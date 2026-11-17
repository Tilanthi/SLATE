"""Stop-hook decision logic for session rotation.

Run by the project Stop hook (settings.json):
    python3 "$CLAUDE_PROJECT_DIR/slate_core/session_rotation/hook_stop.py"

Receives the hook payload on stdin; prints a JSON decision (block/systemMessage)
or nothing. Fail-safe by design: any internal error exits 0 silently (logged
to ``<handover_dir>/rotation.log``) so the hook can never break a session.

Decision table (in order):
  1. disabled                                         -> allow silently
  2. phase requested (same session only)              -> validate candidate:
     promoting moves requested -> announcing and blocks once with the
     announce instruction; invalid candidates strike (3 strikes cancel)
  3. phase announcing (same session only)             -> announcing -> ready,
     allow the stop (the supervisor now owns termination)
  4. phase ready/rotating/failed                      -> allow silently
  5. stop_hook_active on an idle-phase session        -> allow silently
     (prevents infinite block loops)
  6. idle: unknown usage -> allow; warning -> systemMessage; trigger -> all
     guards (cooldown, hourly cap; turn guard applies only to sessions that
     have already rotated) then request the handover by blocking once with
     the full generation instruction.

Phases 2-4 deliberately run REGARDLESS of stop_hook_active: the continuation
stops (Claude Code docs: "already continuing as a result of a stop hook")
are exactly the stops that must validate the candidate and finish the
rotation — guarding them made automatic rotation unreachable.
"""
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

if __package__ in (None, ""):  # direct script execution: bootstrap sys.path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Import as a TOP-LEVEL package first: `slate_core.session_rotation` executes
# the heavy slate_core/__init__.py (~5 s + logging) on every Stop event, which
# is unacceptable in a per-turn hook and the supervisor's watcher loop. The
# slate_core.* route remains for tests and programmatic use.
try:
    from session_rotation import handover as sr_h
    from session_rotation.config import load_config
    from session_rotation.context_measure import classify, read_context_usage
    from session_rotation.state import (
        load_state,
        new_rotation_id,
        rate_limit_ok,
        rotation_dir,
        supervisor_alive,
        turns_since_rotation_ok,
        update_state,
    )
except ImportError:  # imported as slate_core.session_rotation.*
    from slate_core.session_rotation import handover as sr_h
    from slate_core.session_rotation.config import load_config
    from slate_core.session_rotation.context_measure import classify, read_context_usage
    from slate_core.session_rotation.state import (
        load_state,
        new_rotation_id,
        rate_limit_ok,
        rotation_dir,
        supervisor_alive,
        turns_since_rotation_ok,
        update_state,
    )

STRIKE_LIMIT = 3
LOG_MAX_BYTES = 1_000_000
LOG_KEEP_LINES = 200


def _log(directory: Path, message: str) -> None:
    try:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "rotation.log"
        if path.exists() and path.stat().st_size > LOG_MAX_BYTES:
            lines = path.read_text().splitlines()
            path.write_text("\n".join(lines[-LOG_KEEP_LINES:]) + "\n")
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with open(path, "a") as fh:
            fh.write(f"{stamp} {message}\n")
    except OSError:
        pass


def resolve_transcript(payload: dict) -> Path | None:
    path = payload.get("transcript_path")
    if path:
        return Path(path)
    cwd = payload.get("cwd")
    session_id = payload.get("session_id")
    if cwd and session_id:
        slug = str(cwd).replace("/", "-")
        return Path.home() / ".claude" / "projects" / slug / f"{session_id}.jsonl"
    return None


