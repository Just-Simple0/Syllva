"""First-run model installation. Nothing here is invoked on import or during inference.

Only trusted Core code supplies the application-owned root (not a library, model
picker or renderer path). An explicit action can establish the standard Mac
support hierarchy. Call blocking methods off the UI/relay thread; cache_status()
rehashes all bytes, not a polling API.
"""
from __future__ import annotations

import errno
import hashlib
import http.client
import os
import platform
import queue
import socket
import ssl
import stat
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Generator, Iterator
from contextlib import ExitStack, closing, contextmanager
from enum import Enum
from pathlib import Path
from typing import Any, BinaryIO, cast
from urllib.parse import urljoin, urlsplit

from syllva.buzz_manifest import (
    DIRECTORY_NAME,
    FILES,
    MODEL_ID,
    REVISION,
    mac_model_root,
    model_directory,
)

_CHUNK = 512 * 1024
_SOCKET_TIMEOUT = 20
_OPEN_SECONDS = 60  # DNS, TLS, redirects and headers, not per received byte
_POLL_SECONDS = 0.05
_TRANSPORT_SLOTS = threading.BoundedSemaphore(2)  # a retry may overlap a stopped DNS lookup
_MAX_SECONDS = 6 * 60 * 60
_STAGE = f".{DIRECTORY_NAME}.partial"
_OLD = f".{DIRECTORY_NAME}.replaced"
_REMOVING = f".{DIRECTORY_NAME}.removing"  # never collected by installer/repair
# The anonymous pinned endpoint currently redirects Xet weights here. An upstream
# CDN host change requires a reviewed allowlist update; never follow a wildcard.
_CDN = frozenset({"us.aws.cdn.hf.co"})
Cancel = Callable[[], bool]
Progress = Callable[[int, int], None]


class CacheStatus(str, Enum):
    UNSUPPORTED = "UNSUPPORTED"
    RUNTIME_UNAVAILABLE = "RUNTIME_UNAVAILABLE"
    MISSING = "MISSING"
    READY = "READY"
    INVALID = "INVALID"
    BUSY = "BUSY"
    UNAVAILABLE = "UNAVAILABLE"


