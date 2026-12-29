"""Progress reporting shared by the sidecar handlers.

The protocol is JSON Lines; a progress message is a line that carries
``"event": "progress"`` instead of a request ``id``. The Electron host routes
those lines to the renderer so long imports are observable and cancellable.
"""

from __future__ import annotations

from typing import Any, Callable

Emitter = Callable[[dict[str, Any]], None]

_emitter: Emitter | None = None


def set_emitter(emitter: Emitter | None) -> None:
    global _emitter
    _emitter = emitter


def emit(stage: str, message: str, current: int | None = None, total: int | None = None) -> None:
    if _emitter is None:
        return
    payload: dict[str, Any] = {"stage": stage, "message": message}
    if current is not None:
        payload["current"] = current
    if total is not None:
        payload["total"] = total
    try:
        _emitter(payload)
    except Exception:  # A broken pipe must never abort the actual work.
        pass
