"""Checkpoint Agent core.

The pattern, for any AI agent that runs risky commands:

  1. Boot a disposable machine, egress deny-all.
  2. Capture a point (memory+disk snapshot) BEFORE the risky task.
  3. Run the task. Verify with an independent check command.
  4. PASS  -> keep the machine, capture a new point, continue.
     FAIL  -> roll back: fresh machine from the pre-task point, mutated
              machine removed. The bad state never survives.
  5. Fork-and-race: clone the point into N machines, try N strategies in
     parallel, keep the first that verifies, discard the rest.
  6. Every step lands in a hash-chained evidence log.

Approval gate: a task marked `needs_approval` pauses after verification and
only commits (keeps state) when approve() is called; reject() rolls back.
"""
import uuid
from dataclasses import dataclass
from enum import Enum

from .evidence import EvidenceLog


class Verdict(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    PENDING_APPROVAL = "PENDING_APPROVAL"


@dataclass
class TaskResult:
    name: str
    verdict: Verdict
    exit_code: int
    output: str
    errors: str
    verify_code: int | None
    point_before: str
    machine_id: str


class Session:
    def __init__(self, agent, machine_id, name):
        self.agent = agent
        self.backend = agent.backend
        self.log = agent.log
        self.machine_id = machine_id
        self.name = name
        self._pending: TaskResult | None = None
        self._last_point: str | None = None

    # -- primitives ------------------------------------------------------
    def exec(self, command, timeout_s=120):
        return self.backend.exec(self.machine_id, command, timeout_s)

    def write(self, path, data: bytes):
        self.backend.write_file(self.machine_id, path, data)

    def read(self, path) -> bytes:
        return self.backend.read_file(self.machine_id, path)

    def allow_egress(self, cidrs: list[str]):
        self.backend.set_egress(self.machine_id, cidrs)
        self.log.record("egress", machine=self.machine_id, allow=cidrs)

    def checkpoint(self, label="checkpoint") -> str:
        pid = self.backend.capture_point(
            self.machine_id, f"{self.name}-{label}-{uuid.uuid4().hex[:6]}")
        self._last_point = pid
        self.log.record("checkpoint", machine=self.machine_id, point=pid,
                        label=label)
        return pid

    def rollback(self, point_id: str | None = None) -> str:
        point_id = point_id or self._last_point
        if not point_id:
            raise RuntimeError("no checkpoint to roll back to")
        old = self.machine_id
        self.machine_id = self.backend.clone_from_point(
            point_id, f"{self.name}-rollback")
        self.backend.remove_machine(old)
        self.log.record("rollback", **{"from": old, "to": self.machine_id,
                                       "point": point_id})
        return self.machine_id

    # -- the guarded task -------------------------------------------------
    def run_task(self, name: str, command: list[str],
                 verify: list[str] | None = None,
                 needs_approval: bool = False,
                 timeout_s: int = 120) -> TaskResult:
        point = self.checkpoint(label=f"before-{name}")
        res = self.exec(command, timeout_s)
        verify_code = None
        ok = res.code == 0
        if verify is not None:
            v = self.exec(verify, timeout_s)
            verify_code = v.code
            ok = ok and v.code == 0
        verdict = (Verdict.PENDING_APPROVAL if ok and needs_approval
                   else Verdict.PASS if ok else Verdict.FAIL)
        result = TaskResult(name, verdict, res.code, res.output, res.errors,
                            verify_code, point, self.machine_id)
        self.log.record("task", name=name, verdict=verdict.value,
                        exit_code=res.code, verify_code=verify_code,
                        point_before=point, machine=self.machine_id)
        if verdict is Verdict.FAIL:
            self.rollback(point)
            result.machine_id = self.machine_id
        elif verdict is Verdict.PENDING_APPROVAL:
            self._pending = result
        else:
            self.checkpoint(label=f"after-{name}")
        return result

    def approve(self) -> TaskResult:
        if not self._pending:
            raise RuntimeError("nothing pending approval")
        result, self._pending = self._pending, None
        result.verdict = Verdict.PASS
        self.log.record("approved", name=result.name)
        self.checkpoint(label=f"after-{result.name}")
        return result

    def reject(self) -> TaskResult:
        if not self._pending:
            raise RuntimeError("nothing pending approval")
        result, self._pending = self._pending, None
        result.verdict = Verdict.FAIL
        self.log.record("rejected", name=result.name)
        self.rollback(result.point_before)
        result.machine_id = self.machine_id
        return result

    # -- fork and race ------------------------------------------------------
    def race(self, strategies: dict[str, list[str]],
             verify: list[str] | None = None,
             timeout_s: int = 120) -> TaskResult | None:
        """Clone the current point per strategy; first verified PASS wins
        and becomes this session's machine. Losers are removed."""
        base_point = self.checkpoint(label="before-race")
        winner = None
        clones = {label: self.backend.clone_from_point(base_point, f"race-{label}")
                  for label in strategies}

        def attempt(label, command):
            mid = clones[label]
            res = self.backend.exec(mid, command, timeout_s)
            ok, vcode = res.code == 0, None
            if ok and verify is not None:
                v = self.backend.exec(mid, verify, timeout_s)
                vcode, ok = v.code, v.code == 0
            return label, mid, res, ok, vcode

        # Strategies run in parallel on separate point clones; results are
        # judged in declaration order so the winner is deterministic.
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=len(strategies)) as pool:
            results = list(pool.map(lambda kv: attempt(*kv), strategies.items()))
        for label, mid, res, ok, vcode in results:
            self.log.record("race_attempt", strategy=label, ok=ok,
                            exit_code=res.code, verify_code=vcode, machine=mid)
            if ok and winner is None:
                winner = TaskResult(label, Verdict.PASS, res.code, res.output,
                                    res.errors, vcode, base_point, mid)
        for label, mid in clones.items():
            if winner is None or mid != winner.machine_id:
                self.backend.remove_machine(mid)
        if winner is not None:
            old = self.machine_id
            self.machine_id = winner.machine_id
            self.backend.remove_machine(old)
            self.log.record("race_winner", strategy=winner.name,
                            machine=self.machine_id)
            self.checkpoint(label="after-race")
        else:
            self.log.record("race_no_winner", machine=self.machine_id)
        return winner

    def close(self):
        self.backend.remove_machine(self.machine_id)
        self.log.record("session_closed", machine=self.machine_id)


class CheckpointAgent:
    def __init__(self, backend, evidence_path=None):
        self.backend = backend
        self.log = EvidenceLog(evidence_path)

    def session(self, name="agent") -> Session:
        mid = self.backend.create_machine(name)
        self.log.record("session_started", machine=mid, name=name,
                        egress="deny-all")
        return Session(self, mid, name)
