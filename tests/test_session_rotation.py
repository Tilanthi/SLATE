"""Tests for the session-rotation package (Claude Code session handover/rotation).

Spec: the session-rotation implementation spec (original build; see docs/session-rotation.md)
Plan: docs/superpowers/plans/2026-11-17-claude-session-rotation.md
"""
import json
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SUPERVISOR = REPO_ROOT / "bin" / "claude-rotate"

from slate_core.session_rotation import config as sr_config
from slate_core.session_rotation import context_measure as sr_cm
from slate_core.session_rotation import handover as sr_h
from slate_core.session_rotation import hook_stop as sr_hook
from slate_core.session_rotation import cli as sr_cli
from slate_core.session_rotation import state as sr_state


def _enabled_project(tmp_path, enabled=True, occupied=160000, sid="sess-1",
                     model="glm-5.3-flash"):
    """Build a project root with real config file + transcript + empty state."""
    root = tmp_path / "proj"
    (root / ".claude").mkdir(parents=True)
    cfg = dict(sr_config.DEFAULTS, enabled=enabled)
    sr_config.config_path(root).write_text(sr_config.dump_config(cfg))
    hd = root / ".claude" / "session-rotation"
    hd.mkdir()
    transcript = tmp_path / f"{sid}.jsonl"
    inp = occupied // 4
    _write_transcript(transcript, [
        _assistant_row(inp=inp, cache_create=inp, cache_read=inp, out=inp,
                       model=model),
    ])
    payload = {
        "session_id": sid,
        "transcript_path": str(transcript),
        "cwd": str(root),
        "hook_event_name": "Stop",
        "stop_hook_active": False,
    }
    return root, payload, hd


