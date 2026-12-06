"""macOS ADI implementation for Anisette."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import importlib
import json
import queue
import re
import threading
import uuid
import weakref
from concurrent.futures import Future
from ctypes import c_ulonglong
from pathlib import Path
from typing import TYPE_CHECKING, Any

from typing_extensions import Self, override

from ._adi import CPIM, ADIFactory, BaseADI, OneTimePassword

if TYPE_CHECKING:
    from collections.abc import Callable

_STATE_PROVIDER = "macos"
_STATE_VERSION = 1
_DEFAULT_DS_ID = c_ulonglong(-2).value
_BINARY_SHA256 = "4b6b320f08edcf5d65ed1141399b76a8d9323fee2045c577c5d2f30f35a5dae1"

# Longest one emulator job may run: one ADI call, plus the boot of the emulated daemon when
# the job is the first one of an emulator. Nothing was measured: no reviewer could run the
# binary, and on aarch64 hosts Unicorn translates every x86_64 instruction, so this is a
# guess with a wide margin. It sits below the coordinator's 120 s fetch timeout so that a
# hang ends with this module's own error rather than a bare cancellation.
_CALL_DEADLINE = 90.0

# How long a new call waits for the thread of a discarded emulator to end after it was
# asked to stop. Unicorn leaves emulation at the next translated block, so this is mostly
# slack for a busy host.
_STOP_GRACE = 5.0

# ``AdidError`` text is ``adid returned <code> (<name>)``: the daemon ran to its end and
# reported a status. Any other text means the class is used for something else.
_STATUS_TEXT = re.compile(r"adid returned -?\d+ ")

# The emulator class and its status error, imported on first use so that this module (and
# its tests) load without the separately installed emulator. Tests replace both.
Adid: Any = None
AdidError: type[BaseException] | None = None


def _adid_class() -> Any:
    global Adid, AdidError  # noqa: PLW0603
    if Adid is None:
        module = importlib.import_module("macos_adi_emulator.adi")
        # Without the status class every emulator error discards the instance (the safe side).
        AdidError = getattr(module, "AdidError", None)
        Adid = module.Adid
    return Adid


def _is_status_error(err: BaseException) -> bool:
    """Return whether ``err`` is a status the emulated daemon returned after running to its end.

    Such an error leaves the daemon in a state it chose itself, so the instance stays usable.
    Everything else (an emulation fault, an unmapped access, a stop on the deadline, a bug in
    the harness) may have left the daemon half-updated. The exact type is required, not a
    subclass, so that a fault class derived from the status class still counts as a fault.
    """
    status = AdidError
    return status is not None and type(err) is status and _STATUS_TEXT.match(str(err)) is not None


def _binary_path(url: str | None = None) -> Path:
    # The adapter supplies an explicit path. No downloads or environment mutation.
    if not url:
        raise FileNotFoundError("Supply the supported CoreADI.x86_64 binary first")
    local = Path(url)
    if not local.is_file():
        raise FileNotFoundError("Supply the supported CoreADI.x86_64 binary first")
    if hashlib.sha256(local.read_bytes()).hexdigest() != _BINARY_SHA256:
        raise ValueError("The macOS ADI binary does not match the supported build")
    return local


class EmulatorError(RuntimeError):
    """The emulator could not run a call. The text never carries ADI state."""


class EmulatorTimeoutError(EmulatorError):
    """An emulator call did not finish within its deadline; the emulator was discarded.

    Deliberately not a ``TimeoutError``: callers such as the FindMy worker read
    ``TimeoutError`` as "my own timeout fired", which this is not.
    """


class EmulatorBusyError(EmulatorError):
    """A discarded emulator's thread is still running, so no new emulator is started yet."""


class EmulatorClosedError(EmulatorError):
    """The ADI instance was closed."""


class _Status:
    """A daemon status error together with the daemon state after it."""

    __slots__ = ("error", "files")

    def __init__(self, error: BaseException, files: dict[str, bytes]) -> None:
        self.error = error
        self.files = files


def _snapshot(emulator: Any) -> dict[str, bytes]:
    return {path: bytes(contents) for path, contents in emulator.stubs.files.items()}


