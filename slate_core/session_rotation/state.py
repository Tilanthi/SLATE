"""Rotation state machine: phases, per-session stop counts, lock, rate limits.

State file: ``<handover_dir>/state.json`` (machine-readable, atomically
written). Every read-modify-write goes through :func:`update_state`, which
holds an exclusive flock so concurrent writers (Stop hook, supervisor
heartbeat, CLI) can never lose each other's updates. Lock:
``<handover_dir>/lock`` (O_EXCL create, supervisor-pid-recorded, stale locks
stolen after ``stale_seconds``). All decisions are made from the state file
so the hook, the supervisor and the CLI agree without talking to each other.

Phases: idle → requested (handover asked) → announcing (validated, announce
turn in flight) → ready (session idle at the prompt; the supervisor may end
it) → (rotating/failed are supervisor-side markers) → idle.
"""
import fcntl
import json
import os
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

STATE_FILENAME = "state.json"
STATE_LOCK_FILENAME = ".state.lock"
LOCK_FILENAME = "lock"

PHASES = ("idle", "requested", "announcing", "ready", "rotating", "failed")


def new_rotation_id(now: float | None = None) -> str:
    stamp = datetime.fromtimestamp(
        now if now is not None else time.time(), tz=timezone.utc
    ).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{uuid.uuid4().hex[:8]}"


@dataclass
class RotationState:
    phase: str = "idle"
    rotation_id: str | None = None
    requesting_session: str | None = None
    requested_at: float | None = None
    ready_at: float | None = None
    candidate_path: str | None = None
    active_model: str | None = None
    supervisor_pid: int | None = None
    supervisor_heartbeat: float | None = None
    cooldown_until: float = 0.0
    rotations: list = field(default_factory=list)
    stops: dict = field(default_factory=dict)
    candidate_strikes: int = 0
    last_message: str = ""


def rotation_dir(project_root: Path, cfg: dict) -> Path:
    return Path(project_root) / cfg["handover_dir"]


def load_state(directory: Path) -> RotationState:
    path = Path(directory) / STATE_FILENAME
    try:
        data = json.loads(path.read_text())
        known = {f for f in RotationState.__dataclass_fields__}
        return RotationState(**{k: v for k, v in data.items() if k in known})
    except (OSError, ValueError, TypeError):
        return RotationState()


def save_state(directory: Path, st: RotationState) -> None:
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / STATE_FILENAME
    fd, tmp_name = tempfile.mkstemp(dir=str(directory), prefix=".tmp-state-")
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(asdict(st), fh, indent=1, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def update_state(directory: Path, mutator):
    """Exclusive-flock read-modify-write of the state file.

    ``mutator(state)`` mutates the RotationState in place and may return a
    value, which is passed through. Concurrent writers (Stop hook,
    supervisor heartbeat, CLI helpers) are serialized, so no update is lost.
    """
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    lock_path = directory / STATE_LOCK_FILENAME
    with open(lock_path, "w") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            st = load_state(directory)
            result = mutator(st)
            save_state(directory, st)
            return result
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def record_stop(st: RotationState, session_id: str) -> int:
    st.stops[session_id] = st.stops.get(session_id, 0) + 1
    return st.stops[session_id]


def turns_since_rotation_ok(st: RotationState, cfg: dict, session_id: str) -> bool:
    """Guard RESUMED sessions only (spec req. 7: useful work after rotation).

    A session that has never rotated is exactly the one the 150k trigger is
    for — the guard must not suppress it, or the stops counter (which only
    resets on a rotation) would silently suppress rotation forever.
    """
    if not st.rotations:
        return True
    return st.stops.get(session_id, 0) >= cfg["min_turns_between_rotations"]


def rate_limit_ok(st: RotationState, cfg: dict, now: float) -> tuple:
    """(allowed, reason) covering cooldown and the rolling hourly window."""
    if st.cooldown_until > now:
        remaining = int(st.cooldown_until - now)
        return False, f"cooldown active, {remaining}s remaining"
    window = [t for t in st.rotations if now - t <= 3600]
    limit = cfg["max_rotations_per_hour"]
    if len(window) >= limit:
        return False, f"hourly rotation cap reached ({len(window)}/{limit} in the last hour)"
    return True, ""


def _owner_pid() -> int:
    """Lock owner: the supervisor pid when running under it, else this process.

    The supervisor's _sup-lock/_sup-unlock run in DIFFERENT python processes;
    ownership must bind to the long-lived supervisor, not the helper.
    """
    try:
        return int(os.environ.get("CLAUDE_ROTATE_SUPERVISOR_PID", "")) or os.getpid()
    except ValueError:
        return os.getpid()


def acquire_lock(directory: Path, stale_seconds: float = 3600) -> bool:
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / LOCK_FILENAME
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        with os.fdopen(fd, "w") as fh:
            fh.write(f"pid={_owner_pid()} at={time.time()}\n")
        return True
    except FileExistsError:
        try:
            age = time.time() - path.stat().st_mtime
            if age > stale_seconds:
                path.unlink()
                return acquire_lock(directory, stale_seconds)
        except OSError:
            return acquire_lock(directory, stale_seconds)
        return False


def lock_is_mine(directory: Path) -> bool:
    path = Path(directory) / LOCK_FILENAME
    try:
        return f"pid={_owner_pid()}" in path.read_text()
    except OSError:
        return False


def release_lock(directory: Path) -> None:
    path = Path(directory) / LOCK_FILENAME
    try:
        if f"pid={_owner_pid()}" in path.read_text():
            path.unlink()
    except OSError:
        pass


def supervisor_alive(st: RotationState, now: float, max_age: float = 30.0) -> bool:
    if st.supervisor_pid is None or st.supervisor_heartbeat is None:
        return False
    return (now - st.supervisor_heartbeat) <= max_age
