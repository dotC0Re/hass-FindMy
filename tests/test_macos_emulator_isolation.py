# pyright: basic, reportAttributeAccessIssue=false
"""The macOS ADI emulator runs in its own thread, with a deadline, and is discarded after a fault.

A fake emulator stands in for ``macos_adi_emulator.adi.Adid``: no Unicorn, no Apple binary.
It models what the integration relies on: ``stubs.files``, the ADI calls, the status error
``AdidError`` and the stop hook ``harness.uc.emu_stop()``.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import itertools
import json
import threading
import time
from types import SimpleNamespace

import pytest

from custom_components.findmy._vendor.anisette_macos import macos

# Long enough that no test should ever reach it; a fake that hangs gives up after it.
_SAFETY = 10.0


class FakeStatusError(Exception):
    """Stands in for the emulator's ``AdidError``."""


class FakeEngine:
    def __init__(self) -> None:
        self.stopped = threading.Event()

    def emu_stop(self) -> None:
        self.stopped.set()


class FakeAdid:
    def __init__(self, emulator, *, binary, host_uuid) -> None:
        self._emulator = emulator
        self.binary = binary
        self.host_uuid = host_uuid
        self.thread = threading.current_thread()
        self.stubs = SimpleNamespace(files={})
        self.harness = SimpleNamespace(uc=FakeEngine())
        self.otps = 0

    def _behave(self, name, default):
        behaviour = self._emulator.behaviour.pop(name, None) or self._emulator.always.get(name)
        return default() if behaviour is None else behaviour(self)

    def is_machine_provisioned(self, ds_id):
        return self._behave("is_machine_provisioned", lambda: "/adi.pb" in self.stubs.files)

    def start_provisioning(self, ds_id, spim):
        return self._behave("start_provisioning", lambda: (b"cpim", 7))

    def end_provisioning(self, session, ptm, tk):
        def default():
            self.stubs.files["/adi.pb"] = bytearray(b"provisioned")

        return self._behave("end_provisioning", default)

    def request_otp(self, ds_id):
        def default():
            self.otps += 1
            return b"machine", b"otp-%d" % self.otps

        return self._behave("request_otp", default)

    def set_idms_routing(self, ds_id, routing):
        return self._behave("set_idms_routing", lambda: None)


class FakeEmulator:
    """Builds fake emulators and lets a test choose the next result of a call."""

    def __init__(self) -> None:
        self.instances: list[FakeAdid] = []
        self.behaviour = {}  # used once, by the next call of that name
        self.always = {}  # used by every call of that name
        self.hanging = threading.Event()  # set once a hang has written its half result
        self.release = threading.Event()  # set at teardown, ends every hang

    def __call__(self, *, binary, host_uuid):
        adid = FakeAdid(self, binary=binary, host_uuid=host_uuid)
        self.instances.append(adid)
        return adid

    def hang(self, adid):
        """Write half a result, then spin until the engine is told to stop."""
        adid.stubs.files["/adi.pb"] = bytearray(b"half-written")
        self.hanging.set()
        deadline = time.monotonic() + _SAFETY
        while not adid.harness.uc.stopped.is_set() and not self.release.is_set():
            assert time.monotonic() < deadline
            time.sleep(0.005)
        return b"garbage", b"garbage"


@pytest.fixture
def binary(tmp_path, monkeypatch):
    path = tmp_path / "CoreADI.x86_64"
    path.write_bytes(b"fake-macos-binary")
    monkeypatch.setattr(macos, "_BINARY_SHA256", hashlib.sha256(path.read_bytes()).hexdigest())
    return str(path)


@pytest.fixture
def emulator(monkeypatch):
    fake = FakeEmulator()
    monkeypatch.setattr(macos, "Adid", fake)
    monkeypatch.setattr(macos, "AdidError", FakeStatusError)
    yield fake
    fake.release.set()


@pytest.fixture
def adis(binary, emulator):
    """Create instances that are closed at teardown, so no test leaves a thread behind."""
    created = []

    def create(adi_pb=None, identifier="ADI-ID"):
        adi = macos.MacOSADI(identifier, adi_pb, binary)
        created.append(adi)
        return adi

    yield create
    for adi in created:
        adi.close()


