"""Bounded metadata-only listing of the current Canvas user's non-archived Inbox."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urljoin

from syllva.canvas.collect import Fetch, Incomplete, _link_values
from syllva.canvas.http import (
    INBOX_MAX_PAGES,
    INBOX_PATH,
    INBOX_PER_PAGE,
    MAX_RESPONSE_BYTES,
    CanvasCheckError,
    CanvasOrigin,
    inbox_target,
    open_canvas_connection,
    validate_canvas_origin,
)

_INBOX_SECONDS = 45.0
_ID = re.compile(r"[1-9][0-9]{0,63}")
_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)
_STATUS_CODES = {401: "INVALID_CREDENTIAL", 403: "PERMISSION_MISSING",
                 404: "NOT_FOUND", 429: "RATE_LIMITED"}


@contextmanager
def live_inbox_fetch(origin: str, token: str) -> Iterator[Fetch]:
    with open_canvas_connection(origin) as connection:
        yield lambda url, deadline: connection.inbox(url, token, deadline=deadline)


def _object(fields: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(fields)
    if len(result) != len(fields):
        raise ValueError
    return result


def _timestamp(raw: object) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, str) and _TIMESTAMP.fullmatch(raw):
        try:
            return datetime.fromisoformat(raw).astimezone(UTC).isoformat().replace("+00:00", "Z")
        except (ValueError, OverflowError):
            pass
    raise CanvasCheckError("PROVIDER_UNAVAILABLE")


def _row(row: object) -> tuple[str, tuple[int, str | None]]:
    if not isinstance(row, dict) or not {"id", "message_count", "last_message_at"} <= row.keys():
        raise CanvasCheckError("PROVIDER_UNAVAILABLE")
    workflow = row.get("workflow_state")
    if isinstance(workflow, str) and workflow.casefold() == "archived":
        raise CanvasCheckError("PROVIDER_UNAVAILABLE")
    raw_id, count = row["id"], row["message_count"]
    if ((type(raw_id) is not int and not isinstance(raw_id, str)) or not _ID.fullmatch(str(raw_id))
            or type(count) is not int or not 0 <= count <= 2**63 - 1):
        raise CanvasCheckError("PROVIDER_UNAVAILABLE")
    return str(raw_id), (count, _timestamp(row["last_message_at"]))


def _links(fields: list[str], *, current: str, target: CanvasOrigin, page: int,
           probing: bool) -> tuple[bool, bool]:
    # Canvas emits RFC 8288 Link fields. Accept only known relations and the same
    # index/scope on every link; opaque cursors have no admitted representation.
    seen: dict[str, int] = {}
    header = ", ".join(fields)
    if len(header) > 8192 or any(not field.strip() for field in fields):
        raise CanvasCheckError("PROVIDER_UNAVAILABLE")
    for raw, params in _link_values(header):
        relation = params.get("rel", "").lower()
        if (set(params) != {"rel"} or relation not in {"current", "first", "last", "next", "prev", "previous"}
                or relation in seen):
            raise CanvasCheckError("PROVIDER_UNAVAILABLE")
        _, number = inbox_target(target, urljoin(current, raw))
        seen[relation] = number
    expected = {"current": page, "first": 1, "next": page + 1, "prev": page - 1, "previous": page - 1}
    last = seen.get("last")
    minimum = page - 1 if probing else page
    if (any(seen.get(rel, value) != value for rel, value in expected.items())
            or ("prev" in seen and "previous" in seen)
            or (last is not None and (last < minimum or (last > page) != ("next" in seen)))):
        raise CanvasCheckError("PROVIDER_UNAVAILABLE")
    return "next" in seen, last == page


def read_inbox(fetch: Fetch, *, origin: str,
               monotonic: Callable[[], float] = time.monotonic) -> dict[str, tuple[int, str | None]]:
    """Return only validated conversation metadata, or fail without a partial snapshot.

    No date-watermark early exit: each page is validated even if all its threads
    are old. A full page missing a Link needs a final empty numeric probe.
    """
    target = validate_canvas_origin(origin)
    deadline = monotonic() + _INBOX_SECONDS
    base = target.origin + INBOX_PATH + f"?per_page={INBOX_PER_PAGE}"
    result: dict[str, tuple[int, str | None]] = {}
    probing = False

    for page in range(1, INBOX_MAX_PAGES + 1):
        if monotonic() >= deadline:
            raise CanvasCheckError("TIMEOUT")
        url = base if page == 1 else f"{base}&page={page}"
        response = fetch(url, deadline)
        if monotonic() >= deadline:
            raise CanvasCheckError("TIMEOUT")
        if response.status != 200:
            raise CanvasCheckError(_STATUS_CODES.get(response.status, "PROVIDER_UNAVAILABLE"))
        if len(response.body) > MAX_RESPONSE_BYTES:
            raise CanvasCheckError("PROVIDER_UNAVAILABLE")
        try:
            rows = json.loads(response.body.decode("utf-8"), object_pairs_hook=_object)
            headers = [value for key, value in response.headers.items() if key.lower() == "link"]
            following, final_page = _links(headers, current=url, target=target, page=page, probing=probing)
        except (ValueError, RecursionError, Incomplete):
            raise CanvasCheckError("PROVIDER_UNAVAILABLE") from None

        if not isinstance(rows, list) or len(rows) > INBOX_PER_PAGE:
            raise CanvasCheckError("PROVIDER_UNAVAILABLE")
        if probing and (rows or following):
            raise CanvasCheckError("PROVIDER_UNAVAILABLE")
        for row in rows:
            key, metadata = _row(row)
            if key in result:
                raise CanvasCheckError("PROVIDER_UNAVAILABLE")
            result[key] = metadata
        if monotonic() >= deadline:
            raise CanvasCheckError("TIMEOUT")
        if not following:
            if final_page or len(rows) < INBOX_PER_PAGE:
                return result
            probing = True
    raise CanvasCheckError("PROVIDER_UNAVAILABLE")
