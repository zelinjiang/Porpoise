"""Local checkpoints, cancellation requests and per-run event logs."""
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time


_LOG_BYTES = 1024 * 1024
_LOG_BACKUPS = 3


class JournalBusy(RuntimeError):
    """Another process holds the project lock."""


def _checksum(state):
    data = json.dumps(state, sort_keys=True, allow_nan=False).encode()
    return hashlib.sha256(data).hexdigest()


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Journal:
    """Hold the project lock across validation, dispatch and checkpointing."""

    def __init__(self, project: Path):
        self.fd = None
        self.project = project.resolve(strict=True)
        if hasattr(fcntl, "F_GETPATH"):
            # macOS realpath can retain alternate spellings on case-insensitive disks.
            fd = os.open(self.project, os.O_RDONLY | os.O_DIRECTORY)
            try:
                actual = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024))
                self.project = Path(os.fsdecode(actual.split(b"\0")[0]))
            finally:
                os.close(fd)
        home = Path(os.environ.get("PORPOISE_HOME", "~/.local/state/porpoise")).expanduser().resolve()
        if home.is_relative_to(self.project) or any(
                p.exists() and p.samefile(self.project) for p in (home, *home.parents)):
            raise RuntimeError("Keep PORPOISE_HOME outside the project")
        self.root = home / hashlib.sha256(os.fsencode(self.project)).hexdigest()

    def __enter__(self):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.fd = os.open(self.root / ".lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(self.fd)
            self.fd = None
            if isinstance(exc, BlockingIOError):
                raise JournalBusy("Cannot lock project for exclusive use") from exc
            raise RuntimeError("Cannot lock project for exclusive use") from exc
        self.path = None
        return self

    def __exit__(self, *args):
        # Never LOCK_UN. A server started with pass_fds=(journal.fd,) may
        # still hold the same open file description after controller exit.
        os.close(self.fd)
        self.fd = None

    def _path(self, run):
        if not isinstance(run, str) or not re.fullmatch("[0-9a-f]{32}", run):
            raise RuntimeError("Expected a hexadecimal run identifier")
        return self.root / run / "checkpoint.json"

    def _validate(self, state, run):
        if (not isinstance(state, dict) or state.get("run") != run
                or state.get("project") != str(self.project)
                or not isinstance(state.get("status"), str) or not state["status"]):
            raise RuntimeError("Invalid checkpoint identity or status")

    def snapshot(self, run):
        """Read a single atomically published checkpoint without taking the writer lock."""
        path = self._path(run)
        try:
            record = json.loads(path.read_bytes())
        except (FileNotFoundError, ValueError) as exc:
            raise RuntimeError(f"Missing or unreadable checkpoint: {path}") from exc
        if not isinstance(record, dict) or record.get("sha256") != _checksum(record.get("state")):
            raise RuntimeError(f"Checkpoint checksum mismatch: {path}")
        self._validate(record["state"], run)
        return record["state"]

    def request_cancel(self, run):
        """Signal the writer without competing for its lock or rewriting its checkpoint."""
        state = self.snapshot(run)
        if state.get("version") != 2:
            raise RuntimeError("Cancellation requires a V2 checkpoint")
        if state["status"] in ("done", "cancelled"):
            return False
        marker = self._path(run).with_name("cancel.requested")
        try:
            marker.touch(mode=0o600, exist_ok=False)
        except FileExistsError:
            return True
        _sync_directory(marker.parent)
        return True

    def cancel_requested(self, run):
        return self._path(run).with_name("cancel.requested").exists()

    def log_path(self, run):
        return self._path(run).with_name("events.jsonl")

    def event(self, state, name, **fields):
        """Append only explicit event metadata. Never serialize the full checkpoint."""
        self._require_open(state["run"])
        fields.update(timestamp=datetime.now(timezone.utc).isoformat(), run=state["run"],
                      supervisor=state.get("supervisor"), event=name)
        line = (json.dumps(fields, allow_nan=False, ensure_ascii=False) + "\n").encode()
        path = self.log_path(state["run"])
        if path.exists() and path.stat().st_size + len(line) > _LOG_BYTES:
            for index in range(_LOG_BACKUPS, 0, -1):
                older = path.with_name(f"{path.name}.{index - 1}") if index > 1 else path
                if older.exists():
                    older.replace(path.with_name(f"{path.name}.{index}"))
        with path.open("ab") as log:
            log.write(line)

    def _receipt(self, folder):
        return _checksum(dict(run=folder.name, project=str(self.project))).encode()

    def _retire(self, folder, state):
        """Only reclaim a verified, terminal generation under the project lock."""
        if (folder.is_symlink() or state.get("version") != 2 or state.get("pid")
                or state.get("active") or state.get("wake")):
            return
        files = [folder / name for name in ("checkpoint.json", "mirror.json", "generation")]
        cutoff = time.time() - 7 * 86400
        try:
            for field in ("started", "finished"):
                if field in state and not (0 < state[field] < cutoff):
                    return
            for path in files:
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_mtime >= cutoff or info.st_nlink != 1:
                    return
            digest = _checksum(state)
            if files[2].read_text() != digest or json.loads(files[1].read_bytes()) != state:
                return
            # Publish the receipt before removing the primary so a directory
            # of retained logs is distinguishable from a lost dispatch.
            with (folder / "retired").open("xb") as output:
                output.write(self._receipt(folder))
                output.flush()
                os.fsync(output.fileno())
            _sync_directory(folder)
            for path in reversed(files):
                path.unlink()
            _sync_directory(folder)
        except (OSError, ValueError, TypeError):
            # Leave uncertain records alone, including an interrupted cleanup.
            return

    def _retired(self, folder):
        receipt = folder / "retired"
        return (not folder.is_symlink() and receipt.is_file() and not receipt.is_symlink()
                and not self._path(folder.name).exists()
                and receipt.read_bytes() == self._receipt(folder))

    def start(self, state: dict):
        if self.fd is None:
            raise RuntimeError("Journal is not locked")
        run = state["run"]
        path = self._path(run)
        self._validate(state, run)
        completed = []
        for entry in self.root.iterdir():
            if entry.name == ".lock" or self._retired(entry):
                continue
            saved = self.snapshot(entry.name)
            if saved["status"] not in ("done", "cancelled"):
                raise RuntimeError(f"Unresolved run: {entry.name}")
            if saved.get("version") == 2 and not entry.is_symlink():
                completed.append(entry)
        # An unresolved task or uncertain dispatch may still depend on old evidence.
        for entry in completed:
            self._retire(entry, self.snapshot(entry.name))
        # A missing checkpoint without a retirement receipt still blocks dispatch.
        path.parent.mkdir(mode=0o700)
        _sync_directory(self.root)
        self.path = path
        self._write(state)

    def load(self, run_id: str) -> dict:
        if self.fd is None:
            raise RuntimeError("Journal is not locked")
        self.path = self._path(run_id)
        try:
            state = self.snapshot(run_id)
        except RuntimeError:
            # A mirror is usable only for the committed generation. Never
            # silently roll back across a dispatch intent or receipt.
            mirror = self.path.with_name("mirror.json")
            if not mirror.exists():
                raise
            state = json.loads(mirror.read_bytes())
            self._validate(state, run_id)
            if _checksum(state) != self.path.with_name("generation").read_text():
                raise RuntimeError("Unconfirmed checkpoint generation")
            self._write(state)
        self._digest = _checksum(state)
        return state

    def _require_open(self, run):
        if self.fd is None or self._path(run) != self.path:
            raise RuntimeError("Run does not match the open checkpoint")

    def save(self, state: dict):
        run = state["run"]
        self._require_open(run)
        self._validate(state, run)
        previous = self.snapshot(run)
        if previous["status"] in ("done", "cancelled") or _checksum(previous) != self._digest:
            raise RuntimeError("Checkpoint already completed or changed")
        digest = _checksum(state)
        if digest != self._digest:
            self._write(state, digest)

    def _write(self, state, digest=None):
        digest = digest or _checksum(state)
        if state.get("version") == 2:
            self._publish("generation", digest.encode())
            self._publish("mirror.json", json.dumps(state).encode())
        self._publish(self.path.name, json.dumps(dict(state=state, sha256=digest), indent=2).encode())
        if self.snapshot(state["run"]) != state:
            raise RuntimeError("Checkpoint readback mismatch")
        self._digest = digest

    def _publish(self, name, data):
        with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as staged:
            temp = Path(staged.name)
            try:
                staged.write(data)
                staged.flush()
                os.fsync(staged.fileno())
                os.replace(temp, self.path.with_name(name))
            finally:
                temp.unlink(missing_ok=True)
        _sync_directory(self.path.parent)
