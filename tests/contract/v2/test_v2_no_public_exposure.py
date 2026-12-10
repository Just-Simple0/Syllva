"""C-13: exercise the actual v2 Core socket; do not import a retired launcher."""

from __future__ import annotations

import pytest

from syllva.core.stdio import LOOPBACK_HOST, bind_loopback

pytestmark = pytest.mark.contract


def test_core_socket_is_ipv4_loopback_on_an_assigned_port() -> None:
    assert LOOPBACK_HOST == "127.0.0.1"
    with bind_loopback() as sock:
        host, port = sock.getsockname()[:2]
        assert host == "127.0.0.1" and port > 0


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "localhost", "192.0.2.1"])
def test_core_refuses_any_other_bind_host(host: str) -> None:
    with pytest.raises(ValueError, match=r"127\.0\.0\.1"):
        bind_loopback(host)
