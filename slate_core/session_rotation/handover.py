"""Handover document: schema, validation, atomic candidate promotion, backups.

Lifecycle: the session writes a CANDIDATE file
(``SESSION_HANDOVER.candidate-<rotation-id>.md``); the hook validates the
candidate and only then atomically promotes it to ``SESSION_HANDOVER.md``
(previous handover first moved to a timestamped backup). A failed validation
keeps both the candidate (for repair) and any previous handover (never
discarded).
"""
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path

HANDOVER_FILENAME = "SESSION_HANDOVER.md"
CANDIDATE_PREFIX = "SESSION_HANDOVER.candidate-"
BACKUP_PREFIX = "SESSION_HANDOVER.backup-"

REQUIRED_HEADER_LINES = ("Rotation ID:", "Generated at (UTC):", "Active model:")

REQUIRED_SECTIONS = (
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
)

_ROTATION_ID_RE = re.compile(r"(?m)^Rotation ID:\s*(\S+)\s*$")

# Values that are redaction placeholders or safe references, not secrets.
_REDACTION_VALUES = {"<value-hidden>", "<redacted>", "[redacted]", "redacted"}


class HandoverError(RuntimeError):
    pass


def estimate_tokens(text: str) -> int:
    """Rough token estimate (4 chars/token). A budget check, not a count."""
    return len(text) // 4


def find_secrets(text: str) -> list:
    """Return secret-looking matches; [] means the text scanned clean.

    Redaction placeholders (<value-hidden>, REDACTED, ***, [REDACTED]) and
    environment-variable references ($NAME, ${NAME}) are allowed: storing
    safe references is explicitly permitted.
    """
    found = []
    patterns = (
        r"sk-[A-Za-z0-9_\-]{16,}",
        r"ghp_[A-Za-z0-9]{20,}",
        r"github_pat_[A-Za-z0-9_]{20,}",
        r"AKIA[0-9A-Z]{16}",
        r"xox[baprs]-[A-Za-z0-9\-]{10,}",
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    )
    for pattern in patterns:
        found.extend(m.group(0) for m in re.finditer(pattern, text))

    assigned = re.compile(
        r"(?im)^\s*(?:#*\s*)?[*_\`]*(?:api[_-]?key|secret|token|passwd|password)"
        r"[*_\`]*\s*[=:]\s*(\S+)\s*$"
    )
    for m in assigned.finditer(text):
        value = m.group(1).strip("\"'`,")
        low = value.lower()
        if low in _REDACTION_VALUES:
            continue
        if value.startswith("$") or value.startswith("${"):
            continue
        if value.startswith("<") and value.endswith(">"):
            continue
        if set(value) <= {"*"}:
            continue
        if len(value) >= 8:
            found.append(m.group(0))
    return found


def validate_handover(text: str, cfg: dict) -> list:
    """Return a list of problems; [] means the handover is acceptable."""
    errors = []
    if not text.strip():
        return ["handover is empty"]
    budget = cfg["max_handover_tokens"]
    est = estimate_tokens(text)
    if est > budget:
        errors.append(
            f"handover exceeds size budget: ~{est} tokens estimated > {budget} "
            "(move large evidence into referenced files)"
        )
    for section in REQUIRED_SECTIONS:
        if section not in text:
            errors.append(f"missing required section: {section}")
    for header in REQUIRED_HEADER_LINES:
        m = re.search(rf"(?m)^{re.escape(header)}\s*(\S.*)?$", text)
        if m is None or not (m.group(1) or "").strip():
            errors.append(f"missing or empty header line: {header}")
    secrets = find_secrets(text)
    if secrets:
        errors.append(
            f"{len(secrets)} possible secret(s) detected; replace with safe "
            "paths or references (never include credentials)"
        )
    return errors


def _atomic_write(path: Path, text: str) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-handover-")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def write_candidate(directory: Path, rotation_id: str, text: str) -> Path:
    """Atomically write the candidate for this rotation id."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{CANDIDATE_PREFIX}{rotation_id}.md"
    _atomic_write(path, text)
    return path


def backup_existing(handover_path: Path, keep: int) -> list:
    """Move an existing handover to a timestamped backup; prune to ``keep``."""
    handover_path = Path(handover_path)
    directory = handover_path.parent
    kept = []
    if handover_path.exists():
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        target = directory / f"{BACKUP_PREFIX}{stamp}.md"
        os.replace(handover_path, target)
    backups = sorted(directory.glob(f"{BACKUP_PREFIX}*.md"))
    for stale in backups[:-keep] if keep > 0 else backups:
        try:
            stale.unlink()
        except OSError:
            pass
    return sorted(directory.glob(f"{BACKUP_PREFIX}*.md"))


def promote_candidate(directory: Path, rotation_id: str, cfg: dict) -> Path:
    """Validate the candidate, back up the current handover, promote atomically.

    Raises HandoverError (candidate kept, current handover untouched) when the
    candidate is missing, belongs to another rotation id, or fails validation.
    """
    directory = Path(directory)
    candidate = directory / f"{CANDIDATE_PREFIX}{rotation_id}.md"
    if not candidate.exists():
        raise HandoverError(f"candidate not found: {candidate.name}")
    text = candidate.read_text()
    errors = validate_handover(text, cfg)
    m = _ROTATION_ID_RE.search(text)
    if m is None or m.group(1) != rotation_id:
        errors.append(
            f"candidate Rotation ID {m.group(1) if m else '(missing)'} does not "
            f"match the requested {rotation_id}"
        )
    if errors:
        raise HandoverError("invalid handover candidate: " + "; ".join(errors))
    handover_path = directory / HANDOVER_FILENAME
    if handover_path.exists():
        backup_existing(handover_path, keep=cfg["keep_handover_backups"])
    os.replace(candidate, handover_path)
    return handover_path


def latest_handover(directory: Path) -> Path | None:
    path = Path(directory) / HANDOVER_FILENAME
    return path if path.exists() else None
