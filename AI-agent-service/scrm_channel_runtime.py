"""Runtime boundary for manually confirmed cross-channel continuation."""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import threading

from scrm_channel_continuity import ContinuityStore

_local = threading.local()


def configured_store() -> ContinuityStore | None:
    """Only managed processes receive the trusted shared store location."""
    path = os.environ.get("SCRM_CONTINUITY_DB", "")
    if not path or not os.environ.get("SCRM_BINDING_ID"):
        return None
    return ContinuityStore(Path(path), initialize=False)


@contextmanager
def sending(conversation_id: str):
    """Serialize channel switches against actual sends, including nested calls."""
    binding = os.environ.get("SCRM_BINDING_ID", "")
    if not binding or not os.environ.get("SCRM_CONTINUITY_DB"):
        yield
        return
    key = (binding, str(conversation_id))
    active = getattr(_local, "active", None)
    if active == key:
        yield
        return
    if active is not None:
        raise RuntimeError("接续发送期间不能切换到另一会话")
    store = configured_store()
    with store.send_guard(*key):
        _local.active = key
        try:
            yield
        finally:
            _local.active = None


def history(conversation_id: str, *, limit: int = 50, offset: int = 0) -> dict:
    """Read only the explicitly confirmed counterpart's history."""
    store = configured_store()
    if store is None:
        return {"items": [], "total": 0}
    return store.history(os.environ["SCRM_BINDING_ID"], conversation_id, limit=limit, offset=offset)
