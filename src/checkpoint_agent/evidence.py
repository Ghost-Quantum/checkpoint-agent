"""Hash-chained evidence log: every checkpoint, task, verdict is recorded
and chained (sha256 of previous record) so the trail cannot be quietly edited."""
import hashlib, json, time
from pathlib import Path

class EvidenceLog:
    def __init__(self, path=None):
        self.path = Path(path) if path else None
        self.records = []
        self._prev = "0" * 64
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)

    def record(self, event: str, **fields) -> dict:
        rec = {"seq": len(self.records), "ts": round(time.time(), 3),
               "event": event, "prev": self._prev, **fields}
        rec["hash"] = hashlib.sha256(
            json.dumps(rec, sort_keys=True, default=str).encode()).hexdigest()
        self._prev = rec["hash"]
        self.records.append(rec)
        if self.path:
            with self.path.open("a") as f:
                f.write(json.dumps(rec, default=str) + "\n")
        return rec

    def verify(self) -> bool:
        prev = "0" * 64
        for rec in self.records:
            if rec["prev"] != prev:
                return False
            body = {k: v for k, v in rec.items() if k != "hash"}
            if hashlib.sha256(json.dumps(body, sort_keys=True,
                    default=str).encode()).hexdigest() != rec["hash"]:
                return False
            prev = rec["hash"]
        return True
