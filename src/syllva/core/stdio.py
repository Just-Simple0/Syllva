"""``syllva core --stdio``: the Core side of the Shell protocol (implementation spec §2).

Sequence (§2.2): nothing listens until a valid ``hello``; then lock + migrate the
library, bind the UI server on ``127.0.0.1:0``, mint the first bootstrap token
(window ``main``) and answer ``ready``. Afterwards the loop serves ``ping``,
``session.bootstrap`` and ``shutdown``; stdin EOF or 30 s without ``ping`` ends
the process (§2.4). Exit codes follow §2.5.

Channel integrity (R2 plan rev 2, item 8): at start the real stdout fd is
duplicated for the protocol writer and fd 1 is pointed at stderr, so no library
``print`` or warning can corrupt the JSON Lines stream. Protocol lines are never
logged — only their type and size (§13.1). ``shell_secret`` stays in a
``Secret`` in this process' memory (§2.2, C-20).
"""

from __future__ import annotations

import base64
import json
import os
import queue
import re
import socket
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, BinaryIO

from syllva import __version__
from syllva.core.backup_job import REQUESTS as NATIVE_LIBRARY_REQUESTS
from syllva.core.backup_job import NativeBackup
from syllva.core.logging import configure, log_event
from syllva.core.recovered_handoff import REQUESTS as HANDOFF_REQUESTS
from syllva.core.recovered_handoff import Admission, ViewerHandoff
from syllva.core.secret import Secret
from syllva.library.dblock import DatabaseLocked
from syllva.library.paths import layout
from syllva.state.v2.database import Database, open_database

PROTOCOL_VERSION = 1
MAX_LINE = 64 * 1024
PING_TIMEOUT_S = 30.0
PLATFORMS = ("darwin", "win32", "linux")
LOOPBACK_HOST = "127.0.0.1"
WINDOW_LABEL = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")

EXIT_OK, EXIT_PROTOCOL, EXIT_DB_LOCKED, EXIT_MIGRATION, EXIT_SHELL_GONE = 0, 2, 3, 4, 5
_HANDOFF = -1  # internal sentinel, never a process exit status

# Origins the relayed webview presents (design rev 5, errata E25/E29): Tauri 2 serves a custom
# scheme as ``<scheme>://localhost`` on macOS/Linux and ``http://<scheme>.localhost`` on Windows.
APP_ORIGINS: dict[str, tuple[str, ...]] = {
    "darwin": ("syllva://localhost",),
    "linux": ("syllva://localhost",),
    "win32": ("http://syllva.localhost",),
}


class ProtocolViolation(Exception):
    pass


class ShellGone(Exception):
    """The Shell's end of the protocol pipe is closed."""


def bind_loopback(host: str = LOOPBACK_HOST) -> socket.socket:
    """C-13: the UI server binds exactly 127.0.0.1 on an OS-assigned port."""

    if host != LOOPBACK_HOST:
        raise ValueError("the UI server binds 127.0.0.1 only")
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind((LOOPBACK_HOST, 0))
        sock.listen(64)
    except BaseException:
        sock.close()
        raise
    return sock


