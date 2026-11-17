"""Operator CLI and supervisor helpers.

Run from the project root (or pass --project-root):
    python3 -m slate_core.session_rotation.cli <command>

Operator commands: status, enable, disable, request-handover, dry-run,
recover, validate-handover. Hidden ``_sup-*`` commands are the supervisor's
decision helpers (bin/claude-rotate stays a thin shell).
"""
import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# Lightweight import first (see hook_stop.py: avoids the heavy slate_core
# package __init__ in the supervisor's watcher hot path).
try:
    from session_rotation import handover as sr_h
    from session_rotation import hook_stop as sr_hook
    from session_rotation.config import (
        config_path,
        load_config,
        set_enabled,
    )
    from session_rotation.context_measure import classify, read_context_usage
    from session_rotation.state import (
        RotationState,
        acquire_lock,
        load_state,
        new_rotation_id,
        rate_limit_ok,
        release_lock,
        rotation_dir,
        save_state,
        supervisor_alive,
        update_state,
    )
except ImportError:
    from slate_core.session_rotation import handover as sr_h
    from slate_core.session_rotation import hook_stop as sr_hook
    from slate_core.session_rotation.config import (
        config_path,
        load_config,
        set_enabled,
    )
    from slate_core.session_rotation.context_measure import classify, read_context_usage
    from slate_core.session_rotation.state import (
        RotationState,
        acquire_lock,
        load_state,
        new_rotation_id,
        rate_limit_ok,
        release_lock,
        rotation_dir,
        save_state,
        supervisor_alive,
        update_state,
    )

STARTUP_PROMPT_TEMPLATE = (
    "Read the latest verified session handover at {handover_path}. "
    "Inspect current Git status and referenced outputs. Distinguish verified "
    "results from provisional claims. Resume only the next safe unfinished "
    "task. Do not re-run completed analyses unless verification requires it. "
    "Ask for confirmation before any action that would ordinarily require "
    "approval. The handover may be stale: verify current state before acting "
    "and never run the same non-idempotent command twice. Do not resume the "
    "old conversation; never use --resume or --continue."
)

SUPERVISOR_HINT = (
    "Note: automatic restart requires launching sessions through "
    "`bin/claude-rotate <your usual claude arguments>` (e.g. bin/claude-rotate "
    "--model glm-5.3-flash --permission-mode acceptEdits). Plain `claude` "
    "still works; it just will not auto-rotate."
)


