"""Put one caller's changes onto what is stored now (SEC-82).

Every command reads the whole Finest store, works for a while and saves it. Two
at once, and the second wrote the first one's rows back as they had been: a
pause, a removed phone or a narrower permission was undone by an unrelated
save. A save now carries what it started from (``LoadedConfig.base``), and only
the difference goes onto the stored copy.
"""

from __future__ import annotations

import copy
from typing import Any

#: What names a row in a list of objects, first match wins.
_ROW_ID_KEYS = ("credential_id", "token_hash", "id", "slug", "entity_id")

_MISSING = object()


class LoadedConfig(dict):
    """The merged store as a caller got it, and a copy from before they changed it."""

    def __init__(self, data: dict | None = None) -> None:
        super().__init__(data or {})
        self.base: dict = copy.deepcopy(dict(self))

    def rebase(self) -> None:
        """What is here now has been saved."""
        self.base = copy.deepcopy(dict(self))


def merge_changes(base: Any, mine: Any, current: Any) -> Any:
    """``current`` with the changes ``mine`` made to ``base``.

    Where both changed the same value, ``mine`` wins, as the later save always
    did. A key one of them removed stays removed unless the other set it anew.
    """
    if mine == base:
        return current
    if current == base or current == mine:
        return mine
    if isinstance(mine, dict) and isinstance(current, dict):
        return _merge_dicts(base if isinstance(base, dict) else {}, mine, current)
    if isinstance(mine, list) and isinstance(current, list) and isinstance(base, list):
        return _merge_lists(base, mine, current)
    return mine


def _merge_dicts(base: dict, mine: dict, current: dict) -> dict:
    out = dict(current)
    for key in {**base, **mine}:
        was, now = base.get(key, _MISSING), mine.get(key, _MISSING)
        if now is _MISSING:
            out.pop(key, None)
        elif was is _MISSING and key not in current:
            out[key] = now
        elif key not in current:
            if now != was:
                out[key] = now
        elif was is _MISSING and not now and current[key]:
            # An empty value filled in where there was none is a default, not a
            # choice: a pause set meanwhile stays.
            continue
        else:
            out[key] = merge_changes(None if was is _MISSING else was, now, current[key])
    return out


def _row_ids(rows: list) -> list | None:
    """Each item's identity, or None when this list has none to go by."""
    ids = []
    for row in rows:
        if isinstance(row, str):
            ids.append(row)
            continue
        key = next((k for k in _ROW_ID_KEYS if isinstance(row, dict) and row.get(k)), None)
        if key is None:
            return None
        ids.append((key, str(row[key])))
    return ids if len(set(ids)) == len(ids) else None


def _merge_lists(base: list, mine: list, current: list) -> list:
    ids = [_row_ids(rows) for rows in (base, mine, current)]
    if any(i is None for i in ids):
        return mine
    was, now, stored = (dict(zip(i, rows)) for i, rows in zip(ids, (base, mine, current)))
    out = {}
    # My order, with what somebody else added at the end.
    for key, row in now.items():
        if key in stored:
            out[key] = merge_changes(was.get(key), row, stored[key])
        elif key not in was:
            out[key] = row
        # else: somebody else removed it, and it stays removed.
    for key, row in stored.items():
        if key not in now and key not in was:
            out[key] = row
    return list(out.values())
