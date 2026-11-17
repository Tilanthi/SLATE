"""Configuration for session rotation (flat-YAML, typed, bounded).

Config file: ``<project>/.claude/session-rotation.yaml`` — flat ``key: value``
lines only, ``#`` comments allowed. Model fields (``claude_model``,
``claude_permission_mode``) are display/metadata defaults ONLY: the supervisor
forwards the user's launch arguments verbatim and never injects a model from
config, so any model string validates identically.
"""
import re
from pathlib import Path

CONFIG_FILENAME = ".claude/session-rotation.yaml"

DEFAULTS = {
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

_BOOL_KEYS = {"enabled", "auto_resume", "require_verified_handover"}
_STR_KEYS = {
    "handover_dir",
    "launch_mode",
    "claude_model",
    "claude_permission_mode",
}
_INT_KEYS = {
    "trigger_tokens",
    "warning_tokens",
    "max_handover_tokens",
    "target_fresh_context_tokens",
    "min_turns_between_rotations",
    "cooldown_seconds",
    "max_rotations_per_hour",
    "keep_handover_backups",
}

_INT_RE = re.compile(r"^[+-]?\d+$")


def config_path(project_root: Path) -> Path:
    return Path(project_root) / CONFIG_FILENAME


def _split_comment(line: str) -> str:
    """Drop a ``#`` comment that is not inside single/double quotes."""
    out = []
    quote = None
    for ch in line:
        if quote:
            out.append(ch)
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
            out.append(ch)
        elif ch == "#":
            break
        else:
            out.append(ch)
    return "".join(out)


def _coerce(raw: str, key: str):
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    if value.lower() in ("true", "false"):
        return value.lower() == "true"
    if _INT_RE.match(value):
        return int(value)
    if any(ch in value for ch in "[]{},"):
        raise ValueError(
            f"{key}: collections are not supported in the flat config: {value!r}"
        )
    return value


def parse_flat_yaml(text: str) -> dict:
    """Parse flat ``key: value`` lines; comments and blank lines allowed."""
    result = {}
    for lineno, raw_line in enumerate(text.splitlines(), 1):
        line = _split_comment(raw_line).strip()
        if not line:
            continue
        if ":" not in line:
            raise ValueError(f"line {lineno}: expected 'key: value', got {line!r}")
        key, _, value = line.partition(":")
        key = key.strip()
        value = value.strip()
        if not key or not value:
            raise ValueError(
                f"line {lineno}: nested or empty mapping is not supported: {raw_line!r}"
            )
        result[key] = _coerce(value, key)
    return result


def dump_config(cfg: dict) -> str:
    """Serialize back to the flat-YAML form (round-trips with parse_flat_yaml)."""
    lines = ["# Session rotation configuration (opt-in).", "# See docs/session-rotation.md."]
    for key in DEFAULTS:
        value = cfg[key]
        if isinstance(value, bool):
            rendered = "true" if value else "false"
        elif isinstance(value, str):
            rendered = f'"{value}"' if ("#" in value or " " in value) else value
        else:
            rendered = str(value)
        lines.append(f"{key}: {rendered}")
    return "\n".join(lines) + "\n"


def validate_config(cfg: dict) -> list:
    """Return a list of error strings; [] means valid."""
    errors = []
    for key in cfg:
        if key not in DEFAULTS:
            errors.append(f"unknown key: {key}")
            continue
        value = cfg[key]
        if key in _BOOL_KEYS:
            if not isinstance(value, bool):
                errors.append(f"{key}: must be true/false")
        elif key in _INT_KEYS:
            if isinstance(value, bool) or not isinstance(value, int):
                errors.append(f"{key}: must be an integer")
        elif key in _STR_KEYS and not isinstance(value, str):
            errors.append(f"{key}: must be a string")

    def _int(key):
        v = cfg[key]
        return v if isinstance(v, int) and not isinstance(v, bool) else None

    trigger = _int("trigger_tokens")
    if trigger is not None and not (10000 <= trigger <= 900000):
        errors.append("trigger_tokens: must be 10000..900000")
    warning = _int("warning_tokens")
    if warning is not None:
        if warning < 0:
            errors.append("warning_tokens: must be >= 0")
        if trigger is not None and warning > trigger:
            errors.append("warning_tokens: must be <= trigger_tokens")
    fresh = _int("target_fresh_context_tokens")
    if fresh is not None and fresh < 1000:
        errors.append("target_fresh_context_tokens: must be >= 1000")
    handover = _int("max_handover_tokens")
    if handover is not None and not (500 <= handover <= 50000):
        errors.append("max_handover_tokens: must be 500..50000")
    turns = _int("min_turns_between_rotations")
    if turns is not None and not (0 <= turns <= 10000):
        errors.append("min_turns_between_rotations: must be 0..10000")
    cooldown = _int("cooldown_seconds")
    if cooldown is not None and cooldown < 0:
        errors.append("cooldown_seconds: must be >= 0")
    per_hour = _int("max_rotations_per_hour")
    if per_hour is not None and not (1 <= per_hour <= 60):
        errors.append("max_rotations_per_hour: must be 1..60")
    keep = _int("keep_handover_backups")
    if keep is not None and not (1 <= keep <= 100):
        errors.append("keep_handover_backups: must be 1..100")

    handover_dir = cfg.get("handover_dir")
    if isinstance(handover_dir, str):
        if not handover_dir:
            errors.append("handover_dir: must not be empty")
        if handover_dir.startswith("/"):
            errors.append("handover_dir: must be relative to the project root")
    if cfg.get("launch_mode") not in (None, "interactive_terminal"):
        errors.append("launch_mode: only 'interactive_terminal' is supported")
    for key in ("claude_model", "claude_permission_mode"):
        value = cfg.get(key)
        if isinstance(value, str) and not value.strip():
            errors.append(f"{key}: must not be empty")
    return errors


def load_config(project_root: Path) -> dict:
    """Load config merged over DEFAULTS; raise ValueError when invalid.

    When the file does not set ``warning_tokens`` explicitly it is derived as
    ``min(DEFAULTS["warning_tokens"], trigger_tokens)`` so that a threshold
    override alone can never produce an invalid (rotation-disabling) config.
    """
    path = config_path(project_root)
    cfg = dict(DEFAULTS)
    parsed = {}
    if path.exists():
        parsed = parse_flat_yaml(path.read_text())
        cfg.update(parsed)
    if "warning_tokens" not in parsed:
        cfg["warning_tokens"] = min(DEFAULTS["warning_tokens"], cfg["trigger_tokens"])
    errors = validate_config(cfg)
    if errors:
        raise ValueError("invalid session-rotation config: " + "; ".join(errors))
    return cfg


def set_enabled(project_root: Path, enabled: bool) -> None:
    """Flip the ``enabled`` key in place, preserving the rest of the file."""
    path = config_path(project_root)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        cfg = dict(DEFAULTS, enabled=bool(enabled))
        path.write_text(dump_config(cfg))
        return
    text = path.read_text()
    new_text, n = re.subn(
        r"(?m)^enabled:.*$", f"enabled: {'true' if enabled else 'false'}", text
    )
    if n == 0:
        new_text = f"enabled: {'true' if enabled else 'false'}\n" + text
    path.write_text(new_text)
