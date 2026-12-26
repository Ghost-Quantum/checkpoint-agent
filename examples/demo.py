"""End-to-end demo. Local backend by default; set VIRTAX_API/VIRTAX_API_KEY
and pass --virtax to run the identical flow on a real virtax cluster."""
import json, sys
sys.path.insert(0, "src")
from checkpoint_agent import CheckpointAgent, LocalBackend, VirtaxBackend

backend = VirtaxBackend() if "--virtax" in sys.argv else LocalBackend()
agent = CheckpointAgent(backend, evidence_path="evidence.jsonl")
s = agent.session("demo-agent")
print(f"[boot] machine={s.machine_id} egress=deny-all")

# Seed a tiny project the agent must fix
s.write("app.py", b"def add(a, b):\n    return a - b  # BUG\n")
s.write("test_app.py", b"from app import add\nassert add(2, 3) == 5\nprint('tests pass')\n")

# 1) A bad fix: verified FAIL -> automatic rollback, bug state restored
r = s.run_task("bad-fix",
               ["python3", "-c", "open('app.py','w').write('def add(a,b): return 0\\n')"],
               verify=["python3", "test_app.py"])
print(f"[task] bad-fix verdict={r.verdict.value} verify_code={r.verify_code}")
print(f"[rollback] machine now {s.machine_id}; app.py = {s.read('app.py')!r}")

# 2) Fork-and-race two strategies; only the correct one survives
winner = s.race(
    {"guess-42": ["python3", "-c", "open('app.py','w').write('def add(a,b): return 42\\n')"],
     "real-fix": ["python3", "-c", "open('app.py','w').write('def add(a,b): return a+b\\n')"]},
    verify=["python3", "test_app.py"])
print(f"[race] winner={winner.name if winner else None}")

# 3) Approval gate: verified change held until a human approves
r = s.run_task("add-readme",
               ["python3", "-c", "open('README.md','w').write('# fixed\\n')"],
               verify=["python3", "test_app.py"], needs_approval=True)
print(f"[gate] add-readme verdict={r.verdict.value} -> approving")
s.approve()
print(f"[gate] README.md = {s.read('README.md')!r}")

print(f"[evidence] {len(agent.log.records)} records, chain valid: {agent.log.verify()}")
for rec in agent.log.records:
    print(" ", json.dumps({k: rec[k] for k in rec if k not in ('hash', 'prev', 'ts')}))
s.close()
print("[done] session closed, machine removed")
