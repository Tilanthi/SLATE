# Session rotation for Claude Code — architecture and operator manual (SLATE)

Opt-in automatic session handover and restart for interactive Claude Code in
macOS Terminal. Rotates near a configurable token threshold (default
**150,000**) by having the session write a validated structured handover, then
starting a **fresh** session that loads it — no conversation replay.

Ported from the identical, review-hardened system originally built in the
ASTRA repo (2026-11-17). Fully self-contained for this repository: every path
is derived at runtime from the supervisor's own script location
(`BASH_SOURCE`), the hook's own `__file__` plus the payload's
`cwd`/`$CLAUDE_PROJECT_DIR`, and `Path.home()` for transcripts. Nothing here
references any other repository, on this disk or any other.

## Architecture decision

A hook cannot replace the interactive parent process, and this session is an
interactive foreground TTY process (`claude --model … --permission-mode
acceptEdits`). The chosen architecture is:

1. **Supervisor (`bin/claude-rotate`, bash)** — owns the terminal, launches
   `claude` as a foreground child (inheriting stdin/stdout/stderr, so keyboard
   input, display, Ctrl-C and exit status behave normally), and relaunches
   fresh sessions when a rotation completes. Everything you pass on the
   command line is forwarded **verbatim** to every launch, restarts included.
2. **Stop hook (`slate_core/session_rotation/hook_stop.py`)** — fires only at turn
   boundaries (never mid-tool). Measures live context occupancy, and at the
   trigger threshold blocks the stop once, instructing the session to write a
   structured handover candidate; validates it at the next stop.
3. **Decision helpers (`slate_core/session_rotation/cli.py`)** — shared by the
   supervisor, the CLI and the hook, so all three agree through one state
   file. All state read-modify-writes hold an exclusive flock, so the hook,
   the supervisor heartbeat and the CLI never overwrite each other.

Hooks alone cannot restart a process; the supervisor is the restart facility.
Plain `claude` (without the supervisor) still works: the hook can request a
handover and the message then tells you to exit and relaunch manually. The
system is domain-neutral session infrastructure: it never imports or touches
SLATE's own engines — the handover content comes from whatever the session
was actually doing, so it adapts to this repository's work automatically.

## Model selection and preservation

The system is model-agnostic:

- `bin/claude-rotate --model glm-5.3-flash --permission-mode acceptEdits`
- `bin/claude-rotate --model glm-5.3 --permission-mode acceptEdits`

Your `--model` / `--permission-mode` arguments are forwarded unchanged to
every relaunch; the supervisor never reads a model from config and never
switches models silently. Config `claude_model` / `claude_permission_mode`
are display defaults only. Thresholds are token counts independent of the
selected model. The active model is measured from the transcript
(`requestedModel`), recorded in the rotation state, and pre-filled into the
handover's `Active model:` line. The handover schema is model-neutral, so a
handover written by one model is read and continued by the other. Provider
routing (`ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN`) is untouched.

## Measurement (and its accuracy limits)

Occupied context = the last main-chain assistant row's
`input_tokens + cache_creation_input_tokens + cache_read_input_tokens +
output_tokens` from the session transcript JSONL — the live context of the
most recent request, **not** cumulative billed usage. An estimate, labelled
as such (±a few thousand tokens of turn drift); all-zero usage rows (broken
requests) are skipped and fall back to the last real row. Reads are
tail-bounded (2 MB). Unknown or missing usage data never triggers rotation.

Import note: the hook and supervisor import the package as top-level
`session_rotation` (with `slate_core/` on the path) because importing via
`slate_core.session_rotation` executes the heavy package `__init__` (light `slate_core/__init__.py` (65 lines; the dual import route is kept anyway for uniformity))
on every Stop event; the `slate_core.*` route remains for tests.

## Lifecycle

```
idle --(stop, occupancy >= trigger, guards pass)--> requested
requested --(candidate written, validation passes)--> announcing
announcing --(announce turn done)--> ready
ready    --(supervisor TERM->TERM->KILL escalation ends the idle session)--> idle
```

The `announcing` phase ensures the supervisor only ever ends a session that
has finished its announcement turn and is idle at the prompt — never
mid-turn. Continuation stops (`stop_hook_active: true`) are exactly the stops
that validate the candidate and finish the rotation; the protocol phases run
regardless of that flag, while the idle-phase trigger logic never does.
Guards before every rotation request: min 8 turns between rotations **for
sessions that have already rotated** (a never-rotated session is exactly what
the trigger is for), cooldown 600 s, max 4 rotations per hour, rotation lock,
max 3 consecutive launch failures then halt. Handover writes are atomic
(candidate → validate → backup old → rename). Backups: 10.

