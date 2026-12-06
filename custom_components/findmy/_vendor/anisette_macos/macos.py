"""macOS ADI implementation for Anisette, with the emulator in a child process.

The emulator (``macos_adi_emulator``, Unicorn based) runs in a child process started from
``sys.executable`` (review finding E-2): a fault in Unicorn's native code ends that process,
not Home Assistant, and a hang, also while the emulated daemon boots, is ended by killing it.
This process never imports the emulator or Unicorn. The child is ``_emulator_child.py``; the
wire format is described there.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import weakref
from collections import deque
from concurrent.futures import Future
from ctypes import c_ulonglong
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from typing_extensions import Self, override

from . import _emulator_child as _wire
from ._adi import CPIM, ADIFactory, BaseADI, OneTimePassword

if TYPE_CHECKING:
    from collections.abc import Callable

_LOGGER = logging.getLogger(__name__)

_STATE_PROVIDER = "macos"
_STATE_VERSION = 1
_DEFAULT_DS_ID = c_ulonglong(-2).value
_BINARY_SHA256 = "4b6b320f08edcf5d65ed1141399b76a8d9323fee2045c577c5d2f30f35a5dae1"

# Longest one emulator job may run: one ADI call, plus, for the first job of an emulator,
# starting the child process, importing the emulator and booting the emulated daemon. Nothing
# was measured: no reviewer could run the binary, and on aarch64 hosts Unicorn translates every
# x86_64 instruction, so this is a guess with a wide margin. It sits below the coordinator's
# 120 s fetch timeout so that a hang ends with this module's own error rather than a bare
# cancellation.
_CALL_DEADLINE = 90.0

# How long a new call waits for the process of a discarded emulator to be reaped after it was
# killed. A kill ends a process at once unless the kernel is stuck in I/O for it.
_STOP_GRACE = 5.0

# Default for the import check; the first import of Unicorn loads a native library.
_IMPORT_CHECK_TIMEOUT = 60.0

_CHILD_SCRIPT = Path(__file__).with_name("_emulator_child.py")

# What the child's environment keeps of this process's: what the interpreter, the dynamic
# loader and Unicorn's library lookup (LIBUNICORN_PATH) need on Linux and Windows. Everything
# else, such as SUPERVISOR_TOKEN or credentials a user put into Home Assistant's environment,
# stays behind: a process's environment and command line can be read by other processes of
# the same user. This is crash containment, not a sandbox: the child runs as the same user
# with the same file access as Home Assistant.
_ENVIRONMENT = ("PATH", "SYSTEMROOT", "WINDIR", "LD_LIBRARY_PATH", "LIBUNICORN_PATH", "LANG", "LC_ALL", "LC_CTYPE")

# Lines of the child's stderr kept for the log and the diagnostics, and the longest line.
_STDERR_LINES = 40
_STDERR_LINE_BYTES = 2048

# Test seam. When a test sets this to a function that returns a stand-in for the module
# ``macos_adi_emulator.adi`` (an object with ``Adid`` and optionally ``AdidError``), every
# emulator and import check of this module runs on that stand-in in threads of this process,
# through the same wire format and the same child code (``_emulator_child.Server``), instead of
# in a child process. Nothing in the integration sets it. A stand-in that hangs cannot be
# stopped there: there is no process to kill.
_IN_PROCESS_EMULATOR_FOR_TESTS: Callable[[], Any] | None = None


def _self_limit(deadline: float) -> float:
    """How long the child lets one job run before it ends itself (its backstop, not the deadline)."""
    return 2 * deadline + 60.0


def _binary_path(url: str | None = None) -> Path:
    """An early check of the binary, so that a wrong file fails when the instance is built.

    The decisive check is in the child, on the bytes it hands to the emulator (E-12).
    """
    # The adapter supplies an explicit path. No downloads or environment mutation.
    if not url:
        raise FileNotFoundError("Supply the supported CoreADI.x86_64 binary first")
    local = Path(url)
    if not local.is_file():
        raise FileNotFoundError("Supply the supported CoreADI.x86_64 binary first")
    if hashlib.sha256(local.read_bytes()).hexdigest() != _BINARY_SHA256:
        raise ValueError("The macOS ADI binary does not match the supported build")
    return local.absolute()


# --- Errors ----------------------------------------------------------------------------------


class EmulatorError(RuntimeError):
    """The emulator could not run a call. The text never carries ADI state or emulator messages."""


class EmulatorTimeoutError(EmulatorError):
    """An emulator call did not finish within its deadline; its process was killed.

    Deliberately not a ``TimeoutError``: callers such as the FindMy worker read
    ``TimeoutError`` as "my own timeout fired", which this is not.
    """


class EmulatorBusyError(EmulatorError):
    """The process of a discarded emulator has not ended after it was killed, so no new one starts yet."""


class EmulatorClosedError(EmulatorError):
    """The ADI instance was closed."""


class EmulatorStartError(EmulatorError):
    """No emulator could be started: the process, the import of the emulator, or the binary failed.

    ``reason`` is a short form for the import check.
    """

    def __init__(self, message: str, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


class EmulatorFaultError(EmulatorError):
    """The emulator raised an exception other than a daemon status; the emulator was discarded.

    The text names the exception type and where it was raised, never its message.
    """

    def __init__(self, message: str, error_type: str, where: list[str]) -> None:
        super().__init__(message)
        self.error_type = error_type
        self.where = where


class EmulatorCrashedError(EmulatorError):
    """The emulator process ended without answering, for example after a native crash."""

    def __init__(self, message: str, exit_code: int | None) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.signal = _exit_signal(exit_code)


class EmulatorProtocolError(EmulatorError):
    """A message between this process and the emulator process was malformed or too large."""


class EmulatorStatusError(EmulatorError):
    """The emulated daemon ran to its end and returned an error status. The emulator is kept.

    The text is the emulator's fixed status format, ``adid returned <code> (<name>)``.
    """

    def __init__(self, operation: str, code: int, name: str | None) -> None:
        status = f"adid returned {code} ({name})" if name else f"adid returned {code}"
        super().__init__(f"The macOS ADI daemon refused {operation}: {status}")
        self.code = code
        self.name = name


_CLOSED = "The macOS ADI instance was closed"


# --- Exit status and stderr ------------------------------------------------------------------

# NTSTATUS values a crashed Windows process exits with.
_WINDOWS_STATUS = {
    0xC0000005: "STATUS_ACCESS_VIOLATION",
    0xC000001D: "STATUS_ILLEGAL_INSTRUCTION",
    0xC0000017: "STATUS_NO_MEMORY",
    0xC0000094: "STATUS_INTEGER_DIVIDE_BY_ZERO",
    0xC00000FD: "STATUS_STACK_OVERFLOW",
    0xC000013A: "STATUS_CONTROL_C_EXIT",
    0xC0000409: "STATUS_STACK_BUFFER_OVERRUN",
}


def _exit_signal(code: int | None) -> str | None:
    """The name of the signal or Windows status that ended a process, if there is one."""
    if code is None:
        return None
    if code < 0:
        try:
            return signal.Signals(-code).name
        except ValueError:
            return f"signal {-code}"
    if os.name == "nt":
        return _WINDOWS_STATUS.get(code & 0xFFFFFFFF)
    return None


def _describe_exit(code: int | None) -> str:
    if code is None:
        return "no exit status"
    name = _exit_signal(code)
    if code < 0:
        return name or f"signal {-code}"
    if code > 0xFFFF:
        return f"exit code 0x{code & 0xFFFFFFFF:08X} ({name})" if name else f"exit code 0x{code & 0xFFFFFFFF:08X}"
    return f"exit code {code}"


class _StderrTail:
    """The last lines of the child's stderr that are safe to log.

    Kept are only lines of fixed formats: what faulthandler prints for a crash or a watchdog
    timeout (a header, then file name, line and function per frame; it never prints values),
    the frame lines of a Python traceback (``File "...", line N, in name``, without the source
    line that follows them), and the child's own fixed lines. Anything else, such as the
    message line of a traceback or whatever the emulator, Unicorn or other native code prints,
    could quote emulator data and is only counted. That is why the kept lines may go to the
    debug log and into the diagnostics.
    """

    _SAFE = re.compile(
        r"(?:Fatal Python error: [A-Za-z ]{1,80}"
        r"|Windows fatal exception: [A-Za-z0-9 ]{1,80}"
        r"|Python runtime state: [a-z ]{1,40}"
        r"|(?:Current thread|Thread) 0x[0-9a-fA-F]{1,16}(?: \[[\w .-]{0,40}\])? \(most recent call first\):"
        r"|Stack \(most recent call first\):"
        r"|Timeout \(\d{1,3}:\d\d:\d\d(?:\.\d{1,6})?\)!"
        r'|  File "[^"\n]{1,400}", line \d{1,7},? in [\w<>.]{1,100}'
        r"|  <no Python frame>"
        r"|  \.\.\."
        r"|Extension modules: [\w., ]{0,2000} \(total: \d{1,5}\)"
        r"|" + re.escape(_wire.STDERR_PREFIX) + r"[\w .,()-]{1,200}"
        r")\Z"
    )

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._lines: deque[str] = deque(maxlen=_STDERR_LINES)
        self._partial = bytearray()
        self._overlong = False
        self.withheld = 0
        self.watchdog_fired = False

    def feed(self, chunk: bytes) -> None:
        with self._lock:
            start = 0
            while (end := chunk.find(b"\n", start)) >= 0:
                self._append(chunk[start:end])
                self._finish_line()
                start = end + 1
            self._append(chunk[start:])

    def close(self) -> None:
        with self._lock:
            if self._partial or self._overlong:
                self._finish_line()

    def lines(self) -> list[str]:
        with self._lock:
            return list(self._lines)

    def _append(self, piece: bytes) -> None:
        if self._overlong:
            return
        self._partial += piece
        if len(self._partial) > _STDERR_LINE_BYTES:
            self._partial.clear()
            self._overlong = True

    def _finish_line(self) -> None:
        if self._overlong:
            self.withheld += 1
            self._overlong = False
            return
        line = bytes(self._partial).rstrip(b"\r").decode("utf-8", "replace")
        self._partial.clear()
        if self._SAFE.match(line):
            self._lines.append(line)
            if line.startswith("Timeout ("):
                self.watchdog_fired = True
        elif line:
            self.withheld += 1


# --- What crosses the pipe, checked ----------------------------------------------------------

_TYPE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,99}\Z")
_FILE_NAME = re.compile(r"[\w.<>-]{1,100}\Z")
_FUNCTION = re.compile(r"[\w.<>]{1,100}\Z")
_VERSION = re.compile(r"[\w.+!-]{1,64}\Z")


@dataclass(frozen=True)
class _ChildError:
    """An exception the child reported: its type and innermost frames, never its message."""

    type: str
    where: list[str] = field(default_factory=list)

    @classmethod
    def parse(cls, value: Any) -> _ChildError:
        if not isinstance(value, dict):
            return cls("an unknown exception")
        name = value.get("type")
        where = []
        frames = value.get("frames")
        for frame in frames if isinstance(frames, list) else []:
            if isinstance(frame, list) and len(frame) == 3:
                file, line, function = frame
                file = file if isinstance(file, str) and _FILE_NAME.match(file) else "?"
                line = line if isinstance(line, int) and not isinstance(line, bool) else 0
                function = function if isinstance(function, str) and _FUNCTION.match(function) else "?"
                where.append(f"{file}:{line} in {function}")
        return cls(name if isinstance(name, str) and _TYPE_NAME.match(name) else "an unknown exception", where)

    @property
    def innermost(self) -> str:
        return f" at {self.where[-1]}" if self.where else ""


def _clean_versions(value: Any) -> dict[str, str | None]:
    versions: dict[str, str | None] = {}
    for name in _wire.DISTRIBUTIONS:
        version = value.get(name) if isinstance(value, dict) else None
        versions[name] = version if isinstance(version, str) and _VERSION.match(version) else None
    return versions


def _clean_files(value: Any) -> dict[str, bytes]:
    if not isinstance(value, dict) or not all(
        isinstance(path, str) and isinstance(contents, bytes) for path, contents in value.items()
    ):
        msg = "The macOS ADI emulator process sent malformed daemon files"
        raise EmulatorProtocolError(msg)
    return value


def _seconds(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return round(float(value), 3)
    return None


# The path in a frame line of a traceback, as faulthandler and the interpreter print it.
_FRAME_PATH = re.compile(r'(  File ")[^"\n]*[\\/]([^"\\/\n]+")')


def _without_directories(line: str) -> str:
    """A frame line with the file's name only: directories can hold the name of a user."""
    return _FRAME_PATH.sub(r"\1\2", line)


