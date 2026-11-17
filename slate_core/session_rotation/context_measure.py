"""Live context-occupancy measurement from a session transcript.

Occupied context = the LAST main-chain assistant row's
``input_tokens + cache_creation_input_tokens + cache_read_input_tokens +
output_tokens`` — the input side of the most recent request is the live
context, plus that request's own output. This is NOT cumulative billed usage:
earlier rows' tokens are never summed.

The result is an ESTIMATE (labelled ``is_estimate=True``): a turn's later
tool-calling requests drift slightly above the last recorded row, and a new
user message adds a little more. Reads are tail-bounded (``tail_bytes``) so a
multi-gigabyte transcript is never slurped.
"""
import json
from dataclasses import dataclass
from pathlib import Path

DEFAULT_TAIL_BYTES = 2_000_000


@dataclass
class UsageSample:
    occupied_tokens: int
    timestamp: str | None
    model: str | None
    source: str
    is_estimate: bool = True


def _row_usage_total(row: dict) -> int | None:
    if row.get("type") != "assistant":
        return None
    if row.get("isSidechain"):
        return None
    message = row.get("message")
    if not isinstance(message, dict):
        return None
    usage = message.get("usage")
    if not isinstance(usage, dict):
        return None
    total = 0
    for key in (
        "input_tokens",
        "cache_creation_input_tokens",
        "cache_read_input_tokens",
        "output_tokens",
    ):
        value = usage.get(key)
        total += value if isinstance(value, int) and not isinstance(value, bool) else 0
    return total


def read_context_usage(transcript_path: Path, tail_bytes: int = DEFAULT_TAIL_BYTES) -> UsageSample | None:
    """Return the last main-chain usage sample, or None when unavailable."""
    path = Path(transcript_path)
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            fh.seek(max(0, size - tail_bytes))
            data = fh.read(tail_bytes)
    except (OSError, ValueError):
        return None
    best = None
    for line in data.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        total = _row_usage_total(row)
        if total is None or total <= 0:
            continue
        message = row.get("message") or {}
        best = UsageSample(
            occupied_tokens=total,
            timestamp=row.get("timestamp"),
            model=row.get("requestedModel") or message.get("model"),
            source=f"transcript:{path.name}:last-mainchain-assistant",
        )
    return best


def classify(occupied: int | None, cfg: dict) -> str:
    """Classify occupancy against the configured thresholds."""
    if occupied is None:
        return "unknown"
    if occupied >= cfg["trigger_tokens"]:
        return "trigger"
    if occupied >= cfg["warning_tokens"]:
        return "warning"
    return "ok"
