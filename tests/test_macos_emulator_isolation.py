# pyright: basic, reportAttributeAccessIssue=false
"""The macOS ADI emulator runs in a child process, with a deadline, and is killed after a fault.

These tests start real child processes from ``sys.executable``. The child imports a stand-in
``macos_adi_emulator`` package from ``tests/macos_stub`` (no Unicorn, no Apple binary), found
only through the parent's ``sys.path``, which the parent hands to the child. What the stand-in
does is chosen by the fake binary's bytes (the boot) and by the SPIM of ``start_provisioning``
(one call); see ``tests/macos_stub/good/macos_adi_emulator/adi.py``.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import itertools
import json
import logging
import os
import subprocess
import sys
import time
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from custom_components.findmy._vendor.anisette_macos import _emulator_child as wire
from custom_components.findmy._vendor.anisette_macos import macos

STUBS = Path(__file__).parent / "macos_stub"
SECRET = "secret-text-that-must-not-leave-the-child"
LOGGER = macos.__name__
# Long enough that no test should ever reach it.
SAFETY = 20.0


@pytest.fixture
def stub(monkeypatch):
    """Put the stand-in emulator on this process's sys.path only, like Home Assistant's deps."""
    monkeypatch.syspath_prepend(str(STUBS / "good"))


@pytest.fixture
def children(monkeypatch):
    """Every child built during the test; each must have ended and been reaped at teardown."""
    created = []

    class Recorded(macos._Child):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            created.append(self)

    monkeypatch.setattr(macos, "_Child", Recorded)
    yield created
    for child in created:
        child.retire("test over")
    for child in created:
        child.finished.result(SAFETY)
        if child._proc is not None:
            assert child._proc.returncode is not None
            if os.name != "nt":
                with pytest.raises(ChildProcessError):
                    os.waitpid(child._proc.pid, os.WNOHANG)  # already reaped: no zombie
        if child.workdir is not None:
            assert not Path(child.workdir).exists()


@pytest.fixture
def make_binary(tmp_path, monkeypatch):
    """Write a fake binary whose lines tell the stand-in what to do while booting."""

    def make(*boot: str) -> str:
        path = tmp_path / "CoreADI.x86_64"
        path.write_bytes(
            b"fake-macos-binary\n" + b"".join(f"boot={line}\n".encode() for line in boot)
        )
        monkeypatch.setattr(macos, "_BINARY_SHA256", hashlib.sha256(path.read_bytes()).hexdigest())
        return str(path)

    return make


@pytest.fixture
def adis(stub, children, make_binary):
    """Create instances that are closed at teardown, so no test leaves a process behind."""
    created = []

    def create(adi_pb=None, identifier="ADI-ID", binary=None, deadline=None):
        adi = macos.MacOSADI(identifier, adi_pb, binary or make_binary())
        if deadline is not None:
            adi._deadline = deadline
        created.append(adi)
        return adi

    yield create
    for adi in created:
        adi.close()


def files_of(adi):
    state = json.loads(adi.adi_pb)
    return {path: base64.b64decode(contents) for path, contents in state["files"].items()}


async def whoami(adi):
    return json.loads((await adi.start_provisioning(b"whoami")).cpim)


async def ended(child):
    await asyncio.wait_for(asyncio.wrap_future(child.finished), SAFETY)
    return child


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


# --- Normal calls ----------------------------------------------------------------------------


async def test_construction_starts_nothing(adis, children):
    adi = adis()
    assert json.loads(adi.adi_pb)["files"] == {}
    assert children == []
    assert adi.diagnostics()["child_running"] is False


async def test_calls_run_in_a_child_process_and_the_parent_imports_no_emulator(adis):
    before = set(sys.modules)
    adi = adis()
    assert await adi.is_machine_provisioned() is False
    otp = await adi.request_otp()
    assert (otp.otp, otp.machine_id) == (b"otp-1", b"machine")
    facts = await whoami(adi)
    assert facts["pid"] != os.getpid()
    assert "macos_adi_emulator" not in set(sys.modules) - before
    assert "unicorn" not in set(sys.modules) - before
    diagnostics = adi.diagnostics()
    assert diagnostics["isolation"] == "child process"
    assert diagnostics["child_running"] is True
    assert diagnostics["children_started"] == 1


async def test_state_round_trips_through_the_child(adis):
    adi = adis()
    await adi.end_provisioning(7, b"provisioned", b"tk")
    await adi.set_idms_routing(50660608)
    assert (await adi.request_otp()).otp == b"otp-1"
    host_uuid = (await whoami(adi))["host_uuid"]
    assert files_of(adi) == {"/adi.pb": b"provisioned", "/otp-count": b"1", "/routing": b"50660608"}
    assert adi.routing_information == 50660608

    restored = adis(adi.adi_pb)
    assert await restored.is_machine_provisioned() is True
    assert (await restored.request_otp()).otp == b"otp-2"  # the counter came back from the state
    assert (await whoami(restored))["host_uuid"] == host_uuid
    assert restored.routing_information == 50660608


async def test_saved_state_is_injected_into_the_new_emulator(adis):
    adi = adis(_state(routing_information=17106176))
    assert adi.routing_information == 17106176
    assert await adi.is_machine_provisioned() is True
    assert (await whoami(adi))["host_uuid"] == "00" * 16
    assert json.loads(adi.adi_pb) == json.loads(_state(routing_information=17106176))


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
async def test_damaged_saved_state_raises_at_construction(adis, children, adi_pb, error):
    with pytest.raises(error):
        adis(adi_pb)
    assert children == []


async def test_slow_call_does_not_block_other_tasks_on_the_loop(adis):
    adi = adis()
    await adi.request_otp()  # boot first
    ticks = []

    async def ticker():
        while True:
            ticks.append(time.monotonic())
            await asyncio.sleep(0.01)

    task = asyncio.create_task(ticker())
    await asyncio.sleep(0)
    await adi.start_provisioning(b"sleep:0.6")
    task.cancel()
    gaps = [b - a for a, b in itertools.pairwise(ticks)]
    assert len(gaps) > 20
    assert max(gaps) < 0.3  # blocking would show one gap of the whole 0.6 s call


async def test_concurrent_callers_are_serialised_in_call_order(adis, children):
    adi = adis()
    results = await asyncio.gather(adi.request_otp(), adi.request_otp(), adi.request_otp())
    assert [r.otp for r in results] == [b"otp-1", b"otp-2", b"otp-3"]
    assert len(children) == 1


# --- What crosses into the child -------------------------------------------------------------


async def test_secrets_travel_over_the_pipe_not_the_command_line_or_environment(adis, monkeypatch):
    monkeypatch.setenv("SUPERVISOR_TOKEN", "supervisor-secret")
    monkeypatch.setenv("PYTHONPATH", "/somewhere")
    started = []
    popen = subprocess.Popen

    def recording_popen(command, **kwargs):
        started.append((command, kwargs))
        return popen(command, **kwargs)

    monkeypatch.setattr(macos.subprocess, "Popen", recording_popen)
    adi = adis(_state())
    facts = await whoami(adi)

    ((command, kwargs),) = started
    assert command == [sys.executable, "-I", str(macos._CHILD_SCRIPT)]
    assert set(kwargs["env"]) <= set(macos._ENVIRONMENT)
    assert "00" * 16 not in " ".join(command)
    if sys.platform == "win32":
        assert kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW
    else:
        assert kwargs["start_new_session"] is True
    # What the child itself sees. The Windows venv launcher adds its own marker.
    assert set(facts["environment"]) - {"__PYVENV_LAUNCHER__"} <= set(macos._ENVIRONMENT)
    assert facts["argv"] == [str(macos._CHILD_SCRIPT)]


async def test_the_emulator_runs_exactly_the_bytes_that_were_hashed(adis, make_binary, children):
    """E-12: the child reads the binary once, checks it, and hands those bytes to the emulator."""
    original = make_binary()
    adi = adis(binary=original)
    facts = await whoami(adi)
    assert facts["binary_sha256"] == macos._BINARY_SHA256
    copy = Path(facts["binary_path"])
    assert copy != Path(original)
    assert copy.parent == Path(children[0].workdir)
    assert copy.parent.name.startswith("findmy-adi-")
    assert facts["binary_exists"] is False  # removed once the emulator had read it
    if os.name != "nt":
        assert copy.parent.stat().st_mode & 0o777 == 0o700


async def test_a_binary_replaced_after_the_check_is_refused_by_the_child(adis, make_binary):
    original = make_binary()
    adi = adis(binary=original)  # the parent's early check passes here
    await asyncio.to_thread(Path(original).write_bytes, b"other bytes")
    with pytest.raises(macos.EmulatorStartError, match="does not match the supported build"):
        await adi.request_otp()


async def test_the_child_finds_the_emulator_only_through_the_parents_sys_path(
    children, make_binary, monkeypatch
):
    adi = macos.MacOSADI("ADI-ID", None, make_binary())
    try:
        for _ in range(2):  # failing again, not a cached failure
            with pytest.raises(
                macos.EmulatorStartError,
                match=r"Importing the macOS ADI emulator failed \(ModuleNotFoundError\)",
            ):
                await adi.request_otp()
        monkeypatch.syspath_prepend(str(STUBS / "good"))
        assert (await adi.request_otp()).otp == b"otp-1"
        versions = adi.diagnostics()["versions"]
        assert isinstance(versions, dict)
        assert versions["macos-adi-emulator"] == "0.0.0+stand.in"
    finally:
        adi.close()


# --- Errors of the emulator ------------------------------------------------------------------


async def test_daemon_status_error_keeps_the_child_and_its_state(adis, children):
    adi = adis()
    pid = (await whoami(adi))["pid"]
    with pytest.raises(macos.EmulatorStatusError) as error:
        await adi.start_provisioning(b"status")
    assert (error.value.code, error.value.name) == (-45061, "kADIErrorNotProvisioned")
    assert str(error.value).endswith("adid returned -45061 (kADIErrorNotProvisioned)")
    assert files_of(adi) == {"/var/db/fpsd/adi/x": b"daemon-chose-this"}
    assert (await whoami(adi))["pid"] == pid
    assert len(children) == 1


@pytest.mark.parametrize("command", [b"raise", b"status-subclass", b"status-other-text"])
async def test_anything_but_an_exact_status_error_discards_the_child(adis, children, command):
    adi = adis()
    await adi.end_provisioning(7, b"provisioned", b"tk")
    good = adi.adi_pb
    with pytest.raises(macos.EmulatorFaultError) as error:
        await adi.start_provisioning(command)
    assert SECRET not in str(error.value)
    assert adi.adi_pb == good  # not the half-written state
    assert await adi.is_machine_provisioned() is True
    assert len(children) == 2
    await ended(children[0])
    assert children[0].killed
    assert adi.diagnostics()["children_discarded"] == 1


async def test_an_exception_in_the_emulator_names_its_type_and_place_but_not_its_text(adis, caplog):
    adi = adis()
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    with pytest.raises(macos.EmulatorFaultError) as error:
        await adi.start_provisioning(b"raise")
    assert error.value.error_type == "RuntimeError"
    assert error.value.where[-1].startswith("adi.py:")
    assert error.value.where[-1].endswith(" in _act")
    assert "RuntimeError during start_provisioning at adi.py:" in str(error.value)
    assert SECRET not in caplog.text


async def test_an_exception_while_booting_is_a_fault(adis, make_binary):
    adi = adis(binary=make_binary("raise"))
    with pytest.raises(
        macos.EmulatorFaultError, match="raised RuntimeError while booting"
    ) as error:
        await adi.request_otp()
    assert SECRET not in str(error.value)


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        (b"huge", "could not send the result of start_provisioning (ProtocolError)"),
        (b"object", "(TypeError)"),
    ],
)
async def test_a_result_that_cannot_be_sent_is_a_fault(adis, children, command, expected):
    adi = adis()
    with pytest.raises(macos.EmulatorFaultError) as error:
        await adi.start_provisioning(command)
    assert expected in str(error.value)
    assert (await adi.request_otp()).otp == b"otp-1"
    assert len(children) == 2


# --- Hangs and crashes -----------------------------------------------------------------------


@pytest.mark.parametrize("command", [b"hang", b"spin"])
async def test_a_hang_during_a_call_is_killed_on_the_deadline(adis, children, caplog, command):
    adi = adis(deadline=2.0)
    await adi.end_provisioning(7, b"provisioned", b"tk")
    good = adi.adi_pb
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    start = time.monotonic()
    with pytest.raises(
        macos.EmulatorTimeoutError, match="start_provisioning did not finish within 2 s"
    ) as error:
        await adi.start_provisioning(command)
    assert time.monotonic() - start < 4.0
    assert "provisioned" not in str(error.value)
    first = await ended(children[0])
    assert first.killed
    assert first.kill_reason == "deadline"
    exit_info = adi.diagnostics()["last_exit"]
    assert exit_info["killed_by_parent"] is True
    assert exit_info["kill_reason"] == "deadline"
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "killed on its deadline" in warnings[0].getMessage()
    assert adi.adi_pb == good
    assert await adi.is_machine_provisioned() is True
    assert len(children) == 2


async def test_a_hang_while_the_daemon_boots_is_killed_on_the_deadline(adis, make_binary, children):
    adi = adis(binary=make_binary("hang"), deadline=2.0)
    start = time.monotonic()
    with pytest.raises(macos.EmulatorTimeoutError):
        await adi.request_otp()
    assert time.monotonic() - start < 4.0
    child = await ended(children[0])
    assert child.killed
    assert child.workdir is not None
    assert not await asyncio.to_thread(Path(child.workdir).exists)  # the binary's copy is gone


@pytest.mark.parametrize("command", [b"exit", b"abort", b"segv"])
async def test_a_child_that_dies_hard_is_reported_and_replaced(adis, children, caplog, command):
    adi = adis()
    await adi.end_provisioning(7, b"provisioned", b"tk")
    good = adi.adi_pb
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    with pytest.raises(
        macos.EmulatorCrashedError, match="ended unexpectedly during start_provisioning"
    ) as error:
        await adi.start_provisioning(command)
    expected = {
        b"exit": ("exit code 9", 9, None),
        b"abort": ("exit code 3", 3, None) if os.name == "nt" else ("SIGABRT", -6, "SIGABRT"),
        b"segv": ("STATUS_ACCESS_VIOLATION", 0xC0000005, "STATUS_ACCESS_VIOLATION")
        if os.name == "nt"
        else ("SIGSEGV", -11, "SIGSEGV"),
    }[command]
    assert expected[0] in str(error.value)
    assert (error.value.exit_code, error.value.signal) == expected[1:]
    first = await ended(children[0])
    assert not first.killed
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "crashed" in warnings[0].getMessage()
    if command == b"segv":
        tail = adi.diagnostics()["stderr_tail"]
        assert any(
            line.startswith(("Fatal Python error", "Windows fatal exception")) for line in tail
        )
        assert any(line.startswith("  File ") and line.endswith(" in _act") for line in tail)
        # The report is made for a public issue: files by name, without their directories.
        frames = [line for line in tail if line.startswith("  File ")]
        assert not any("/" in line or "\\" in line for line in frames)
        assert any(line.startswith('  File "adi.py", line ') for line in frames)
    assert adi.adi_pb == good
    assert await adi.is_machine_provisioned() is True


async def test_the_child_ends_itself_when_a_job_runs_far_past_the_deadline(
    adis, children, monkeypatch
):
    monkeypatch.setattr(macos, "_self_limit", lambda _deadline: 1.0)
    adi = adis(deadline=SAFETY)
    await adi.request_otp()
    start = time.monotonic()
    with pytest.raises(macos.EmulatorCrashedError, match="ended itself") as error:
        await adi.start_provisioning(b"spin")
    assert time.monotonic() - start < 5.0
    assert error.value.exit_code == 1
    child = await ended(children[0])
    assert not child.killed
    assert any(line.startswith("Timeout (") for line in adi.diagnostics()["stderr_tail"])


async def test_printed_output_cannot_corrupt_the_protocol_and_is_withheld(adis, children, caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    adi = adis()
    assert (await adi.start_provisioning(b"print")).cpim == b"cpim"
    assert (await adi.request_otp()).otp == b"otp-1"
    adi.close()
    await ended(children[0])
    diagnostics = adi.diagnostics()
    # Python's print, a raw write to fd 1, a write to stderr and native code's standard output.
    assert diagnostics["stderr_withheld_lines"] >= 4
    assert SECRET not in json.dumps(diagnostics)
    assert SECRET not in caplog.text


# --- The pipe --------------------------------------------------------------------------------


async def test_the_child_exits_when_the_parent_closes_the_pipe_mid_job(adis, children):
    adi = adis(deadline=SAFETY)
    await adi.request_otp()
    child = children[0]
    task = asyncio.create_task(adi.start_provisioning(b"spin"))
    await asyncio.sleep(0.5)  # the job is running and holds the interpreter in a busy loop
    child._proc.stdin.close()
    assert await asyncio.to_thread(child._proc.wait, SAFETY) == wire.EXIT_DONE
    with pytest.raises(macos.EmulatorCrashedError, match="exit code 0"):
        await task
    assert not child.killed


def _raw_child() -> subprocess.Popen[bytes]:
    proc = subprocess.Popen(  # noqa: S603  # fixed command
        [sys.executable, "-I", str(macos._CHILD_SCRIPT)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=macos._child_environment(),
        **macos._popen_options(),
    )
    return cast("subprocess.Popen[bytes]", proc)


def frame(payload: bytes) -> bytes:
    return len(payload).to_bytes(4, "big") + payload


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        ((wire.MAX_MESSAGE + 1).to_bytes(4, "big"), "message too large"),
        (frame(b"{{{"), "not JSON"),
        ((10).to_bytes(4, "big") + b"{}", "truncated message"),
        (
            wire.encode_message({"type": "call", "op": "request_otp", "args": []}),
            "unexpected message",
        ),
        (wire.encode_message({"type": "boot", "sys_path": "not a list"}), "unexpected message"),
    ],
    ids=["oversized", "not-json", "truncated", "call-before-boot", "bad-boot"],
)
def test_malformed_input_ends_the_child_with_a_fixed_reason(data, reason):
    proc = _raw_child()
    try:
        assert proc.stdin is not None
        proc.stdin.write(data)
        proc.stdin.flush()
        if reason == "truncated message":
            proc.stdin.close()  # only the end of the pipe shows that the rest is missing
        proc.wait(SAFETY)  # the pipe stays open otherwise: the child ends on its own
        _, stderr = proc.communicate(timeout=SAFETY)
    finally:
        proc.kill()
    assert proc.returncode == wire.EXIT_PROTOCOL
    assert f"{wire.STDERR_PREFIX}malformed input from the parent ({reason})" in stderr.decode()


def test_a_child_whose_pipe_closes_before_any_message_exits_cleanly():
    proc = _raw_child()
    _, stderr = proc.communicate(b"", timeout=SAFETY)
    assert proc.returncode == wire.EXIT_DONE
    assert stderr == b""


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        ((wire.MAX_MESSAGE + 1).to_bytes(4, "big") + b"x", "message too large"),
        ((5).to_bytes(4, "big") + b"[1,2", "truncated message"),
        (frame(b"[1]"), "not a message"),
        (frame(b"\xff\xfe\xfd"), "not JSON"),
        (frame(b'{"type":"x","v":NaN}'), "not JSON"),
        (frame(b'{"type":"x","v":{"$b":1}}'), "bad bytes value"),
        (frame(b'{"type":"x","v":{"$b":"!!"}}'), "bad bytes value"),
        ((2).to_bytes(4, "big"), "truncated message"),
        (b"\x00\x00", "truncated message"),
    ],
)
def test_the_reader_refuses_malformed_messages(data, reason):
    stream = io.BytesIO(data)
    with pytest.raises(wire.ProtocolError, match=reason):
        wire.read_message(stream.read)


def test_messages_round_trip_with_bytes_and_refuse_what_the_format_lacks():
    message = {"type": "x", "files": {"/a": b"\x00\xff"}, "value": [b"1", 2, None, True]}
    stream = io.BytesIO(wire.encode_message(message))
    assert wire.read_message(stream.read) == {
        "type": "x",
        "files": {"/a": b"\x00\xff"},
        "value": [b"1", 2, None, True],
    }
    assert wire.read_message(stream.read) is None
    with pytest.raises(TypeError):
        wire.encode_message({"type": "x", "value": object()})
    with pytest.raises(TypeError):
        wire.encode_message({"type": "x", "value": float("nan")})
    with pytest.raises(wire.ProtocolError, match="too large"):
        wire.encode_message({"type": "x", "value": b"x" * wire.MAX_MESSAGE})


# --- Cancellation, close and start failures --------------------------------------------------


async def test_a_cancelled_await_returns_promptly_and_kills_the_child(adis, children):
    adi = adis(deadline=SAFETY)
    await adi.end_provisioning(7, b"provisioned", b"tk")
    start = time.monotonic()
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.5):  # the worker's own timeout, cancelling the await
            await adi.start_provisioning(b"hang")
    assert time.monotonic() - start < 2.0
    first = await ended(children[0])
    assert first.kill_reason == "cancelled"
    assert files_of(adi) == {"/adi.pb": b"provisioned"}
    assert (await adi.request_otp()).otp == b"otp-1"
    assert len(children) == 2


async def test_close_during_a_call_kills_the_child_and_keeps_the_last_good_state(adis, children):
    adi = adis(deadline=SAFETY)
    await adi.end_provisioning(7, b"provisioned", b"tk")
    good = adi.adi_pb
    task = asyncio.create_task(adi.start_provisioning(b"hang"))
    await asyncio.sleep(0.5)
    adi.close()
    with pytest.raises(macos.EmulatorClosedError):
        async with asyncio.timeout(SAFETY):
            await task
    child = await ended(children[0])
    assert child.killed
    assert child.kill_reason == "closed"
    assert adi.adi_pb == good


async def test_close_is_idempotent_and_later_calls_fail_cleanly(adis, children):
    adi = adis()
    await adi.end_provisioning(7, b"provisioned", b"tk")
    good = adi.adi_pb
    adi.close()
    adi.close()
    await ended(children[0])
    with pytest.raises(macos.EmulatorClosedError):
        await adi.request_otp()
    assert adi.adi_pb == good
    assert len(children) == 1
    assert adi.diagnostics()["closed"] is True


async def test_a_child_that_cannot_be_started_says_why(adis, monkeypatch, tmp_path):
    adi = adis()
    monkeypatch.setattr(sys, "executable", str(tmp_path / "no-python-here"))
    with pytest.raises(
        macos.EmulatorStartError, match=r"could not be started \(FileNotFoundError\)"
    ):
        await adi.request_otp()
    assert macos.emulator_import_failure(SAFETY) == "could not start (FileNotFoundError)"


async def test_no_new_child_while_a_killed_one_has_not_ended(adis, children, monkeypatch):
    monkeypatch.setattr(macos, "_STOP_GRACE", 0.1)
    adi = adis()
    with pytest.raises(macos.EmulatorFaultError):
        await adi.start_provisioning(b"raise")
    discarded = adi._discarded
    await ended(discarded)
    real = discarded.finished
    stuck: Future[None] = Future()
    stuck.set_running_or_notify_cancel()
    discarded.finished = stuck  # as if the kill had not ended it yet
    with pytest.raises(macos.EmulatorBusyError):
        await adi.request_otp()
    assert len(children) == 1
    stuck.set_result(None)
    discarded.finished = real
    assert (await adi.request_otp()).otp == b"otp-1"


# --- Diagnostics -----------------------------------------------------------------------------


async def test_diagnostics_are_plain_and_carry_no_state(adis, children):
    adi = adis(_state())
    assert (await adi.request_otp()).otp == b"otp-1"
    with pytest.raises(macos.EmulatorFaultError):
        await adi.start_provisioning(b"raise")
    diagnostics = adi.diagnostics()
    text = json.dumps(diagnostics)
    assert json.loads(text) == diagnostics
    assert "00" * 16 not in text
    assert base64.b64encode(b"saved").decode() not in text
    assert diagnostics["deadline_seconds"] == macos._CALL_DEADLINE
    assert diagnostics["children_started"] == 1
    assert diagnostics["children_discarded"] == 1
    assert diagnostics["last_operation"]["name"] == "start_provisioning"
    assert diagnostics["last_operation"]["outcome"] == "failed: EmulatorFaultError"
    assert "RuntimeError" in diagnostics["last_failure"]
    assert diagnostics["last_start"]["pid"] == children[0].pid
    assert diagnostics["versions"]["macos-adi-emulator"] == "0.0.0+stand.in"


def test_the_stderr_tail_keeps_only_lines_of_fixed_formats():
    tail = macos._StderrTail()
    safe = [
        "Fatal Python error: Segmentation fault",
        "Windows fatal exception: access violation",
        "Current thread 0x00007f00 (most recent call first):",
        "Thread 0x000037ec [findmy-adi-pipe] (most recent call first):",
        '  File "/x/adi.py", line 48 in _act',
        '  File "/x/adi.py", line 48, in _act',
        "Timeout (0:00:01)!",
        f"{wire.STDERR_PREFIX}uncaught ValueError",
    ]
    unsafe = [
        f"RuntimeError: {SECRET}",
        f"    raise RuntimeError({SECRET!r})",
        SECRET,
        f'  File "/x/adi.py", line 48 in _act {SECRET}',
    ]
    data = "\r\n".join([*safe, *unsafe]).encode() + b"\n" + b"x" * 5000 + b"\npartial"
    for start in range(0, len(data), 7):  # lines split across chunks
        tail.feed(data[start : start + 7])
    tail.close()
    assert tail.lines() == safe
    assert tail.withheld == len(unsafe) + 2  # the overlong line and the unterminated one
    assert tail.watchdog_fired


# --- The import check ------------------------------------------------------------------------


async def test_the_import_check_reports_versions_when_the_emulator_imports(stub, children):
    before = set(sys.modules)
    check = await asyncio.to_thread(macos.emulator_import_check, SAFETY)
    assert check.failure is None
    assert check.versions["macos-adi-emulator"] == "0.0.0+stand.in"
    assert set(check.versions) == {"macos-adi-emulator", "unicorn"}
    assert "macos_adi_emulator" not in set(sys.modules) - before
    (child,) = children
    assert child.finished.result(SAFETY) is None
    assert not child.killed  # it ended itself after answering
    assert child.exit_code == wire.EXIT_DONE


async def test_the_import_check_reports_a_missing_emulator_by_type(children):
    assert await asyncio.to_thread(macos.emulator_import_failure, SAFETY) == "ModuleNotFoundError"


async def test_the_import_check_reports_a_crash_while_importing(children, monkeypatch):
    monkeypatch.syspath_prepend(str(STUBS / "crash_on_import"))
    failure = await asyncio.to_thread(macos.emulator_import_failure, SAFETY)
    assert failure is not None
    assert failure.startswith("the check process ended (")


async def test_the_import_check_gives_up_on_a_hanging_import(children, monkeypatch):
    monkeypatch.syspath_prepend(str(STUBS / "hang_on_import"))
    start = time.monotonic()
    assert await asyncio.to_thread(macos.emulator_import_failure, 1.0) == "no answer within 1 s"
    assert time.monotonic() - start < 1.0 + macos._STOP_GRACE + 2
    (child,) = children
    assert child.finished.result(SAFETY) is None
    assert child.killed


# --- The in-process test seam ----------------------------------------------------------------


class FakeStatusError(Exception):
    """Stands in for the emulator's ``AdidError``."""


