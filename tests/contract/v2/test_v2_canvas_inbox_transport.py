import json
from collections.abc import Mapping

import pytest

from syllva.canvas import inbox
from syllva.canvas.http import CanvasCheckError, CanvasResponse, open_canvas_connection

pytestmark = pytest.mark.contract
ORIGIN = "https://canvas.invalid"
PATH = "/api/v1/conversations?per_page=50"
TOKEN = "synthetic-token"
PRIVATE = "synthetic PRIVATE subject, preview or participant"


def row(ident=1, when="2026-09-01T09:00:00+09:00"):
    return {"id": ident, "message_count": 3, "last_message_at": when,
            "subject": PRIVATE, "last_message": PRIVATE, "participants": [{"name": PRIVATE}]}


def page(rows, link=None, status=200):
    return CanvasResponse(status, {"Link": link} if link is not None else {}, json.dumps(rows).encode())


def fake(*responses):
    calls = []

    def fetch(url, deadline):
        calls.append((url, deadline))
        return responses[len(calls) - 1]

    return fetch, calls


def test_collects_full_listing_without_exposing_private_provider_fields():
    fetch, calls = fake(
        page([row()], f'<{ORIGIN}{PATH}&page=2>; rel="next", <{ORIGIN}{PATH}>; rel="current"'),
        page([row("2", None), row(3, "1900-01-01T00:00:00.100Z")]),
    )
    got = inbox.read_inbox(fetch, origin=ORIGIN)
    assert got == {"1": (3, "2026-09-01T00:00:00Z"), "2": (3, None), "3": (3, "1900-01-01T00:00:00.100000Z")}
    assert [url for url, _ in calls] == [ORIGIN + PATH, ORIGIN + PATH + "&page=2"]
    assert calls[0][1] == calls[1][1]
    assert PRIVATE not in repr(got)


@pytest.mark.parametrize("link", [
    "", "broken", '<https://other.invalid/api/v1/conversations?per_page=50&page=2>; rel="next"',
    '</api/v1/conversations/2?per_page=50&page=2>; rel="next"',
    '<?per_page=50&page=opaque>; rel="next"', '<?per_page=50&page=02>; rel="next"',
    '<?per_page=50&page=1>; rel="next"', '<?per_page=50&page=3>; rel="next"',
    '<?per_page=50&page=2&page=2>; rel="next"', '<?per_page=50&page=2&scope=unread>; rel="next"',
    '<?per_page=50&page=2&as_user_id=5>; rel="next"', '<?per_page=50&page=2>; rel="last"',
    '<?per_page=50&page=2>; rel="next", <?per_page=50&page=2>; rel="next"',
])
def test_bad_continuation_never_reaches_transport_or_returns_partial_rows(link):
    fetch, calls = fake(page([row()], link))
    with pytest.raises(CanvasCheckError):
        inbox.read_inbox(fetch, origin=ORIGIN)
    assert len(calls) == 1


@pytest.mark.parametrize("bad", [
    row(True), row(0), row("01"), row(-1), row(1, "2026-09-01"), row(1, "2026-09-01T00:00:00+03:60"),
    row(1, "0001-01-01T00:00:00+09:00"), row(1, PRIVATE), {**row(), "message_count": True},
    {**row(), "message_count": -1}, {**row(), "workflow_state": "archived"}, {"id": 1, "message_count": 3}, "wrong-shape",
])
def test_secret_free_errors_for_bad_row_fields(bad):
    fetch, _ = fake(page([bad]))
    with pytest.raises(CanvasCheckError, match="^PROVIDER_UNAVAILABLE$") as info:
        inbox.read_inbox(fetch, origin=ORIGIN)
    assert PRIVATE not in repr(info.value)


def test_duplicate_ids_within_or_across_pages_and_duplicate_json_keys_fail():
    for responses in [
        (page([row(1), row("1")]),),
        (page([row(1)], '<?per_page=50&page=2>; rel="next"'), page([row("1")])),
        (CanvasResponse(200, {}, b'[{"id":2,"id":3,"message_count":1,"last_message_at":null}]'),),
    ]:
        fetch, _ = fake(*responses)
        with pytest.raises(CanvasCheckError, match="^PROVIDER_UNAVAILABLE$"):
            inbox.read_inbox(fetch, origin=ORIGIN)