class _EmulatorThread:
    """One daemon thread that builds, owns and runs one emulator, one job at a time.

    A Unicorn engine is not safe for concurrent use, and only this thread ever touches the
    emulator. Daemon thread: if the emulation cannot be stopped, the thread is abandoned and
    must not keep the interpreter (Home Assistant) from exiting. ``ThreadPoolExecutor`` is
    not used because its threads are joined at interpreter exit.
    """

    def __init__(self, build: Callable[[], Any]) -> None:
        self._build = build
        self._jobs: queue.SimpleQueue[tuple[Callable[[Any], Any], Future[Any]] | None] = queue.SimpleQueue()
        self._emulator: Any = None
        self._retired = False
        # Already running, so that cancelling a wrapping asyncio future cannot cancel it.
        self.finished: Future[None] = Future()
        self.finished.set_running_or_notify_cancel()
        self._thread = threading.Thread(target=self._serve, name="findmy-macos-adi", daemon=True)
        self._thread.start()

    @property
    def alive(self) -> bool:
        return self._thread.is_alive()

    def submit(self, job: Callable[[Any], Any]) -> Future[Any]:
        future: Future[Any] = Future()
        self._jobs.put((job, future))
        return future

    def request_stop(self) -> bool:
        """Ask a running emulation to return. Callable from any thread.

        Unicorn's own timer stops emulation with ``uc.emu_stop()``; the emulator keeps its
        engine at ``adid.harness.uc``. That is a private structure of a separately installed
        package, so it is reached defensively. If it is missing (another emulator release,
        or the daemon is still booting and no emulator object exists yet), nothing stops the
        emulation: the thread is abandoned and keeps running until the emulation returns on
        its own, possibly never.
        """
        engine = getattr(getattr(self._emulator, "harness", None), "uc", None)
        stop = getattr(engine, "emu_stop", None)
        if not callable(stop):
            return False
        try:
            stop()
        except Exception:  # noqa: BLE001  # the engine may be idle or already released
            return False
        return True

    def retire(self) -> None:
        """Stop the running job, if any, and end the thread once it returns. Idempotent."""
        if self._retired:
            return
        self._retired = True
        self.request_stop()
        self._jobs.put(None)

    def _serve(self) -> None:
        item = None
        try:
            while (item := self._jobs.get()) is not None and not self._retired:
                self._run(*item)
                item = None  # do not keep the finished job's result alive while idle
        finally:
            # Drop the emulator here, on the only thread that used it, and fail what is queued.
            self._emulator = None
            if item is not None:
                item[1].cancel()
            while True:
                try:
                    item = self._jobs.get_nowait()
                except queue.Empty:
                    break
                if item is not None:
                    item[1].cancel()
            self.finished.set_result(None)

    def _run(self, job: Callable[[Any], Any], future: Future[Any]) -> None:
        if not future.set_running_or_notify_cancel():
            return  # the caller gave up before the job started
        try:
            if self._emulator is None:
                self._emulator = self._build()
            result = job(self._emulator)
        except BaseException as err:  # noqa: BLE001  # handed to the awaiting caller
            future.set_exception(err)
        else:
            future.set_result(result)


def _retire_all(threads: list[_EmulatorThread]) -> None:
    for thread in threads:
        thread.retire()
    threads.clear()