def files_of(adi):
    state = json.loads(adi.adi_pb)
    return {path: base64.b64decode(contents) for path, contents in state["files"].items()}


def finished(thread, timeout=_SAFETY):
    thread.finished.result(timeout)
    thread._thread.join(timeout)  # ``finished`` is set just before the thread returns
    return not thread.alive


async def test_construction_builds_no_emulator_and_imports_nothing(adis, emulator, monkeypatch):
    monkeypatch.setattr(macos, "Adid", None)
    imported = []
    monkeypatch.setattr(macos.importlib, "import_module", imported.append)
    adi = adis()
    assert json.loads(adi.adi_pb)["files"] == {}
    assert imported == []
    assert adi._threads == []


async def test_emulator_is_built_and_called_on_its_own_daemon_thread(adis, emulator):
    adi = adis()
    assert await adi.is_machine_provisioned() is False
    otp = await adi.request_otp()
    assert (otp.otp, otp.machine_id) == (b"otp-1", b"machine")
    (adid,) = emulator.instances
    assert adid.thread is not threading.current_thread()
    assert adid.thread.daemon


async def test_slow_call_does_not_block_other_tasks_on_the_loop(adis, emulator):
    adi = adis()

    def slow(adid):
        time.sleep(0.6)
        return b"machine", b"otp"

    emulator.behaviour["request_otp"] = slow
    ticks = []

    async def ticker():
        while True:
            ticks.append(time.monotonic())
            await asyncio.sleep(0.01)

    task = asyncio.create_task(ticker())
    await asyncio.sleep(0)
    await adi.request_otp()
    task.cancel()
    gaps = [b - a for a, b in itertools.pairwise(ticks)]
    assert len(gaps) > 20
    assert max(gaps) < 0.3  # blocking would show one gap of the whole 0.6 s call


async def test_cancelled_await_returns_promptly_and_instance_is_rebuilt(adis, emulator):
    adi = adis()
    await adi.end_provisioning(7, b"ptm", b"tk")
    emulator.behaviour["request_otp"] = emulator.hang
    start = time.monotonic()
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.1):  # the worker's own timeout, cancelling the await
            await adi.request_otp()
    assert time.monotonic() - start < 1.0
    first = emulator.instances[0]
    assert first.harness.uc.stopped.is_set()  # the cancellation asked the emulation to stop
    assert files_of(adi) == {"/adi.pb": b"provisioned"}  # not the half-written state

    otp = await adi.request_otp()
    assert otp.otp == b"otp-1"
    assert len(emulator.instances) == 2
    assert emulator.instances[1].stubs.files == {"/adi.pb": bytearray(b"provisioned")}
    assert emulator.instances[1].thread is not first.thread


async def test_deadline_fires_and_stops_the_emulation(adis, emulator):
    adi = adis()
    await adi.end_provisioning(7, b"ptm", b"tk")
    adi._deadline = 0.1
    emulator.behaviour["request_otp"] = emulator.hang
    start = time.monotonic()
    with pytest.raises(macos.EmulatorTimeoutError) as error:
        await adi.request_otp()
    assert time.monotonic() - start < 1.0
    assert "request_otp" in str(error.value)
    assert "provisioned" not in str(error.value)
    assert "half-written" not in str(error.value)
    assert emulator.instances[0].harness.uc.stopped.is_set()
    assert files_of(adi) == {"/adi.pb": b"provisioned"}
    assert await adi.is_machine_provisioned() is True
    assert len(emulator.instances) == 2


async def test_failed_call_leaves_the_last_good_state(adis, emulator):
    adi = adis()
    await adi.end_provisioning(7, b"ptm", b"tk")
    await adi.set_idms_routing(50660608)
    good = adi.adi_pb

    def fault(adid):
        adid.stubs.files["/adi.pb"] = bytearray(b"half-written")
        msg = "unmapped access at rip 0x1234"
        raise RuntimeError(msg)

    emulator.behaviour["end_provisioning"] = fault
    with pytest.raises(RuntimeError, match="unmapped access"):
        await adi.end_provisioning(8, b"ptm", b"tk")
    assert adi.adi_pb == good
    assert adi.routing_information == 50660608

    emulator.behaviour["set_idms_routing"] = fault
    with pytest.raises(RuntimeError):
        await adi.set_idms_routing(1)
    assert adi.adi_pb == good
    assert adi.routing_information == 50660608

    await adi.request_otp()
    assert len(emulator.instances) == 3  # every fault discarded its emulator
    assert emulator.instances[2].stubs.files == {"/adi.pb": bytearray(b"provisioned")}
    restored = adis(good)
    assert restored.adi_pb == good