class FakeAdid:
    def __init__(self, *, binary, host_uuid) -> None:
        self.data = binary.read_bytes()
        self.host_uuid = host_uuid
        self.stubs = SimpleNamespace(files={})

    def is_machine_provisioned(self, ds_id):
        return "/adi.pb" in self.stubs.files

    def request_otp(self, ds_id):
        msg = "adid returned -45061 (kADIErrorNotProvisioned)"
        raise FakeStatusError(msg)


async def test_the_seam_runs_a_stand_in_in_this_process_through_the_same_code(
    make_binary, monkeypatch
):
    built = []

    def create(**kwargs):
        built.append(FakeAdid(**kwargs))
        return built[-1]

    module = SimpleNamespace(Adid=create, AdidError=FakeStatusError)
    monkeypatch.setattr(macos, "_IN_PROCESS_EMULATOR_FOR_TESTS", lambda: module)
    adi = macos.MacOSADI("ADI-ID", _state(), make_binary())
    try:
        assert await adi.is_machine_provisioned() is True
        assert built[0].stubs.files == {"/adi.pb": bytearray(b"saved")}
        assert built[0].data.startswith(b"fake-macos-binary")
        with pytest.raises(macos.EmulatorStatusError):
            await adi.request_otp()
        assert len(built) == 1  # a status keeps the emulator, as in the child
        diagnostics = adi.diagnostics()
        assert diagnostics["isolation"] == "in-process test stand-in"
        assert diagnostics["child_pid"] is None
        child = adi._current
    finally:
        adi.close()
    await ended(child)
    check = await asyncio.to_thread(macos.emulator_import_check, SAFETY)
    assert check.failure is None