def _parent_sys_path() -> list[str]:
    # Absolute, because the child resolves relative entries against its own working directory.
    return [os.path.abspath(entry) for entry in sys.path if isinstance(entry, str)]


def _child_environment() -> dict[str, str]:
    return {name: os.environ[name] for name in _ENVIRONMENT if name in os.environ}


def _popen_options() -> dict[str, Any]:
    if os.name == "nt":
        # No console window for the child, also when Home Assistant runs without a console.
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    # A session of its own, so that a Ctrl-C or a signal to Home Assistant's process group does
    # not interrupt an emulation half-way; the child ends when its pipe closes instead.
    return {"start_new_session": True}


# --- Diagnostics shared by an instance and its children --------------------------------------


class _Record:
    """What ``MacOSADI.diagnostics`` reports. Children write to it from their threads.

    Children hold this object, not the instance, so that an instance can still be collected
    (and its children killed by its finalizer) while children exist.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.started = 0
        self.discarded = 0
        self.last_operation: dict[str, object] | None = None
        self.last_failure: str | None = None
        self.last_start: dict[str, object] | None = None
        self.last_exit: dict[str, object] | None = None
        self.versions: dict[str, str | None] = {}
        self.stderr_tail: list[str] = []
        self.stderr_withheld = 0

    def child_started(self) -> None:
        with self.lock:
            self.started += 1

    def child_ready(self, child: _Child, reply: dict[str, Any], seconds: float) -> None:
        start = {
            "pid": child.pid,
            "ready_seconds": round(seconds, 3),
            "import_seconds": _seconds(reply.get("import_seconds")),
            "boot_seconds": _seconds(reply.get("boot_seconds")),
        }
        with self.lock:
            self.last_start = start
            self.versions = child.versions
        _LOGGER.debug(
            "macOS ADI emulator process %s is ready after %.2f s (import %s s, boot %s s); "
            "macos-adi-emulator %s, unicorn %s",
            child.pid,
            seconds,
            start["import_seconds"],
            start["boot_seconds"],
            child.versions.get("macos-adi-emulator"),
            child.versions.get("unicorn"),
        )

    def child_ended(self, child: _Child) -> None:
        code = child.exit_code
        info: dict[str, object] = {
            "pid": child.pid,
            "purpose": child.purpose,
            "exit_code": code,
            "signal": _exit_signal(code),
            "killed_by_parent": child.killed,
            "kill_reason": child.kill_reason if child.killed else None,
        }
        tail = child.stderr.lines()
        with self.lock:
            self.last_exit = info
            self.stderr_tail = tail
            self.stderr_withheld = child.stderr.withheld
        if child.pid is None:
            _LOGGER.debug("macOS ADI in-process test stand-in for %s ended", child.purpose)
            return
        how = _describe_exit(code)
        if child.killed and child.kill_reason == "deadline":
            _LOGGER.warning(
                "The macOS ADI emulator process %s was killed on its deadline (%s); the next call "
                "starts a new one. Debug logging of this module shows its last output",
                child.pid,
                how,
            )
        elif not child.killed and code != 0:
            ended = "ended itself after a job ran far past its deadline" if child.stderr.watchdog_fired else "crashed"
            _LOGGER.warning(
                "The macOS ADI emulator process %s %s (%s); the next call starts a new one. "
                "Debug logging of this module shows its last output",
                child.pid,
                ended,
                how,
            )
        else:
            _LOGGER.debug(
                "macOS ADI %s process %s ended (%s; %s)",
                child.purpose,
                child.pid,
                how,
                f"killed by this module: {child.kill_reason}" if child.killed else "on its own",
            )
        if tail or child.stderr.withheld:
            _LOGGER.debug(
                "Last output of macOS ADI process %s (%d other lines withheld, they may quote data):\n%s",
                child.pid,
                child.stderr.withheld,
                "\n".join(tail),
            )


# --- One child -------------------------------------------------------------------------------


class _Child:
    """One emulator in its own process, and the two threads of this process that serve it.

    The conversation thread starts the process on its first job and is the only thread that
    writes to or reads from it, one job at a time. The watcher thread drains the child's
    stderr into a bounded tail, reaps the process (no zombies) and removes its working
    directory. Both are daemon threads: they never keep Home Assistant from exiting, and when
    Home Assistant exits the child's pipe closes and the child ends itself. Stopping is killing
    the process: the conversation thread's read then ends, wherever the emulation was.
    """

    def __init__(self, boot: dict[str, Any], record: _Record, *, purpose: str) -> None:
        self._boot = boot
        self._record = record
        self.purpose = purpose
        self._load = _IN_PROCESS_EMULATOR_FOR_TESTS
        self._lock = threading.Lock()  # kill() against starting the process and closing pipes
        self._write_lock = threading.Lock()  # closing the stand-in's input against a write to it
        self._proc: subprocess.Popen[bytes] | None = None
        self._to_child: Any = None
        self._from_child: Any = None
        self._spawned = False
        self._ready = False
        self._retired = False
        self.workdir: str | None = None
        self.pid: int | None = None
        self.kill_reason: str | None = None
        self.killed = False
        self.exit_code: int | None = None
        self.versions: dict[str, str | None] = {}
        self.stderr = _StderrTail()
        # Already running, so that cancelling a wrapping asyncio future cannot cancel it.
        self.finished: Future[None] = Future()
        self.finished.set_running_or_notify_cancel()
        self._jobs: queue.SimpleQueue[tuple[dict[str, Any] | None, Future[Any]] | None] = queue.SimpleQueue()
        self._thread = threading.Thread(target=self._serve, name="findmy-macos-adi", daemon=True)
        self._thread.start()

    @property
    def alive(self) -> bool:
        """Whether the process (or the test stand-in) has been started and has not ended."""
        return self._spawned and not self.finished.done()

    def submit(self, message: dict[str, Any] | None) -> Future[Any]:
        """Queue one call (or, with ``None``, only the start) and return its raw reply's future."""
        future: Future[Any] = Future()
        self._jobs.put((message, future))
        return future

    def retire(self, reason: str) -> None:
        """Kill the process, if any, and end the conversation thread. Idempotent."""
        if self._retired:
            return
        self._retired = True
        self.kill(reason)
        self._jobs.put(None)

    def kill(self, reason: str) -> None:
        with self._lock:
            if self.kill_reason is None:
                self.kill_reason = reason
            proc, to_child = self._proc, self._to_child
            if proc is not None:
                # After the child ended on its own (it was reaped), there is nothing to kill.
                if proc.poll() is None:
                    with contextlib.suppress(OSError):
                        proc.kill()
                        self.killed = True
            elif to_child is not None:
                # The in-process stand-in: ending its input ends it once its job returns.
                with self._write_lock, contextlib.suppress(OSError):
                    to_child.close()
                self.killed = True

    def _serve(self) -> None:
        item = None
        try:
            while (item := self._jobs.get()) is not None and not self._retired:
                self._run(*item)
                item = None  # do not keep the finished job's result alive while idle
        finally:
            if item is not None:
                item[1].cancel()
            while True:
                try:
                    item = self._jobs.get_nowait()
                except queue.Empty:
                    break
                if item is not None:
                    item[1].cancel()
            self.kill(self.kill_reason or "retired")
            with self._lock:
                for stream in (self._to_child, self._from_child):
                    if stream is not None:
                        with contextlib.suppress(OSError):
                            stream.close()
            if not self._spawned:
                self._ended(None)

    def _run(self, message: dict[str, Any] | None, future: Future[Any]) -> None:
        if not future.set_running_or_notify_cancel():
            return  # the caller gave up before the job started
        try:
            if not self._ready:
                reply = self._start()
                if message is None:
                    future.set_result(reply)
                    return
            if message is None:
                future.set_result(None)
                return
            self._send(message, message["op"])
            reply = self._receive(message["op"])
        except BaseException as err:  # noqa: BLE001  # handed to the awaiting caller
            future.set_exception(err)
        else:
            future.set_result(reply)

    # -- Starting ----------------------------------------------------------------------------

    def _start(self) -> dict[str, Any]:
        if self._spawned:
            raise EmulatorClosedError(_CLOSED)  # a start already failed; the caller discards
        started = time.monotonic()
        boot = dict(self._boot)
        if "binary" in boot:
            try:
                # Mode 0o700: only this user can read the copy of the binary the child writes;
                # on Windows Python 3.13+ applies an owner-only ACL for this mode.
                self.workdir = tempfile.mkdtemp(prefix="findmy-adi-")
            except OSError as err:
                msg = f"The macOS ADI emulator could not create its working directory ({type(err).__name__})"
                raise EmulatorStartError(msg, f"no working directory ({type(err).__name__})") from None
            boot["workdir"] = self.workdir
        with self._lock:
            if self.kill_reason is not None:
                raise EmulatorClosedError(_CLOSED)
            if self._load is None:
                self._spawn()
            else:
                self._spawn_in_process(self._load)
            self._spawned = True
        self._record.child_started()
        self._send(boot, "start-up")
        reply = self._receive("start-up")
        kind = reply["type"]
        self.versions = _clean_versions(reply.get("versions"))
        if kind == "checked" and boot["type"] == "check":
            return reply
        if kind == "error":
            raise self._start_error(reply)
        if kind != "ready" or boot["type"] != "boot":
            self.kill("malformed answer")
            msg = "The macOS ADI emulator process sent an unexpected answer while starting"
            raise EmulatorProtocolError(msg)
        self._ready = True
        self._record.child_ready(self, reply, time.monotonic() - started)
        return reply

    def _spawn(self) -> None:
        if not sys.executable:
            msg = "The macOS ADI emulator process could not be started (no Python interpreter is known)"
            raise EmulatorStartError(msg, "no Python interpreter")
        # -I: isolated mode. PYTHON* variables and the user's site-packages are ignored, and the
        # script's directory is not put on sys.path, so the vendored modules next to it cannot
        # be imported by accident. Nothing secret is on this command line.
        command = [sys.executable, "-I", str(_CHILD_SCRIPT)]
        try:
            proc = subprocess.Popen(  # noqa: S603  # fixed command, no shell
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=_child_environment(),
                close_fds=True,
                bufsize=0,
                **_popen_options(),
            )
        except (OSError, ValueError, subprocess.SubprocessError) as err:
            msg = f"The macOS ADI emulator process could not be started ({type(err).__name__})"
            raise EmulatorStartError(msg, f"could not start ({type(err).__name__})") from None
        self._proc = proc
        self.pid = proc.pid
        self._to_child, self._from_child = proc.stdin, proc.stdout
        _LOGGER.debug("Started macOS ADI %s process %s", self.purpose, proc.pid)
        threading.Thread(target=self._watch, args=(proc,), name="findmy-macos-adi-watch", daemon=True).start()

    def _spawn_in_process(self, load: Callable[[], Any]) -> None:
        to_child_read, to_child_write = os.pipe()
        from_child_read, from_child_write = os.pipe()
        self._to_child = open(to_child_write, "wb", buffering=0)  # noqa: SIM115  # closed by _serve
        self._from_child = open(from_child_read, "rb", buffering=0)  # noqa: SIM115  # closed by _serve
        child_in = open(to_child_read, "rb", buffering=0)  # noqa: SIM115  # closed when it ends
        child_out = open(from_child_write, "wb", buffering=0)  # noqa: SIM115  # closed when it ends
        _LOGGER.debug("Started macOS ADI in-process test stand-in for %s", self.purpose)

        def serve() -> None:
            inbox: queue.SimpleQueue[dict[str, Any] | None] = queue.SimpleQueue()

            def at_end(_err: BaseException | None) -> None:
                inbox.put(None)
                child_in.close()

            threading.Thread(
                target=_wire.pump, args=(child_in.read, inbox, at_end), name="findmy-macos-adi-stand-in", daemon=True
            ).start()

            def send(message: dict[str, Any]) -> None:
                _wire.write_all(child_out.write, _wire.encode_message(message))

            try:
                _wire.Server(inbox, send, load=load, own_process=False).run()
            except (_wire.ProtocolError, OSError, ValueError):
                pass
            finally:
                child_out.close()
                self._ended(None)

        threading.Thread(target=serve, name="findmy-macos-adi-stand-in", daemon=True).start()

    def _watch(self, proc: subprocess.Popen[bytes]) -> None:
        stderr = proc.stderr
        try:
            if stderr is not None:
                while chunk := stderr.read(4096):
                    self.stderr.feed(chunk)
        except (OSError, ValueError):
            pass
        finally:
            self.stderr.close()
            if stderr is not None:
                with contextlib.suppress(OSError):
                    stderr.close()
        self._ended(proc.wait())

    def _ended(self, code: int | None) -> None:
        try:
            self.exit_code = code
            if self.workdir is not None:
                shutil.rmtree(self.workdir, ignore_errors=True)
            self._record.child_ended(self)
        finally:
            if not self.finished.done():
                self.finished.set_result(None)

    def _start_error(self, reply: dict[str, Any]) -> EmulatorError:
        stage = reply.get("stage")
        error = _ChildError.parse(reply.get("error"))
        if stage == "import":
            msg = (
                f"Importing the macOS ADI emulator failed ({error.type}); check that macos-adi-emulator "
                "and unicorn are installed and load on this system"
            )
            return EmulatorStartError(msg, error.type)
        if stage == "binary":
            if error.type == "BinaryMismatch":
                msg = (
                    "The macOS ADI binary the emulator process read does not match the supported build; "
                    "place the supported binary again"
                )
                return EmulatorStartError(msg, "binary mismatch")
            msg = f"The macOS ADI emulator process could not read or copy the binary ({error.type})"
            return EmulatorStartError(msg, f"binary unreadable ({error.type})")
        if stage == "boot":
            msg = f"The macOS ADI emulator raised {error.type} while booting the emulated daemon{error.innermost}"
            _LOGGER.debug("macOS ADI boot failed with %s; innermost frames: %s", error.type, error.where)
            return EmulatorFaultError(msg, error.type, error.where)
        msg = "The macOS ADI emulator process sent an unexpected answer while starting"
        return EmulatorProtocolError(msg)

    # -- Talking -----------------------------------------------------------------------------

    def _send(self, message: dict[str, Any], operation: str) -> None:
        try:
            data = _wire.encode_message(message)
        except (TypeError, _wire.ProtocolError):
            msg = f"The macOS ADI request {operation} is too large or malformed to send to the emulator process"
            raise EmulatorProtocolError(msg) from None
        try:
            with self._write_lock:
                _wire.write_all(self._to_child.write, data)
        except (OSError, ValueError):
            raise self._gone(operation) from None

    def _receive(self, operation: str) -> dict[str, Any]:
        try:
            reply = _wire.read_message(self._from_child.read)
        except _wire.ProtocolError as err:
            self.kill("malformed answer")
            msg = f"The macOS ADI emulator process sent a malformed answer during {operation} ({err})"
            raise EmulatorProtocolError(msg) from None
        except (OSError, ValueError):
            reply = None
        if reply is None:
            raise self._gone(operation)
        return reply

    def _gone(self, operation: str) -> EmulatorError:
        """The error for a child that stopped answering: closed, killed, or ended on its own."""
        if self.kill_reason is not None:
            return EmulatorClosedError(f"The macOS ADI emulator process was stopped ({self.kill_reason})")
        # Wait for the watcher to reap it, for its exit status.
        with contextlib.suppress(TimeoutError):
            self.finished.result(_STOP_GRACE)
        code = self.exit_code
        if self.stderr.watchdog_fired:
            msg = (
                f"The macOS ADI emulator process ended itself during {operation} because a job ran far past "
                f"its deadline ({_describe_exit(code)})"
            )
        else:
            msg = (
                f"The macOS ADI emulator process ended unexpectedly during {operation} ({_describe_exit(code)}); "
                "debug logging of the FindMy integration shows its last output"
            )
        return EmulatorCrashedError(msg, code)