async def test_new_instance_starts_again_empty_after_a_failure(adis, emulator):
    adi = adis()
    host_uuid = json.loads(adi.adi_pb)["host_uuid"]

    def fault(adid):
        adid.stubs.files["/adi.pb"] = bytearray(b"half-written")
        raise RuntimeError

    emulator.behaviour["start_provisioning"] = fault
    with pytest.raises(RuntimeError):
        await adi.start_provisioning(b"spim")
    assert json.loads(adi.adi_pb)["files"] == {}
    assert await adi.is_machine_provisioned() is False
    assert emulator.instances[1].stubs.files == {}
    assert emulator.instances[1].host_uuid.hex() == host_uuid


async def test_daemon_status_error_keeps_the_instance_and_its_state(adis, emulator):
    adi = adis()

    def status(adid):
        adid.stubs.files["/var/db/fpsd/adi/x"] = bytearray(b"daemon-chose-this")
        msg = "adid returned -45061 (kADIErrorNotProvisioned)"
        raise FakeStatusError(msg)

    emulator.behaviour["request_otp"] = status
    with pytest.raises(FakeStatusError, match="-45061"):
        await adi.request_otp()
    assert files_of(adi) == {"/var/db/fpsd/adi/x": b"daemon-chose-this"}
    await adi.request_otp()
    assert len(emulator.instances) == 1


@pytest.mark.parametrize(
    ("status_class", "error"),
    [
        (FakeStatusError, FakeStatusError("emulator ran out of heap")),  # not a status text
        (FakeStatusError, type("Derived", (FakeStatusError,), {})("adid returned -1 (x)")),
        (None, FakeStatusError("adid returned -45061 (kADIErrorNotProvisioned)")),
    ],
    ids=["other-text", "subclass", "no-status-class"],
)
async def test_anything_but_an_exact_status_error_discards(
    adis, emulator, monkeypatch, status_class, error
):
    monkeypatch.setattr(macos, "AdidError", status_class)
    adi = adis()

    def raise_error(adid):
        raise error

    emulator.behaviour["request_otp"] = raise_error
    with pytest.raises(FakeStatusError):
        await adi.request_otp()
    await adi.request_otp()
    assert len(emulator.instances) == 2


async def test_concurrent_callers_are_serialised(adis, emulator):
    adi = adis()
    lock = threading.Lock()
    running = []
    overlaps = []

    def call(adid):
        with lock:
            running.append(1)
            overlaps.append(len(running))
        time.sleep(0.05)
        with lock:
            running.pop()
        return b"machine", b"otp"

    emulator.always["request_otp"] = call
    results = await asyncio.gather(adi.request_otp(), adi.request_otp(), adi.request_otp())
    assert [r.otp for r in results] == [b"otp"] * 3
    assert overlaps == [1, 1, 1]
    assert len(emulator.instances) == 1


async def test_close_is_idempotent_and_later_calls_fail_cleanly(adis, emulator):
    adi = adis()
    await adi.end_provisioning(7, b"ptm", b"tk")
    (thread,) = adi._threads
    good = adi.adi_pb
    adi.close()
    adi.close()
    assert finished(thread)
    assert thread._emulator is None  # the emulator was dropped
    with pytest.raises(macos.EmulatorClosedError):
        await adi.request_otp()
    assert adi.adi_pb == good
    assert len(emulator.instances) == 1


