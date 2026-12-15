"""Local account-scoped Canvas Inbox activity summary; never stores message text."""
from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from syllva.state.v2.ownership import Actor, Owner
from syllva.state.v2.writer import StateWriter

_TABLE = "canvas_inbox_baselines"
_ACTOR = Actor.CANVAS_COLLECTOR


def _pack(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"))


def _read(value: str | None) -> Any:
    return json.loads(value) if value is not None else None


class InboxState:
    def __init__(self, writer: StateWriter) -> None:
        self._writer = writer

    def _current(self, profile: Mapping[str, Any]) -> bool:
        return self._writer.query_one(
            "SELECT 1 FROM canvas_profile WHERE id = 1 AND token_state = 'SET' "
            "AND profile_id = ? AND generation = ? AND origin = ? AND user_id = ?",
            (profile["profile_id"], profile["profile_generation"], profile["origin"], profile["user_id"]),
        ) is not None

    @staticmethod
    def _where(profile: Mapping[str, Any]) -> dict[str, Any]:
        return {"profile_id": profile["profile_id"], "generation": profile["profile_generation"]}

    def starting(self, profile: Mapping[str, Any], *, only_if_incomplete: bool = False) -> bool:
        with self._writer.transaction():
            if not self._current(profile):
                return False
            where = self._where(profile)
            row = self._writer.query_one(
                "SELECT state FROM canvas_inbox_baselines WHERE profile_id = ? AND generation = ?",
                tuple(where.values()),
            )
            if only_if_incomplete and (row is None or row["state"] != "INCOMPLETE"):
                return False
            if row is None:
                self._writer.insert(Owner.SYSTEM, _ACTOR, _TABLE, {**where, "state": "CHECKING"})
            else:
                self._writer.update(Owner.SYSTEM, _ACTOR, _TABLE, {"profile_id": where["profile_id"]},
                                    {"state": "CHECKING"})
        return True

    def incomplete(self, profile: Mapping[str, Any]) -> None:
        with self._writer.transaction():
            if not self._current(profile):
                return
            if self._writer.query_one(
                    "SELECT 1 FROM canvas_inbox_baselines WHERE profile_id = ? AND generation = ? AND state = 'CHECKING'",
                    tuple(self._where(profile).values())) is not None:
                self._writer.update(Owner.SYSTEM, _ACTOR, _TABLE, {"profile_id": profile["profile_id"]},
                                    {"state": "INCOMPLETE"})

    def complete(self, profile: Mapping[str, Any], snapshot: dict[str, tuple[int, str | None]], through: str) -> None:
        with self._writer.transaction():
            if not self._current(profile):
                return
            where = self._where(profile)
            row = self._writer.query_one(
                "SELECT * FROM canvas_inbox_baselines WHERE profile_id = ? AND generation = ? AND state = 'CHECKING'",
                tuple(where.values()))
            if row is None:
                return
            prev = _read(row["last_complete_json"])
            old = _read(row["snapshot_json"])
            # A later timestamp or a higher message count is an observed change; read
            # state, disappearance, count decreases and timestamp regressions are not.
            # A newly visible row can also be an unarchived or newly visible conversation.
            changed = 0 if old is None else sum(
                key not in old or count > old[key][0] or (
                    stamp is not None and (old[key][1] is None or datetime.fromisoformat(stamp) > datetime.fromisoformat(old[key][1])))
                for key, (count, stamp) in snapshot.items()
            )
            summary = {"since": prev["through"] if prev else None, "through": through, "changed_threads": changed}
            prior = None
            if not changed:
                prior = _pack(prev) if prev and prev["changed_threads"] else row["previous_changes_json"]
            self._writer.update(Owner.SYSTEM, _ACTOR, _TABLE, {"profile_id": where["profile_id"]}, {
                "state": "COMPLETE", "snapshot_json": _pack(snapshot), "last_complete_json": _pack(summary),
                "previous_changes_json": prior,
            })

    def recover(self) -> int:
        recovered = 0
        with self._writer.transaction():
            for row in self._writer.query("SELECT profile_id FROM canvas_inbox_baselines WHERE state = 'CHECKING'"):
                self._writer.update(Owner.SYSTEM, _ACTOR, _TABLE, dict(row), {"state": "INCOMPLETE"})
                recovered += 1
        return recovered

    def status(self) -> dict[str, Any] | None:
        row = self._writer.query_one(
            "SELECT b.state, b.last_complete_json, b.previous_changes_json FROM canvas_profile p "
            "LEFT JOIN canvas_inbox_baselines b ON b.profile_id = p.profile_id AND b.generation = p.generation "
            "WHERE p.id = 1 AND p.token_state = 'SET'")
        if row is None:
            return None
        return {"state": row["state"] or "NOT_CHECKED", "last_complete": _read(row["last_complete_json"]),
                "previous_changes": _read(row["previous_changes_json"])}