def test_unproven_full_page_and_page_cap_fail_closed():
    first = page([row(i) for i in range(1, 51)])
    fetch, calls = fake(first, page([]))
    assert len(inbox.read_inbox(fetch, origin=ORIGIN)) == 50
    assert len(calls) == 2
    fetch, calls = fake(first, page([row(51)]))
    with pytest.raises(CanvasCheckError):
        inbox.read_inbox(fetch, origin=ORIGIN)
    assert len(calls) == 2

    def lots(url, deadline):
        calls.append(url)
        ident = len(calls)
        return page([row(ident)], f'<?per_page=50&page={ident + 1}>; rel="next"')

    calls = []
    with pytest.raises(CanvasCheckError):
        inbox.read_inbox(lots, origin=ORIGIN)
    assert len(calls) == inbox.INBOX_MAX_PAGES


def test_late_final_response_fails_and_redirects_never_follow():
    fetch, calls = fake(page([]))
    ticks = iter([0.0, 0.0, 45.0])
    with pytest.raises(CanvasCheckError, match="^TIMEOUT$"):
        inbox.read_inbox(fetch, origin=ORIGIN, monotonic=lambda: next(ticks))
    assert len(calls) == 1
    fetch, calls = fake(CanvasResponse(302, {"Location": "https://other.invalid"}, b""))
    with pytest.raises(CanvasCheckError, match="^PROVIDER_UNAVAILABLE$"):
        inbox.read_inbox(fetch, origin=ORIGIN)
    assert len(calls) == 1


def test_live_context_uses_existing_pin_and_never_crosses_endpoint_or_redirect(monkeypatch):
    requests = []
    resolutions = []
    closed = []

    class Transport:
        def request(self, method: str, target: str, headers: Mapping[str, str], timeout: float):
            requests.append((method, target, headers))
            return CanvasResponse(302, {"Location": "https://other.invalid"}, b"")

        def close(self):
            closed.append(True)

    def open_inbox(origin):
        def resolve(host, port):
            resolutions.append((host, port))
            return ["8.8.8.8"]

        def connect(host, port, address, timeout):
            assert (host, port, address) == ("canvas.invalid", 443, "8.8.8.8")
            return Transport()

        return open_canvas_connection(origin, resolver=resolve, connector=connect)

    monkeypatch.setattr(inbox, "open_canvas_connection", open_inbox)
    with inbox.live_inbox_fetch(ORIGIN, TOKEN) as fetch:
        for path in ("/api/v1/conversations/1?per_page=50", PATH + "&scope=sent",
                     PATH + "&scope=archived", PATH + "&include_all_conversation_ids=true", "https://other.invalid" + PATH):
            with pytest.raises(CanvasCheckError):
                fetch(path, float("inf"))
        assert requests == []
        with pytest.raises(CanvasCheckError, match="^PROVIDER_UNAVAILABLE$"):
            inbox.read_inbox(fetch, origin=ORIGIN)
    assert resolutions == [("canvas.invalid", 443)]
    assert closed == [True]
    assert requests == [("GET", PATH, {"Authorization": "Bearer " + TOKEN, "Accept": "application/json"})]


def test_upstream_page_first_link_order_and_explicit_last_prove_full_terminal_page():
    def link(n, rel):
        return f'<{ORIGIN}/api/v1/conversations?page={n}&per_page=50>; rel="{rel}"'

    fetch, calls = fake(
        page([row(100)], ",".join([link(1, "current"), link(2, "next"), link(1, "first"), link(2, "last")])),
        page([row(i) for i in range(1, 51)], ",".join([link(2, "current"), link(1, "prev"), link(1, "first"), link(2, "last")])),
    )
    assert len(inbox.read_inbox(fetch, origin=ORIGIN)) == 51
    assert len(calls) == 2