async def test_close_during_a_call_stops_it_and_keeps_the_last_good_state(adis, emulator):
    adi = adis()
    await adi.end_provisioning(7, b"ptm", b"tk")
    good = adi.adi_pb
    emulator.behaviour["request_otp"] = emulator.hang
    task = asyncio.create_task(adi.request_otp())
    assert await asyncio.to_thread(emulator.hanging.wait, _SAFETY)
    adi.close()
    with pytest.raises(macos.EmulatorClosedError):
        async with asyncio.timeout(_SAFETY):
            await task
    assert emulator.instances[0].harness.uc.stopped.is_set()
    assert adi.adi_pb == good


async def test_an_emulation_that_cannot_be_stopped_is_abandoned_once(adis, emulator, monkeypatch):
    monkeypatch.setattr(macos, "_STOP_GRACE", 0.1)
    adi = adis()
    adi._deadline = 0.1
    unstoppable = threading.Event()

    def hang(adid):
        assert unstoppable.wait(_SAFETY)
        return b"machine", b"otp"

    def no_stop_hook(adid):
        adid.harness = None  # another emulator release: no engine to stop
        return hang(adid)

    emulator.behaviour["request_otp"] = no_stop_hook
    with pytest.raises(macos.EmulatorTimeoutError):
        await adi.request_otp()
    abandoned = adi._discarded
    assert abandoned is not None
    assert abandoned.alive
    assert abandoned._thread.daemon  # cannot keep Home Assistant from exiting
    # No second emulator next to the one still running.
    with pytest.raises(macos.EmulatorBusyError):
        await adi.request_otp()
    assert len(emulator.instances) == 1

    unstoppable.set()
    assert finished(abandoned)
    assert (await adi.request_otp()).otp == b"otp-1"
    assert len(emulator.instances) == 2


async def test_missing_emulator_fails_on_first_use_and_is_retried(adis, emulator, monkeypatch):
    monkeypatch.setattr(macos, "Adid", None)
    monkeypatch.setattr(macos, "AdidError", None)

    def missing(name):
        raise ModuleNotFoundError(name)

    monkeypatch.setattr(macos.importlib, "import_module", missing)
    adi = adis()
    with pytest.raises(ModuleNotFoundError):
        await adi.request_otp()
    with pytest.raises(ModuleNotFoundError):
        await adi.request_otp()

    module = SimpleNamespace(Adid=emulator, AdidError=FakeStatusError)
    monkeypatch.setattr(macos.importlib, "import_module", lambda name: module)
    assert (await adi.request_otp()).otp == b"otp-1"
    assert macos.AdidError is FakeStatusError


def _state(**changes):
    state = {
        "provider": "macos",
        "version": 1,
        "identifier": "ADI-ID",
        "host_uuid": "00" * 16,
        "routing_information": None,
        "files": {"/adi.pb": base64.b64encode(b"saved").decode()},
    }
    state.update(changes)
    return json.dumps(state).encode()


@pytest.mark.parametrize(
    ("adi_pb", "error"),
    [
        (b"not json", ValueError),
        (_state(provider="android"), ValueError),
        (_state(version=2), ValueError),
        (_state(identifier="OTHER"), ValueError),
        (_state(host_uuid="zz"), ValueError),
        (_state(host_uuid="00"), ValueError),
        (_state(host_uuid=None), TypeError),
        (_state(files=[]), ValueError),
        (_state(files={"/adi.pb": "not base64!"}), ValueError),
        (_state(files={"/adi.pb": 1}), TypeError),
        (_state(routing_information=True), ValueError),
        (_state(routing_information=1 << 64), ValueError),
        (
            json.dumps({"provider": "macos", "version": 1, "identifier": "ADI-ID"}).encode(),
            KeyError,
        ),
    ],
)
async def test_damaged_saved_state_raises_at_construction(adis, emulator, adi_pb, error):
    with pytest.raises(error):
        adis(adi_pb)
    assert emulator.instances == []


async def test_saved_state_is_injected_into_the_new_emulator(adis, emulator):
    adi = adis(_state(routing_information=17106176))
    assert adi.routing_information == 17106176
    assert await adi.is_machine_provisioned() is True
    (adid,) = emulator.instances
    assert adid.host_uuid == bytes(16)
    assert adid.stubs.files == {"/adi.pb": bytearray(b"saved")}
    assert json.loads(adi.adi_pb) == json.loads(_state(routing_information=17106176))
