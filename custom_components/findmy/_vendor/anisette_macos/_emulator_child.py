"""The child process that runs the macOS ADI emulator, and the wire format both sides share.

``macos.py`` starts this file as a script (``python -I _emulator_child.py``) and also imports
it for the wire format and for the in-process test stand-in. Until the parent's ``sys.path``
has arrived over the pipe this file may use only the standard library: it must never import
Home Assistant, the integration or the emulator at module level, because a fresh interpreter
cannot find them and because the parent imports this module too.

Wire format: each message is a 4-byte big-endian length followed by that many bytes of JSON
(ASCII, ``ensure_ascii``). Bytes travel as ``{"$b": "<base64>"}``. No pickle: a message from
a confused or compromised peer is data, never code. A message larger than ``MAX_MESSAGE`` is
refused before it is read.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import faulthandler
import hashlib
import importlib
import importlib.metadata
import io
import json
import os
import queue
import re
import struct
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

# The largest message either side sends or accepts. The daemon's saved files are a few KiB
# (review notes on the emulator, "State"); this leaves room for growth and bounds what a
# broken peer can make the other side allocate.
MAX_MESSAGE = 4 * 1024 * 1024
_HEADER = struct.Struct(">I")

# The same limit experimental_macos.validate_binary applies.
MAX_BINARY_SIZE = 32 * 1024 * 1024
BINARY_NAME = "CoreADI.x86_64"

EMULATOR_MODULE = "macos_adi_emulator.adi"
DISTRIBUTIONS = ("macos-adi-emulator", "unicorn")

OPERATIONS = frozenset(
    {"start_provisioning", "end_provisioning", "is_machine_provisioned", "request_otp", "set_idms_routing"}
)
# Their return value is not used by the parent; not sending it keeps odd values (such as a
# test double's) off the wire.
_RESULTLESS = frozenset({"end_provisioning", "set_idms_routing"})

# ``AdidError`` text is ``adid returned <code> (<name>)``: the daemon ran to its end and
# reported a status. Any other text means the class is used for something else.
_STATUS_TEXT = re.compile(r"adid returned (-?\d{1,20}) ")
_STATUS_NAME = re.compile(r"\(([A-Za-z0-9_.:-]{1,64})\)\Z")

# Innermost frames of an exception that are reported: file name, line, function. No source
# lines and no message text, which can quote emulator data.
FRAMES = 5

# Exit codes of this process when it ends on its own. A watchdog exit (faulthandler) is 1.
EXIT_DONE = 0  # the parent closed the pipe, or a check or failed boot has been answered
EXIT_INTERNAL = 70
EXIT_PROTOCOL = 76

# Every line this process writes to stderr itself starts with this; macos.py keeps such lines.
STDERR_PREFIX = "findmy-adi-child: "


class ProtocolError(Exception):
    """A message was malformed, truncated, unexpected or too large. Its text is a fixed reason."""


# --- Wire format -----------------------------------------------------------------------------


def _to_wire(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"$b": base64.b64encode(bytes(value)).decode("ascii")}
    if isinstance(value, (list, tuple)):
        return [_to_wire(item) for item in value]
    if isinstance(value, dict):
        encoded = {}
        for key, item in value.items():
            if not isinstance(key, str) or key == "$b":
                msg = "a mapping key is not a plain string"
                raise TypeError(msg)
            encoded[key] = _to_wire(item)
        return encoded
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    msg = f"cannot send a {type(value).__name__}"
    raise TypeError(msg)


def _from_wire(mapping: dict[str, Any]) -> Any:
    if mapping.keys() == {"$b"}:
        encoded = mapping["$b"]
        if not isinstance(encoded, str):
            msg = "bad bytes value"
            raise ProtocolError(msg)
        try:
            return base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            msg = "bad bytes value"
            raise ProtocolError(msg) from None
    return mapping


def _no_constant(_name: str) -> Any:
    msg = "not JSON"
    raise ProtocolError(msg)


def encode_message(message: dict[str, Any]) -> bytes:
    """Return the framed message. Raises TypeError for a value that cannot be sent."""
    try:
        payload = json.dumps(_to_wire(message), separators=(",", ":"), allow_nan=False).encode("ascii")
    except ValueError:
        msg = "cannot send a non-finite number"
        raise TypeError(msg) from None
    if len(payload) > MAX_MESSAGE:
        msg = "message too large"
        raise ProtocolError(msg)
    return _HEADER.pack(len(payload)) + payload


def _read_exact(read: Callable[[int], bytes | None], size: int) -> bytes:
    chunks = []
    missing = size
    while missing:
        chunk = read(min(missing, 65536))
        if not chunk:
            break
        chunks.append(chunk)
        missing -= len(chunk)
    return b"".join(chunks)


def read_message(read: Callable[[int], bytes | None]) -> dict[str, Any] | None:
    """Read one message; ``None`` at a clean end of the stream between messages."""
    header = _read_exact(read, _HEADER.size)
    if not header:
        return None
    if len(header) < _HEADER.size:
        msg = "truncated message"
        raise ProtocolError(msg)
    (size,) = _HEADER.unpack(header)
    if size > MAX_MESSAGE:
        msg = "message too large"
        raise ProtocolError(msg)
    payload = _read_exact(read, size)
    if len(payload) < size:
        msg = "truncated message"
        raise ProtocolError(msg)
    try:
        message = json.loads(payload.decode("ascii"), object_hook=_from_wire, parse_constant=_no_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        msg = "not JSON"
        raise ProtocolError(msg) from None
    if not isinstance(message, dict) or not isinstance(message.get("type"), str):
        msg = "not a message"
        raise ProtocolError(msg)
    return message


def write_all(write: Callable[[bytes], int | None], data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = write(view)
        if not written:
            raise BrokenPipeError
        view = view[written:]


def describe(err: BaseException) -> dict[str, Any]:
    """The type and the innermost frames of an exception, as a traceback shows them without values."""
    frames = traceback.extract_tb(err.__traceback__)[-FRAMES:]
    return {
        "type": type(err).__name__,
        "frames": [[os.path.basename(frame.filename), frame.lineno or 0, frame.name] for frame in frames],
    }


# --- The emulator side ---------------------------------------------------------------------


def import_emulator() -> Any:
    """Import the emulator the way the integration uses it. Raises whatever the import raises."""
    importlib.invalidate_caches()  # the installer may have added files since start-up
    module = importlib.import_module(EMULATOR_MODULE)
    _ = module.Adid  # the name this file uses
    return module


def installed_versions() -> dict[str, str | None]:
    versions: dict[str, str | None] = {}
    for name in DISTRIBUTIONS:
        try:
            versions[name] = importlib.metadata.version(name)
        except Exception:  # noqa: BLE001  # not installed, or broken metadata: unknown
            versions[name] = None
    return versions


class _BinaryMismatchError(Exception):
    """The bytes read here are not the supported build."""


def _read_binary(path: Path, expected_sha256: str) -> bytes:
    # Open once, check it is a regular file, read at most the limit plus one byte: a FIFO or a
    # device at the path can neither block nor fill the memory.
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    with os.fdopen(fd, "rb") as file:
        if not _is_regular(file.fileno()):
            raise _BinaryMismatchError
        data = file.read(MAX_BINARY_SIZE + 1)
    if len(data) > MAX_BINARY_SIZE or hashlib.sha256(data).hexdigest() != expected_sha256:
        raise _BinaryMismatchError
    return data


def _is_regular(fd: int) -> bool:
    import stat  # noqa: PLC0415  # only needed here

    return stat.S_ISREG(os.fstat(fd).st_mode)


def _write_private_copy(directory: Path, data: bytes) -> Path:
    path = directory / BINARY_NAME
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "wb") as file:
        file.write(data)
    return path


def _is_status(err: BaseException, status_class: type[BaseException] | None) -> re.Match[str] | None:
    """Whether ``err`` is a status the emulated daemon returned after running to its end.

    Such an error leaves the daemon in a state it chose itself, so the instance stays usable.
    Everything else (an emulation fault, an unmapped access, a bug in the harness) may have
    left the daemon half-updated. The exact type is required, not a subclass, so that a fault
    class derived from the status class still counts as a fault.
    """
    if status_class is None or type(err) is not status_class:
        return None
    try:
        text = str(err)
    except Exception:  # noqa: BLE001  # an exception whose text cannot be built is no status
        return None
    return _STATUS_TEXT.match(text)


def _require(condition: bool) -> None:  # noqa: FBT001
    if not condition:
        msg = "unexpected message"
        raise ProtocolError(msg)


class Server:
    """Answer the parent's messages: one boot or check, then one call at a time.

    Runs on the main thread of the child process. The parent's messages arrive through
    ``inbox``, filled by a separate thread that reads the pipe (see ``pump``), so that the end
    of the pipe is noticed while an emulation runs. ``watch`` arms a watchdog around each job.
    """

    def __init__(
        self,
        inbox: queue.SimpleQueue[dict[str, Any] | None],
        send: Callable[[dict[str, Any]], None],
        *,
        load: Callable[[], Any] = import_emulator,
        watch: Callable[[float | None], contextlib.AbstractContextManager[None]] | None = None,
        own_process: bool = True,
    ) -> None:
        self._inbox = inbox
        self._send_raw = send
        self._load = load
        self._watch = watch or (lambda _limit: contextlib.nullcontext())
        # False for the in-process test stand-in, which must not reorder its host's sys.path.
        self._own_process = own_process
        self._limit: float | None = None

    def run(self) -> None:
        """Serve until the input ends. Raises ProtocolError for a message that makes no sense."""
        message = self._inbox.get()
        if message is None:
            return
        kind = message["type"]
        _require(kind in {"check", "boot"})
        entries = message.get("sys_path")
        _require(isinstance(entries, list) and all(isinstance(entry, str) for entry in entries))
        if self._own_process:
            self._apply_sys_path(entries)
        limit = message.get("self_limit")
        _require(limit is None or (isinstance(limit, (int, float)) and not isinstance(limit, bool) and limit > 0))
        self._limit = limit
        if kind == "check":
            self._check()
            return
        booted = self._boot(message)
        if booted is None:
            return
        adid, status_class = booted
        while (message := self._inbox.get()) is not None:
            _require(message["type"] == "call")
            self._call(adid, status_class, message)

    def _send(self, message: dict[str, Any]) -> None:
        try:
            self._send_raw(message)
        except (TypeError, ProtocolError) as err:
            # A result that cannot be sent (too large, or of a type the wire format lacks) is
            # an emulator fault like any other; the parent discards this emulator.
            self._send_raw({"type": "error", "stage": "reply", "error": describe(err)})

    @staticmethod
    def _apply_sys_path(entries: list[str]) -> None:
        # The parent's sys.path, in its order, then whatever this interpreter has that the
        # parent lacks. Home Assistant may install packages into a directory (its ``deps``)
        # that is on its own sys.path but not on a fresh interpreter's.
        sys.path[:] = [*entries, *(entry for entry in sys.path if entry not in entries)]

    def _check(self) -> None:
        started = time.monotonic()
        try:
            with self._watch(self._limit):
                self._load()
        except BaseException as err:  # noqa: BLE001  # reported to the parent
            error = describe(err)
        else:
            error = None
        self._send(
            {
                "type": "checked",
                "error": error,
                "versions": installed_versions(),
                "import_seconds": time.monotonic() - started,
            }
        )

    def _boot(self, message: dict[str, Any]) -> tuple[Any, type[BaseException] | None] | None:
        binary, expected = message.get("binary"), message.get("sha256")
        workdir, host_uuid, files = message.get("workdir"), message.get("host_uuid"), message.get("files")
        _require(isinstance(binary, str) and isinstance(expected, str) and isinstance(workdir, str))
        _require(isinstance(host_uuid, bytes) and len(host_uuid) == 16)  # noqa: PLR2004  # a UUID
        _require(isinstance(files, dict) and all(isinstance(value, bytes) for value in files.values()))

        started = time.monotonic()
        try:
            with self._watch(self._limit):
                module = self._load()
        except BaseException as err:  # noqa: BLE001  # reported to the parent
            self._send({"type": "error", "stage": "import", "error": describe(err), "versions": installed_versions()})
            return None
        imported = time.monotonic()
        versions = installed_versions()
        status_class = getattr(module, "AdidError", None)
        if not (isinstance(status_class, type) and issubclass(status_class, BaseException)):
            status_class = None  # then every emulator error discards the emulator: the safe side

        # Review finding E-12: the bytes that were hashed must be the bytes that run. The
        # emulator's constructor takes a path, checks ``binary.is_file()`` and reads the file
        # itself (adi.py:133-137 of the reviewed commit). So the file is read here once, its
        # SHA-256 is checked, and exactly those bytes are written to a new file in a directory
        # the parent created for this process alone (mode 0o700, which Python 3.13+ also maps
        # to an owner-only ACL on Windows). The emulator gets that path. Nothing of the
        # emulator's internals is touched beyond the documented constructor; the alternatives
        # (patching how it reads files, or handing it /proc/self/fd/N of a memfd) depend on
        # more of its private behaviour or work on Linux only. The copy is removed as soon as
        # the constructor returns; the parent removes the directory after this process ended,
        # also when it was killed while booting.
        try:
            data = _read_binary(Path(binary), expected)
            copy = _write_private_copy(Path(workdir), data)
        except _BinaryMismatchError:
            self._send({"type": "error", "stage": "binary", "error": {"type": "BinaryMismatch", "frames": []}})
            return None
        except OSError as err:
            self._send({"type": "error", "stage": "binary", "error": describe(err)})
            return None
        del data

        try:
            with self._watch(self._limit):
                # Boots the emulated daemon on an empty file system, then injects the saved
                # files, as the emulator's own tools do.
                adid = module.Adid(binary=copy, host_uuid=host_uuid)
                for path, contents in files.items():
                    adid.stubs.files[path] = bytearray(contents)
        except BaseException as err:  # noqa: BLE001  # reported to the parent
            self._send({"type": "error", "stage": "boot", "error": describe(err), "versions": versions})
            return None
        finally:
            with contextlib.suppress(OSError):
                copy.unlink()
        self._send(
            {
                "type": "ready",
                "versions": versions,
                "import_seconds": imported - started,
                "boot_seconds": time.monotonic() - imported,
            }
        )
        return adid, status_class

    def _call(self, adid: Any, status_class: type[BaseException] | None, message: dict[str, Any]) -> None:
        operation, args = message.get("op"), message.get("args")
        _require(operation in OPERATIONS and isinstance(args, list))
        try:
            with self._watch(self._limit):
                result = getattr(adid, operation)(*args)
        except BaseException as err:  # noqa: BLE001  # reported to the parent
            status = _is_status(err, status_class)
            if status is None:
                self._send({"type": "error", "stage": "call", "error": describe(err)})
                return
            name = _STATUS_NAME.match(str(err), status.end())
            reply = {
                "type": "status",
                "code": int(status.group(1)),
                "name": name.group(1) if name else None,
            }
        else:
            reply = {"type": "result", "value": None if operation in _RESULTLESS else result}
        try:
            reply["files"] = {str(path): bytes(contents) for path, contents in adid.stubs.files.items()}
        except Exception as err:  # noqa: BLE001  # reported to the parent
            self._send({"type": "error", "stage": "snapshot", "error": describe(err)})
            return
        self._send(reply)


def pump(
    read: Callable[[int], bytes | None],
    inbox: queue.SimpleQueue[dict[str, Any] | None],
    at_end: Callable[[BaseException | None], None],
) -> None:
    """Move messages from the pipe to ``inbox`` until it ends; then call ``at_end``."""
    try:
        while (message := read_message(read)) is not None:
            inbox.put(message)
    except (ProtocolError, OSError) as err:
        at_end(err)
    else:
        at_end(None)


# --- Process entry -------------------------------------------------------------------------


def _say(text: str) -> None:
    """Write one fixed line to stderr. Never pass data: macos.py keeps these lines."""
    with contextlib.suppress(OSError):
        os.write(2, (STDERR_PREFIX + text + "\n").encode("ascii", "replace"))


def _take_protocol_streams() -> tuple[io.FileIO, io.FileIO]:
    """Move the protocol to private descriptors before anything else can print.

    The parent talks over stdin and stdout. Their descriptors are duplicated for the protocol;
    then fd 0 is pointed at the null device and fd 1 at stderr, so that whatever the emulator,
    Unicorn or other native code prints, through Python or through the C runtime, ends up in
    the parent's bounded stderr tail and cannot corrupt a message. On Windows ``os.dup2`` goes
    through the C runtime, which also updates the process's standard handles for 0-2 in a
    console application; a DLL loaded later (Unicorn's) finds the redirected handle. That is
    from knowledge of the C runtime; the tests check it for Python and for WriteFile on the
    standard output handle.
    """
    protocol_in = os.dup(0)
    protocol_out = os.dup(1)
    if os.name == "nt":
        import msvcrt  # noqa: PLC0415  # Windows only

        msvcrt.setmode(protocol_in, os.O_BINARY)
        msvcrt.setmode(protocol_out, os.O_BINARY)
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.close(null)
    os.dup2(2, 1)
    return io.FileIO(protocol_in, "rb"), io.FileIO(protocol_out, "wb")


def _quiet_hooks() -> None:
    """Report uncaught exceptions by type only: their text could quote emulator data."""

    def excepthook(kind: type[BaseException], _value: object, _tb: object) -> None:
        _say(f"uncaught {kind.__name__}")

    def thread_excepthook(args: threading.ExceptHookArgs) -> None:
        _say(f"uncaught {args.exc_type.__name__} in a thread")

    def unraisablehook(unraisable: Any) -> None:
        _say(f"unraisable {type(unraisable.exc_value).__name__}")

    sys.excepthook = excepthook
    threading.excepthook = thread_excepthook
    sys.unraisablehook = unraisablehook


def _no_crash_dialogs() -> None:
    """On Windows, let a crash end the process instead of opening an error-reporting dialog.

    A dialog would keep the dead emulator's process alive, invisible, until the parent kills it.
    """
    if os.name != "nt":
        return
    import ctypes  # noqa: PLC0415  # Windows only

    sem_failcriticalerrors, sem_nogpfaulterrorbox, sem_noopenfileerrorbox = 0x0001, 0x0002, 0x8000
    with contextlib.suppress(Exception):
        ctypes.windll.kernel32.SetErrorMode(sem_failcriticalerrors | sem_nogpfaulterrorbox | sem_noopenfileerrorbox)  # type: ignore[attr-defined]


@contextlib.contextmanager
def _watchdog(limit: float | None) -> Iterator[None]:
    """End this process if one job runs far past the parent's deadline.

    The parent normally kills this process on its deadline. This is the backstop for a parent
    that cannot do so. faulthandler's timer runs in a C thread that needs no Python lock, so it
    fires even if the emulation never gives the interpreter back; it first prints where every
    thread was (no values) and then exits with code 1.
    """
    if limit is None:
        yield
        return
    faulthandler.dump_traceback_later(limit, exit=True)
    try:
        yield
    finally:
        faulthandler.cancel_dump_traceback_later()


def _end_of_input(err: BaseException | None) -> None:
    # The parent is gone or closed the pipe: nothing will ever read an answer. Leave at once,
    # also in the middle of an emulation (this runs on the pipe thread, not the emulating one).
    if err is not None:
        reason = str(err) if isinstance(err, ProtocolError) else type(err).__name__
        _say(f"malformed input from the parent ({reason})")
        os._exit(EXIT_PROTOCOL)
    os._exit(EXIT_DONE)


def main() -> None:
    protocol_in, protocol_out = _take_protocol_streams()
    _no_crash_dialogs()
    _quiet_hooks()
    # A native crash (Unicorn is C code) then leaves a Python traceback on stderr: file names,
    # lines and function names of every thread, no values.
    faulthandler.enable(file=sys.stderr, all_threads=True)

    inbox: queue.SimpleQueue[dict[str, Any] | None] = queue.SimpleQueue()
    reader = threading.Thread(
        target=pump, args=(protocol_in.read, inbox, _end_of_input), name="findmy-adi-pipe", daemon=True
    )
    reader.start()
    send_lock = threading.Lock()

    def send(message: dict[str, Any]) -> None:
        data = encode_message(message)
        with send_lock:
            write_all(protocol_out.write, data)

    try:
        Server(inbox, send, watch=_watchdog).run()
    except ProtocolError as err:
        _say(f"malformed input from the parent ({err})")
        os._exit(EXIT_PROTOCOL)
    except OSError:
        os._exit(EXIT_DONE)  # the parent stopped reading
    except BaseException as err:  # noqa: BLE001  # anything else is a bug here, reported by type
        _say(f"internal error {type(err).__name__}")
        os._exit(EXIT_INTERNAL)
    # A check or a failed boot has been answered. os._exit skips the emulator's and Unicorn's
    # clean-up at interpreter exit, which has nothing left to save.
    os._exit(EXIT_DONE)


if __name__ == "__main__":
    main()