def _generation_reason(cfg: dict, rotation_id: str, candidate_path: Path,
                       occupied: int, model: str | None) -> str:
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    sections = "\n".join(f"  - {s}" for s in sr_h.REQUIRED_SECTIONS)
    budget_chars = cfg["max_handover_tokens"] * 4
    return (
        f"SESSION ROTATION REQUESTED (rotation {rotation_id}): live context is "
        f"~{occupied} tokens, at or above the configured trigger "
        f"({cfg['trigger_tokens']}). This is a safe turn boundary; write the "
        "session handover now, exactly as follows.\n"
        f"1. With the Write tool, create exactly: {candidate_path}\n"
        "2. Header lines (copy the values verbatim):\n"
        f"   Rotation ID: {rotation_id}\n"
        f"   Generated at (UTC): {now_iso}\n"
        f"   Active model: {model if model else 'UNKNOWN'}\n"
        "3. Include ALL of these sections, each with real content:\n"
        f"{sections}\n"
        f"4. Keep it within the budget (~{cfg['max_handover_tokens']} tokens, "
        f"~{budget_chars} characters): move large evidence into referenced "
        "files. Use UNKNOWN or NOT VERIFIED for missing facts; never invent a "
        "process ID, result, filename or completion status. Never include "
        "secrets, credentials or .env contents — safe paths and references "
        "only.\n"
        "5. Record any long-running computation you leave running: its process "
        "identity, output path and restart/recovery procedure.\n"
        "6. After writing the candidate, stop. Do not start new work. The "
        "session ends at the next stop and a fresh session continues from the "
        "validated handover (which may be stale: the fresh session must check "
        "current Git/filesystem state before acting)."
    )


def _manual_suffix(cfg: dict) -> str:
    return (
        "No supervisor detected: once the handover is validated, exit this "
        "session (Ctrl-D twice or type exit) and continue fresh with: "
        "`bin/claude-rotate <your usual claude arguments>` from the project "
        "root (e.g. bin/claude-rotate --model glm-5.3-flash "
        "--permission-mode acceptEdits)."
    )


def _requested_block_reason(cfg: dict, st, supervisor: bool) -> str:
    base = (
        f"Handover {st.rotation_id} validated and promoted to "
        f"{Path(st.candidate_path).parent / sr_h.HANDOVER_FILENAME}. "
        "Tell the user this session will rotate now, then stop. Do not start "
        "new work."
    )
    if supervisor:
        return base + " The supervisor will end this session and start the fresh one."
    return base + " " + _manual_suffix(cfg)


def _handle_requested(cfg: dict, st, directory: Path, now: float) -> dict | None:
    """Validate the candidate under the state lock; promote to announcing."""
    rotation_id = st.rotation_id

    def mutate(current):
        if current.phase != "requested" or current.rotation_id != rotation_id:
            return None  # state moved underneath us; leave it alone
        candidate = Path(current.candidate_path
                         or directory / f"{sr_h.CANDIDATE_PREFIX}{rotation_id}.md")
        text = ""
        try:
            text = candidate.read_text()
        except OSError:
            pass
        errors = sr_h.validate_handover(text, cfg)
        if not errors:
            try:
                sr_h.promote_candidate(directory, rotation_id, cfg)
            except sr_h.HandoverError as exc:
                errors = [str(exc)]
        if not errors:
            current.phase = "announcing"
            current.last_message = f"handover {rotation_id} validated"
            return {
                "decision": "block",
                "reason": _requested_block_reason(
                    cfg, current, supervisor_alive(current, time.time())),
            }
        current.candidate_strikes += 1
        if current.candidate_strikes >= STRIKE_LIMIT:
            current.phase = "idle"
            current.rotation_id = None
            current.requesting_session = None
            current.candidate_path = None
            current.last_message = (
                "handover generation cancelled after "
                f"{STRIKE_LIMIT} invalid candidates: {errors[0]}"
            )
            return {
                "systemMessage": (
                    "Session-rotation cancelled after "
                    f"{STRIKE_LIMIT} invalid handover candidates "
                    f"({errors[0]}). Continuing this session normally."
                )
            }
        current.last_message = f"invalid candidate ({len(errors)} problems)"
        return {
            "decision": "block",
            "reason": (
                "The handover candidate is not valid yet:\n- "
                + "\n- ".join(errors)
                + f"\nRepair the candidate at {candidate} (same rotation id, "
                  "all required sections) and then stop again. Do not start "
                  "new work."
            ),
        }

    out = update_state(directory, mutate)
    if isinstance(out, dict) and out.get("decision") == "block" and "validated" in out.get("reason", ""):
        _log(directory, f"rotation {rotation_id} validated (announcing)")
    elif isinstance(out, dict) and "cancelled" in str(out.get("systemMessage", "")):
        _log(directory, f"rotation {rotation_id} cancelled after {STRIKE_LIMIT} strikes")
    return out


