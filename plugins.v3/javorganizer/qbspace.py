"""Read the free space reported by each qBittorrent WebUI."""
from __future__ import annotations

from collections.abc import Mapping


GIB = 1024 ** 3


def _field(data, name: str):
    return data.get(name) if isinstance(data, Mapping) else getattr(data, name, None)


def reported_free_bytes(qb) -> int | None:
    client = getattr(qb, "qbc", None)
    if client is None:
        return None
    try:
        # Use the same server state as the qB WebUI status bar.
        state = _field(client.sync_maindata(rid=0), "server_state")
        value = _field(state, "free_space_on_disk")
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            return None
        free = int(value)
        return free if free >= 0 else None
    except Exception:
        return None
