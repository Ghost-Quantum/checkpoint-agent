"""checkpoint-agent demo [--virtax] — run the end-to-end demo."""
import sys

def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] != "demo":
        print("usage: checkpoint-agent demo [--virtax]"); return 2
    from . import CheckpointAgent, LocalBackend, Verdict, VirtaxBackend
    backend = VirtaxBackend() if "--virtax" in argv else LocalBackend()
    agent = CheckpointAgent(backend, evidence_path="evidence.jsonl")
    s = agent.session("demo-agent")
    print(f"[boot] machine={s.machine_id} egress=deny-all")
    s.write("app.py", b"def add(a, b):\n    return a - b  # BUG\n")
    s.write("test_app.py", b"from app import add\nassert add(2, 3) == 5\n")
    r = s.run_task("bad-fix", ["python3", "-c",
                   "open('app.py','w').write('def add(a,b): return 0\\n')"],
                   verify=["python3", "test_app.py"])
    print(f"[task] bad-fix verdict={r.verdict.value} -> rolled back, "
          f"app.py={s.read('app.py')!r}")
    w = s.race({"guess-42": ["python3", "-c",
                "open('app.py','w').write('def add(a,b): return 42\\n')"],
                "real-fix": ["python3", "-c",
                "open('app.py','w').write('def add(a,b): return a+b\\n')"]},
               verify=["python3", "test_app.py"])
    print(f"[race] winner={w.name if w else None}")
    print(f"[evidence] {len(agent.log.records)} records, "
          f"chain valid: {agent.log.verify()}")
    s.close()
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