def _retire_all(children: list[_Child], reason: str) -> None:
    for child in children:
        child.retire(reason)
    children.clear()


# --- Results ---------------------------------------------------------------------------------


def _pair(first: type, second: type) -> Callable[[Any], tuple[Any, Any]]:
    def convert(value: Any) -> tuple[Any, Any]:
        if (
            isinstance(value, list)
            and len(value) == 2
            and all(isinstance(item, kind) and not isinstance(item, bool) for item, kind in zip(value, (first, second)))
        ):
            return value[0], value[1]
        msg = "The macOS ADI emulator returned a result of an unexpected shape"
        raise EmulatorProtocolError(msg)

    return convert


def _flag(value: Any) -> bool:
    if isinstance(value, (bool, int)):
        return bool(value)
    msg = "The macOS ADI emulator returned a result of an unexpected shape"
    raise EmulatorProtocolError(msg)


def _nothing(_value: Any) -> None:
    return None


def _interpret(reply: dict[str, Any], operation: str, convert: Callable[[Any], Any]) -> tuple[Any, dict[str, bytes]]:
    """Return the converted result and the daemon files of a reply; raise for anything but a result."""
    kind = reply["type"]
    if kind == "result":
        return convert(reply.get("value")), _clean_files(reply.get("files"))
    if kind == "status":
        code, name = reply.get("code"), reply.get("name")
        if isinstance(code, int) and not isinstance(code, bool) and (name is None or isinstance(name, str)):
            raise _Status(EmulatorStatusError(operation, code, name), _clean_files(reply.get("files")))
    if kind == "error":
        error = _ChildError.parse(reply.get("error"))
        stage = reply.get("stage")
        if stage == "reply":
            msg = f"The macOS ADI emulator process could not send the result of {operation} ({error.type})"
        elif stage == "snapshot":
            msg = f"The macOS ADI emulator could not save the daemon files after {operation} ({error.type})"
        else:
            msg = f"The macOS ADI emulator raised {error.type} during {operation}{error.innermost}"
        _LOGGER.debug("macOS ADI %s failed with %s; innermost frames: %s", operation, error.type, error.where)
        raise EmulatorFaultError(msg, error.type, error.where)
    msg = f"The macOS ADI emulator process sent an unexpected answer during {operation}"
    raise EmulatorProtocolError(msg)