class MacOSADI(BaseADI):
    """Run ADI calls through the synchronous macOS emulator in a thread of its own.

    The awaiting event loop is never blocked by emulation, and the await stays cancellable.
    Each call has a deadline. After a deadline, a cancellation during a call, or any error
    that is not a status of the emulated daemon, the emulator is discarded and never used or
    serialized again; the next call builds a fresh one from the last state known to be good.
    Use one instance from one event loop.
    """

    def __init__(self, identifier: str, adi_pb: bytes | None, url: str | None = None) -> None:
        """Initialize from an Anisette identity and saved ADI state.

        A damaged saved state raises ``ValueError``, ``KeyError`` or ``TypeError`` here,
        before any emulator exists. The emulator itself is built on first use, in its thread.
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
        self._current: _EmulatorThread | None = None
        self._discarded: _EmulatorThread | None = None
        # Threads to retire on close() or when the instance is collected without close().
        self._threads: list[_EmulatorThread] = []
        self._finalizer = weakref.finalize(self, _retire_all, self._threads)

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
        """Stop the emulator thread and drop the emulator. Idempotent; calls then fail.

        Does not wait: an idle thread ends at once, a running emulation is asked to stop.
        ``adi_pb`` keeps returning the last good state.
        """
        self._closed = True
        self._current = None
        self._finalizer()

    @override
    async def start_provisioning(
        self,
        spim: bytes,
        ds_id: int = _DEFAULT_DS_ID,
    ) -> CPIM:
        """Start provisioning and return Apple's client provisioning data."""
        signed = _signed_ds_id(ds_id)
        cpim, session = await self._call("start_provisioning", lambda adid: adid.start_provisioning(signed, spim))
        return CPIM(cpim, session)

    @override
    async def end_provisioning(
        self,
        session: int,
        persistent_token_metadata: bytes,
        trust_key: bytes,
    ) -> None:
        """Finish provisioning and save the resulting daemon state."""
        await self._call(
            "end_provisioning",
            lambda adid: adid.end_provisioning(session, persistent_token_metadata, trust_key),
        )

    @override
    async def is_machine_provisioned(self, ds_id: int = _DEFAULT_DS_ID) -> bool:
        """Return whether the ADI machine is provisioned."""
        signed = _signed_ds_id(ds_id)
        return await self._call("is_machine_provisioned", lambda adid: adid.is_machine_provisioned(signed))

    @override
    async def request_otp(self, ds_id: int = _DEFAULT_DS_ID) -> OneTimePassword:
        """Request an Anisette OTP and machine identifier."""
        signed = _signed_ds_id(ds_id)
        machine_id, otp = await self._call("request_otp", lambda adid: adid.request_otp(signed))
        return OneTimePassword(otp=otp, machine_id=machine_id)

    @property
    def routing_information(self) -> int | None:
        """The routing value returned by Apple during provisioning."""
        with self._state_lock:
            return self._routing_information

    async def set_idms_routing(self, routing_information: int) -> None:
        """Apply Apple's provisioning routing value to the ADI daemon."""
        signed = _signed_ds_id(_DEFAULT_DS_ID)
        await self._call(
            "set_idms_routing",
            lambda adid: adid.set_idms_routing(signed, routing_information),
            routing=routing_information,
        )

    async def _call(self, operation: str, job: Callable[[Any], Any], *, routing: int | None = None) -> Any:
        """Run ``job`` on the emulator thread within the deadline and keep the state it leaves."""

        def run(adid: Any) -> tuple[Any, dict[str, bytes]]:
            try:
                result = job(adid)
            except BaseException as err:
                if _is_status_error(err):
                    return _Status(err, _snapshot(adid)), {}
                raise
            return result, _snapshot(adid)

        async with self._turn:
            thread = await self._thread()
            result, files = await self._await(thread, thread.submit(run), operation)
            if thread is not self._current:
                # close() ran during the call, which asked the emulation to stop.
                msg = "The macOS ADI instance was closed"
                raise EmulatorClosedError(msg)
            if isinstance(result, _Status):
                self._keep(result.files, None)
                raise result.error
            self._keep(files, routing)
            return result

    async def _await(self, thread: _EmulatorThread, future: Future[Any], operation: str) -> Any:
        """Wait for a job within the deadline; discard the emulator if the job's effect is unknown."""
        deadline = asyncio.timeout(self._deadline)
        try:
            async with deadline:
                # Cancelling this await cancels a job that has not started; a running one
                # cannot be cancelled and is stopped through the engine instead.
                return await asyncio.wrap_future(future)
        except asyncio.CancelledError:
            if not future.cancelled():
                self._discard(thread)  # the call ran or is running: its effect is unknown
                raise
            task = asyncio.current_task()
            if task is not None and not task.cancelling():
                # Nobody cancelled this task: close() dropped the job before it started.
                msg = "The macOS ADI instance was closed"
                raise EmulatorClosedError(msg) from None
            raise
        except BaseException:
            # A deadline, or any error that is not a daemon status (those come back as results).
            self._discard(thread)
            if not deadline.expired():
                raise
            msg = f"The macOS ADI call {operation} did not finish within {self._deadline:g} s"
            raise EmulatorTimeoutError(msg) from None

    async def _thread(self) -> _EmulatorThread:
        """Return the emulator thread, starting one built from the last good state if needed."""
        if self._closed:
            msg = "The macOS ADI instance was closed"
            raise EmulatorClosedError(msg)
        if self._current is not None:
            return self._current
        previous = self._discarded
        if previous is not None and previous.alive:
            # At most one abandoned thread per instance: a second emulator next to one that
            # does not stop would only add another busy CPU core.
            try:
                async with asyncio.timeout(_STOP_GRACE):
                    await asyncio.wrap_future(previous.finished)
            except TimeoutError:
                msg = "A discarded macOS ADI emulator is still running after it was asked to stop"
                raise EmulatorBusyError(msg) from None
            if self._closed:
                msg = "The macOS ADI instance was closed"
                raise EmulatorClosedError(msg)
        self._discarded = None
        with self._state_lock:
            files = dict(self._good_files)
        binary, host_uuid = self._binary, self._host_uuid

        def build() -> Any:
            # Boots the emulated daemon on an empty file system, then injects the saved
            # files, as the emulator's own tools do.
            adid = _adid_class()(binary=binary, host_uuid=host_uuid)
            for path, contents in files.items():
                adid.stubs.files[path] = bytearray(contents)
            return adid

        thread = _EmulatorThread(build)
        self._threads.append(thread)
        self._current = thread
        return thread

    def _discard(self, thread: _EmulatorThread) -> None:
        """Never use or serialize this emulator again; ask a running emulation to stop."""
        thread.retire()
        if thread in self._threads:
            self._threads.remove(thread)
        if self._current is thread:
            self._current = None
            self._discarded = thread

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