def _b64decode(text: str) -> bytes:
    if not isinstance(text, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", text):
        raise ValueError("not base64url")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


@dataclass
class Hello:
    secret: Secret
    shell_version: str
    platform: str


def parse_hello(message: dict[str, Any]) -> Hello:
    if message.get("t") != "hello" or type(message.get("v")) is not int or message.get("v") != PROTOCOL_VERSION:
        raise ProtocolViolation("expected hello v1")
    try:
        secret = Secret(_b64decode(message.get("secret_b64", "")))
    except ValueError as exc:
        raise ProtocolViolation("bad secret") from exc
    version, platform = message.get("shell_version"), message.get("platform")
    if not isinstance(version, str) or not 0 < len(version) <= 64 or platform not in PLATFORMS:
        raise ProtocolViolation("bad hello fields")
    return Hello(secret, version, str(platform))


class Channel:
    """JSON Lines over the inherited stdin and a private duplicate of the original stdout."""

    def __init__(self, stdin: BinaryIO, out_fd: int) -> None:
        self._stdin = stdin
        self._out = out_fd
        self._lock = threading.Lock()
        self.quiet = True  # no logger until the first valid ordinary handshake

    def send(self, message: dict[str, Any]) -> None:
        data = json.dumps({"v": PROTOCOL_VERSION, **message}, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
        with self._lock:
            try:
                remain = memoryview(data)
                while remain:
                    count = os.write(self._out, remain)
                    if not count:
                        raise ShellGone
                    remain = remain[count:]
            except OSError as exc:  # BrokenPipe / EPIPE: the Shell is gone (§2.4)
                raise ShellGone from exc
        if not self.quiet:
            log_event("PROTO_OUT", t=message.get("t"), size=len(data))

    def read(self) -> dict[str, Any] | None:
        line = self._stdin.readline(MAX_LINE + 1)
        if not line:
            return None
        if len(line) > MAX_LINE or not line.endswith(b"\n"):
            raise ProtocolViolation("line too long or unterminated")
        try:
            message = json.loads(line, object_pairs_hook=_unique_fields)
        except (ValueError, UnicodeDecodeError, RecursionError) as exc:
            raise ProtocolViolation("not json") from exc
        if not isinstance(message, dict) or not isinstance(message.get("t"), str):
            raise ProtocolViolation("not a message")
        if not self.quiet:
            log_event("PROTO_IN", t=message["t"], size=len(line))
        return message


def _unique_fields(items: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(items)
    if len(fields) != len(items):
        raise ValueError("duplicate protocol field")
    return fields


@dataclass
class CoreState:
    hello: Hello
    db: Database
    port: int
    stop: threading.Event = field(default_factory=threading.Event)
    handlers: dict[str, Callable[[dict[str, Any]], None]] = field(default_factory=dict)


def _isolate_stdout() -> int:
    """Return a private fd for the protocol and point fd 1 (and sys.stdout) at stderr."""

    protocol_fd = os.dup(1)
    try:
        os.dup2(2, 1)
    except OSError:  # no usable stderr (e.g. a GUI parent on Windows): discard stray writes instead
        null = os.open(os.devnull, os.O_WRONLY)
        os.dup2(null, 1)
        os.close(null)
    if hasattr(os, "set_inheritable"):
        os.set_inheritable(protocol_fd, False)  # never handed to child processes (§2.4)
    if sys.platform == "win32":  # pragma: no cover - binary mode so no CRLF enters the JSONL stream
        import msvcrt

        msvcrt.setmode(protocol_fd, os.O_BINARY)
    sys.stdout = sys.stderr
    return protocol_fd


class _UiServer:
    def __init__(self, app: Any, sock: socket.socket) -> None:
        import uvicorn

        self._server = uvicorn.Server(uvicorn.Config(
            app, lifespan="off", access_log=False, log_config=None, log_level="critical",
            proxy_headers=False, server_header=False, date_header=False,
        ))
        self._sock = sock
        self._thread = threading.Thread(target=self._run, name="ui-server", daemon=True)

    def _run(self) -> None:
        self._server.run(sockets=[self._sock])

    def start(self) -> None:
        self._thread.start()
        deadline = time.monotonic() + 10
        while not self._server.started and time.monotonic() < deadline and self._thread.is_alive():
            time.sleep(0.01)

    def stop(self) -> bool:
        self._server.should_exit = True
        self._thread.join(timeout=5)
        self._sock.close()
        return not self._thread.is_alive()


def run_stdio(stdin: BinaryIO | None = None) -> int:
    out_fd = _isolate_stdout()
    channel = Channel(stdin or sys.stdin.buffer, out_fd)
    try:
        first = channel.read()
        if first is None:
            return EXIT_SHELL_GONE
        if first["t"] == "view.hello":
            from syllva.core.recovered_stdio import run_recovered_stdio

            return run_recovered_stdio(channel, first, timeout=PING_TIMEOUT_S)
        hello = parse_hello(first)
    except ProtocolViolation:
        return EXIT_PROTOCOL

    data = layout()
    try:
        db = open_database(data)
    except DatabaseLocked:
        channel.send({"t": "error", "code": "DB_LOCKED", "message": "another Core holds the library"})
        return EXIT_DB_LOCKED
    except Exception as exc:  # noqa: BLE001 - reported by code, never with content
        channel.send({"t": "error", "code": "MIGRATION_FAILED", "message": type(exc).__name__})
        return EXIT_MIGRATION
    try:
        configure(data.logs_dir)  # log setup/pruning is writing: only the lock owner may do it
    except OSError:
        db.close()
        configure(None)
        channel.send({"t": "error", "code": "LOG_UNAVAILABLE", "message": "the library log is unavailable"})
        return EXIT_MIGRATION
    channel.quiet = False
    log_event("CORE_START", core_version=__version__, platform=hello.platform)

    from syllva.canvas.archive import CanvasArchive
    from syllva.canvas.client import LiveCanvasClient
    from syllva.canvas.credential import CanvasCredentials
    from syllva.canvas.inbox import live_inbox_fetch
    from syllva.canvas.sync import CanvasSync
    from syllva.core.transcription_models import TranscriptionModels
    from syllva.core.worker import IntakeWorker
    from syllva.gate.service import GateService
    from syllva.intake.v2 import IntakeConfig, LocalIntake
    from syllva.library.blobs import BlobStore
    from syllva.study.exam_drafts import ExamDrafts
    from syllva.ui.canvas import CanvasApi
    from syllva.ui.http import create_app
    from syllva.ui.library import LibraryApi
    from syllva.ui.sessions import SessionStore
    from syllva.ui.transcription import TranscriptionApi

    sessions = SessionStore()
    blobs = BlobStore(db.layout.blobs_dir, db.layout.tmp_dir)
    blobs.clean_tmp()  # leftovers of an interrupted upload (spec §3.1: tmp/ is cleaned at start)
    gate = GateService(
        db.writer(), sessions.alive, secret=hello.secret, shell_version=hello.shell_version,
        exam_target=lambda writer, key: ExamDrafts(writer, blobs).confirmation_target(key),
    )
    intake = LocalIntake(db.writer(), blobs)
    worker = IntakeWorker(intake)
    library = LibraryApi(db, blobs, intake, kick=worker.kick, upload_limit=IntakeConfig().max_bytes)
    models = TranscriptionModels(data.root, env_model=os.environ.get("SYLLVA_STT_MODEL_DIR"))
    transcription = TranscriptionApi(library, sessions.alive, None, models=models)
    canvas_client = LiveCanvasClient()
    credentials = CanvasCredentials(db.writer(), verify=canvas_client.verify)
    credentials.recover()  # an interrupted token write/forget (R3 plan §6.1); keychain errors only defer it
    archive = CanvasArchive(db.writer(), intake, kick=worker.kick)
    canvas_sync = CanvasSync(db.writer(), credentials, verify=canvas_client.verify, archive=archive, open_inbox=live_inbox_fetch)
    canvas_sync.recover()  # runs interrupted by the last Core stop (R3 plan §6.3)
    sock = bind_loopback()
    port = int(sock.getsockname()[1])
    from syllva.ui.relay import RelayVerifier

    native = sys.platform == hello.platform == "darwin"
    admission = Admission() if native else None
    app = create_app(sessions, port=port, allowed_origins=APP_ORIGINS[hello.platform], gate=gate, library=library,
                     relay=RelayVerifier(hello.secret), canvas=CanvasApi(credentials, canvas_client, canvas_sync),
                     transcription=transcription, local_admission=admission.wrap if admission else None)
    backups = NativeBackup(db) if native else None
    handoff = None
    if admission is not None and backups is not None:
        durable = backups
        handoff = ViewerHandoff(data.root, admission, busy=lambda: (
            durable.running or canvas_sync.running or transcription.blocks_handoff() or models.blocks_handoff()
        ), park_worker=worker.park_if_idle, normal_lock=db.lock.identity)
    server = _UiServer(app, sock)
    server.start()
    worker.start()
    if credentials.status().get("connected") and canvas_sync.due_for_auto():
        canvas_sync.start(automatic=True)  # catch up established baselines once per app start
    channel.send({"t": "ready", "port": port, "bootstrap": sessions.issue_bootstrap("main"), "core_version": __version__})
    log_event("CORE_READY", port=port)
    try:
        code = _loop(channel, sessions, gate, backups, handoff=handoff)
    finally:
        if backups is not None:
            backups.close()
        worker.stop()
        server_stopped = server.stop()
        if models.setup is not None:
            models.setup.close()
        canvas_sync.wait(5)  # a run still going is RUNNING in the DB and becomes INTERRUPTED at the next start
        idle = not worker.alive and not canvas_sync.running
        if idle and (handoff is None or handoff.releasing is None or server_stopped):
            db.close()  # never signal an expected release if its live DB was not closed
        log_event("CORE_STOP")
    if code != _HANDOFF:
        return code
    if not server_stopped or not idle or handoff is None or handoff.releasing is None:
        return EXIT_PROTOCOL
    channel.send({"t": "view.released", "ticket": handoff.releasing})
    return EXIT_OK


def main_stdio() -> int:
    """Process entry: run the protocol, then leave without interpreter finalization.

    The stdin reader thread may still block in ``readline``; normal finalization would
    abort on its buffer lock. Everything (UI server, database, log file) is closed by
    ``run_stdio`` before this point, so ``os._exit`` loses nothing.
    """

    code = EXIT_SHELL_GONE
    try:
        code = run_stdio()
    except ShellGone:
        log_event("CORE_SHELL_GONE")
    except BaseException as exc:  # noqa: BLE001 - never die through interpreter finalization (no abort, no core dump)
        log_event("CORE_CRASH", error=type(exc).__name__)
        code = EXIT_PROTOCOL if isinstance(exc, ProtocolViolation) else 1
    try:
        sys.stderr.flush()
    finally:
        os._exit(code)


def run_headless() -> int:
    """Development/CI mode (§6.7): no Shell, so no shell_secret and no Human-Proof."""

    data = layout()
    try:
        db = open_database(data)
    except DatabaseLocked:
        sys.stderr.write("the library is in use by another Core\n")
        return EXIT_DB_LOCKED
    try:
        configure(data.logs_dir)
    except OSError:
        db.close()
        configure(None)
        sys.stderr.write("the library log is unavailable\n")
        return EXIT_MIGRATION
    from syllva.ui.http import create_app
    from syllva.ui.sessions import SessionStore

    sessions = SessionStore()
    sock = bind_loopback()
    port = int(sock.getsockname()[1])
    server = _UiServer(create_app(sessions, port=port, allowed_origins=(f"http://127.0.0.1:{port}",)), sock)
    server.start()
    # The token goes to the developer's terminal only (stderr); it is never logged.
    sys.stderr.write(f"headless UI: http://127.0.0.1:{port}/bootstrap#{sessions.issue_bootstrap('main')}\n")
    log_event("CORE_HEADLESS", port=port)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        return EXIT_OK
    finally:
        server.stop()
        db.close()


NONCE_ID = re.compile(r"[0-9a-f]{32}")


def _gate_message(gate: Any, item: dict[str, Any]) -> dict[str, Any]:
    """gate.get / gate.confirm / gate.deny (§2.3, §6.3); window_label comes from the Shell, never the webview."""

    kind, nonce_id, window = item["t"], item.get("nonce_id"), item.get("window_label")
    if not isinstance(nonce_id, str) or not NONCE_ID.fullmatch(nonce_id):
        return {"t": "error", "code": "BAD_NONCE", "message": "invalid nonce id"}
    if kind == "gate.deny":
        result: dict[str, Any] = gate.deny(nonce_id)
        return result
    if not isinstance(window, str) or not WINDOW_LABEL.fullmatch(window):
        return {"t": "error", "code": "BAD_WINDOW_LABEL", "message": "invalid window label"}
    if kind == "gate.get":
        view: dict[str, Any] = gate.view(nonce_id, window)
        return view
    confirmed: dict[str, Any] = gate.confirm(nonce_id, window, item.get("mac_b64"))
    return confirmed


def _loop(channel: Channel, sessions: Any, gate: Any = None, backups: NativeBackup | None = None,
          *, handoff: ViewerHandoff | None = None, clock: Callable[[], float] = time.monotonic) -> int:
    inbox: queue.Queue[dict[str, Any] | None | ProtocolViolation] = queue.Queue()
    last_ping = clock()
    heartbeat = threading.Lock()

    def remaining() -> float:
        with heartbeat:
            return last_ping + PING_TIMEOUT_S - clock()

    def reader() -> None:
        nonlocal last_ping
        while True:
            try:
                message = channel.read()
            except ProtocolViolation as exc:
                inbox.put(exc)
                return
            # A well-formed, timely ping counts on arrival, even when another
            # FIFO request is being served. A late ping cannot revive a lost Shell.
            if (message is not None and message.get("t") == "ping" and type(message.get("v")) is int
                    and message["v"] == PROTOCOL_VERSION and type(message.get("seq")) is int
                    and 0 <= message["seq"] < 2**64):
                with heartbeat:
                    now = clock()
                    if now - last_ping < PING_TIMEOUT_S:
                        last_ping = now
            inbox.put(message)
            if message is None:
                return

    threading.Thread(target=reader, name="stdin", daemon=True).start()
    while True:
        left = remaining()
        if left <= 0:
            log_event("CORE_PING_TIMEOUT")
            return EXIT_SHELL_GONE
        try:
            item = inbox.get(timeout=min(1.0, left))
        except queue.Empty:
            continue
        if item is None:
            return EXIT_SHELL_GONE
        if isinstance(item, ProtocolViolation):
            log_event("CORE_PROTOCOL_VIOLATION")
            return EXIT_PROTOCOL
        kind = item["t"]
        if type(item.get("v")) is not int or item.get("v") != PROTOCOL_VERSION or kind == "hello":
            log_event("CORE_PROTOCOL_VIOLATION", t=kind)
            return EXIT_PROTOCOL
        if kind != "shutdown" and remaining() <= 0:
            log_event("CORE_PING_TIMEOUT")
            return EXIT_SHELL_GONE
        if kind == "ping":
            seq = item.get("seq")
            channel.send({"t": "pong", "seq": seq if type(seq) is int else None})
        elif kind == "shutdown":
            channel.send({"t": "bye"})
            return EXIT_OK
        elif kind == "session.end":
            label = item.get("window_label")
            if not isinstance(label, str) or not WINDOW_LABEL.fullmatch(label):
                channel.send({"t": "error", "code": "BAD_WINDOW_LABEL", "message": "invalid window label"})
                continue
            channel.send({"t": "session.ended", "window_label": label, "ended": bool(sessions.end_window(label))})
        elif kind == "session.bootstrap":
            label = item.get("window_label")
            if not isinstance(label, str) or not WINDOW_LABEL.fullmatch(label):
                channel.send({"t": "error", "code": "BAD_WINDOW_LABEL", "message": "invalid window label"})
                continue
            channel.send({"t": "session.bootstrap_ok", "window_label": label, "bootstrap": sessions.issue_bootstrap(label)})
        elif kind in HANDOFF_REQUESTS and handoff is not None:
            answer = handoff.handle(item)
            if answer is None:
                return _HANDOFF
            channel.send(answer)
        elif kind in NATIVE_LIBRARY_REQUESTS and backups is not None:
            channel.send(backups.handle(item))
        elif kind in ("gate.get", "gate.confirm", "gate.deny") and gate is not None:
            channel.send(_gate_message(gate, item))
        else:
            channel.send({"t": "error", "code": "UNKNOWN_TYPE", "message": "unknown message type"})


__all__ = ["APP_ORIGINS", "bind_loopback", "main_stdio", "parse_hello", "run_headless", "run_stdio"]