class _Status(Exception):  # noqa: N818  # a carrier, never raised past _call
    """A daemon status error together with the daemon files after it."""

    def __init__(self, error: EmulatorStatusError, files: dict[str, bytes]) -> None:
        super().__init__()
        self.error = error
        self.files = files


# --- The import check ------------------------------------------------------------------------


@dataclass(frozen=True)
class ImportCheck:
    """The result of ``emulator_import_check``."""

    failure: str | None
    versions: dict[str, str | None]
    seconds: float


def emulator_import_check(timeout: float = _IMPORT_CHECK_TIMEOUT) -> ImportCheck:
    """Import ``macos_adi_emulator.adi`` in a child process and report how that went.

    ``failure`` is ``None`` when the import worked, else a short reason without data: the
    exception type, or how the child ended. ``versions`` are those of macos-adi-emulator and
    unicorn as the child's ``importlib.metadata`` sees them (``None`` if not installed). The
    child gets this process's ``sys.path``, so it finds what Home Assistant installed. Blocking
    for up to ``timeout`` seconds (and a short grace); run it in an executor.
    """
    started = time.monotonic()
    child = _Child(
        {"type": "check", "sys_path": _parent_sys_path(), "self_limit": _self_limit(timeout)},
        _Record(),
        purpose="import check",
    )
    failure: str | None = None
    try:
        reply = child.submit(None).result(timeout)
    except TimeoutError:
        child.kill("deadline")
        failure = f"no answer within {timeout:g} s"
    except EmulatorStartError as err:
        failure = err.reason
    except EmulatorCrashedError as err:
        failure = f"the check process ended ({_describe_exit(err.exit_code)})"
    except EmulatorError:
        failure = "malformed answer from the check process"
    else:
        error = reply.get("error")
        failure = None if error is None else _ChildError.parse(error).type
    finally:
        # The child ends itself after answering; kill it only if it does not.
        with contextlib.suppress(TimeoutError):
            child.finished.result(_STOP_GRACE)
        child.retire("import check finished")
    seconds = time.monotonic() - started
    _LOGGER.debug(
        "Import check of the macOS ADI emulator took %.2f s: %s; versions %s",
        seconds,
        failure or "imports",
        child.versions,
    )
    return ImportCheck(failure, dict(child.versions), seconds)