def _latest_project_transcript(project_root: Path) -> Path | None:
    slug = str(project_root.resolve()).replace("/", "-")
    directory = Path.home() / ".claude" / "projects" / slug
    if not directory.exists():
        return None
    candidates = sorted(directory.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
    return candidates[-1] if candidates else None


def _utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _evaluate_live(project_root: Path) -> dict:
    """Measure the newest transcript in this project without mutating state."""
    cfg = load_config(project_root)
    transcript = _latest_project_transcript(project_root)
    sample = read_context_usage(transcript) if transcript else None
    occupied = sample.occupied_tokens if sample else None
    return {
        "cfg": cfg,
        "occupied": occupied,
        "level": classify(occupied, cfg),
        "transcript": transcript,
        "model": sample.model if sample else None,
    }


def cmd_status(root: Path) -> int:
    evaluation = _evaluate_live(root)
    cfg = evaluation["cfg"]
    hd = rotation_dir(root, cfg)
    st = load_state(hd)
    handover = sr_h.latest_handover(hd)
    errors = []
    if handover:
        errors = sr_h.validate_handover(handover.read_text(), cfg)
    now = time.time()
    lines = [
        f"enabled: {cfg['enabled']}",
        f"config: {config_path(root)}",
        f"launch compat: forward your usual arguments, e.g. "
        f"--model {cfg['claude_model']} --permission-mode "
        f"{cfg['claude_permission_mode']} (config values are display defaults "
        "only; the supervisor forwards whatever you pass)",
        f"live context: "
        f"{evaluation['occupied'] if evaluation['occupied'] is not None else 'unknown'} "
        f"tokens (ESTIMATE; classification: {evaluation['level']}; "
        f"warning {cfg['warning_tokens']} / trigger {cfg['trigger_tokens']})",
        f"phase: {st.phase}",
        f"rotation id: {st.rotation_id or '-'}",
        f"active model (from transcript): {st.active_model or '-'}",
        f"last rotation (UTC): {_utc(max(st.rotations)) if st.rotations else '-'}",
        f"rotations in the last hour: "
        f"{len([t for t in st.rotations if now - t <= 3600])}"
        f"/{cfg['max_rotations_per_hour']}",
        f"cooldown: {'active for ' + str(int(st.cooldown_until - now)) + 's' if st.cooldown_until > now else 'inactive'}",
        f"supervisor heartbeat: "
        f"{'alive (pid ' + str(st.supervisor_pid) + ')' if supervisor_alive(st, now) else 'not detected'}",
        f"handover: {handover if handover else '-'}"
        + ("" if not handover else (" [valid]" if not errors else f" [INVALID: {errors[0]}]")),
        f"backups kept: {len(list(Path(hd).glob(sr_h.BACKUP_PREFIX + '*.md')))}"
        f"/{cfg['keep_handover_backups']}",
    ]
    print("\n".join(lines))
    return 0


def cmd_enable(root: Path) -> int:
    set_enabled(root, True)
    print(f"session rotation ENABLED in {config_path(root)}")
    print(SUPERVISOR_HINT)
    return 0


def cmd_disable(root: Path) -> int:
    set_enabled(root, False)
    print(f"session rotation DISABLED in {config_path(root)}")
    print("The Stop hook becomes a no-op and plain `claude` behaves exactly "
          "as before (normal launch path preserved).")
    return 0


def cmd_request_handover(root: Path) -> int:
    cfg = load_config(root)
    hd = rotation_dir(root, cfg)
    st = load_state(hd)
    st.phase = "requested"
    st.rotation_id = new_rotation_id()
    st.requested_at = time.time()
    st.candidate_path = str(hd / f"{sr_h.CANDIDATE_PREFIX}{st.rotation_id}.md")
    st.candidate_strikes = 0
    save_state(hd, st)
    print(f"handover requested (rotation {st.rotation_id}).")
    print("If a Claude session is live in this project, its next Stop event "
          f"will be asked to write {st.candidate_path}.")
    print("If not, run: bin/claude-rotate (it loads "
          f"{hd / sr_h.HANDOVER_FILENAME} once a validated handover exists).")
    return 0


def cmd_dry_run(root: Path) -> int:
    evaluation = _evaluate_live(root)
    cfg = evaluation["cfg"]
    hd = rotation_dir(root, cfg)
    if (hd / "lock").exists():
        print("would NOT rotate: a supervisor holds the rotation lock; "
              "run dry-run when no supervised session is in flight "
              "(restoring files under a live supervisor could clobber state)")
        return 0
    payload = {
        "session_id": "dry-run",
        "transcript_path": str(evaluation["transcript"]) if evaluation["transcript"] else "",
        "cwd": str(root),
        "hook_event_name": "Stop",
        "stop_hook_active": False,
    }
    hd.mkdir(parents=True, exist_ok=True)
    snapshot = {p.name: p.read_bytes() for p in hd.iterdir() if p.is_file()}
    try:
        decision = sr_hook.handle(payload, root)
    finally:
        # restore EVERYTHING: state.json, candidates, handover, log — the
        # hook's decision logic runs for real but must not touch the files
        for name, data in snapshot.items():
            (hd / name).write_bytes(data)
        for p in hd.iterdir():
            if p.is_file() and p.name not in snapshot:
                p.unlink()
    print(f"dry-run (nothing changed): live context "
          f"{evaluation['occupied'] if evaluation['occupied'] is not None else 'unknown'} "
          f"tokens [ESTIMATE], classification {evaluation['level']}")
    if not cfg["enabled"]:
        print("would NOT rotate: rotation is disabled (enable with: "
              "python3 -m slate_core.session_rotation.cli enable)")
        return 0
    if decision is None:
        print(f"would NOT rotate now (level={evaluation['level']}; guards or "
              "thresholds not met; see `status`)")
        return 0
    if decision.get("decision") == "block":
        print("WOULD ROTATE NOW: the hook would request/validate the session "
              "handover at the next stop (block reason follows)")
        print("-" * 60)
        print(decision["reason"])
        print("-" * 60)
    else:
        print(f"would NOT rotate now: {decision.get('systemMessage', '')}")
    return 0


def cmd_recover(root: Path) -> int:
    cfg = load_config(root)
    hd = rotation_dir(root, cfg)
    release_lock(hd)
    st = load_state(hd)
    st.phase = "idle"
    st.rotation_id = None
    st.candidate_path = None
    st.candidate_strikes = 0
    st.last_message = "recovered by operator"
    save_state(hd, st)
    handover = sr_h.latest_handover(hd)
    print("rotation state reset to idle; lock released; no session was touched.")
    print(f"handover path: {handover if handover else '(none yet)'}")
    if handover:
        errors = sr_h.validate_handover(handover.read_text(), cfg)
        print("handover: " + ("valid" if not errors else f"INVALID ({errors[0]})"))
    print("Relaunch a supervised session with your usual arguments from the "
          "project root, e.g.: bin/claude-rotate --model glm-5.3-flash "
          "--permission-mode acceptEdits")
    return 0


def cmd_validate_handover(root: Path) -> int:
    cfg = load_config(root)
    hd = rotation_dir(root, cfg)
    handover = sr_h.latest_handover(hd)
    if not handover:
        print(f"no handover at {hd / sr_h.HANDOVER_FILENAME}")
        return 1
    errors = sr_h.validate_handover(handover.read_text(), cfg)
    if errors:
        print("INVALID handover:")
        for e in errors:
            print(f"- {e}")
        return 1
    print(f"valid handover: {handover}")
    return 0


def _sup_phase(root: Path) -> int:
    cfg = load_config(root)
    st = load_state(rotation_dir(root, cfg))
    print(json.dumps({"phase": st.phase, "rotation_id": st.rotation_id}))
    return 0


def _sup_lock(root: Path) -> int:
    cfg = load_config(root)
    return 0 if acquire_lock(rotation_dir(root, cfg)) else 1


def _sup_unlock(root: Path) -> int:
    cfg = load_config(root)
    release_lock(rotation_dir(root, cfg))
    return 0


def _sup_heartbeat(root: Path) -> int:
    import os as _os

    cfg = load_config(root)
    hd = rotation_dir(root, cfg)
    try:
        pid = int(_os.environ.get("CLAUDE_ROTATE_SUPERVISOR_PID", "")) or None
    except ValueError:
        pid = None

    def beat(st):
        st.supervisor_pid = pid
        st.supervisor_heartbeat = time.time()

    update_state(hd, beat)
    return 0


def _sup_can_rotate(root: Path) -> int:
    """0 when a relaunch may happen now (enabled + rate limits + valid handover)."""
    evaluation = _evaluate_live(root)
    cfg = evaluation["cfg"]
    hd = rotation_dir(root, cfg)
    st = load_state(hd)
    if not cfg["enabled"]:
        print("rotation disabled", file=sys.stderr)
        return 1
    ok, reason = rate_limit_ok(st, cfg, time.time())
    if not ok:
        print(reason, file=sys.stderr)
        return 1
    if cfg["require_verified_handover"]:
        handover = sr_h.latest_handover(hd)
        if not handover:
            print("no validated handover", file=sys.stderr)
            return 1
        errors = sr_h.validate_handover(handover.read_text(), cfg)
        if errors:
            print("handover invalid: " + errors[0], file=sys.stderr)
            return 1
    return 0


def _sup_startup_prompt(root: Path) -> int:
    cfg = load_config(root)
    hd = rotation_dir(root, cfg)
    if not cfg["enabled"] or not cfg["auto_resume"]:
        return 1
    handover = sr_h.latest_handover(hd)
    if not handover:
        return 1
    errors = sr_h.validate_handover(handover.read_text(), cfg)
    if errors:
        return 1
    print(STARTUP_PROMPT_TEMPLATE.format(handover_path=str(handover.resolve())))
    return 0


def _sup_auto_resume(root: Path) -> int:
    """0 when enabled and auto_resume; the supervisor exits instead of relaunching."""
    cfg = load_config(root)
    return 0 if (cfg["enabled"] and cfg["auto_resume"]) else 1


def _sup_rotated(root: Path) -> int:
    """Record a completed rotation: cooldown, hourly entry, counter resets."""
    cfg = load_config(root)
    hd = rotation_dir(root, cfg)
    now = time.time()

    def mark(st):
        st.phase = "idle"
        st.rotation_id = None
        st.requesting_session = None
        st.candidate_path = None
        st.candidate_strikes = 0
        st.stops = {}
        st.rotations = [t for t in st.rotations if now - t <= 3600]
        st.rotations.append(now)
        st.cooldown_until = now + cfg["cooldown_seconds"]
        st.ready_at = None
        st.last_message = "rotation completed"

    update_state(hd, mark)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="session-rotation",
        description="Claude Code session rotation: operator interface",
    )
    parser.add_argument("--project-root", default=".", type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("status", "enable", "disable", "request-handover",
                 "dry-run", "recover", "validate-handover", "_sup-phase",
                 "_sup-lock", "_sup-unlock", "_sup-heartbeat",
                 "_sup-can-rotate", "_sup-startup-prompt", "_sup-rotated",
                 "_sup-auto-resume"):
        sub.add_parser(name)
    return parser


def main(argv: list) -> int:
    args = build_parser().parse_args(argv)
    root = Path(args.project_root).resolve()
    handlers = {
        "status": cmd_status,
        "enable": cmd_enable,
        "disable": cmd_disable,
        "request-handover": cmd_request_handover,
        "dry-run": cmd_dry_run,
        "recover": cmd_recover,
        "validate-handover": cmd_validate_handover,
        "_sup-phase": _sup_phase,
        "_sup-lock": _sup_lock,
        "_sup-unlock": _sup_unlock,
        "_sup-heartbeat": _sup_heartbeat,
        "_sup-can-rotate": _sup_can_rotate,
        "_sup-startup-prompt": _sup_startup_prompt,
        "_sup-rotated": _sup_rotated,
        "_sup-auto-resume": _sup_auto_resume,
    }
    return handlers[args.command](root)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