def handle(payload: dict, project_root: Path) -> dict | None:
    """Decide the hook output for one Stop event. None = allow silently."""
    root = Path(project_root)
    try:
        cfg = load_config(root)
    except ValueError as exc:
        return {"systemMessage": f"session-rotation config error: {exc}"}
    if not cfg.get("enabled"):
        return None

    directory = rotation_dir(root, cfg)
    session_id = str(payload.get("session_id") or "unknown")
    st = load_state(directory)
    now = time.time()

    # --- rotation protocol phases: run regardless of stop_hook_active ----
    if st.phase == "requested":
        if st.requesting_session and session_id != st.requesting_session:
            _log(directory, f"requested phase: ignoring stop from {session_id}")
            return None
        return _handle_requested(cfg, st, directory, now)
    if st.phase == "announcing":
        if st.requesting_session and session_id != st.requesting_session:
            return None
        update_state(directory, lambda s: (
            None if s.phase != "announcing" else _finish_announcing(s, now)))
        return None
    if st.phase in ("ready", "rotating", "failed"):
        return None

    # --- idle-phase measurement: never run on stop-hook continuations ----
    if payload.get("stop_hook_active"):
        return None

    def measure_and_decide(current):
        stops_before = current.stops.get(session_id, 0)
        current.stops[session_id] = stops_before + 1
        transcript = resolve_transcript(payload)
        sample = read_context_usage(transcript) if transcript else None
        occupied = sample.occupied_tokens if sample else None
        level = classify(occupied, cfg)
        if level == "unknown":
            return None
        if level == "warning":
            return {
                "systemMessage": (
                    f"Session-rotation: live context ~{occupied} tokens "
                    f"(warning at {cfg['warning_tokens']}, rotation at "
                    f"{cfg['trigger_tokens']})."
                )
            }
        if level == "trigger":
            if current.rotations and stops_before < cfg["min_turns_between_rotations"]:
                _log(directory, "trigger suppressed: min turns between rotations")
                return None
            ok_rate, rate_reason = rate_limit_ok(current, cfg, now)
            if not ok_rate:
                _log(directory, f"trigger suppressed: {rate_reason}")
                return None
            rotation_id = new_rotation_id()
            current.phase = "requested"
            current.rotation_id = rotation_id
            current.requesting_session = session_id
            current.requested_at = now
            current.candidate_path = str(
                directory / f"{sr_h.CANDIDATE_PREFIX}{rotation_id}.md")
            current.active_model = sample.model if sample else None
            current.candidate_strikes = 0
            _log(directory, f"rotation {rotation_id} requested at ~{occupied} tokens")
            return {
                "decision": "block",
                "reason": _generation_reason(
                    cfg, rotation_id, Path(current.candidate_path), occupied,
                    sample.model if sample else None,
                ) + "\n" + _manual_suffix(cfg),
            }
        return None

    return update_state(directory, measure_and_decide)


def _finish_announcing(st, now: float) -> None:
    st.phase = "ready"
    st.ready_at = now
    st.requesting_session = None


def main(argv: list) -> int:
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            return 0
        project_root = payload.get("cwd") or os.getcwd()
        out = handle(payload, Path(project_root))
        if out:
            print(json.dumps(out))
    except Exception as exc:  # never break the session
        try:
            _log(Path(os.getcwd()) / ".claude" / "session-rotation",
                 f"hook error: {exc!r}")
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
