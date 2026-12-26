"""Backends.

VirtaxBackend drives a real virtax cluster through the official Python SDK
(`virtax` on PyPI): machines from OCI images, points (memory+disk snapshots),
egress rules, exec, fs. Rollback = start a fresh machine from the point and
remove the mutated one — the point is the truth, the machine is disposable.

LocalBackend implements the same contract with a directory + subprocesses so
the agent logic can be exercised end-to-end anywhere (CI, a laptop) with real
commands and real file state. It is not a mock: tasks really run, checkpoints
really snapshot the tree, rollback really restores it.
"""
import shutil, subprocess, tempfile, time, uuid
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class ExecResult:
    code: int
    output: str
    errors: str


class VirtaxBackend:
    """Real cluster backend on the official virtax Python SDK (>=0.1.19)."""

    def __init__(self, client=None, image="docker.io/library/python:3.12-slim",
                 cpus=2, memory_gib=2):
        if client is None:
            import virtax
            client = virtax.Client()  # VIRTAX_API / VIRTAX_API_KEY env
        self.client = client
        self.image = image
        self.cpus = cpus
        self.memory_gib = memory_gib
        self._net = None

    @staticmethod
    def _unwrap_id(obj) -> str:
        # SDK wait=True returns Arrived(machine=Placed(id=...)); unwrap it.
        for attr in ("machine", "point", "disk"):
            inner = getattr(obj, attr, None)
            if inner is not None and hasattr(inner, "id"):
                return inner.id
        return obj.id if hasattr(obj, "id") else str(obj)

    # -- lifecycle -------------------------------------------------------
    def _network(self):
        if self._net is None:
            nets = self.client.network.list(name="checkpoint-agent")
            self._net = nets[0] if nets else self.client.network.create(
                name="checkpoint-agent")
        return self._net

    def create_machine(self, name: str) -> str:
        import virtax
        start = self.client.image.oci(self.image)
        deny_all = (virtax.Rule(action="deny", to="0.0.0.0/0"),
                    virtax.Rule(action="deny", to="::/0"))
        machine = self.client.machine.create(
            start, cpus=self.cpus, memory=self.memory_gib * virtax.GiB,
            name=name, labels={"app": "checkpoint-agent"},
            command=["sh", "-c", "sleep infinity"],  # image args become $0, harmless
            devices=[virtax.NetDevice(network=self._network().id,
                                      name="net0", egress=deny_all)],
            wait=True)
        return self._unwrap_id(machine)

    def remove_machine(self, machine_id: str) -> None:
        try:
            self.client.machine.stop(machine_id, wait=True)
        except Exception:
            pass
        self.client.machine.remove(machine_id, disks="boot")

    def clone_from_point(self, point_id: str, name: str) -> str:
        import virtax
        start = self.client.image.point(point_id)
        deny_all = (virtax.Rule(action="deny", to="0.0.0.0/0"),
                    virtax.Rule(action="deny", to="::/0"))
        machine = self.client.machine.create(
            start, name=name, labels={"app": "checkpoint-agent"},
            devices=[virtax.NetDevice(network=self._network().id,
                                      name="net0", egress=deny_all)],
            wait=True)
        return self._unwrap_id(machine)

    # -- checkpoint ------------------------------------------------------
    def capture_point(self, machine_id: str, name: str) -> str:
        point = self.client.machine.capture(machine_id, name=name, wait=True)
        return self._unwrap_id(point)

    def remove_point(self, point_id: str) -> None:
        self.client.point.remove(point_id)

    # -- inside ----------------------------------------------------------
    def exec(self, machine_id: str, command: list[str],
             timeout_s: int = 120) -> ExecResult:
        from datetime import timedelta
        out, err, code = [], [], None
        cmd = self._retry(lambda: self.client.inside.exec(
            machine_id, command, timeout=timedelta(seconds=timeout_s)))
        for event in cmd:
            kind = type(event).__name__
            if kind == "Output":
                out.append(event.bytes)
            elif kind == "Errors":
                err.append(event.bytes)
            elif kind == "Exited":
                code = event.code
        return ExecResult(code if code is not None else -1,
                          b"".join(out).decode(errors="replace"),
                          b"".join(err).decode(errors="replace"))

    def _retry(self, fn, tries=30):
        # A freshly arrived machine's init may need a moment before fs/exec.
        for i in range(tries):
            try:
                return fn()
            except Exception as e:
                if i == tries - 1 or type(e).__name__ not in ("Unavailable", "Conflict"):
                    raise
                time.sleep(1)

    def write_file(self, machine_id: str, path: str, data: bytes) -> None:
        self._retry(lambda: self.client.fs.write(machine_id, path, data))

    def read_file(self, machine_id: str, path: str) -> bytes:
        chunks = []
        for part in self._retry(lambda: list(self.client.fs.read(machine_id, path))):
            # Stream: Entry first, then byte chunks, then a count.
            if isinstance(part, (bytes, bytearray)):
                chunks.append(bytes(part))
            elif hasattr(part, "bytes"):
                chunks.append(part.bytes)
        return b"".join(chunks)

    def set_egress(self, machine_id: str, allow: list[str]) -> None:
        """allow=[] means deny-all. Entries are CIDRs allowed on tcp/443."""
        import virtax
        rules = [virtax.Rule(action="allow", to=cidr, protocol="tcp",
                             ports=(443,)) for cidr in allow]
        rules += [virtax.Rule(action="deny", to="0.0.0.0/0"),
                  virtax.Rule(action="deny", to="::/0")]
        self.client.machine.egress(machine_id, "net0", tuple(rules))