class ProvisionError(Exception):
    """Fixed code only. Never expose OS paths, signed redirect URLs or server bodies."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _supported() -> bool:
    if sys.platform != "darwin" or platform.machine() != "arm64":
        return False
    major = platform.mac_ver()[0].partition(".")[0]
    return major.isascii() and major.isdecimal() and len(major) <= 3 and int(major) >= 15


def _not_cancelled() -> bool:
    return False


def _check(cancelled: Cancel) -> None:
    if cancelled():
        raise ProvisionError("CANCELLED")


class _WireStop:
    """Interrupt established sockets; a system resolver may finish independently."""

    def __init__(self) -> None:
        self.stopped = threading.Event()
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None

    @staticmethod
    def _shutdown(sock: socket.socket | None) -> None:
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            finally:
                sock.close()

    def register(self, sock: socket.socket | None) -> None:
        with self._lock:
            if not self.stopped.is_set():
                self._sock = sock
                return
        self._shutdown(sock)
        raise ProvisionError("CANCELLED")

    def dial(
        self, address: tuple[str, int], timeout: float,
        source_address: tuple[str, int] | None = None,
    ) -> socket.socket:
        # http.client's socket factory seam. A system resolver is not
        # interruptible in Python, but it has NO authority to connect if the
        # caller has since canceled, even when it eventually succeeds.
        if source_address is not None:
            raise ProvisionError("DOWNLOAD_FAILED")
        _check(self.stopped.is_set)
        candidates = socket.getaddrinfo(*address, type=socket.SOCK_STREAM)
        _check(self.stopped.is_set)
        for family, kind, protocol, _, peer in candidates[:16]:
            _check(self.stopped.is_set)
            sock = socket.socket(family, kind, protocol)
            try:
                self.register(sock)
                sock.settimeout(timeout)
                sock.connect(peer)
                _check(self.stopped.is_set)
                return sock
            except OSError:
                sock.close()
            except ProvisionError:
                sock.close()
                raise
        raise ProvisionError("DOWNLOAD_FAILED")

    def stop(self) -> None:
        self.stopped.set()
        with self._lock:
            sock, self._sock = self._sock, None
        self._shutdown(sock)


class _CancellableHTTPS(urllib.request.HTTPSHandler):
    def __init__(self, stop: _WireStop) -> None:
        super().__init__()
        self._stop = stop

    def https_open(self, req: urllib.request.Request) -> Any:
        stop = self._stop

        class Connection(http.client.HTTPSConnection):
            # Initialized by stdlib HTTPSConnection; not declared in typeshed.
            _context: ssl.SSLContext
            _tunnel_host: str | None

            def connect(self) -> None:
                if stop.stopped.is_set():
                    raise ProvisionError("CANCELLED")
                self._create_connection = stop.dial
                # Preserve the stdlib's TCP connection, default verifying TLS
                # context and SNI, but register the wrapped fd BEFORE negotiation:
                # wrap_socket detaches the raw descriptor from its old object.
                if self._tunnel_host is not None:
                    raise ProvisionError("DOWNLOAD_FAILED")
                http.client.HTTPConnection.connect(self)
                connected = False
                try:
                    _check(stop.stopped.is_set)
                    if (self.sock is None or not self._context.check_hostname
                            or self._context.verify_mode != ssl.CERT_REQUIRED):
                        raise ProvisionError("DOWNLOAD_FAILED")
                    secured = self._context.wrap_socket(
                        self.sock, server_hostname=self.host, do_handshake_on_connect=False
                    )
                    self.sock = secured
                    stop.register(secured)
                    _check(stop.stopped.is_set)
                    secured.do_handshake()
                    _check(stop.stopped.is_set)
                    connected = True
                finally:
                    if not connected:
                        self.close()

        return self.do_open(Connection, req)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # Manual handling allows only the immutable repo route and known data CDN;
    # no automatic redirect can forward a request to any other destination.
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


def _allowed_url(url: str, name: str) -> bool:
    if len(url) > 16_384 or any(ord(c) < 33 or ord(c) > 126 for c in url):
        return False
    try:
        p = urlsplit(url)
        if (p.scheme != "https" or p.fragment or p.username is not None
                or p.password is not None or p.port not in (None, 443)):
            return False
        if p.hostname == "huggingface.co":
            return p.path in {
                f"/{MODEL_ID}/resolve/{REVISION}/{name}",
                f"/api/resolve-cache/models/{MODEL_ID}/{REVISION}/{name}",
            }
        return p.hostname in _CDN
    except ValueError:
        return False


@contextmanager
def _open_asset(name: str, size: int, stop: _WireStop) -> Iterator[BinaryIO]:
    # No HF SDK, environment proxies, .netrc, cookies, auth handlers, Referer,
    # custom URLs, Range requests, telemetry or inference-side downloading.
    if (name, size) not in {(n, expected) for n, expected, _ in FILES}:
        raise ProvisionError("DOWNLOAD_FAILED")
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _NoRedirect(), _CancellableHTTPS(stop)
    )
    url = f"https://huggingface.co/{MODEL_ID}/resolve/{REVISION}/{name}"
    for _ in range(4):
        if stop.stopped.is_set():
            raise ProvisionError("CANCELLED")
        if not _allowed_url(url, name):
            raise ProvisionError("DOWNLOAD_FAILED")
        request = urllib.request.Request(
            url, headers={"User-Agent": "Syllva/model-setup", "Accept-Encoding": "identity"}
        )
        try:
            response = opener.open(request, timeout=_SOCKET_TIMEOUT)
        except urllib.error.HTTPError as exc:
            with exc:
                location = exc.headers.get("Location")
                if exc.code in (301, 302, 303, 307, 308) and location:
                    try:
                        url = urljoin(url, location)
                    except ValueError:
                        raise ProvisionError("DOWNLOAD_FAILED") from None
                    continue
            raise ProvisionError("DOWNLOAD_FAILED") from None
        except (OSError, http.client.HTTPException, ValueError):
            raise ProvisionError("DOWNLOAD_FAILED") from None
        with response:
            if response.getcode() != 200 or response.headers.get(
                "Content-Encoding", "identity"
            ).lower() != "identity":
                raise ProvisionError("DOWNLOAD_FAILED")
            length = response.headers.get("Content-Length")
            if length is not None and length.strip() != str(size):
                raise ProvisionError("INTEGRITY_FAILED")
            yield cast(BinaryIO, response)
            return
    raise ProvisionError("DOWNLOAD_FAILED")


def _pump(
    name: str, size: int, stop: _WireStop, messages: queue.Queue[bytes | str | None],
) -> None:
    # The producer only has a public asset identifier and a bounded RAM queue.
    # It never receives a filesystem descriptor, cache lock, caller's callbacks
    # or publication capability. A canceled DNS lookup cannot become a stale writer.
    def send(value: bytes | str | None) -> None:
        while not stop.stopped.is_set():
            try:
                messages.put(value, timeout=_POLL_SECONDS)
                break
            except queue.Full:
                pass

    result = None
    try:
        with _open_asset(name, size, stop) as source:
            remaining = size
            while not stop.stopped.is_set():
                block = source.read1(min(_CHUNK, remaining + 1))  # type: ignore[attr-defined]
                if not block:
                    break
                if len(block) > remaining:
                    raise ProvisionError("INTEGRITY_FAILED")
                remaining -= len(block)
                send(block)
    except ProvisionError as exc:
        result = exc.code
    except Exception:  # noqa: BLE001 - transport failures must never leak signed URLs
        result = "DOWNLOAD_FAILED"
    finally:
        _TRANSPORT_SLOTS.release()
        send(result)


def _asset_blocks(
    name: str, size: int, cancelled: Cancel, deadline: float,
) -> Generator[bytes, None, None]:
    _check(cancelled)
    if not _TRANSPORT_SLOTS.acquire(blocking=False):
        # At most two producers may still be in the system network stack.
        raise ProvisionError("TRANSPORT_BUSY")
    stop = _WireStop()
    messages: queue.Queue[bytes | str | None] = queue.Queue(maxsize=1)
    try:
        threading.Thread(
            target=_pump, args=(name, size, stop, messages), name="syllva-model-wire", daemon=True
        ).start()
    except RuntimeError:
        _TRANSPORT_SLOTS.release()
        raise ProvisionError("DOWNLOAD_FAILED") from None
    idle_deadline = time.monotonic() + _OPEN_SECONDS
    try:
        while True:
            _check(cancelled)
            remaining = min(deadline, idle_deadline) - time.monotonic()
            if remaining <= 0:
                raise ProvisionError("DOWNLOAD_FAILED")
            try:
                part = messages.get(timeout=min(_POLL_SECONDS, remaining))
            except queue.Empty:
                continue
            _check(cancelled)
            if time.monotonic() >= min(deadline, idle_deadline):
                raise ProvisionError("DOWNLOAD_FAILED")
            if part is None:
                return
            if isinstance(part, str):
                raise ProvisionError(part)
            yield part
            idle_deadline = time.monotonic() + _SOCKET_TIMEOUT
    finally:
        # No join on an uninterruptible OS lookup. Free the staging/lock even
        # in that case; late results are discarded and new GETs are prohibited.
        stop.stop()


def _safe_file(info: os.stat_result) -> bool:
    return (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
            and info.st_nlink == 1 and not info.st_mode & 0o022)


@contextmanager
def _private_dir(
    name: str | Path, parent: int | None, *, create: bool = False, support_parent: bool = False,
) -> Iterator[int]:
    # Root's ancestors are trusted system/application directories. Beneath that
    # root all lookups are relative to pinned directory FDs, without symlinks.
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(name, flags, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or info.st_mode & (0o022 if support_parent else 0o077):
            raise ProvisionError("UNSAFE_CACHE")
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _runtime_dir(root: Path, *, create: bool) -> Iterator[int]:
    # Only an explicit write below the exact standard Mac hierarchy may
    # establish missing Library/Application Support. Leave every other root
    # unchanged, and don't create folders from a status check or startup.
    home = root.parents[2] if len(root.parents) > 2 else None
    if not create or home is None or root != mac_model_root(home):
        with _private_dir(root, None, create=create) as fd:
            yield fd
        return
    # The generic support parents can be user-readable by others, unlike the
    # managed root. Pin each user-owned, non-writable-by-others directory
    # without following its final component, including before creating a child.
    with ExitStack() as parents:
        try:
            anchor = parents.enter_context(_private_dir(home, None, support_parent=True))
            library = parents.enter_context(_private_dir("Library", anchor, create=True, support_parent=True))
            support = parents.enter_context(
                _private_dir("Application Support", library, create=True, support_parent=True)
            )
        except (OSError, ProvisionError):
            raise ProvisionError("CACHE_UNAVAILABLE") from None
        with _private_dir(root.name, support, create=True) as fd:
            yield fd


@contextmanager
def _locked_cache(root: Path, *, write: bool) -> Iterator[int]:
    # Import locally so the unsupported-platform status works on Windows.
    import fcntl

    with _runtime_dir(root, create=write) as parent, _private_dir(
        "speech-models", parent, create=write
    ) as cache:
        # Lock the stable directory inode, never a stale PID file or a path that
        # gets replaced at publish. Kernel releases the lock on crash/exit.
        try:
            fcntl.flock(cache, (fcntl.LOCK_EX if write else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ProvisionError("BUSY") from None
        yield cache


def _file_stamp(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns, info.st_mtime_ns)


def _verified_files(tree: int, cancelled: Cancel, *, partial: bool = False) -> dict[str, tuple[int, ...]] | None:
    """Verify bytes of the opened directory and retain their identity for a destructive operation."""
    names = set(os.listdir(tree))
    expected = {name for name, _, _ in FILES}
    if not names <= expected or (not partial and names != expected):
        return None
    stamps = {}
    for name, size, digest in FILES:
        if name not in names:
            continue
        _check(cancelled)
        before = os.stat(name, dir_fd=tree, follow_symlinks=False)
        if not _safe_file(before) or before.st_size != size:
            return None
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(name, flags, dir_fd=tree), "rb") as src:
            info = os.fstat(src.fileno())
            if not os.path.samestat(before, info) or not _safe_file(info) or info.st_size != size:
                return None
            seen = 0
            check = hashlib.sha256()
            while seen < size:
                _check(cancelled)
                block = src.read(min(_CHUNK, size - seen))
                if not block:
                    return None
                check.update(block)
                seen += len(block)
            if src.read(1) or check.hexdigest() != digest:
                return None
            now = os.stat(name, dir_fd=tree, follow_symlinks=False)
            if _file_stamp(info) != _file_stamp(now) or not _safe_file(now):
                return None
            stamps[name] = _file_stamp(info)
    return stamps


def _verified(cache: int, cancelled: Cancel, slot: str = DIRECTORY_NAME) -> CacheStatus:
    try:
        with _private_dir(slot, cache) as model:
            return CacheStatus.READY if _verified_files(model, cancelled) is not None else CacheStatus.INVALID
    except FileNotFoundError:
        # A missing file within an existing final directory is damage, not an absent install.
        try:
            os.stat(slot, dir_fd=cache, follow_symlinks=False)
        except FileNotFoundError:
            return CacheStatus.MISSING
        return CacheStatus.INVALID
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            return CacheStatus.INVALID
        raise

def _clear_owned_tree(cache: int, slot: str) -> None:
    """Remove only single-link owned regular files with exact manifest names."""
    try:
        with _private_dir(slot, cache) as tree:
            names = os.listdir(tree)
            allowed = {name for name, _, _ in FILES}
            if any(name not in allowed or not _safe_file(os.stat(
                    name, dir_fd=tree, follow_symlinks=False
            )) for name in names):
                raise ProvisionError("UNSAFE_CACHE")
            for name in names:
                os.unlink(name, dir_fd=tree)
        os.rmdir(slot, dir_fd=cache)
    except FileNotFoundError:
        pass


def _exists_at(parent: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=parent, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False


def _same_tree(cache: int, slot: str, tree: int) -> bool:
    return os.path.samestat(os.fstat(tree), os.stat(slot, dir_fd=cache, follow_symlinks=False))


def _matches_stamp(tree: int, name: str, stamp: tuple[int, ...]) -> bool:
    info = os.stat(name, dir_fd=tree, follow_symlinks=False)
    return _safe_file(info) and _file_stamp(info) == stamp


def _assert_set(cache: int, slot: str, tree: int, stamps: dict[str, tuple[int, ...]]) -> None:
    if (not _same_tree(cache, slot, tree) or set(os.listdir(tree)) != set(stamps)
            or not all(_matches_stamp(tree, name, stamp) for name, stamp in stamps.items())):
        raise ProvisionError("UNSAFE_CACHE")


def _unlink_verified(cache: int, tree: int, stamps: dict[str, tuple[int, ...]]) -> None:
    # Never reopen the tree by name. Refuse changes after the hash, including
    # a regular owned file substituted at an otherwise valid manifest name.
    _assert_set(cache, _REMOVING, tree, stamps)
    for name, stamp in stamps.items():
        if not _same_tree(cache, _REMOVING, tree) or not _matches_stamp(tree, name, stamp):
            raise ProvisionError("UNSAFE_CACHE")
        os.unlink(name, dir_fd=tree)
    if not _same_tree(cache, _REMOVING, tree) or os.listdir(tree):
        raise ProvisionError("UNSAFE_CACHE")
    os.rmdir(_REMOVING, dir_fd=cache)
    os.fsync(cache)

def _can_replace(cache: int) -> bool:
    # Never adopt or delete unknown user entries, symlinks or special files
    # that happen to be present at the managed final name.
    with _private_dir(DIRECTORY_NAME, cache) as model:
        allowed = {name for name, _, _ in FILES}
        return all(name in allowed and _safe_file(os.stat(
            name, dir_fd=model, follow_symlinks=False
        )) for name in os.listdir(model))


def _write_asset(
    stage: int, asset: tuple[str, int, str], received: int, total: int,
    cancelled: Cancel, progress: Progress | None, deadline: float,
) -> int:
    name, size, expected = asset
    seen = 0
    digest = hashlib.sha256()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with os.fdopen(os.open(name, flags, 0o600, dir_fd=stage), "wb") as out:
        with closing(_asset_blocks(name, size, cancelled, deadline)) as blocks:
            for block in blocks:
                if len(block) > size - seen:
                    raise ProvisionError("INTEGRITY_FAILED")
                out.write(block)
                seen += len(block)
                digest.update(block)
                if progress is not None:
                    progress(received + seen, total)
        if seen != size or digest.hexdigest() != expected:
            raise ProvisionError("INTEGRITY_FAILED")
        out.flush()
        os.fsync(out.fileno())
    return received + seen


def _publish(cache: int, *, replacing: bool) -> None:
    if replacing:
        os.rename(DIRECTORY_NAME, _OLD, src_dir_fd=cache, dst_dir_fd=cache)
    renamed = False
    try:
        os.rename(_STAGE, DIRECTORY_NAME, src_dir_fd=cache, dst_dir_fd=cache)
        renamed = True
        os.fsync(cache)
    except OSError:
        # In particular a late ENOSPC during the directory flush should not
        # leave a just-failed installation visible to the next status check.
        if renamed:
            os.rename(DIRECTORY_NAME, _STAGE, src_dir_fd=cache, dst_dir_fd=cache)
        if replacing:
            os.rename(_OLD, DIRECTORY_NAME, src_dir_fd=cache, dst_dir_fd=cache)
        raise
    if replacing:
        # Publish is already committed; garbage collection trouble cannot
        # retroactively turn a verified installation into a failed download.
        try:
            _clear_owned_tree(cache, _OLD)
        except (OSError, ProvisionError):
            pass


class SpeechModelProvisioner:
    """Internal service for one fixed model; no caller-supplied URL or revision."""

    def __init__(self, root: Path, *, runtime_available: Callable[[], bool]) -> None:
        if not root.is_absolute() or ".." in root.parts:
            raise ValueError("expected trusted absolute application root")
        self._root = root
        # The trusted Core supplies its packaged-runtime probe, never a UI flag.
        self._runtime_available = runtime_available

    def _unsupported(self) -> CacheStatus | None:
        if not _supported():
            return CacheStatus.UNSUPPORTED
        try:
            if self._runtime_available() is True:
                return None
        except (ImportError, OSError, RuntimeError, ValueError):
            pass
        return CacheStatus.RUNTIME_UNAVAILABLE

    def is_deferred(self) -> bool:
        """A cosmetic first-run preference, outside the course library and asset set."""
        if not _supported():
            return False
        try:
            with _private_dir(self._root, None) as root, _private_dir(".setup-deferred-v1", root):
                return True
        except (OSError, ProvisionError):
            return False

    def defer(self) -> None:
        if not _supported():
            raise ProvisionError("UNSUPPORTED")
        try:
            with _runtime_dir(self._root, create=True) as root:
                with _private_dir(".setup-deferred-v1", root, create=True):
                    pass
                os.fsync(root)
        except OSError:
            raise ProvisionError("CACHE_UNAVAILABLE") from None

    @contextmanager
    def _job_guard(self, *, exclusive: bool) -> Iterator[None]:
        # This stable inode is separate from the publication lock: a repair
        # keeps the #118 snapshot contract, but explicit removal waits for every
        # previously admitted upload/inference (including another library/Core).
        import fcntl

        try:
            with _private_dir(self._root, None) as fd:
                try:
                    fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise ProvisionError("BUSY") from None
                yield
        except FileNotFoundError:
            raise ProvisionError("CACHE_MISSING") from None
        except OSError:
            raise ProvisionError("CACHE_UNAVAILABLE") from None

    @contextmanager
    def use_model(self) -> Iterator[None]:
        """Pin against deletion from admission through inference, never for a preview."""
        with self._job_guard(exclusive=False):
            # A different Core might have removed the model since our readiness
            # snapshot. Don't accept an upload against that obsolete snapshot.
            with (_private_dir(self._root, None) as root, _private_dir("speech-models", root) as cache,
                  _private_dir(DIRECTORY_NAME, cache)):
                pass
            yield

    def has_cleanup(self) -> bool:
        """Off-thread startup hint. Never inspect contents or follow a retired slot."""
        if not _supported():
            return False
        try:
            with _private_dir(self._root, None) as root, _private_dir("speech-models", root) as cache:
                return _exists_at(cache, _REMOVING)
        except (OSError, ProvisionError):
            return False

    def remove(self) -> None:
        """Detach only the exact verified revision, keeping its directory FD until reclaimed."""
        if not _supported():
            raise ProvisionError("UNSUPPORTED")
        with self._job_guard(exclusive=True), _locked_cache(self._root, write=True) as cache:
            if _exists_at(cache, _REMOVING):
                raise ProvisionError("CLEANUP_PENDING")
            with _private_dir(DIRECTORY_NAME, cache) as tree:
                stamps = _verified_files(tree, _not_cancelled)
                if stamps is None:
                    raise ProvisionError("UNSAFE_CACHE")
                # If saving the first-run preference or checking identity fails,
                # leave the live path and all its bytes untouched.
                self.defer()
                _assert_set(cache, DIRECTORY_NAME, tree, stamps)
                os.rename(DIRECTORY_NAME, _REMOVING, src_dir_fd=cache, dst_dir_fd=cache)
                try:
                    _assert_set(cache, _REMOVING, tree, stamps)
                    os.fsync(cache)
                except (OSError, ProvisionError):
                    # Nothing has been unlinked. Roll back only our actual inode
                    # into an unused live name, never overwrite another model.
                    if not _exists_at(cache, DIRECTORY_NAME) and _same_tree(cache, _REMOVING, tree):
                        os.rename(_REMOVING, DIRECTORY_NAME, src_dir_fd=cache, dst_dir_fd=cache)
                        raise
                    raise ProvisionError("CLEANUP_CHANGED") from None
                try:
                    _unlink_verified(cache, tree, stamps)
                except ProvisionError:
                    raise ProvisionError("CLEANUP_CHANGED") from None
                except OSError:
                    raise ProvisionError("CLEANUP_PENDING") from None

    def retry_cleanup(self) -> None:
        """A separate explicit confirmation, scoped to remaining verified files, never a download."""
        if not _supported():
            raise ProvisionError("UNSUPPORTED")
        with self._job_guard(exclusive=True), _locked_cache(self._root, write=True) as cache:
            if not _exists_at(cache, _REMOVING):
                # Another Core may have finished; a prior final fsync may have
                # failed. Confirm absence durably without touching the live slot.
                os.fsync(cache)
                return
            with _private_dir(_REMOVING, cache) as tree:
                stamps = _verified_files(tree, _not_cancelled, partial=True)
                if stamps is None:
                    raise ProvisionError("CLEANUP_CHANGED")
                _unlink_verified(cache, tree, stamps)

    def cache_status(self) -> CacheStatus:
        unavailable = self._unsupported()
        if unavailable is not None:
            return unavailable
        try:
            with _locked_cache(self._root, write=False) as cache:
                return _verified(cache, _not_cancelled)
        except FileNotFoundError:
            return CacheStatus.MISSING
        except ProvisionError as exc:
            return CacheStatus.BUSY if exc.code == "BUSY" else CacheStatus.INVALID
        except OSError:
            return CacheStatus.UNAVAILABLE

    def install(
        self, *, cancelled: Cancel = _not_cancelled, progress: Progress | None = None,
    ) -> Path:
        """Explicit user-initiated call only. Return the private path, never to a renderer.

        Bytes reported are streamed bytes, not verified readiness. Retry uses a new
        stage; it neither appends to nor promotes a previous attempt. Cancellation
        is honored until the atomic publish point. No live model is taken offline.
        """
        unavailable = self._unsupported()
        if unavailable is not None:
            raise ProvisionError(unavailable.value)
        _check(cancelled)
        try:
            with _locked_cache(self._root, write=True) as cache:
                if _exists_at(cache, _REMOVING):
                    raise ProvisionError("CLEANUP_PENDING")
                state = _verified(cache, cancelled)
                if state == CacheStatus.READY:
                    # A killed process may have published successfully but not
                    # finished garbage collection. Never touch unknown files.
                    for slot in (_STAGE, _OLD):
                        try:
                            _clear_owned_tree(cache, slot)
                        except (OSError, ProvisionError):
                            pass
                    return model_directory(self._root)
                if state == CacheStatus.INVALID and not _can_replace(cache):
                    raise ProvisionError("UNSAFE_CACHE")
                _clear_owned_tree(cache, _STAGE)
                _clear_owned_tree(cache, _OLD)
                capacity = os.fstatvfs(cache)
                total = sum(size for _, size, _ in FILES)
                if capacity.f_bavail * capacity.f_frsize < total + 8 * 1024**2:
                    raise ProvisionError("INSUFFICIENT_SPACE")
                deadline = time.monotonic() + _MAX_SECONDS
                try:
                    os.mkdir(_STAGE, 0o700, dir_fd=cache)
                    with _private_dir(_STAGE, cache) as stage:
                        received = 0
                        for asset in FILES:
                            _check(cancelled)
                            received = _write_asset(
                                stage, asset, received, total, cancelled, progress, deadline
                            )
                        os.fsync(stage)
                    if _verified(cache, cancelled, _STAGE) != CacheStatus.READY:
                        raise ProvisionError("INTEGRITY_FAILED")
                    _check(cancelled)
                    _publish(cache, replacing=state == CacheStatus.INVALID)
                finally:
                    _clear_owned_tree(cache, _STAGE)
                return model_directory(self._root)
        except OSError as exc:
            code = "INSUFFICIENT_SPACE" if exc.errno in (errno.ENOSPC, errno.EDQUOT) else "CACHE_UNAVAILABLE"
            raise ProvisionError(code) from None