class TestStopHook:
    CFG = dict(sr_config.DEFAULTS)

    def test_disabled_is_silent_noop(self, tmp_path):
        root, payload, _ = _enabled_project(tmp_path, enabled=False)
        assert sr_hook.handle(payload, root) is None

    def test_stop_hook_active_never_blocks(self, tmp_path):
        root, payload, _ = _enabled_project(tmp_path)
        payload["stop_hook_active"] = True
        assert sr_hook.handle(payload, root) is None

    def test_ready_and_rotating_phases_do_not_block(self, tmp_path):
        root, payload, hd = _enabled_project(tmp_path)
        for phase in ("ready", "rotating"):
            sr_state.save_state(hd, sr_state.RotationState(phase=phase))
            assert sr_hook.handle(payload, root) is None

    def test_failed_phase_does_not_block(self, tmp_path):
        root, payload, hd = _enabled_project(tmp_path)
        sr_state.save_state(hd, sr_state.RotationState(phase="failed"))
        assert sr_hook.handle(payload, root) is None

    def test_unknown_usage_never_rotates(self, tmp_path):
        root, payload, _ = _enabled_project(tmp_path)
        payload["transcript_path"] = str(tmp_path / "missing.jsonl")
        assert sr_hook.handle(payload, root) is None

    def test_ok_usage_is_silent(self, tmp_path):
        root, payload, _ = _enabled_project(tmp_path, occupied=100000)
        assert sr_hook.handle(payload, root) is None

    def test_warning_shows_system_message_only(self, tmp_path):
        root, payload, _ = _enabled_project(tmp_path, occupied=140000)
        out = sr_hook.handle(payload, root)
        assert out is not None and "decision" not in out
        assert "140" in out["systemMessage"]

    def _trigger_payload(self, tmp_path, **kw):
        root, payload, hd = _enabled_project(tmp_path, occupied=160000, **kw)
        return root, payload, hd

    def test_full_hook_protocol_with_stop_hook_active_true(self, tmp_path):
        # The REAL protocol: stop A blocks; the model writes the candidate
        # during the continuation; stops B and C BOTH carry stop_hook_active
        # =True (Claude Code docs: "already continuing as a result of a stop
        # hook"). Validation must still run at stop B.
        root, payload, hd = self._trigger_payload(tmp_path)
        out_a = sr_hook.handle(payload, root)  # stop A: request
        assert out_a["decision"] == "block"
        rid = sr_state.load_state(hd).rotation_id
        sr_h.write_candidate(hd, rid, _handover_text(rotation_id=rid))
        cont = dict(payload, stop_hook_active=True)
        out_b = sr_hook.handle(cont, root)  # stop B: validate + announce
        assert out_b is not None and out_b["decision"] == "block"
        assert rid in out_b["reason"]
        st = sr_state.load_state(hd)
        assert st.phase == "announcing"
        out_c = sr_hook.handle(cont, root)  # stop C: announce done
        assert out_c is None  # allow the stop -> supervisor TERMs an idle session
        assert sr_state.load_state(hd).phase == "ready"

    def test_requested_phase_not_hijacked_by_other_session(self, tmp_path):
        root, payload, hd = self._trigger_payload(tmp_path)
        sr_hook.handle(payload, root)
        rid = sr_state.load_state(hd).rotation_id
        sr_h.write_candidate(hd, rid, _handover_text(rotation_id=rid))
        stranger = dict(payload, session_id="someone-else", stop_hook_active=True)
        assert sr_hook.handle(stranger, root) is None
        assert sr_state.load_state(hd).phase == "requested"
        owner = dict(payload, stop_hook_active=True)
        assert sr_hook.handle(owner, root)["decision"] == "block"
        assert sr_state.load_state(hd).phase == "announcing"

    def test_trigger_requests_handover_with_full_instruction(self, tmp_path):
        root, payload, hd = self._trigger_payload(tmp_path)
        out = sr_hook.handle(payload, root)
        assert out["decision"] == "block"
        reason = out["reason"]
        st = sr_state.load_state(hd)
        assert st.phase == "requested" and st.rotation_id
        assert sr_h.CANDIDATE_PREFIX + st.rotation_id in reason
        assert st.candidate_path in reason
        assert "UNKNOWN" in reason and "NOT VERIFIED" in reason
        assert "## Established scientific results" in reason
        assert "## Security and permission constraints" in reason
        assert "Active model: glm-5.3-flash" in reason  # measured, pre-filled
        assert "do not start new work" in reason.lower()
        # manual mode (no supervisor heartbeat)
        assert "exit this session" in reason and "bin/claude-rotate" in reason

    def test_trigger_blocked_by_turn_guard_only_after_a_rotation(self, tmp_path):
        # min_turns_between_rotations guards RESUMED sessions (post-rotation),
        # never a first/never-rotated session: for those the 150k trigger is
        # the whole point (spec req. 7: "before a resumed session has done
        # useful work").
        root, payload, hd = self._trigger_payload(tmp_path)
        now = __import__("time").time()
        st = sr_state.RotationState(rotations=[now - 10])
        for _ in range(self.CFG["min_turns_between_rotations"] - 1):
            sr_state.record_stop(st, "sess-1")
        sr_state.save_state(hd, st)
        assert sr_hook.handle(payload, root) is None
        assert sr_state.load_state(hd).phase == "idle"
        st = sr_state.RotationState(rotations=[now - 10])
        for _ in range(self.CFG["min_turns_between_rotations"]):
            sr_state.record_stop(st, "sess-1")
        sr_state.save_state(hd, st)
        out = sr_hook.handle(payload, root)
        assert out is not None and out["decision"] == "block"

    def test_never_rotated_session_at_trigger_rotates_regardless_of_stops(
            self, tmp_path):
        root, payload, hd = self._trigger_payload(tmp_path)
        st = sr_state.RotationState()
        for _ in range(50):
            sr_state.record_stop(st, "sess-1")
        sr_state.save_state(hd, st)
        out = sr_hook.handle(payload, root)
        assert out is not None and out["decision"] == "block"

    def test_trigger_blocked_by_cooldown(self, tmp_path):
        root, payload, hd = self._trigger_payload(tmp_path)
        now = __import__("time").time()
        sr_state.save_state(hd, sr_state.RotationState(cooldown_until=now + 600))
        assert sr_hook.handle(payload, root) is None
        assert sr_state.load_state(hd).phase == "idle"

    def test_trigger_blocked_by_hourly_cap(self, tmp_path):
        root, payload, hd = self._trigger_payload(tmp_path)
        now = __import__("time").time()
        sr_state.save_state(hd, sr_state.RotationState(rotations=[now - 5] * 4))
        assert sr_hook.handle(payload, root) is None
        assert sr_state.load_state(hd).phase == "idle"

    def test_requested_with_valid_candidate_promotes_to_ready(self, tmp_path):
        root, payload, hd = self._trigger_payload(tmp_path)
        first = sr_hook.handle(payload, root)  # -> requested
        rid = sr_state.load_state(hd).rotation_id
        sr_h.write_candidate(hd, rid, _handover_text(rotation_id=rid))
        cont = dict(payload, stop_hook_active=True)
        second = sr_hook.handle(cont, root)  # validates -> announcing
        assert second["decision"] == "block" and rid in second["reason"]
        assert "bin/claude-rotate" in second["reason"]  # still manual (no supervisor)
        st = sr_state.load_state(hd)
        assert st.phase == "announcing" and st.ready_at is None
        assert (hd / sr_h.HANDOVER_FILENAME).exists()
        assert sr_h.latest_handover(hd).read_text() == _handover_text(rotation_id=rid)
        # announce turn done -> ready -> stop allowed (supervisor TERMs)
        assert sr_hook.handle(cont, root) is None
        st = sr_state.load_state(hd)
        assert st.phase == "ready" and st.ready_at
        assert sr_hook.handle(cont, root) is None  # stable in ready
        assert sr_state.load_state(hd).rotation_id == rid

    def test_requested_with_supervisor_announces_without_manual_exit(self, tmp_path):
        root, payload, hd = self._trigger_payload(tmp_path)
        sr_hook.handle(payload, root)
        rid = sr_state.load_state(hd).rotation_id
        sr_h.write_candidate(hd, rid, _handover_text(rotation_id=rid))
        now = __import__("time").time()
        st = sr_state.load_state(hd)
        st.supervisor_pid, st.supervisor_heartbeat = 4321, now - 2
        sr_state.save_state(hd, st)
        out = sr_hook.handle(dict(payload, stop_hook_active=True), root)
        assert "supervisor" in out["reason"].lower()
        assert "exit this session" not in out["reason"]
        assert sr_state.load_state(hd).phase == "announcing"

    def test_invalid_candidate_strikes_then_cancels(self, tmp_path):
        root, payload, hd = self._trigger_payload(tmp_path)
        sr_hook.handle(payload, root)
        rid = sr_state.load_state(hd).rotation_id
        good = hd / sr_h.HANDOVER_FILENAME
        good.write_text("previous good handover")
        # three consecutive invalid candidates
        for i in range(3):
            bad = hd / (sr_h.CANDIDATE_PREFIX + rid + ".md")
            bad.write_text("still not a handover")
            out = sr_hook.handle(payload, root)
        st = sr_state.load_state(hd)
        assert st.phase == "idle"
        assert "cancel" in st.last_message.lower()
        assert "decision" not in (out or {})
        assert good.read_text() == "previous good handover"

    def test_invalid_candidate_keeps_session_requested(self, tmp_path):
        root, payload, hd = self._trigger_payload(tmp_path)
        sr_hook.handle(payload, root)
        rid = sr_state.load_state(hd).rotation_id
        (hd / (sr_h.CANDIDATE_PREFIX + rid + ".md")).write_text("not a handover")
        out = sr_hook.handle(payload, root)
        assert out["decision"] == "block"
        assert str(candidate_reason := out["reason"]) and rid in candidate_reason
        st = sr_state.load_state(hd)
        assert st.phase == "requested" and st.candidate_strikes == 1

    def test_handle_never_touches_the_worktree(self, tmp_path):
        import subprocess as sp

        root, payload, hd = self._trigger_payload(tmp_path)
        sp.run(["git", "init", "-q", str(root)], check=True)
        (root / "tracked.txt").write_text("base\n")
        sp.run(["git", "-C", str(root), "add", "tracked.txt"], check=True)
        sp.run(["git", "-C", str(root), "-c", "user.email=t@t", "-c",
                "user.name=t", "commit", "-qm", "base"], check=True,
               capture_output=True)
        (root / "untracked.txt").write_text("keep me")
        (root / "tracked.txt").write_text("modified\n")
        porcelain = sp.run(["git", "-C", str(root), "status", "--porcelain"],
                           capture_output=True, text=True).stdout
        sr_hook.handle(payload, root)
        rid = sr_state.load_state(hd).rotation_id
        sr_h.write_candidate(hd, rid, _handover_text(rotation_id=rid))
        sr_hook.handle(payload, root)
        porcelain2 = sp.run(["git", "-C", str(root), "status", "--porcelain"],
                            capture_output=True, text=True).stdout
        assert porcelain == porcelain2
        assert " M tracked.txt" in porcelain2
        assert "?? untracked.txt" in porcelain2

    def test_config_error_reported_not_fatal(self, tmp_path):
        root, payload, _ = _enabled_project(tmp_path)
        sr_config.config_path(root).write_text("trigger_tokens: 5\n")
        out = sr_hook.handle(payload, root)
        assert out and "config" in out.get("systemMessage", "").lower()
        assert "decision" not in out

    def test_resolve_transcript_derives_from_cwd(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        payload = {"session_id": "abc", "cwd": str(tmp_path / "proj")}
        expected = tmp_path / ".claude" / "projects" / (str(tmp_path / "proj").replace("/", "-")) / "abc.jsonl"
        assert sr_hook.resolve_transcript(payload) == expected

    def test_main_roundtrip_and_fail_safe(self, tmp_path, monkeypatch, capsys):
        import io as _io

        root, payload, _ = _enabled_project(tmp_path, occupied=140000)
        monkeypatch.setattr("sys.stdin", _io.StringIO(json.dumps(payload)))
        assert sr_hook.main([]) == 0
        out = json.loads(capsys.readouterr().out)
        assert "systemMessage" in out
        # fail-safe: garbage stdin exits 0 silently
        monkeypatch.setattr("sys.stdin", _io.StringIO("{broken"))
        assert sr_hook.main([]) == 0
        assert capsys.readouterr().out == ""


def _cli(argv, root):
    return sr_cli.main(["--project-root", str(root)] + argv)


def _ready_project(tmp_path, occupied=160000):
    """Enabled project whose handover is written, validated and announced
    through (phase ready — the supervisor may end the session)."""
    root, payload, hd = _enabled_project(tmp_path, occupied=occupied)
    sr_hook.handle(payload, root)
    rid = sr_state.load_state(hd).rotation_id
    sr_h.write_candidate(hd, rid, _handover_text(rotation_id=rid))
    cont = dict(payload, stop_hook_active=True)
    sr_hook.handle(cont, root)  # -> announcing
    sr_hook.handle(cont, root)  # -> ready
    return root, hd, rid


class TestCli:
    def test_dry_run_no_rotation_when_disabled(self, tmp_path, capsys):
        root, _, _ = _enabled_project(tmp_path, enabled=False)
        assert _cli(["dry-run"], root) == 0
        out = capsys.readouterr().out.lower()
        assert "would not rotate" in out
        assert "disabled" in out

    def test_dry_run_would_rotate_and_mutates_nothing(self, tmp_path, capsys, monkeypatch):
        # dry-run must not promote a PENDING candidate either (it used to:
        # handle() ran for real and only state.json was restored).
        root, hd, _ = _ready_project(tmp_path)
        monkeypatch.setattr(sr_cli, "_latest_project_transcript", lambda _r: tmp_path / "sess-1.jsonl")
        st = sr_state.load_state(hd)
        st.phase = "idle"
        sr_state.save_state(hd, st)
        before_state = (hd / sr_state.STATE_FILENAME).read_bytes()
        assert _cli(["dry-run"], root) == 0
        out = capsys.readouterr().out
        assert "WOULD ROTATE" in out
        assert (hd / sr_state.STATE_FILENAME).read_bytes() == before_state
        # now the pending-candidate case: dry-run in requested phase leaves
        # the candidate and any existing handover untouched
        st2 = sr_state.RotationState(
            phase="requested", rotation_id="20261117T120000Z-abcd1234",
            requested_at=__import__("time").time(),
            candidate_path=str(hd / (sr_h.CANDIDATE_PREFIX + "20261117T120000Z-abcd1234.md")),
        )
        sr_state.save_state(hd, st2)
        cand = hd / (sr_h.CANDIDATE_PREFIX + "20261117T120000Z-abcd1234.md")
        cand.write_text(_handover_text(rotation_id="20261117T120000Z-abcd1234"))
        current = hd / sr_h.HANDOVER_FILENAME
        current.write_text("previous handover")
        before_all = {p.name: p.read_bytes() for p in hd.iterdir() if p.is_file()}
        assert _cli(["dry-run"], root) == 0
        after_all = {p.name: p.read_bytes() for p in hd.iterdir() if p.is_file()}
        assert after_all == before_all
        assert cand.exists() and current.read_text() == "previous handover"

    def test_dry_run_unknown_usage(self, tmp_path, capsys):
        root, _, _ = _enabled_project(tmp_path)
        (root / ".claude" / "session-rotation" / "state.json").unlink(missing_ok=True)
        # point the project at a slug with no transcripts
        import os as _os

        _os.chdir(root)
        try:
            assert _cli(["dry-run"], root) == 0
            out = capsys.readouterr().out.lower()
            assert "would not rotate" in out
            assert "unknown" in out
        finally:
            _os.chdir("/")

    def test_enable_disable(self, tmp_path, capsys):
        root, _, _ = _enabled_project(tmp_path, enabled=False)
        assert _cli(["enable"], root) == 0
        assert sr_config.load_config(root)["enabled"] is True
        assert "bin/claude-rotate" in capsys.readouterr().out
        assert _cli(["disable"], root) == 0
        assert sr_config.load_config(root)["enabled"] is False
        out = capsys.readouterr().out.lower()
        assert "no-op" in out and "plain" in out

    def test_status_fields(self, tmp_path, capsys, monkeypatch):
        root, hd, rid = _ready_project(tmp_path)
        monkeypatch.setattr(sr_cli, "_latest_project_transcript", lambda _r: tmp_path / "sess-1.jsonl")
        now = __import__("time").time()
        st = sr_state.load_state(hd)
        st.cooldown_until = now + 123
        sr_state.save_state(hd, st)
        assert _cli(["status"], root) == 0
        out = capsys.readouterr().out
        assert "enabled" in out.lower() and "ready" in out.lower()
        assert "160000" in out or "160,000" in out or "160k" in out.lower()
        assert str(hd / sr_h.HANDOVER_FILENAME) in out
        assert "cooldown" in out.lower()
        assert "trigger" in out.lower() and "150000" in out.replace(",", "")

    def test_recover(self, tmp_path, capsys):
        root, hd, _ = _ready_project(tmp_path)
        st = sr_state.load_state(hd)
        st.phase = "requested"
        sr_state.save_state(hd, st)
        assert sr_state.acquire_lock(hd) is True  # someone left a lock
        assert _cli(["recover"], root) == 0
        assert sr_state.acquire_lock(hd) is True  # lock released
        sr_state.release_lock(hd)
        assert sr_state.load_state(hd).phase == "idle"
        out = capsys.readouterr().out
        assert str(hd / sr_h.HANDOVER_FILENAME) in out
        assert "bin/claude-rotate" in out

    def test_request_handover(self, tmp_path, capsys):
        root, _, hd = _enabled_project(tmp_path)
        assert _cli(["request-handover"], root) == 0
        st = sr_state.load_state(hd)
        assert st.phase == "requested" and st.rotation_id

    def test_validate_handover_command(self, tmp_path, capsys):
        root, hd, rid = _ready_project(tmp_path)
        assert _cli(["validate-handover"], root) == 0
        assert "valid" in capsys.readouterr().out.lower()
        (hd / sr_h.HANDOVER_FILENAME).write_text("broken")
        assert _cli(["validate-handover"], root) == 1

    def test_sup_phase(self, tmp_path, capsys):
        root, hd, _ = _ready_project(tmp_path)
        assert _cli(["_sup-phase"], root) == 0
        assert json.loads(capsys.readouterr().out)["phase"] == "ready"

    def test_sup_lock_unlock(self, tmp_path, capsys):
        root, _, hd = _enabled_project(tmp_path)
        hd.mkdir(parents=True, exist_ok=True)
        assert _cli(["_sup-lock"], root) == 0
        assert _cli(["_sup-lock"], root) == 1
        assert _cli(["_sup-unlock"], root) == 0

    def test_sup_startup_prompt(self, tmp_path, capsys):
        root, _, hd = _enabled_project(tmp_path)
        assert _cli(["_sup-startup-prompt"], root) == 1
        capsys.readouterr()
        rid = "20261117T120000Z-abcd1234"
        (hd / sr_h.HANDOVER_FILENAME).write_text(_handover_text(rotation_id=rid))
        st = sr_state.RotationState(phase="idle")
        sr_state.save_state(hd, st)
        assert _cli(["_sup-startup-prompt"], root) == 0
        prompt = capsys.readouterr().out
        assert "Read the latest verified session handover" in prompt
        assert "Inspect current Git status" in prompt
        assert "Do not re-run completed analyses unless verification requires it" in prompt
        assert "Ask for confirmation before any action that would ordinarily require approval" in prompt
        assert str(hd / sr_h.HANDOVER_FILENAME) in prompt

    def test_sup_can_rotate(self, tmp_path, capsys):
        root, hd, _ = _ready_project(tmp_path)
        st = sr_state.load_state(hd)
        st.phase = "idle"
        sr_state.save_state(hd, st)
        assert _cli(["_sup-can-rotate"], root) == 0
        now = __import__("time").time()
        st = sr_state.RotationState(cooldown_until=now + 600)
        sr_state.save_state(hd, st)
        assert _cli(["_sup-can-rotate"], root) == 1

    def test_sup_heartbeat_records_env_pid(self, tmp_path, capsys, monkeypatch):
        root, _, hd = _enabled_project(tmp_path)
        monkeypatch.setenv("CLAUDE_ROTATE_SUPERVISOR_PID", "424242")
        assert _cli(["_sup-heartbeat"], root) == 0
        st = sr_state.load_state(hd)
        assert st.supervisor_pid == 424242
        assert sr_state.supervisor_alive(st, __import__("time").time()) is True

    def test_sup_startup_prompt_requires_enabled(self, tmp_path, capsys):
        root, _, hd = _enabled_project(tmp_path, enabled=False)
        rid = "20261117T120000Z-abcd1234"
        hd.mkdir(parents=True, exist_ok=True)
        (hd / sr_h.HANDOVER_FILENAME).write_text(_handover_text(rotation_id=rid))
        assert _cli(["_sup-startup-prompt"], root) == 1

    def test_sup_auto_resume(self, tmp_path, capsys):
        root, _, _ = _enabled_project(tmp_path)
        assert _cli(["_sup-auto-resume"], root) == 0
        sr_config.config_path(root).write_text(
            sr_config.dump_config(dict(sr_config.DEFAULTS, enabled=True,
                                       auto_resume=False)))
        assert _cli(["_sup-auto-resume"], root) == 1

    def test_sup_rotated_records_and_resets(self, tmp_path, capsys):
        root, hd, rid = _ready_project(tmp_path)
        st = sr_state.load_state(hd)
        st.phase = "ready"
        st.stops = {"sess-1": 9}
        st.candidate_strikes = 2
        sr_state.save_state(hd, st)
        assert _cli(["_sup-rotated"], root) == 0
        st2 = sr_state.load_state(hd)
        assert st2.phase == "idle"
        assert st2.stops == {}
        assert st2.candidate_strikes == 0
        assert len(st2.rotations) == 1
        assert st2.cooldown_until > __import__("time").time()


class TestRotationState:
    def test_record_stop_counts_per_session(self):
        st = sr_state.RotationState()
        assert sr_state.record_stop(st, "s1") == 1
        assert sr_state.record_stop(st, "s1") == 2
        assert sr_state.record_stop(st, "s2") == 1

    def test_turns_guard_applies_only_after_a_rotation(self):
        cfg = dict(sr_config.DEFAULTS)
        never_rotated = sr_state.RotationState()
        for _ in range(50):
            sr_state.record_stop(never_rotated, "s1")
        # never rotated: the guard must not suppress the 150k trigger
        assert sr_state.turns_since_rotation_ok(never_rotated, cfg, "s1") is True
        resumed = sr_state.RotationState(rotations=[1_000_000.0])
        for _ in range(cfg["min_turns_between_rotations"] - 1):
            sr_state.record_stop(resumed, "s1")
        assert sr_state.turns_since_rotation_ok(resumed, cfg, "s1") is False
        sr_state.record_stop(resumed, "s1")
        assert sr_state.turns_since_rotation_ok(resumed, cfg, "s1") is True

    def test_update_state_serializes_concurrent_writers(self, tmp_path):
        # flock-guarded read-modify-write: 8 threads x 25 increments must
        # land all 200 (plain load->save loses updates).
        import threading

        def bump():
            for _ in range(25):
                sr_state.update_state(tmp_path, lambda st: sr_state.record_stop(st, "w"))

        threads = [threading.Thread(target=bump) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert sr_state.load_state(tmp_path).stops["w"] == 200

    def test_rate_limit_cooldown(self):
        cfg = dict(sr_config.DEFAULTS)
        now = 1_000_000.0
        st = sr_state.RotationState(cooldown_until=now + 600)
        ok, msg = sr_state.rate_limit_ok(st, cfg, now)
        assert ok is False
        assert ("599" in msg or "600" in msg or "cooldown" in msg.lower())
        st2 = sr_state.RotationState(cooldown_until=now - 1)
        ok2, _ = sr_state.rate_limit_ok(st2, cfg, now)
        assert ok2 is True

    def test_rate_limit_hourly_window(self):
        cfg = dict(sr_config.DEFAULTS)
        now = 1_000_000.0
        st = sr_state.RotationState(
            rotations=[now - 10] * 3 + [now - 7200]
        )  # 3 recent + 1 stale (pruned from the window)
        ok, _ = sr_state.rate_limit_ok(st, cfg, now)
        assert ok is True
        st.rotations.append(now - 5)
        ok, msg = sr_state.rate_limit_ok(st, cfg, now)
        assert ok is False and "hour" in msg.lower()

    def test_lock_acquire_release_steal(self, tmp_path):
        assert sr_state.acquire_lock(tmp_path) is True
        assert sr_state.acquire_lock(tmp_path) is False
        assert sr_state.lock_is_mine(tmp_path) is True
        sr_state.release_lock(tmp_path)
        assert sr_state.lock_is_mine(tmp_path) is False
        # stale lock is stolen
        assert sr_state.acquire_lock(tmp_path) is True
        lock = tmp_path / sr_state.LOCK_FILENAME
        old = __import__("time").time() - 7200
        import os as _os

        _os.utime(lock, (old, old))
        assert sr_state.acquire_lock(tmp_path, stale_seconds=3600) is True

    def test_lock_records_pid(self, tmp_path):
        import os as _os

        sr_state.acquire_lock(tmp_path)
        content = (tmp_path / sr_state.LOCK_FILENAME).read_text()
        assert str(_os.getpid()) in content

    def test_lock_release_via_supervisor_env_pid(self, tmp_path, monkeypatch):
        # The supervisor's _sup-lock and _sup-unlock run in different python
        # processes: ownership binds to CLAUDE_ROTATE_SUPERVISOR_PID.
        monkeypatch.setenv("CLAUDE_ROTATE_SUPERVISOR_PID", "999999")
        assert sr_state.acquire_lock(tmp_path) is True
        monkeypatch.setenv("CLAUDE_ROTATE_SUPERVISOR_PID", "")
        assert sr_state.lock_is_mine(tmp_path) is False
        monkeypatch.setenv("CLAUDE_ROTATE_SUPERVISOR_PID", "999999")
        sr_state.release_lock(tmp_path)
        assert not (tmp_path / sr_state.LOCK_FILENAME).exists()

    def test_corrupt_state_file_yields_fresh_idle(self, tmp_path):
        (tmp_path / sr_state.STATE_FILENAME).write_text("{not json")
        st = sr_state.load_state(tmp_path)
        assert st.phase == "idle"

    def test_missing_state_file_yields_fresh_idle(self, tmp_path):
        assert sr_state.load_state(tmp_path).phase == "idle"

    def test_save_load_roundtrip(self, tmp_path):
        st = sr_state.RotationState(
            phase="requested",
            rotation_id="20261117T120000Z-abcd1234",
            requested_at=123.0,
            candidate_path="/tmp/c.md",
            active_model="glm-5.3",
            cooldown_until=99.0,
            rotations=[1.0, 2.0],
            stops={"s1": 3},
            candidate_strikes=1,
            last_message="hello",
        )
        sr_state.save_state(tmp_path, st)
        loaded = sr_state.load_state(tmp_path)
        assert loaded == st

    def test_save_state_is_atomic_no_tmp_left(self, tmp_path):
        sr_state.save_state(tmp_path, sr_state.RotationState())
        leftovers = [p.name for p in tmp_path.iterdir() if p.name.startswith(".tmp")]
        assert leftovers == []

    def test_new_rotation_id_format_and_uniqueness(self):
        import re as _re

        ids = {sr_state.new_rotation_id() for _ in range(50)}
        for rid in ids:
            assert _re.match(r"^\d{8}T\d{6}Z-[0-9a-f]{8}$", rid), rid
        assert len(ids) == 50

    def test_supervisor_alive(self):
        now = 1_000_000.0
        live = sr_state.RotationState(supervisor_pid=123, supervisor_heartbeat=now - 5)
        assert sr_state.supervisor_alive(live, now) is True
        stale = sr_state.RotationState(supervisor_pid=123, supervisor_heartbeat=now - 60)
        assert sr_state.supervisor_alive(stale, now) is False
        assert sr_state.supervisor_alive(sr_state.RotationState(), now) is False


def _handover_text(model="glm-5.3-flash", rotation_id="20261117T120000Z-abcd1234",
                   drop_section=None, drop_header=None):
    header = {
        "Rotation ID:": f"Rotation ID: {rotation_id}",
        "Generated at (UTC):": "Generated at (UTC): 2026-11-17T12:00:00Z",
        "Active model:": f"Active model: {model}",
    }
    if drop_header:
        header.pop(drop_header)
    sections = [
        "## Project objective and immediate user request",
        "## Established scientific results (with source file paths and units)",
        "## Provisional findings / hypotheses / uncertainties",
        "## Decisions, constraints, and rejected approaches (with reasons)",
        "## Modified files and Git status",
        "## Completed computations and verified output artifacts",
        "## Active processes / jobs (PID, command, logs, outputs, recovery)",
        "## Current task and exact last completed action",
        "## Next safe action(s), in priority order",
        "## Tests / validation needed",
        "## Known blockers and unanswered questions",
        "## Source-of-truth files to read (minimal list)",
        "## Security and permission constraints",
    ]
    lines = ["# Session handover"] + [header[k] for k in header]
    for s in sections:
        if s == drop_section:
            continue
        lines += [s, "content here", ""]
    return "\n".join(lines)


class TestHandoverValidation:
    CFG = dict(sr_config.DEFAULTS)

    def test_valid_minimal(self):
        assert sr_h.validate_handover(_handover_text(), self.CFG) == []

    def test_cross_model_handover_validates_identically(self):
        assert sr_h.validate_handover(_handover_text(model="glm-5.3"), self.CFG) == []
        assert sr_h.validate_handover(_handover_text(model="UNKNOWN"), self.CFG) == []

    def test_missing_header_lines_flagged(self):
        for h in ("Rotation ID:", "Generated at (UTC):", "Active model:"):
            errs = sr_h.validate_handover(_handover_text(drop_header=h), self.CFG)
            assert any(h.split(":")[0] in e for e in errs), h

    def test_missing_section_flagged(self):
        errs = sr_h.validate_handover(
            _handover_text(drop_section="## Security and permission constraints"),
            self.CFG,
        )
        assert any("Security and permission" in e for e in errs)

    def test_empty_and_whitespace(self):
        assert sr_h.validate_handover("", self.CFG)
        assert sr_h.validate_handover("\n\n", self.CFG)

    def test_oversized_rejected(self):
        big = _handover_text() + "\n" + "x" * (self.CFG["max_handover_tokens"] * 4 + 100)
        errs = sr_h.validate_handover(big, self.CFG)
        assert any("budget" in e.lower() or "size" in e.lower() for e in errs)

    def test_estimate_tokens(self):
        assert sr_h.estimate_tokens("a" * 4000) == 1000


class TestSecretScan:
    def test_secret_patterns_flagged(self):
        for secret in (
            "key sk-abcdefghijklmnopqrstuvwxyz123456",
            "token ghp_" + "a" * 30,
            "pat github_pat_" + "a" * 22,
            "aws AKIAIOSFODNN7EXAMPLE-ish AKIA" + "0123456789ABCDEF",
            "slack xoxb-123456789012-abcdef",
            "-----BEGIN RSA PRIVATE KEY-----",
        ):
            assert sr_h.find_secrets(secret), secret

    def test_assigned_credential_values_flagged(self):
        assert sr_h.find_secrets("api_key = supersecretvalue123")
        assert sr_h.find_secrets("password: hunter2hunter2")

    def test_redacted_placeholders_allowed(self):
        for safe in (
            "ANTHROPIC_AUTH_TOKEN: <value-hidden>",
            "token = REDACTED",
            "api_key: ***",
            "password: [REDACTED]",
            "auth via $ANTHROPIC_AUTH_TOKEN",
            "key: ${SOME_VAR}",
            "handover at /Users/me/.claude/session-rotation/SESSION_HANDOVER.md",
        ):
            assert sr_h.find_secrets(safe) == [], safe


class TestHandoverWritePromote:
    CFG = dict(sr_config.DEFAULTS)

    def test_write_and_promote_roundtrip(self, tmp_path):
        rid = "20261117T120000Z-abcd1234"
        old = tmp_path / sr_h.HANDOVER_FILENAME
        old.write_text("old handover")
        sr_h.write_candidate(tmp_path, rid, _handover_text(rotation_id=rid))
        candidate = tmp_path / (sr_h.CANDIDATE_PREFIX + rid + ".md")
        assert candidate.exists()
        promoted = sr_h.promote_candidate(tmp_path, rid, self.CFG)
        assert promoted == old
        assert promoted.read_text() == _handover_text(rotation_id=rid)
        assert not candidate.exists()
        backups = list(tmp_path.glob("SESSION_HANDOVER.backup-*.md"))
        assert len(backups) == 1
        assert backups[0].read_text() == "old handover"

    def test_promote_wrong_id_raises(self, tmp_path):
        sr_h.write_candidate(tmp_path, "id-A", _handover_text(rotation_id="id-A"))
        with pytest.raises(sr_h.HandoverError):
            sr_h.promote_candidate(tmp_path, "id-B", self.CFG)

    def test_promote_invalid_candidate_preserves_previous(self, tmp_path):
        bad = tmp_path / (sr_h.CANDIDATE_PREFIX + "id-C.md")
        bad.write_text("not a handover")
        current = tmp_path / sr_h.HANDOVER_FILENAME
        current.write_text("previous good handover")
        with pytest.raises(sr_h.HandoverError):
            sr_h.promote_candidate(tmp_path, "id-C", self.CFG)
        assert current.read_text() == "previous good handover"
        assert bad.exists()  # candidate kept for inspection/repair

    def test_missing_candidate_raises(self, tmp_path):
        with pytest.raises(sr_h.HandoverError):
            sr_h.promote_candidate(tmp_path, "nope", self.CFG)

    def test_backup_pruning(self, tmp_path):
        h = tmp_path / sr_h.HANDOVER_FILENAME
        h.write_text("current")
        for i in range(4):
            sr_h.backup_existing(h, keep=2)
            h.write_text(f"current {i}")
        backups = sorted(tmp_path.glob("SESSION_HANDOVER.backup-*.md"))
        assert len(backups) == 2

    def test_latest_handover(self, tmp_path):
        assert sr_h.latest_handover(tmp_path) is None
        (tmp_path / sr_h.HANDOVER_FILENAME).write_text(
            _handover_text(rotation_id="id-X")
        )
        assert sr_h.latest_handover(tmp_path) == tmp_path / sr_h.HANDOVER_FILENAME



def _assistant_row(inp=0, cache_create=0, cache_read=0, out=0, sidechain=False,
                   model="glm-5.3-flash", timestamp="2026-11-17T12:00:00.000Z",
                   with_usage=True):
    row = {
        "type": "assistant",
        "isSidechain": sidechain,
        "timestamp": timestamp,
        "sessionId": "sid-1",
        "message": {"model": model, "role": "assistant", "content": [{"type": "text"}]},
    }
    if with_usage:
        row["message"]["usage"] = {
            "input_tokens": inp,
            "cache_creation_input_tokens": cache_create,
            "cache_read_input_tokens": cache_read,
            "output_tokens": out,
        }
    return json.dumps(row)


def _write_transcript(path, rows):
    path.write_text("\n".join(rows) + "\n")


class TestContextMeasure:
    def test_occupancy_is_last_row_not_cumulative(self, tmp_path):
        # Spec test-case 2: cumulative billed usage (sum of all rows) must NOT
        # be used; only the last main-chain request's input+cache+output counts.
        t = tmp_path / "t.jsonl"
        _write_transcript(t, [
            _assistant_row(inp=100000, cache_read=80000, out=20000,
                           timestamp="2026-11-17T11:00:00.000Z"),
            _assistant_row(inp=1000, cache_read=30000, out=2000,
                           timestamp="2026-11-17T12:00:00.000Z"),
        ])
        s = sr_cm.read_context_usage(t)
        assert s.occupied_tokens == 1000 + 30000 + 2000
        assert s.timestamp == "2026-11-17T12:00:00.000Z"
        assert s.model == "glm-5.3-flash"
        assert s.is_estimate is True

    def test_sidechain_rows_skipped(self, tmp_path):
        t = tmp_path / "t.jsonl"
        _write_transcript(t, [
            _assistant_row(inp=500000, sidechain=True),
            _assistant_row(inp=100, cache_read=200, out=50),
        ])
        assert sr_cm.read_context_usage(t).occupied_tokens == 350

    def test_rows_without_usage_skipped(self, tmp_path):
        t = tmp_path / "t.jsonl"
        _write_transcript(t, [
            _assistant_row(with_usage=False),
            _assistant_row(inp=7, cache_read=8, out=9),
        ])
        assert sr_cm.read_context_usage(t).occupied_tokens == 24

    def test_empty_and_garbage_and_missing(self, tmp_path):
        assert sr_cm.read_context_usage(tmp_path / "nope.jsonl") is None
        e = tmp_path / "empty.jsonl"
        e.write_text("")
        assert sr_cm.read_context_usage(e) is None
        g = tmp_path / "garbage.jsonl"
        g.write_text("not json\n{\"type\":\"user\"}\n")
        assert sr_cm.read_context_usage(g) is None

    def test_directory_path_returns_none(self, tmp_path):
        assert sr_cm.read_context_usage(tmp_path) is None

    def test_zero_usage_rows_are_not_a_measurement(self, tmp_path):
        # An all-zero usage dict marks a broken/errored request, not live
        # context: skip it and fall back to the last row with real usage.
        t = tmp_path / "t.jsonl"
        _write_transcript(t, [
            _assistant_row(inp=10, cache_read=20, out=5),
            _assistant_row(inp=0, cache_create=0, cache_read=0, out=0),
        ])
        assert sr_cm.read_context_usage(t).occupied_tokens == 35
    def test_tail_read_bounded(self, tmp_path):
        # Usage inside the tail window is found; usage beyond it is not —
        # pinning that the reader never slurps the whole file.
        filler = json.dumps({"type": "user", "pad": "x" * 4000})
        t = tmp_path / "big.jsonl"
        rows = [_assistant_row(inp=999999)] + [filler] * 700
        _write_transcript(t, rows)
        assert t.stat().st_size > 2_500_000
        assert sr_cm.read_context_usage(t) is None  # only usage sits beyond tail
        rows2 = [filler] * 700 + [_assistant_row(inp=12, cache_read=13, out=14)]
        t2 = tmp_path / "big2.jsonl"
        _write_transcript(t2, rows2)
        assert sr_cm.read_context_usage(t2).occupied_tokens == 39

    def test_last_row_wins_when_multiple_in_tail(self, tmp_path):
        t = tmp_path / "t.jsonl"
        _write_transcript(t, [
            _assistant_row(inp=10, out=10),
            _assistant_row(inp=20, out=30),
        ])
        assert sr_cm.read_context_usage(t).occupied_tokens == 50


class TestClassify:
    CFG = dict(sr_config.DEFAULTS)

    def test_unknown_when_no_sample(self):
        assert sr_cm.classify(None, self.CFG) == "unknown"

    def test_ok_below_warning(self):
        assert sr_cm.classify(100000, self.CFG) == "ok"
        assert sr_cm.classify(129999, self.CFG) == "ok"

    def test_warning_at_or_above_warning(self):
        assert sr_cm.classify(130000, self.CFG) == "warning"
        assert sr_cm.classify(149999, self.CFG) == "warning"

    def test_trigger_at_or_above_trigger(self):
        assert sr_cm.classify(150000, self.CFG) == "trigger"
        assert sr_cm.classify(900000, self.CFG) == "trigger"



class TestConfigDefaults:
    def test_defaults_equal_spec_values(self):
        assert sr_config.DEFAULTS == {
            "enabled": False,
            "trigger_tokens": 150000,
            "warning_tokens": 130000,
            "max_handover_tokens": 8000,
            "target_fresh_context_tokens": 30000,
            "min_turns_between_rotations": 8,
            "cooldown_seconds": 600,
            "max_rotations_per_hour": 4,
            "keep_handover_backups": 10,
            "handover_dir": ".claude/session-rotation",
            "auto_resume": True,
            "launch_mode": "interactive_terminal",
            "claude_model": "glm-5.3-flash",
            "claude_permission_mode": "acceptEdits",
            "require_verified_handover": True,
        }

    def test_config_filename(self):
        assert sr_config.CONFIG_FILENAME == ".claude/session-rotation.yaml"

    def test_config_path(self, tmp_path):
        p = sr_config.config_path(tmp_path)
        assert p == tmp_path / ".claude" / "session-rotation.yaml"


class TestFlatYaml:
    def test_parses_comments_blanks_ints_bools_strings(self):
        text = (
            "# session rotation config\n"
            "\n"
            "enabled: false  # opt-in\n"
            "trigger_tokens: 150000\n"
            "auto_resume: true\n"
            'claude_model: "glm-5.3-flash"\n'
            "claude_permission_mode: 'acceptEdits'\n"
            "handover_dir: .claude/session-rotation\n"
        )
        d = sr_config.parse_flat_yaml(text)
        assert d == {
            "enabled": False,
            "trigger_tokens": 150000,
            "auto_resume": True,
            "claude_model": "glm-5.3-flash",
            "claude_permission_mode": "acceptEdits",
            "handover_dir": ".claude/session-rotation",
        }

    def test_hash_inside_quotes_not_a_comment(self):
        d = sr_config.parse_flat_yaml('claude_model: "glm-5.3 # main"\n')
        assert d["claude_model"] == "glm-5.3 # main"

    def test_rejects_nested_structure(self):
        with pytest.raises(ValueError):
            sr_config.parse_flat_yaml("session_rotation:\n  enabled: true\n")

    def test_rejects_line_without_colon(self):
        with pytest.raises(ValueError):
            sr_config.parse_flat_yaml("enabled\n")

    def test_rejects_unknown_type_value(self):
        with pytest.raises(ValueError):
            sr_config.parse_flat_yaml("trigger_tokens: [1, 2]\n")

    def test_models_are_opaque_strings(self):
        # Model-agnosticism: any nonempty model string parses and validates.
        d = sr_config.parse_flat_yaml("claude_model: glm-5.3\n")
        assert d["claude_model"] == "glm-5.3"
        cfg = dict(sr_config.DEFAULTS, claude_model="glm-5.3")
        assert sr_config.validate_config(cfg) == []


class TestValidateConfig:
    def _bad(self, **overrides):
        cfg = dict(sr_config.DEFAULTS, **overrides)
        return sr_config.validate_config(cfg)

    def test_valid_defaults(self):
        assert sr_config.validate_config(dict(sr_config.DEFAULTS)) == []

    def test_trigger_below_floor(self):
        assert self._bad(trigger_tokens=9999)

    def test_trigger_above_ceiling(self):
        assert self._bad(trigger_tokens=900001)

    def test_warning_above_trigger(self):
        assert self._bad(warning_tokens=150001)

    def test_non_int_tokens(self):
        assert self._bad(trigger_tokens="150000")
        assert self._bad(warning_tokens=130000.5)

    def test_max_handover_out_of_bounds(self):
        assert self._bad(max_handover_tokens=499)
        assert self._bad(max_handover_tokens=50001)

    def test_cooldown_negative(self):
        assert self._bad(cooldown_seconds=-1)

    def test_max_rotations_out_of_bounds(self):
        assert self._bad(max_rotations_per_hour=0)
        assert self._bad(max_rotations_per_hour=61)

    def test_keep_backups_out_of_bounds(self):
        assert self._bad(keep_handover_backups=0)
        assert self._bad(keep_handover_backups=101)

    def test_unknown_launch_mode(self):
        assert self._bad(launch_mode="daemon")

    def test_empty_model(self):
        assert self._bad(claude_model="")

    def test_unknown_key_rejected(self):
        assert self._bad(trigger_token=150000)

    def test_non_bool_enabled(self):
        assert self._bad(enabled="yes")


class TestLoadConfig:
    def test_missing_file_returns_defaults(self, tmp_path):
        assert sr_config.load_config(tmp_path) == sr_config.DEFAULTS

    def test_partial_file_merged_over_defaults(self, tmp_path):
        p = sr_config.config_path(tmp_path)
        p.parent.mkdir(parents=True)
        p.write_text("trigger_tokens: 120000\nenabled: true\n")
        cfg = sr_config.load_config(tmp_path)
        assert cfg["trigger_tokens"] == 120000
        assert cfg["enabled"] is True
        assert cfg["cooldown_seconds"] == 600

    def test_invalid_file_raises(self, tmp_path):
        p = sr_config.config_path(tmp_path)
        p.parent.mkdir(parents=True)
        p.write_text("trigger_tokens: 5\n")
        with pytest.raises(ValueError):
            sr_config.load_config(tmp_path)


class TestSetEnabled:
    def _write(self, tmp_path):
        p = sr_config.config_path(tmp_path)
        p.parent.mkdir(parents=True)
        p.write_text(
            "# rotation config\nenabled: false\ntrigger_tokens: 150000  # keep\n"
        )
        return p

    def test_flip_to_true_preserves_rest_of_file(self, tmp_path):
        p = self._write(tmp_path)
        sr_config.set_enabled(tmp_path, True)
        text = p.read_text()
        assert "enabled: true" in text
        assert "# rotation config\n" in text
        assert "trigger_tokens: 150000  # keep\n" in text

    def test_flip_back_to_false(self, tmp_path):
        self._write(tmp_path)
        sr_config.set_enabled(tmp_path, True)
        sr_config.set_enabled(tmp_path, False)
        assert "enabled: false" in sr_config.config_path(tmp_path).read_text()

    def test_creates_config_when_missing(self, tmp_path):
        sr_config.set_enabled(tmp_path, True)
        cfg = sr_config.load_config(tmp_path)
        assert cfg["enabled"] is True
        assert cfg["trigger_tokens"] == 150000


def _write_fake_claude(tmp_path, proj):
    """Fake claude + helper: records launches, scripts exit/rotation behaviour."""
    helper = tmp_path / "fake_helper.py"
    helper_src = (
        "import sys, time, pathlib\n"
        "sys.path.insert(0, __REPO__)\n"
        "from slate_core.session_rotation import config as cfgm\n"
        "from slate_core.session_rotation import handover as hm\n"
        "from slate_core.session_rotation import state as sm\n"
        "PROJ = __PROJ__\n"
        "action = sys.argv[1]\n"
        "cfg = dict(cfgm.DEFAULTS, enabled=True)\n"
        "d = sm.rotation_dir(pathlib.Path(PROJ), cfg)\n"
        "def text(rid):\n"
        "    sections = chr(10).join(hm.REQUIRED_SECTIONS)\n"
        "    head = chr(10).join([\n"
        "        '# Session handover',\n"
        "        'Rotation ID: ' + rid,\n"
        "        'Generated at (UTC): 2026-11-17T12:00:00Z',\n"
        "        'Active model: glm-5.3',\n"
        "        '',\n"
        "    ])\n"
        "    return head + sections + chr(10) + 'content' + chr(10)\n"
        "if action == 'exit1':\n"
        "    sys.exit(1)\n"
        "if action == 'sleep-requested':\n"
        "    time.sleep(2)\n"
        "    sys.exit(0)\n"
        "if action == 'sleep-hang':\n"
        "    time.sleep(20)\n"
        "    sys.exit(0)\n"
        "if action == 'hookcycle':\n"
        "    import json as _json\n"
        "    sys.path.insert(0, __REPO_ASTRACORE__)\n"
        "    from session_rotation import hook_stop as _hk\n"
        "    from session_rotation import state as _sm2\n"
        "    _payload = {'session_id': 'sess-1',\n"
        "                'transcript_path': __TRANSCRIPT__,\n"
        "                'cwd': PROJ, 'hook_event_name': 'Stop',\n"
        "                'stop_hook_active': False}\n"
        "    _out = _hk.handle(_payload, pathlib.Path(PROJ))\n"
        "    assert _out and _out.get('decision') == 'block', _out\n"
        "    _rid = _sm2.load_state(d).rotation_id\n"
        "    hm.write_candidate(d, _rid, text(_rid))\n"
        "    _cont = dict(_payload, stop_hook_active=True)\n"
        "    _out2 = _hk.handle(_cont, pathlib.Path(PROJ))\n"
        "    assert _out2 and _out2.get('decision') == 'block', _out2\n"
        "    assert _sm2.load_state(d).phase == 'announcing'\n"
        "    assert _hk.handle(_cont, pathlib.Path(PROJ)) is None\n"
        "    assert _sm2.load_state(d).phase == 'ready'\n"
        "    sys.exit(0)\n"
        "if action == 'stubborn':\n"
        "    time.sleep(12)\n"
        "    sys.exit(0)\n"
        "if action in ('rotate', 'rotate-stubborn'):\n"
        "    s = sm.load_state(d)\n"
        "    rid = s.rotation_id\n"
        "    hm.write_candidate(d, rid, text(rid))\n"
        "    hm.promote_candidate(d, rid, cfg)\n"
        "    s = sm.load_state(d)\n"
        "    s.phase = 'ready'\n"
        "    sm.save_state(d, s)\n"
        "    if action == 'rotate':\n"
        "        time.sleep(4)\n"   # stay alive so the watcher can TERM us
        "    sys.exit(0)\n"
        "sys.exit(0)\n"
    )
    helper.write_text(
        helper_src.replace("__REPO__", repr(str(REPO_ROOT)))
                  .replace("__REPO_ASTRACORE__", repr(str(REPO_ROOT / "slate_core")))
                  .replace("__TRANSCRIPT__", repr(str(tmp_path / "sess-1.jsonl")))
                  .replace("__PROJ__", repr(str(proj)))
    )
    tui = tmp_path / "fake_tui.py"
    tui.write_text(
        "import os, signal, sys, time\n"
        f"LOG = {str(tmp_path / 'fake.log')!r}\n"
        "def _log(line):\n"
        "    with open(LOG, 'a') as fh:\n"
        "        fh.write(line + '\\n')\n"
        "def on_int(signum, frame):\n"
        "    _log('INT')\n"
        "signal.signal(signal.SIGINT, on_int)   # a TUI re-arms its own INT\n"
        "def on_term(signum, frame):\n"
        "    os._exit(0)\n"
        "signal.signal(signal.SIGTERM, on_term)\n"
        "_log('READY')\n"
        "time.sleep(20)\n"
    )
    fake = tmp_path / "fake_claude.sh"
    fake_src = (
        "#!/bin/bash\n"
        'echo "launch cwd=$(pwd) args=$*" >> "$FAKE_LOG"\n'
        'for a in "$@"; do echo "arg:[$a]" >> "$FAKE_LOG"; done\n'
        "trap 'echo TERM >> \"$FAKE_LOG\"; "
        "tc=$(cat \"$FAKE_TCOUNT\" 2>/dev/null || echo 0); "
        "echo $((tc + 1)) > \"$FAKE_TCOUNT\"; "
        "[ \"$((tc + 1))\" -ge 2 ] && exit 0' TERM\n"
        "trap 'echo INT >> \"$FAKE_LOG\"' INT\n"
        'action=$(head -n1 "$FAKE_CONTROL" 2>/dev/null)\n'
        'tail -n+2 "$FAKE_CONTROL" > "$FAKE_CONTROL.t" 2>/dev/null '
        '&& mv "$FAKE_CONTROL.t" "$FAKE_CONTROL"\n'
        'if [ "$action" = "stubborn" ]; then\n'
        '  sleep 12 &\n'
        '  SLEEP_PID=$!\n'
        '  while kill -0 "$SLEEP_PID" 2>/dev/null; do wait "$SLEEP_PID"; done\n'
        "  exit 0\n"
        "fi\n"
        'if [ "$action" = "sleep-hang" ]; then\n'
        f'  exec python3 "{tui}"\n'
        "fi\n"
        'python3 "__HELPER__" "$action"\n'
        'rc=$?\n'
        'if [ "$action" = "rotate-stubborn" ]; then\n'
        '  sleep 12 &\n'
        '  SLEEP_PID=$!\n'
        '  while kill -0 "$SLEEP_PID" 2>/dev/null; do wait "$SLEEP_PID"; done\n'
        "fi\n"
        "exit $rc\n"
    )
    fake.write_text(fake_src.replace("__HELPER__", str(helper)))
    fake.chmod(0o755)
    return fake


def _launch_arg_blocks(log: str) -> list:
    """argv of each fake-claude launch, one block per launch line."""
    blocks, cur = [], None
    for line in log.splitlines():
        if line.startswith("launch"):
            if cur is not None:
                blocks.append(cur)
            cur = []
        elif line.startswith("arg:[") and cur is not None:
            cur.append(line[5:-1])
    if cur is not None:
        blocks.append(cur)
    return blocks


class TestSupervisor:
    def _project(self, tmp_path, enabled=True):
        root, payload, hd = _enabled_project(tmp_path, enabled=enabled)
        return root, hd

    def test_stubborn_child_exits_on_second_term_at_ready(self, tmp_path):
        # Real claude 2.1.326 survives a single SIGTERM (measured): the
        # supervisor escalates TERM -> TERM -> KILL at the ready boundary.
        import os as _os

        root, hd = self._project(tmp_path)
        self._seed_requested(hd)
        fake = _write_fake_claude(tmp_path, root)
        proc, log = self._run(tmp_path, root, fake, [],
                              "rotate-stubborn\nplain\n")
        assert proc.returncode == 0, (proc.stdout, proc.stderr)
        assert log.count("TERM") >= 2
        st = sr_state.load_state(hd)
        assert st.phase == "idle" and len(st.rotations) == 1

    def _run(self, tmp_path, proj, fake, forward, control, timeout=90,
             extra_env=None):
        import os as _os
        import subprocess as sp

        log = tmp_path / "fake.log"
        ctl = tmp_path / "fake.ctl"
        ctl.write_text(control)
        env = dict(_os.environ,
                   CLAUDE_ROTATE_PROJECT_ROOT=str(proj),
                   CLAUDE_ROTATE_BIN=str(fake),
                   CLAUDE_ROTATE_WATCH_INTERVAL="0.3",
                   FAKE_LOG=str(log),
                   FAKE_CONTROL=str(ctl),
                   FAKE_TCOUNT=str(tmp_path / "tcount"))
        env.update(extra_env or {})
        proc = sp.run([str(SUPERVISOR)] + forward, cwd=str(proj), env=env,
                      capture_output=True, text=True, timeout=timeout)
        return proc, log.read_text() if log.exists() else ""

    def test_dispatch_status(self, tmp_path):
        import subprocess as sp
        root, _ = self._project(tmp_path)
        proc = sp.run([str(SUPERVISOR), "status"], cwd=str(root),
                      env=dict(__import__("os").environ,
                               CLAUDE_ROTATE_PROJECT_ROOT=str(root)),
                      capture_output=True, text=True, timeout=30)
        assert proc.returncode == 0
        assert "enabled" in proc.stdout.lower()

    def _seed_requested(self, hd):
        st = sr_state.RotationState(phase="requested",
                                    rotation_id=sr_state.new_rotation_id(),
                                    requested_at=__import__("time").time(),
                                    candidate_path=str(
                                        hd / (sr_h.CANDIDATE_PREFIX + "x.md")))
        sr_state.save_state(hd, st)
        return st.rotation_id

    def test_rotation_cycle_startup_prompt_and_model_preserved(self, tmp_path):
        root, hd = self._project(tmp_path)
        self._seed_requested(hd)
        fake = _write_fake_claude(tmp_path, root)
        proc, log = self._run(tmp_path, root, fake,
                              ["--model", "glm-5.3", "--permission-mode",
                               "acceptEdits"],
                              "rotate\nplain\n")
        assert proc.returncode == 0, (proc.stdout, proc.stderr)
        blocks = _launch_arg_blocks(log)
        assert len(blocks) == 2, log
        model_args = ["--model", "glm-5.3", "--permission-mode", "acceptEdits"]
        for block in blocks:
            assert "--resume" not in block and "--continue" not in block
        assert blocks[0] == model_args  # plain launch: args forwarded verbatim
        # relaunch: same args + the startup prompt as the final argument
        assert blocks[1][:-1] == model_args
        assert blocks[1][-1].startswith("Read the latest verified session handover")
        assert str(hd / sr_h.HANDOVER_FILENAME) in blocks[1][-1]
        assert "glm-5.3-flash" not in log  # config default never injected
        # signalled only at the ready boundary, at most the escalation ladder
        # (TERM#2 may legitimately land in the fake's exit window under load)
        assert 1 <= log.count("TERM") <= 2
        st = sr_state.load_state(hd)
        assert st.phase == "idle"
        assert len(st.rotations) == 1
        assert st.cooldown_until > __import__("time").time()
        assert (hd / sr_h.HANDOVER_FILENAME).exists()

    def test_no_args_forwards_nothing_extra(self, tmp_path):
        root, _ = self._project(tmp_path)
        fake = _write_fake_claude(tmp_path, root)
        proc, log = self._run(tmp_path, root, fake, [], "plain\n")
        assert proc.returncode == 0
        assert _launch_arg_blocks(log) == [[]]  # no flags, no prompt injected

    def test_no_term_while_requested(self, tmp_path):
        root, hd = self._project(tmp_path)
        self._seed_requested(hd)
        fake = _write_fake_claude(tmp_path, root)
        proc, log = self._run(tmp_path, root, fake, [], "sleep-requested\n")
        assert proc.returncode == 0
        assert "TERM" not in log
        assert sr_state.load_state(hd).phase == "requested"  # not rotated
        launches = [l for l in log.splitlines() if l.startswith("launch")]
        assert len(launches) == 1

    def test_git_changes_preserved_across_rotation(self, tmp_path):
        import subprocess as sp

        root, hd = self._project(tmp_path)
        sp.run(["git", "init", "-q", str(root)], check=True)
        (root / "tracked.txt").write_text("base\n")
        sp.run(["git", "-C", str(root), "add", "tracked.txt"], check=True)
        sp.run(["git", "-C", str(root), "-c", "user.email=t@t", "-c",
                "user.name=t", "commit", "-qm", "base"], check=True,
               capture_output=True)
        (root / "tracked.txt").write_text("modified\n")
        (root / "untracked.txt").write_text("precious\n")
        self._seed_requested(hd)
        fake = _write_fake_claude(tmp_path, root)
        proc, log = self._run(tmp_path, root, fake, [], "rotate\nplain\n")
        assert proc.returncode == 0
        assert (root / "untracked.txt").read_text() == "precious\n"
        assert (root / "tracked.txt").read_text() == "modified\n"

    def test_startup_failure_halts_with_recovery(self, tmp_path):
        root, _ = self._project(tmp_path)
        fake = _write_fake_claude(tmp_path, root)
        proc, log = self._run(tmp_path, root, fake, [], "exit1\nexit1\nexit1\n")
        assert proc.returncode != 0
        assert "RECOVERY" in proc.stderr
        assert len([l for l in log.splitlines() if l.startswith("launch")]) == 3
        assert sr_state.acquire_lock(root / ".claude" / "session-rotation")
        sr_state.release_lock(root / ".claude" / "session-rotation")

    def test_hook_driven_rotation_end_to_end(self, tmp_path):
        # The REAL hook protocol (hook_stop.handle fires all three stops),
        # inside the supervisor: request -> candidate -> validate/announce ->
        # ready -> watcher TERMs -> relaunch loads the handover.
        root, hd = self._project(tmp_path)
        fake = _write_fake_claude(tmp_path, root)
        proc, log = self._run(tmp_path, root, fake, [],
                              "hookcycle\nplain\n", timeout=120)
        assert proc.returncode == 0, (proc.stdout, proc.stderr)
        blocks = _launch_arg_blocks(log)
        assert len(blocks) == 2, log
        assert blocks[1][-1].startswith("Read the latest verified session handover")
        # The fake may exit before the watcher's first poll (0 TERMs) or be
        # TERM'd at the idle boundary (<=1) -- both are correct completions.
        assert log.count("TERM") <= 1
        st = sr_state.load_state(hd)
        assert st.phase == "idle" and len(st.rotations) == 1
        assert (hd / sr_h.HANDOVER_FILENAME).exists()

    def test_ctrl_c_does_not_kill_supervised_session(self, tmp_path):
        # Under plain claude, Ctrl-C interrupts the generation, not the
        # session. The supervisor must behave the same: ignore SIGINT, let
        # the child handle it.
        import os as _os
        import signal as _signal
        import subprocess as _sp
        import time as _time

        root, _ = self._project(tmp_path)
        fake = _write_fake_claude(tmp_path, root)
        log = tmp_path / "fake.log"
        ctl = tmp_path / "fake.ctl"
        ctl.write_text("sleep-hang\n")
        env = dict(_os.environ,
                   CLAUDE_ROTATE_PROJECT_ROOT=str(root),
                   CLAUDE_ROTATE_BIN=str(fake),
                   CLAUDE_ROTATE_WATCH_INTERVAL="0.3",
                   FAKE_LOG=str(log),
                   FAKE_CONTROL=str(ctl),
                   FAKE_TCOUNT=str(tmp_path / "tcount"))
        proc = _sp.Popen([str(SUPERVISOR)], cwd=str(root), env=env,
                         stdout=_sp.PIPE, stderr=_sp.PIPE, text=True,
                         start_new_session=True)
        try:
            deadline = _time.time() + 15
            while _time.time() < deadline:
                text = log.read_text() if log.exists() else ""
                if "READY" in text:  # traps installed; INT may now be delivered
                    break
                _time.sleep(0.2)
            assert "READY" in (log.read_text() if log.exists() else "")
            _os.killpg(_os.getpgid(proc.pid), _signal.SIGINT)
            _time.sleep(1.5)
            assert proc.poll() is None, "supervisor died on Ctrl-C"
            assert "INT" in log.read_text()
            assert "TERM" not in log.read_text()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=20)
            except _sp.TimeoutExpired:
                proc.kill()
        # clean shutdown released the lock
        hd = root / ".claude" / "session-rotation"
        deadline = _time.time() + 10
        while (hd / sr_state.LOCK_FILENAME).exists() and _time.time() < deadline:
            _time.sleep(0.2)
        assert not (hd / sr_state.LOCK_FILENAME).exists()

    def test_disabled_single_plain_launch(self, tmp_path):
        root, hd = self._project(tmp_path, enabled=False)
        rid = "20261117T120000Z-abcd1234"
        hd.mkdir(parents=True, exist_ok=True)
        (hd / sr_h.HANDOVER_FILENAME).write_text(_handover_text(rotation_id=rid))
        fake = _write_fake_claude(tmp_path, root)
        proc, log = self._run(tmp_path, root, fake, [], "plain\n")
        assert proc.returncode == 0
        assert _launch_arg_blocks(log) == [[]]  # disabled: plain launch, no prompt
        assert "Read the latest verified session handover" not in log