**Ctrl-C under the supervisor** behaves like plain `claude`: the supervisor
keeps a no-op INT handler (children inherit the *default* disposition), so
Ctrl-C reaches claude, which interrupts the current generation and stays
alive (verified against real claude in a pty in the original build). Quit the
session the way you quit plain claude; the supervisor propagates the exit
status.

## Operator commands (macOS Terminal)

```bash
cd /Users/gjw255/astrodata/SWARM/SLATE

bin/claude-rotate enable                     # opt in (hooks stop being no-ops)
bin/claude-rotate status                     # live estimate, phase, handover path
bin/claude-rotate dry-run                    # what WOULD happen now, no changes
bin/claude-rotate --model glm-5.3-flash --permission-mode acceptEdits   # supervised session
bin/claude-rotate --model glm-5.3 --permission-mode acceptEdits         # other model
bin/claude-rotate request-handover           # manual handover at the next stop
bin/claude-rotate recover                    # clear lock/state, print paths
bin/claude-rotate disable                    # back to stock behaviour
```

Threshold overrides: edit `.claude/session-rotation.yaml`. When
`warning_tokens` is not set explicitly it follows the trigger at
min(130000, trigger).

**Plain `claude` does NOT auto-rotate.** With plain `claude` and rotation
enabled, the Stop hook still requests a handover at the threshold and the
message instructs: write the handover, exit, and relaunch — either plain
`claude` (no rotation) or `bin/claude-rotate …` (rotation resumes).

## Handover schema

Header: `# Session handover` + `Rotation ID:` + `Generated at (UTC):` +
`Active model:` (measured from the transcript, or UNKNOWN). Required
sections (all 13, exact headings): Project objective and immediate user
request; Established scientific results (with source file paths and units);
Provisional findings / hypotheses / uncertainties; Decisions, constraints,
and rejected approaches (with reasons); Modified files and Git status;
Completed computations and verified output artifacts; Active processes / jobs
(PID, command, logs, outputs, recovery); Current task and exact last
completed action; Next safe action(s), in priority order; Tests / validation
needed; Known blockers and unanswered questions; Source-of-truth files to
read (minimal list); Security and permission constraints.

Budget: ~8000 tokens (~32,000 chars). Missing facts must be `UNKNOWN` /
`NOT VERIFIED`. Secrets are rejected by the validator (redaction
placeholders and env-var references are allowed). The fresh session is told
the handover may be stale: verify Git/filesystem state before acting, never
run the same non-idempotent command twice.

## Security notes

- No `--dangerously-skip-permissions`, no permission changes, no auth changes.
- Your launch arguments are forwarded verbatim; nothing is added or removed.
- The Stop hook runs `python3 …/hook_stop.py` from this repo; it never
  modifies the worktree (pinned by test) and fails safe (any internal error →
  exit 0 silently, logged to `rotation.log`, 1 MB capped).
- Secrets never enter handovers (validator-enforced); state/handover files
  live in `.claude/session-rotation/` (gitignored).

## Wiring (local, untracked — this repo ignores `.claude/`)

`.claude/settings.json`:

```json
{
  "hooks": {
    "Stop": [
      {
        "matcher": "",
        "hooks": [
          {
            "type": "command",
            "command": "python3 \"$CLAUDE_PROJECT_DIR/slate_core/session_rotation/hook_stop.py\"",
            "timeout": 15000
          }
        ]
      }
    ]
  }
}
```

`.claude/session-rotation.yaml` carries the spec defaults with
`enabled: false`.

## Failure recovery

- **Start failures ×3**: the supervisor halts (no loop) and prints recovery:
  `bin/claude-rotate recover`, fix the cause, relaunch with your usual args.
- **Rotation cancelled (3 invalid candidates)**: the session continues
  normally; nothing was lost.
- **Stuck lock**: `bin/claude-rotate recover` (stale locks auto-expire 1 h).
- **Terminal state**: the supervisor runs `stty sane` after abnormal exits.
- A previous valid handover is never discarded on a failed validation; it is
  replaced only via a timestamped backup after the new one validates.

## Verification (2026-11-17, SLATE port)

- Full suite: **117 + 1 = 118 tests passing**
  (`python3 -m pytest tests/test_session_rotation.py`).
- Pipe-tests: disabled → silent exit 0, zero stderr; enabled + over-threshold
  transcript → clean block JSON with rotation id, candidate path, measured
  `Active model`, 13 sections.
- Live dry-run on this repo's own transcript: **22,858 tokens [ESTIMATE] → `ok`**.
- SIGTERM/INT findings carry over from the original build (same claude
  2.1.326): single SIGTERM insufficient → escalation ladder; group INT →
  supervisor and claude both survive (pinned in the suite).
- The hook protocol is exercised end-to-end (`test_hook_driven_rotation_end_to_end`).
- Stop-hook live-fire inside a running session loads on the next session
  start after enabling (or run `/hooks` once in a live session).
