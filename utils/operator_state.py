"""
Operator state shared with the OpenClaw skills on the same host.

Two small files written by other tools are read here (never written):

* STOP FLAG  ``$ROOT/skills/enforce-safety/state/kill/GLOBAL.flag`` - JSON
  ``{"ts": "<ISO-8601 UTC>", "reason": "<text>"}``. Its existence alone means "stop": the bot
  must not start new chat, image or video generations while it is there.
  Override the path with ``OPENCLAW_STOP_FLAG``.
* BUDGET FILE  ``$ROOT/skills/model-router/.budget_info`` - one line
  ``spent:limit:percent:use_or`` written by the model-router skill.
  Override the path with ``OPENCLAW_BUDGET_FILE``.

``ROOT`` is ``$OPENCLAW_ROOT_HOME`` or ``~/.openclaw``.

Both readers are cached for a few seconds so they are cheap to call on every message.
"""

import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

PAUSED_MESSAGE = "⏸️ Paused by operator. I'm not starting new generations right now."

CACHE_SECONDS = 5.0

_stop_cache: Dict[str, Any] = {"at": 0.0, "path": None, "state": None}
_budget_cache: Dict[str, Any] = {"at": 0.0, "path": None, "budget": None}


class OperatorPaused(Exception):
    """Raised where the stop flag has to prevent a generation call."""

    def __init__(self):
        super().__init__(PAUSED_MESSAGE)


@dataclass(frozen=True)
class StopState:
    """The stop flag as found on disk. ``ts`` and ``reason`` are empty if unreadable."""
    path: str
    ts: str = ""
    reason: str = ""


@dataclass(frozen=True)
class BudgetInfo:
    """Spend figures from the shared budget file (USD)."""
    spent: float
    limit: float
    percent: int
    from_openrouter: bool


def openclaw_root() -> Path:
    """Return ROOT: ``$OPENCLAW_ROOT_HOME`` or ``~/.openclaw``."""
    return Path(os.environ.get("OPENCLAW_ROOT_HOME") or Path.home() / ".openclaw")


def stop_flag_path() -> Path:
    """Return the stop flag path (``OPENCLAW_STOP_FLAG`` overrides the default)."""
    override = os.environ.get("OPENCLAW_STOP_FLAG")
    if override:
        return Path(override)
    return openclaw_root() / "skills" / "enforce-safety" / "state" / "kill" / "GLOBAL.flag"


def budget_file_path() -> Path:
    """Return the budget file path (``OPENCLAW_BUDGET_FILE`` overrides the default)."""
    override = os.environ.get("OPENCLAW_BUDGET_FILE")
    if override:
        return Path(override)
    return openclaw_root() / "skills" / "model-router" / ".budget_info"


def clear_cache() -> None:
    """Forget cached results (used by tests)."""
    _stop_cache.update(at=0.0, path=None, state=None)
    _budget_cache.update(at=0.0, path=None, budget=None)


def _read_stop_state(path: Path) -> Optional[StopState]:
    """Look at the flag on disk.

    A missing file or directory means "not stopped". If the flag exists it means "stop",
    whatever it contains. Only an error while looking for the flag fails open.
    """
    try:
        os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as e:
        logger.warning(f"Could not check stop flag {path}: {e} (treating as not stopped)")
        return None

    ts = reason = ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            ts = str(data.get("ts") or "")
            reason = str(data.get("reason") or "")
    except (OSError, ValueError):
        pass  # Existence alone means stop; the details are optional.
    return StopState(path=str(path), ts=ts, reason=reason)


def stop_state() -> Optional[StopState]:
    """Return the stop flag details while the flag exists, else None. Cached briefly."""
    path = stop_flag_path()
    now = time.monotonic()
    if _stop_cache["path"] == path and now - _stop_cache["at"] < CACHE_SECONDS:
        return _stop_cache["state"]
    state = _read_stop_state(path)
    _stop_cache.update(at=now, path=path, state=state)
    return state


def is_paused() -> bool:
    """True while the operator stop flag exists."""
    return stop_state() is not None


def ensure_not_paused() -> None:
    """Raise OperatorPaused while the operator stop flag exists."""
    if is_paused():
        logger.warning("Operator stop flag is set - refusing to start a new generation")
        raise OperatorPaused()


def _read_budget(path: Path) -> Optional[BudgetInfo]:
    """Parse ``spent:limit:percent:use_or``. None if the file is absent or unparsable."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        parts = line.strip().split(":")
        if len(parts) < 4:
            continue
        try:
            spent = float(parts[0])
            limit = float(parts[1])
            percent = int(float(parts[2])) if parts[2] else 0
        except ValueError:
            return None
        if not (spent >= 0 and limit > 0):  # also rejects NaN
            return None
        return BudgetInfo(
            spent=spent, limit=limit, percent=percent, from_openrouter=parts[3] == "true"
        )
    return None


def read_budget() -> Optional[BudgetInfo]:
    """Return the shared budget figures, or None if there are none. Cached briefly."""
    path = budget_file_path()
    now = time.monotonic()
    if _budget_cache["path"] == path and now - _budget_cache["at"] < CACHE_SECONDS:
        return _budget_cache["budget"]
    budget = _read_budget(path)
    _budget_cache.update(at=now, path=path, budget=budget)
    return budget