@dataclass
class _LocalMachine:
    root: Path
    points: dict = field(default_factory=dict)


class LocalBackend:
    """Same contract, local directory + real subprocess execution."""

    def __init__(self, base=None):
        self.base = Path(base or tempfile.mkdtemp(prefix="checkpoint-agent-"))
        self.base.mkdir(parents=True, exist_ok=True)
        self.machines: dict[str, _LocalMachine] = {}
        self.egress: dict[str, list[str]] = {}

    def create_machine(self, name: str) -> str:
        mid = f"mch_local_{uuid.uuid4().hex[:12]}"
        root = self.base / mid
        (root / "work").mkdir(parents=True)
        self.machines[mid] = _LocalMachine(root)
        self.egress[mid] = []  # deny-all by default, recorded not enforced
        return mid

    def remove_machine(self, machine_id: str) -> None:
        m = self.machines.pop(machine_id, None)
        if m:
            shutil.rmtree(m.root, ignore_errors=True)

    def clone_from_point(self, point_id: str, name: str) -> str:
        for m in self.machines.values():
            if point_id in m.points:
                new_id = self.create_machine(name)
                dst = self.machines[new_id].root / "work"
                shutil.rmtree(dst)
                shutil.copytree(m.points[point_id], dst)
                return new_id
        raise KeyError(f"no such point {point_id}")

    def capture_point(self, machine_id: str, name: str) -> str:
        m = self.machines[machine_id]
        pid = f"pnt_local_{uuid.uuid4().hex[:12]}"
        snap = m.root / "points" / pid
        snap.parent.mkdir(exist_ok=True)
        shutil.copytree(m.root / "work", snap)
        m.points[pid] = snap
        return pid

    def remove_point(self, point_id: str) -> None:
        for m in self.machines.values():
            if point_id in m.points:
                shutil.rmtree(m.points.pop(point_id), ignore_errors=True)

    def exec(self, machine_id: str, command: list[str],
             timeout_s: int = 120) -> ExecResult:
        cwd = self.machines[machine_id].root / "work"
        try:
            p = subprocess.run(command, cwd=cwd, capture_output=True,
                               text=True, timeout=timeout_s)
            return ExecResult(p.returncode, p.stdout, p.stderr)
        except subprocess.TimeoutExpired as e:
            return ExecResult(-1, e.stdout or "", "timeout")

    def write_file(self, machine_id: str, path: str, data: bytes) -> None:
        target = self.machines[machine_id].root / "work" / path.lstrip("/")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def read_file(self, machine_id: str, path: str) -> bytes:
        return (self.machines[machine_id].root / "work"
                / path.lstrip("/")).read_bytes()

    def set_egress(self, machine_id: str, allow: list[str]) -> None:
        self.egress[machine_id] = list(allow)
