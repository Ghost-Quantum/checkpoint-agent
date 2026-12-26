# Checkpoint Agent

**Safe execution for AI agents, built on [virtax](https://virtax.dev) points.**

AI agents break things. Checkpoint Agent makes every risky step reversible:
before an agent runs a task, capture a virtax **point** (a snapshot with
memory + disks). Run the task on a disposable machine with egress deny-all.
Verify with an independent check. Pass — keep the state and checkpoint again.
Fail — roll back to the point and delete the mutated machine. The bad state
never survives, and a hash-chained evidence log proves what happened.

Built during the virtax holiday hackathon (21 Dec 2026 – 2 Jan 2027) by
GHOST CORP QUANTUM. Everything in this repo is new hackathon work, written
against the official virtax Python SDK (`virtax` on PyPI, ≥ 0.1.19).

## Why points change agent safety

Containers snapshot files. A virtax point snapshots a **running machine** —
memory and disks — and a new machine starts from it in a fraction of a
second. That makes three patterns cheap enough to use on every task:

1. **Checkpoint → task → verify → commit or rollback.** No task can leave
   the workspace worse than it found it.
2. **Fork-and-race.** Clone one point into N machines, try N strategies in
   parallel, keep the first that verifies, delete the rest. Exploration
   without contamination.
3. **Approval gate.** A verified change can be held `PENDING_APPROVAL`;
   a human approves (commit) or rejects (rollback). The agent proposes,
   the human disposes, the point enforces.

## Quickstart (no cluster needed)

The local backend implements the same contract with real subprocesses and
real file state, so the full flow runs anywhere:

```sh
pip install -e .
checkpoint-agent demo
```

Real output:

```
[boot] machine=mch_local_adeddf54847f egress=deny-all
[task] bad-fix verdict=FAIL -> rolled back, app.py=b'def add(a, b):\n    return a - b  # BUG\n'
[race] winner=real-fix
[evidence] 13 records, chain valid: True
```

## On a real virtax cluster

```sh
pip install -e '.[virtax]'
export VIRTAX_API=https://api.your-cluster.example
export VIRTAX_API_KEY=...   # vx key create
checkpoint-agent demo --virtax
```

The identical code now boots an OCI machine (`python:3.12-slim` by default),
attaches it to a network with **egress deny-all** (`deny 0.0.0.0/0`,
`deny ::/0`), captures points with `machine.capture(wait=True)`, rolls back
by starting a fresh machine from the point (`image.point`) and removing the
mutated one, and races strategies on point clones.

## Library use

```python
from checkpoint_agent import CheckpointAgent, VirtaxBackend

agent = CheckpointAgent(VirtaxBackend(), evidence_path="evidence.jsonl")
s = agent.session("fixer")
s.write("app.py", b"def add(a,b): return a-b  # BUG\n")

result = s.run_task(
    "fix-add",
    ["python3", "-c", "open('app.py','w').write('def add(a,b): return a+b\\n')"],
    verify=["python3", "test_app.py"],   # independent check
    needs_approval=True,                  # hold for a human
)
if result.verdict.value == "PENDING_APPROVAL":
    s.approve()   # or s.reject() -> instant rollback to the pre-task point

winner = s.race({                          # fork the point, race strategies
    "strategy-a": ["./try_a.sh"],
    "strategy-b": ["./try_b.sh"],
}, verify=["python3", "test_app.py"])
```

## How it works under the hood

| Step | virtax API (official Python SDK) |
|---|---|
| Boot disposable machine | `image.oci()` → `machine.create(wait=True)` with a `NetDevice` carrying deny-all egress `Rule`s |
| Checkpoint | `machine.capture(name, wait=True)` → ready point |
| Run task / verify | `inside.exec()` streaming `Output` / `Errors` / `Exited` |
| Seed / inspect files | `fs.write()` / `fs.read()` |
| Rollback | `image.point(point)` → `machine.create(wait=True)`, then `machine.remove(old, disks="boot")` |
| Fork-and-race | one `image.point()` clone per strategy; losers removed |
| Open egress deliberately | `machine.egress()` allow-list on tcp/443, deny-all stays last |

Design choices worth judging:

- **The point is the truth, the machine is disposable.** Rollback never
  tries to undo mutations in place; it starts clean from the snapshot and
  deletes the mutated machine, so partial writes, stray processes and
  in-memory state all die with it.
- **Verify is independent of the task.** A task that exits 0 but breaks
  the check still rolls back (see the demo's `bad-fix`: exit 0, verify 1,
  FAIL).
- **Egress deny-all by default**, opened per-CIDR on tcp/443 only, and
  every opening is evidence-logged.
- **Evidence is hash-chained** (sha256 over the previous record), so the
  audit trail of checkpoints, verdicts, approvals and rollbacks cannot be
  quietly edited after the fact. `agent.log.verify()` re-checks the chain.
- **Same contract, two backends.** `VirtaxBackend` (real cluster) and
  `LocalBackend` (directory + subprocess) share one interface; the agent
  logic, tests and demo are identical on both.

## Tests

```sh
pip install pytest virtax
python -m pytest tests -q   # 7 passed
```

Coverage: failed task rolls back to pre-task bytes; passing task commits;
approval reject removes the change; race keeps only the verified winner and
removes losers; race with no winner keeps the original machine; evidence
tampering is detected; the virtax backend issues the official SDK call
shapes (OCI boot, deny-all egress device, capture, point clone).

## Status / honesty

- Local backend: fully exercised end-to-end (demo + tests above, real
  commands, real rollback).
- Virtax backend: **verified live on a real virtax 0.1.21 cluster**
  (single-node install on a granted boxd machine, 16 vCPU / 32 GiB,
  kernel 6.18, 27 Dec 2026). Real output of `checkpoint-agent demo --virtax`:

  ```
  [boot] machine=mch_ef2e42e61f5d0afd12c5 egress=deny-all
  [task] bad-fix verdict=FAIL -> rolled back, app.py=b'def add(a, b):\n    return a - b  # BUG\n'
  [race] winner=real-fix
  [evidence] 9 records, chain valid: True
  ```

  The live run also hardened the backend against real SDK behaviour:
  `wait=True` returns an `Arrived` wrapper, OCI image args survive a
  `command` override (keep-alive via `sh -c`), point clones must carry
  the same net device, and `fs.read` streams Entry → bytes → count.
- MIT licensed. No telemetry, no network calls except to your cluster.
