import sys
sys.path.insert(0, "src")
from checkpoint_agent import CheckpointAgent, LocalBackend, Verdict
from checkpoint_agent.backends import VirtaxBackend


def make():
    agent = CheckpointAgent(LocalBackend())
    s = agent.session("t")
    s.write("app.py", b"def add(a,b):\n    return a-b\n")
    s.write("test_app.py", b"from app import add\nassert add(2,3)==5\n")
    return agent, s


def test_failed_task_rolls_back():
    agent, s = make()
    r = s.run_task("bad", ["python3", "-c", "open('app.py','w').write('x=1')"],
                   verify=["python3", "test_app.py"])
    assert r.verdict is Verdict.FAIL
    assert b"a-b" in s.read("app.py")          # pre-task state restored
    assert agent.log.verify()


def test_passing_task_commits():
    agent, s = make()
    r = s.run_task("fix", ["python3", "-c",
                   "open('app.py','w').write('def add(a,b): return a+b\\n')"],
                   verify=["python3", "test_app.py"])
    assert r.verdict is Verdict.PASS
    assert b"a+b" in s.read("app.py")


def test_approval_gate_reject_rolls_back():
    agent, s = make()
    r = s.run_task("risky", ["python3", "-c", "open('new.txt','w').write('hi')"],
                   needs_approval=True)
    assert r.verdict is Verdict.PENDING_APPROVAL
    s.reject()
    try:
        s.read("new.txt"); assert False, "rejected file must be gone"
    except FileNotFoundError:
        pass


def test_race_keeps_only_winner():
    agent, s = make()
    w = s.race({"wrong": ["python3", "-c", "open('app.py','w').write('def add(a,b): return 9\\n')"],
                "right": ["python3", "-c", "open('app.py','w').write('def add(a,b): return a+b\\n')"]},
               verify=["python3", "test_app.py"])
    assert w.name == "right"
    assert s.exec(["python3", "test_app.py"]).code == 0
    assert len(s.backend.machines) == 1        # losers + original removed


def test_race_no_winner_keeps_original():
    agent, s = make()
    before = s.machine_id
    w = s.race({"a": ["python3", "-c", "raise SystemExit(1)"]})
    assert w is None and s.machine_id == before


def test_evidence_chain_tamper_detected():
    agent, s = make()
    s.checkpoint("x")
    assert agent.log.verify()
    agent.log.records[0]["name"] = "forged"
    assert not agent.log.verify()


class _Stub:
    """Records virtax SDK calls; mimics 0.1.21 shapes."""
    def __init__(self): self.calls = []
    def __getattr__(self, ns):
        outer = self
        class NS:
            def __getattr__(self, method):
                def call(*a, **kw):
                    outer.calls.append((ns, method, a, kw))
                    if method == "list": return []
                    if method in ("create", "capture"):
                        return type("R", (), {"id": f"{ns}_id"})()
                    if method == "oci": return "start-oci"
                    if method == "point": return "start-point"
                    return type("R", (), {"id": "x_id"})()
                return call
        return NS()


def test_virtax_backend_uses_official_sdk_shapes():
    stub = _Stub()
    b = VirtaxBackend(client=stub)
    mid = b.create_machine("agent-1")
    kinds = [(ns, m) for ns, m, *_ in stub.calls]
    assert ("image", "oci") in kinds and ("machine", "create") in kinds
    create_kw = [kw for ns, m, a, kw in stub.calls
                 if ns == "machine" and m == "create"][0]
    dev = create_kw["devices"][0]
    assert dev.egress[0].action == "deny" and dev.egress[0].to == "0.0.0.0/0"
    pid = b.capture_point(mid, "before-task")
    assert ("machine", "capture") in [(ns, m) for ns, m, *_ in stub.calls]
    b.clone_from_point(pid, "rollback")
    assert ("image", "point") in [(ns, m) for ns, m, *_ in stub.calls]