def emulator_import_failure(timeout: float = _IMPORT_CHECK_TIMEOUT) -> str | None:
    """Return ``None`` if the emulator imports in a child process, else a short reason."""
    return emulator_import_check(timeout).failure


# --- The ADI ---------------------------------------------------------------------------------


class MacOSADI(BaseADI):
    """Run ADI calls through the macOS emulator in a child process of its own.

    The awaiting event loop is never blocked by emulation, and the await stays cancellable.
    Each call has a deadline. After a deadline, a cancellation during a call, or any error
    that is not a status of the emulated daemon, the emulator's process is killed and never
    used or serialized again; the next call starts a fresh one from the last state known to be
    good. Use one instance from one event loop.
    """

    def __init__(self, identifier: str, adi_pb: bytes | None, url: str | None = None) -> None:
        """Initialize from an Anisette identity and saved ADI state.

        A damaged saved state raises ``ValueError``, ``KeyError`` or ``TypeError`` here,
        before any emulator exists. The emulator's process is started on first use.
        """
        self._identifier = identifier
        self._routing_information: int | None = None

        if adi_pb is None:
            self._host_uuid = uuid.uuid4().bytes
            files: dict[str, bytes] = {}
        else:
            state = json.loads(adi_pb)
            if not isinstance(state, dict) or state.get("provider") != _STATE_PROVIDER:
                msg = "Saved ADI state was not created by the macOS ADI provider."
                raise ValueError(msg)
            if state.get("version") != _STATE_VERSION:
                msg = "Unsupported macOS ADI state version."
                raise ValueError(msg)
            if state.get("identifier") != identifier:
                msg = "Saved macOS ADI state belongs to another device."
                raise ValueError(msg)
            self._host_uuid = bytes.fromhex(state["host_uuid"])
            if len(self._host_uuid) != 16:
                msg = "Invalid host UUID in saved macOS ADI state."
                raise ValueError(msg)
            encoded_files = state.get("files")
            if not isinstance(encoded_files, dict):
                msg = "Invalid filesystem in saved macOS ADI state."
                raise ValueError(msg)
            self._routing_information = state.get("routing_information")
            if self._routing_information is not None and (
                not isinstance(self._routing_information, int)
                or isinstance(self._routing_information, bool)
                or not 0 <= self._routing_information < 1 << 64
            ):
                msg = "Invalid routing information in saved macOS ADI state."
                raise ValueError(msg)
            files = {path: base64.b64decode(contents, validate=True) for path, contents in encoded_files.items()}

        self._binary = _binary_path(url)
        # The last state known to be good: the restored one, then the one after each call
        # that ran to its end. It is what ``adi_pb`` returns and what a new emulator starts
        # from. A new instance that has not completed a call starts again empty (same host
        # UUID) after a failure.
        self._state_lock = threading.Lock()
        self._good_files = files
        self._deadline = _CALL_DEADLINE
        self._turn = asyncio.Lock()  # one call in flight per instance, in call order
        self._closed = False
        self._current: _Child | None = None
        self._discarded: _Child | None = None
        self._record = _Record()
        # Children to kill on close() or when the instance is collected without close().
        self._children: list[_Child] = []
        self._finalizer = weakref.finalize(self, _retire_all, self._children, "instance collected")

    @classmethod
    @override
    def create(cls, url: str | None = None) -> ADIFactory[Self]:
        """Return a factory for new or restored macOS ADI instances."""

        def factory(identifier: str, adi_pb: bytes | None) -> Self:
            return cls(identifier, adi_pb, url)

        return factory

    @property
    @override
    def adi_pb(self) -> bytes | None:
        """Return the last ADI state known to be good, never that of a discarded emulator."""
        with self._state_lock:
            return self._encode_state(self._good_files, self._routing_information)

    def close(self) -> None:
        """Kill the emulator process. Idempotent; calls then fail.

        Does not wait for the process to be reaped; its watcher thread does that.
        ``adi_pb`` keeps returning the last good state.
        """
        self._closed = True
        self._current = None
        self._finalizer.detach()
        _retire_all(self._children, "closed")

    def diagnostics(self) -> dict[str, object]:
        """Plain, JSON-safe facts about the emulator processes of this instance. No ADI state.

        Made to be attached to a public issue: the stderr tail holds only lines of fixed
        formats (see _StderrTail), here without the directories of the files they name. Safe
        to call from another thread while a call runs.
        """
        child = self._current
        record = self._record
        with record.lock:
            return {
                "isolation": "child process" if _IN_PROCESS_EMULATOR_FOR_TESTS is None else "in-process test stand-in",
                "deadline_seconds": self._deadline,
                "closed": self._closed,
                "child_running": child is not None and child.alive,
                "child_pid": child.pid if child is not None else None,
                "children_started": record.started,
                "children_discarded": record.discarded,
                "last_operation": dict(record.last_operation) if record.last_operation else None,
                "last_failure": record.last_failure,
                "last_start": dict(record.last_start) if record.last_start else None,
                "last_exit": dict(record.last_exit) if record.last_exit else None,
                "versions": dict(record.versions),
                "stderr_tail": [_without_directories(line) for line in record.stderr_tail],
                "stderr_withheld_lines": record.stderr_withheld,
            }

    @override
    async def start_provisioning(
        self,
        spim: bytes,
        ds_id: int = _DEFAULT_DS_ID,
    ) -> CPIM:
        """Start provisioning and return Apple's client provisioning data."""
        cpim, session = await self._call("start_provisioning", [_signed_ds_id(ds_id), spim], _pair(bytes, int))
        return CPIM(cpim, session)

    @override
    async def end_provisioning(
        self,
        session: int,
        persistent_token_metadata: bytes,
        trust_key: bytes,
    ) -> None:
        """Finish provisioning and save the resulting daemon state."""
        await self._call("end_provisioning", [session, persistent_token_metadata, trust_key], _nothing)

    @override
    async def is_machine_provisioned(self, ds_id: int = _DEFAULT_DS_ID) -> bool:
        """Return whether the ADI machine is provisioned."""
        return await self._call("is_machine_provisioned", [_signed_ds_id(ds_id)], _flag)

    @override
    async def request_otp(self, ds_id: int = _DEFAULT_DS_ID) -> OneTimePassword:
        """Request an Anisette OTP and machine identifier."""
        machine_id, otp = await self._call("request_otp", [_signed_ds_id(ds_id)], _pair(bytes, bytes))
        return OneTimePassword(otp=otp, machine_id=machine_id)

    @property
    def routing_information(self) -> int | None:
        """The routing value returned by Apple during provisioning."""
        with self._state_lock:
            return self._routing_information

    async def set_idms_routing(self, routing_information: int) -> None:
        """Apply Apple's provisioning routing value to the ADI daemon."""
        signed = _signed_ds_id(_DEFAULT_DS_ID)
        await self._call("set_idms_routing", [signed, routing_information], _nothing, routing=routing_information)

    async def _call(
        self, operation: str, args: list[Any], convert: Callable[[Any], Any], *, routing: int | None = None
    ) -> Any:
        """Run one call in the emulator process within the deadline and keep the state it leaves."""
        async with self._turn:
            started = time.monotonic()
            outcome = "ok"
            try:
                child = await self._child()
                reply = await self._await(child, child.submit({"type": "call", "op": operation, "args": args}), operation)
                if child is not self._current:
                    # close() ran during the call and killed the process.
                    raise EmulatorClosedError(_CLOSED)
                try:
                    result, files = _interpret(reply, operation, convert)
                except _Status as status:
                    self._keep(status.files, None)
                    raise status.error from None
                except EmulatorError as err:
                    self._discard(child, type(err).__name__)
                    raise
                self._keep(files, routing)
            except asyncio.CancelledError:
                outcome = "cancelled"
                raise
            except EmulatorStatusError as err:
                outcome = f"daemon status {err.code}"
                raise
            except Exception as err:
                outcome = f"failed: {type(err).__name__}"
                with self._record.lock:
                    self._record.last_failure = str(err) if isinstance(err, EmulatorError) else type(err).__name__
                raise
            finally:
                seconds = time.monotonic() - started
                with self._record.lock:
                    self._record.last_operation = {"name": operation, "seconds": round(seconds, 3), "outcome": outcome}
                _LOGGER.debug("macOS ADI %s took %.3f s: %s", operation, seconds, outcome)
            return result

    async def _await(self, child: _Child, future: Future[Any], operation: str) -> Any:
        """Wait for a job within the deadline; discard the emulator if the job's effect is unknown."""
        deadline = asyncio.timeout(self._deadline)
        try:
            async with deadline:
                # Cancelling this await cancels a job that has not started; a running one is
                # stopped by killing the process.
                return await asyncio.wrap_future(future)
        except asyncio.CancelledError:
            if not future.cancelled():
                self._discard(child, "cancelled")  # the call ran or is running: its effect is unknown
                raise
            task = asyncio.current_task()
            if task is not None and not task.cancelling():
                # Nobody cancelled this task: close() dropped the job before it started.
                raise EmulatorClosedError(_CLOSED) from None
            raise
        except BaseException:
            if deadline.expired():
                self._discard(child, "deadline")
                msg = (
                    f"The macOS ADI call {operation} did not finish within {self._deadline:g} s; "
                    "its emulator process was killed"
                )
                raise EmulatorTimeoutError(msg) from None
            if self._closed:
                raise EmulatorClosedError(_CLOSED) from None
            # Any error that is not a daemon status (those come back as replies).
            self._discard(child, "error")
            raise

    async def _child(self) -> _Child:
        """Return the emulator's child, preparing one from the last good state if needed."""
        if self._closed:
            raise EmulatorClosedError(_CLOSED)
        if self._current is not None:
            return self._current
        previous = self._discarded
        if previous is not None and not previous.finished.done():
            # At most one discarded process per instance that has not ended yet.
            try:
                async with asyncio.timeout(_STOP_GRACE):
                    await asyncio.wrap_future(previous.finished)
            except TimeoutError:
                msg = f"A killed macOS ADI emulator process has not ended within {_STOP_GRACE:g} s"
                raise EmulatorBusyError(msg) from None
            if self._closed:
                raise EmulatorClosedError(_CLOSED)
        self._discarded = None
        with self._state_lock:
            files = dict(self._good_files)
        # Everything secret (the daemon files, the host UUID) travels over the pipe.
        boot = {
            "type": "boot",
            "sys_path": _parent_sys_path(),
            "binary": str(self._binary),
            "sha256": _BINARY_SHA256,
            "host_uuid": self._host_uuid,
            "files": files,
            "self_limit": _self_limit(self._deadline),
        }
        child = _Child(boot, self._record, purpose="emulator")
        self._children.append(child)
        self._current = child
        return child

    def _discard(self, child: _Child, reason: str) -> None:
        """Never use or serialize this emulator again; kill its process."""
        if child in self._children:
            self._children.remove(child)
            with self._record.lock:
                self._record.discarded += 1
            _LOGGER.debug("Discarding macOS ADI emulator process %s (%s)", child.pid, reason)
        child.retire(reason)
        if self._current is child:
            self._current = None
            self._discarded = child

    def _keep(self, files: dict[str, bytes], routing: int | None) -> None:
        with self._state_lock:
            self._good_files = files
            if routing is not None:
                self._routing_information = routing

    def _encode_state(self, files: dict[str, bytes], routing_information: int | None) -> bytes:
        encoded = {path: base64.b64encode(contents).decode("ascii") for path, contents in sorted(files.items())}
        return json.dumps(
            {
                "provider": _STATE_PROVIDER,
                "version": _STATE_VERSION,
                "identifier": self._identifier,
                "host_uuid": self._host_uuid.hex(),
                "routing_information": routing_information,
                "files": encoded,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()


def _signed_ds_id(ds_id: int) -> int:
    """Convert BaseADI's unsigned DS ID representation to the emulator's signed ABI."""
    if ds_id >= 1 << 63:
        return ds_id - (1 << 64)
    return ds_id
