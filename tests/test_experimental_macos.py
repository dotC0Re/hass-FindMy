# pyright: basic, reportAttributeAccessIssue=false, reportArgumentType=false, reportOptionalMemberAccess=false
"""Offline boundary tests: no Apple executable or account is required."""

from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import importlib
import importlib.metadata
import importlib.util
import json
import locale
import logging
import os
import plistlib
import stat
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from findmy import LoginState
from findmy.util.http import HttpResponse
from homeassistant import requirements as ha_requirements
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady
from homeassistant.util import package as pkg_util
from packaging.requirements import Requirement

from custom_components.findmy import account as account_module
from custom_components.findmy import config_flow
from custom_components.findmy import experimental_macos as mac
from custom_components.findmy._vendor.anisette_macos import _session, macos
from custom_components.findmy._vendor.anisette_macos._device import Device
from custom_components.findmy.gsa import APP_HEADERS

from .offline import install_network_guard


@pytest.fixture(autouse=True)
def network_guard(monkeypatch):
    attempts = install_network_guard(monkeypatch)
    yield
    assert not attempts


_emulator_installed = mac.emulator_installed
_emulator_import_failure = mac.emulator_import_failure


@pytest.fixture(autouse=True)
def emulator_missing(monkeypatch):
    monkeypatch.setattr(mac, "emulator_installed", lambda: False)


@pytest.fixture(autouse=True)
def emulator_importable(monkeypatch):
    # The emulator is never installed in this environment; tests of a failing import
    # replace this again.
    monkeypatch.setattr(mac, "emulator_import_failure", lambda: None)


@pytest.fixture
def binary(tmp_path, monkeypatch):
    path = tmp_path / "CoreADI.x86_64"
    path.write_bytes(b"fake-macos-binary")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    monkeypatch.setattr(mac, "BINARY_SHA256", digest)
    monkeypatch.setattr(macos, "_BINARY_SHA256", digest)
    return path


@pytest.fixture
def emulator(monkeypatch):
    instances = []

    def create(*, binary, host_uuid):
        daemon = MagicMock()
        daemon.host_uuid = host_uuid
        # A new daemon starts without files, as the real one does: whatever a restored
        # daemon holds was put there by the restore.
        daemon.stubs.files = {}
        daemon.is_machine_provisioned.return_value = True
        daemon.request_otp.return_value = (b"machine-id", b"otp")
        instances.append(daemon)
        return daemon

    monkeypatch.setattr(
        macos, "_IN_PROCESS_EMULATOR_FOR_TESTS", lambda: SimpleNamespace(Adid=create)
    )
    return instances


@pytest.fixture
def ha_installer(hass, monkeypatch, binary):
    """Home Assistant's real requirements manager, with the uv runs replaced.

    `runs` lists the requirements of each run in order. Set `fail` to the requirements that
    fail to install.
    """
    hass.config.skip_pip = False
    monkeypatch.setattr(mac, "binary_path", lambda _: binary)
    state = SimpleNamespace(runs=[], fail=set())

    def install(requirements, _kwargs):
        state.runs.append(list(requirements))
        failed = {req for req in requirements if req in state.fail}
        return set(requirements) - failed, failed

    monkeypatch.setattr(ha_requirements, "_install_requirements_if_missing", install)
    return state


def _manager(hass):
    return ha_requirements._async_get_manager(hass)


# --- The requirement ---------------------------------------------------------------------


def test_requirement_pins_archive_hash_and_parses_like_home_assistant_does():
    requirement = Requirement(mac.MACOS_REQUIREMENT)
    assert requirement.name == "macos-adi-emulator"
    assert requirement.url == (
        f"{mac._EMULATOR_ARCHIVE}#sha256={mac._EMULATOR_ARCHIVE_SHA256}"
        "&subdirectory=macOS-ADI-emulator"
    )
    assert len(mac._EMULATOR_ARCHIVE_SHA256) == 64
    int(mac._EMULATOR_ARCHIVE_SHA256, 16)
    # Home Assistant parses it, and never takes a URL requirement as installed.
    parsed = pkg_util.parse_requirement_safe(mac.MACOS_REQUIREMENT)
    assert parsed is not None
    assert parsed.name == "macos-adi-emulator"
    assert not pkg_util.is_installed(mac.MACOS_REQUIREMENT)
    # uv records the URL without the fragment in direct_url.json; that is what is compared.
    assert "#" not in mac._EMULATOR_ARCHIVE
    unicorn = Requirement(mac._UNICORN_REQUIREMENT)
    assert (unicorn.name, str(unicorn.specifier)) == ("unicorn", "==2.1.4")


# --- The binary --------------------------------------------------------------------------


def test_binary_rejects_missing_wrong_and_large_files_before_emulation(tmp_path):
    path = tmp_path / "CoreADI.x86_64"
    with pytest.raises(mac.MacOSBinaryError, match="Place the supported"):
        mac.validate_binary(path)
    path.write_bytes(b"wrong")
    with pytest.raises(mac.MacOSBinaryError, match="unsupported SHA-256"):
        mac.validate_binary(path)
    with path.open("wb") as file:
        file.truncate(33 * 1024 * 1024)
    with pytest.raises(mac.MacOSBinaryError, match="too large"):
        mac.validate_binary(path)


def test_binary_is_opened_once_and_hashed_from_the_bytes_that_were_size_checked(
    tmp_path, monkeypatch
):
    path = tmp_path / "CoreADI.x86_64"
    path.write_bytes(b"x" * 64)
    monkeypatch.setattr(mac, "_MAX_BINARY_SIZE", 16)
    real_fstat = os.fstat
    opened = []
    real_open = os.open

    def counting_open(*args, **kwargs):
        opened.append(args[0])
        return real_open(*args, **kwargs)

    def lying_fstat(fd):
        # A file that claims to be small (or grows after the check) is still read only up
        # to the limit plus one byte.
        result = real_fstat(fd)
        return os.stat_result((result.st_mode, *([0] * 5), 0, *([0] * 3)))

    monkeypatch.setattr(mac.os, "open", counting_open)
    monkeypatch.setattr(mac.os, "fstat", lying_fstat)
    with pytest.raises(mac.MacOSBinaryError, match="too large"):
        mac.validate_binary(path)
    assert opened == [path]

    # Exactly at the limit, the hash decides.
    path.write_bytes(b"y" * 16)
    monkeypatch.setattr(mac, "BINARY_SHA256", hashlib.sha256(b"y" * 16).hexdigest())
    mac.validate_binary(path)


def test_binary_must_be_a_regular_file(tmp_path, monkeypatch):
    with pytest.raises(mac.MacOSBinaryError):
        mac.validate_binary(tmp_path)  # a directory
    path = tmp_path / "CoreADI.x86_64"
    path.write_bytes(b"data")
    real_fstat = os.fstat

    def character_device(fd):
        result = real_fstat(fd)
        return os.stat_result((stat.S_IFCHR | 0o644, *tuple(result)[1:10]))

    monkeypatch.setattr(mac.os, "fstat", character_device)
    with pytest.raises(mac.MacOSBinaryError, match="not a regular file"):
        mac.validate_binary(path)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a POSIX FIFO")
def test_binary_check_does_not_block_on_a_fifo(tmp_path):
    path = tmp_path / "CoreADI.x86_64"
    os.mkfifo(path)  # pyright: ignore[reportAttributeAccessIssue]
    with pytest.raises(mac.MacOSBinaryError, match="not a regular file"):
        mac.validate_binary(path)


# --- The emulator preflight --------------------------------------------------------------


@pytest.mark.parametrize("provider", ["aniLocal", "aniRemote", mac.MACOS_TYPE])
async def test_only_experimental_restore_installs_emulator(hass, monkeypatch, binary, provider):
    hass.config.skip_pip = False
    install = AsyncMock()
    monkeypatch.setattr(mac, "async_process_requirements", install)
    monkeypatch.setattr(mac, "binary_path", lambda _: binary)
    monkeypatch.setattr(
        account_module, "async_ensure_anisette_libs", AsyncMock(return_value=binary)
    )

    await account_module.async_local_anisette_libs(hass, {"anisette": {"type": provider}})

    if provider == mac.MACOS_TYPE:
        assert install.await_args_list == [
            ((hass, "findmy", [mac.MACOS_REQUIREMENT]), {"is_built_in": False}),
            ((hass, "findmy", [mac._UNICORN_REQUIREMENT]), {"is_built_in": False}),
        ]
    else:
        install.assert_not_called()


async def test_installed_emulator_skips_the_installer_but_is_imported(hass, monkeypatch, binary):
    hass.config.skip_pip = False
    install = AsyncMock()
    imported = MagicMock(return_value=None)
    monkeypatch.setattr(mac, "async_process_requirements", install)
    monkeypatch.setattr(mac, "binary_path", lambda _: binary)
    monkeypatch.setattr(mac, "emulator_installed", lambda: True)
    monkeypatch.setattr(mac, "emulator_import_failure", imported)
    assert await mac.async_ensure_binary(hass) == binary
    install.assert_not_called()
    imported.assert_called_once()


@pytest.mark.parametrize(
    ("direct_url", "expected"),
    [
        (json.dumps({"url": mac._EMULATOR_ARCHIVE, "archive_info": {}}), True),
        (json.dumps({"url": "https://github.com/sacca97/os-findmy-e/archive/main.zip"}), False),
        ("not json", False),
        (json.dumps(["list"]), False),
        (None, False),
        ("missing", False),
    ],
)
def test_emulator_counts_as_installed_only_from_the_pinned_archive(
    monkeypatch, direct_url, expected
):
    def distribution(name):
        assert name == "macos-adi-emulator"
        if direct_url == "missing":
            raise importlib.metadata.PackageNotFoundError(name)
        return SimpleNamespace(read_text=lambda _file: direct_url)

    monkeypatch.setattr(importlib.metadata, "distribution", distribution)
    assert _emulator_installed() is expected


def test_import_check_passes_on_the_reason_of_the_child_process(monkeypatch):
    """The adapter does not import the emulator itself; the vendored check does, in a child."""
    versions = {"macos-adi-emulator": "0.1.0", "unicorn": "2.1.4"}
    answers = iter(
        [
            macos.ImportCheck("ModuleNotFoundError", {}, 0.1),
            macos.ImportCheck("the check process ended (SIGSEGV)", versions, 0.2),
            macos.ImportCheck(None, versions, 0.3),
        ]
    )
    monkeypatch.setattr(macos, "emulator_import_check", lambda: next(answers))

    def forbidden(name):
        msg = f"{name} was imported into this process"
        raise AssertionError(msg)

    monkeypatch.setattr(importlib, "import_module", forbidden)

    assert _emulator_import_failure() == "ModuleNotFoundError"
    assert _emulator_import_failure() == "the check process ended (SIGSEGV)"
    assert _emulator_import_failure() is None


@pytest.mark.skipif(
    importlib.util.find_spec("macos_adi_emulator") is not None,
    reason="the emulator is installed here; the test needs it missing",
)
def test_import_check_of_a_missing_emulator_runs_in_a_real_child_process(monkeypatch):
    """No stand-in: a child process is started, fails to import and says why."""
    monkeypatch.setattr(macos, "_IN_PROCESS_EMULATOR_FOR_TESTS", None)

    assert _emulator_import_failure() == "ModuleNotFoundError"
    assert "macos_adi_emulator" not in sys.modules


async def test_missing_binary_does_not_install_emulator(hass, monkeypatch):
    hass.config.skip_pip = False
    install = AsyncMock()
    monkeypatch.setattr(mac, "async_process_requirements", install)
    with pytest.raises(mac.MacOSBinaryError, match="Place the supported"):
        await mac.async_ensure_binary(hass)
    install.assert_not_called()


@pytest.mark.parametrize("switch", ["skip_pip", "skip_pip_packages"])
async def test_installing_switched_off_and_emulator_missing_is_an_emulator_error(
    hass, monkeypatch, binary, switch
):
    if switch == "skip_pip":
        hass.config.skip_pip = True
    else:
        hass.config.skip_pip = False
        hass.config.skip_pip_packages = ["macos-adi-emulator"]
    install = AsyncMock()
    monkeypatch.setattr(mac, "async_process_requirements", install)
    monkeypatch.setattr(mac, "binary_path", lambda _: binary)
    monkeypatch.setattr(mac, "emulator_import_failure", lambda: "ModuleNotFoundError")
    with pytest.raises(mac.MacOSEmulatorError, match=r"not installed.*not to install"):
        await mac.async_ensure_binary(hass)
    install.assert_not_called()


async def test_installing_switched_off_accepts_an_importable_emulator(hass, monkeypatch, binary):
    # Installed by hand, which the documentation describes for --skip-pip.
    hass.config.skip_pip = True
    install = AsyncMock()
    monkeypatch.setattr(mac, "async_process_requirements", install)
    monkeypatch.setattr(mac, "binary_path", lambda _: binary)
    assert await mac.async_ensure_binary(hass) == binary
    install.assert_not_called()


async def test_installing_switched_off_and_import_failing_names_the_case(hass, monkeypatch, binary):
    hass.config.skip_pip = True
    install = AsyncMock()
    monkeypatch.setattr(mac, "async_process_requirements", install)
    monkeypatch.setattr(mac, "binary_path", lambda _: binary)
    monkeypatch.setattr(mac, "emulator_installed", lambda: True)
    monkeypatch.setattr(mac, "emulator_import_failure", lambda: "ImportError")
    with pytest.raises(
        mac.MacOSEmulatorError, match=r"installed but cannot be imported \(ImportError\).*not to"
    ):
        await mac.async_ensure_binary(hass)
    install.assert_not_called()


@pytest.mark.parametrize("heals", [True, False])
async def test_installed_but_unimportable_emulator_is_installed_once_more(
    hass, monkeypatch, binary, heals
):
    hass.config.skip_pip = False
    install = AsyncMock()
    monkeypatch.setattr(mac, "async_process_requirements", install)
    monkeypatch.setattr(mac, "binary_path", lambda _: binary)
    monkeypatch.setattr(mac, "emulator_installed", lambda: True)
    results = iter(["OSError", None if heals else "OSError"])
    monkeypatch.setattr(mac, "emulator_import_failure", lambda: next(results))
    if heals:
        assert await mac.async_ensure_binary(hass) == binary
    else:
        with pytest.raises(mac.MacOSEmulatorError, match=r"cannot be imported \(OSError\)"):
            await mac.async_ensure_binary(hass)
    assert [call.args[2] for call in install.await_args_list] == [
        [mac.MACOS_REQUIREMENT],
        [mac._UNICORN_REQUIREMENT],
    ]


async def test_fresh_install_that_cannot_be_imported_is_not_retried(hass, monkeypatch, binary):
    hass.config.skip_pip = False
    install = AsyncMock()
    monkeypatch.setattr(mac, "async_process_requirements", install)
    monkeypatch.setattr(mac, "binary_path", lambda _: binary)
    monkeypatch.setattr(mac, "emulator_import_failure", lambda: "ImportError")
    data = {"anisette": {"type": mac.MACOS_TYPE}}
    with pytest.raises(ConfigEntryError, match=r"cannot be imported \(ImportError\)"):
        await account_module.async_local_anisette_libs(hass, data)
    assert install.await_count == 2  # the emulator, then the unicorn pin


async def test_emulator_install_failure_retries_account_restore(hass, ha_installer, binary):
    # Keep HA's real requirements manager, including its failed-install cache.
    ha_installer.fail = {mac.MACOS_REQUIREMENT}
    data = {"anisette": {"type": mac.MACOS_TYPE}}
    with pytest.raises(ConfigEntryNotReady, match="Could not install the optional"):
        await account_module.async_local_anisette_libs(hass, data)
    ha_installer.fail = set()
    assert await account_module.async_local_anisette_libs(hass, data) == binary
    assert ha_installer.runs == [
        [mac.MACOS_REQUIREMENT],
        [mac.MACOS_REQUIREMENT],
        [mac._UNICORN_REQUIREMENT],
    ]


async def test_failed_install_forgets_only_its_own_requirement(hass, ha_installer):
    _manager(hass).install_failure_history.add("other-integration==1.0")
    ha_installer.fail = {mac.MACOS_REQUIREMENT}
    with pytest.raises(mac.MacOSRequirementsError):
        await mac.async_ensure_binary(hass)
    assert _manager(hass).install_failure_history == {"other-integration==1.0"}


async def test_failed_installs_are_bounded_per_run(hass, ha_installer):
    ha_installer.fail = {mac.MACOS_REQUIREMENT}
    data = {"anisette": {"type": mac.MACOS_TYPE}}
    for _ in range(mac._MAX_FAILED_INSTALLS - 1):
        with pytest.raises(ConfigEntryNotReady, match="Could not install"):
            await account_module.async_local_anisette_libs(hass, data)
    with pytest.raises(ConfigEntryError, match="restarts"):
        await account_module.async_local_anisette_libs(hass, data)
    # The installer is not run again in this run of Home Assistant.
    with pytest.raises(mac.MacOSEmulatorError, match="restarts"):
        await mac.async_ensure_binary(hass)
    assert len(ha_installer.runs) == mac._MAX_FAILED_INSTALLS
    # Home Assistant's own refusal stays as well until it restarts.
    assert mac.MACOS_REQUIREMENT in _manager(hass).install_failure_history


async def test_changed_home_assistant_forgets_nothing_and_reaches_the_bound(
    hass, ha_installer, monkeypatch, caplog
):
    # Without the manager's key nothing can be forgotten: neither another integration's
    # failure nor this one's. Home Assistant then refuses at once until the bound is reached.
    monkeypatch.delattr(ha_requirements, "DATA_REQUIREMENTS_MANAGER")
    _manager(hass).install_failure_history.add("other-integration==1.0")
    ha_installer.fail = {mac.MACOS_REQUIREMENT}
    with caplog.at_level(logging.WARNING), pytest.raises(mac.MacOSRequirementsError):
        await mac.async_ensure_binary(hass)
    assert "Cannot reset" in caplog.text
    with pytest.raises(mac.MacOSRequirementsError):
        await mac.async_ensure_binary(hass)
    with pytest.raises(mac.MacOSEmulatorError, match="restarts"):
        await mac.async_ensure_binary(hass)
    assert ha_installer.runs == [[mac.MACOS_REQUIREMENT]]
    assert "other-integration==1.0" in _manager(hass).install_failure_history


async def test_concurrent_setups_run_a_failing_installer_once(hass, ha_installer):
    ha_installer.fail = {mac.MACOS_REQUIREMENT}
    results = await asyncio.gather(
        mac.async_ensure_binary(hass), mac.async_ensure_binary(hass), return_exceptions=True
    )
    assert all(isinstance(result, mac.MacOSRequirementsError) for result in results)
    assert ha_installer.runs == [[mac.MACOS_REQUIREMENT]]


async def test_concurrent_setups_install_once(hass, ha_installer, monkeypatch, binary):
    installed = []
    monkeypatch.setattr(mac, "emulator_installed", lambda: bool(installed))
    original = ha_requirements._install_requirements_if_missing

    def install(requirements, kwargs):
        installed.append(requirements)
        return original(requirements, kwargs)

    monkeypatch.setattr(ha_requirements, "_install_requirements_if_missing", install)
    assert await asyncio.gather(mac.async_ensure_binary(hass), mac.async_ensure_binary(hass)) == [
        binary,
        binary,
    ]
    assert ha_installer.runs == [[mac.MACOS_REQUIREMENT], [mac._UNICORN_REQUIREMENT]]


async def test_unicorn_pin_follows_every_emulator_install(hass, ha_installer):
    # The pin was installed earlier in this run, then the emulator's install failed. The
    # emulator's next install may upgrade unicorn, so the pin must run again after it.
    ha_installer.fail = {mac.MACOS_REQUIREMENT}
    _manager(hass).is_installed_cache.add(mac._UNICORN_REQUIREMENT)
    with pytest.raises(mac.MacOSRequirementsError):
        await mac.async_ensure_binary(hass)
    ha_installer.fail = set()
    await mac.async_ensure_binary(hass)
    assert ha_installer.runs == [
        [mac.MACOS_REQUIREMENT],
        [mac.MACOS_REQUIREMENT],
        [mac._UNICORN_REQUIREMENT],
    ]


async def test_failing_unicorn_pin_does_not_block_the_backend(hass, ha_installer, caplog):
    ha_installer.fail = {mac._UNICORN_REQUIREMENT}
    with caplog.at_level(logging.WARNING):
        await mac.async_ensure_binary(hass)
    assert "unicorn==2.1.4" in caplog.text
    assert mac._UNICORN_REQUIREMENT not in _manager(hass).install_failure_history


async def test_runtime_validates_mac_binary_and_never_downloads_android_bundle(hass, monkeypatch):
    ensure = AsyncMock(return_value=mac.binary_path(hass))
    legacy = AsyncMock(side_effect=AssertionError("must not use Android bundle"))
    monkeypatch.setattr(account_module, "async_ensure_binary", ensure)
    monkeypatch.setattr(account_module, "async_ensure_anisette_libs", legacy)
    data = {"anisette": {"type": mac.MACOS_TYPE}}
    assert await account_module.async_local_anisette_libs(hass, data) == mac.binary_path(hass)
    ensure.side_effect = mac.MacOSBackendError("missing binary")
    with pytest.raises(ConfigEntryError, match="missing binary"):
        await account_module.async_local_anisette_libs(hass, data)
    legacy.assert_not_called()


# --- The provider ------------------------------------------------------------------------


async def test_roundtrip_keeps_device_daemon_files_host_uuid_and_routing(binary, emulator):
    provider = mac.MacOSAnisetteProvider(binary)
    assert provider._session is not None
    provider._session.provision = AsyncMock(side_effect=AssertionError("must not provision"))
    await provider._adi.set_idms_routing(50660608)
    # What the provisioning leaves in the emulated daemon's file system.
    emulator[0].stubs.files["/adi.pb"] = bytearray(b"provisioning-secret")
    before = await provider.get_headers("ignored", "ignored")
    stored = provider.to_json()
    original = copy.deepcopy(stored)
    restored = mac.MacOSAnisetteProvider.from_json(stored, binary=binary)
    assert restored._session is not None
    restored._session.provision = AsyncMock(side_effect=AssertionError("must not provision"))
    after = await restored.get_headers("ignored", "ignored")
    assert restored.to_json() == original == stored
    for key in ("X-Mme-Device-Id", "X-Apple-I-MD-LU", "X-Apple-I-SRL-NO", "X-Apple-I-MD-RINFO"):
        assert before[key] == after[key]
    assert after["X-Apple-I-MD-RINFO"] == "50660608"
    assert emulator[0].host_uuid == emulator[1].host_uuid
    assert emulator[1].stubs.files == {"/adi.pb": b"provisioning-secret"}
    await provider.close()
    await restored.close()


def _damage(state, key, value):
    state = copy.deepcopy(state)
    if key.startswith("adi."):
        adi = json.loads(base64.b64decode(state["adi_pb"]))
        adi[key.removeprefix("adi.")] = value
        state["adi_pb"] = base64.b64encode(json.dumps(adi).encode()).decode()
    elif key.startswith("device."):
        if value is KeyError:
            del state["device"][key.removeprefix("device.")]
        else:
            state["device"][key.removeprefix("device.")] = value
    elif value is KeyError:
        del state[key]
    else:
        state[key] = value
    return state


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("type", "aniLocal", "Unsupported"),
        ("version", 2, "Unsupported"),
        ("device", "not-a-mapping", "Incomplete saved"),
        ("device", ["list"], "Incomplete saved"),
        ("device", KeyError, "Incomplete saved"),
        ("device.UUID", KeyError, "Incomplete saved"),
        ("device.serial", "", "Incomplete saved"),
        ("device.identifier", 7, "Incomplete saved"),
        ("adi_pb", KeyError, "Invalid saved macOS ADI"),
        ("adi_pb", None, "Invalid saved macOS ADI"),
        ("adi_pb", "not base64!", "Invalid saved macOS ADI"),
        ("adi_pb", base64.b64encode(b'{"provider":"android"}').decode(), "Invalid saved"),
        ("adi_pb", base64.b64encode(b"\xff not json").decode(), "Invalid saved macOS ADI"),
        ("adi_pb", base64.b64encode(b"[]").decode(), "Invalid saved macOS ADI"),
        ("adi.identifier", "another-device", "Invalid saved macOS ADI"),
        ("adi.version", 2, "Invalid saved macOS ADI"),
        ("adi.host_uuid", "abcd", "Invalid saved macOS ADI"),
        ("adi.host_uuid", "zz" * 16, "Invalid saved macOS ADI"),
        ("adi.host_uuid", None, "Invalid saved macOS ADI"),
        ("adi.files", [], "Invalid saved macOS ADI"),
        ("adi.files", {"/adi.pb": "not base64!"}, "Invalid saved macOS ADI"),
        ("adi.files", {"/adi.pb": 7}, "Invalid saved macOS ADI"),
        ("adi.routing_information", True, "Invalid saved macOS ADI"),
        ("adi.routing_information", -1, "Invalid saved macOS ADI"),
        ("adi.routing_information", "17106176", "Invalid saved macOS ADI"),
    ],
)
async def test_damaged_state_is_a_state_error_and_starts_no_emulator(
    binary, emulator, key, value, message
):
    provider = mac.MacOSAnisetteProvider(binary)
    state = _damage(provider.to_json(), key, value)
    await provider.close()
    with pytest.raises(mac.MacOSStateError, match=message) as error:
        mac.MacOSAnisetteProvider.from_json(state, binary=binary)
    # The emulator is built on first use; neither provider got that far.
    assert emulator == []
    assert "secret" not in str(error.value)


@pytest.mark.parametrize("state", [["list"], "not-a-path-that-exists.json", 7])
def test_saved_state_that_is_no_mapping_is_a_state_error(binary, emulator, state):
    with pytest.raises(mac.MacOSStateError):
        mac.MacOSAnisetteProvider.from_json(state, binary=binary)
    assert emulator == []


async def test_valid_state_restores_without_a_state_error(binary, emulator):
    provider = mac.MacOSAnisetteProvider(binary)
    state = provider.to_json()
    await provider.close()
    restored = mac.MacOSAnisetteProvider.from_json(state, binary=binary)
    # Restoring builds no emulator; the first call does, once.
    assert emulator == []
    _ = await restored.get_headers("ignored", "ignored")
    await restored.close()
    assert len(emulator) == 1


def test_restore_without_binary_path_is_a_binary_error(binary):
    with pytest.raises(mac.MacOSBinaryError):
        mac.MacOSAnisetteProvider.from_json({}, binary=None)
    data = {"type": "account", "anisette": {"type": mac.MACOS_TYPE}}
    with pytest.raises(mac.MacOSBinaryError):
        mac.MacOSAppleAccount.from_json(data, anisette_libs_path=None)


async def test_emulator_that_cannot_be_imported_is_an_emulator_error(binary, monkeypatch):
    def missing():
        msg = "macos_adi_emulator at /secret/path"
        raise ModuleNotFoundError(msg)

    monkeypatch.setattr(macos, "_IN_PROCESS_EMULATOR_FOR_TESTS", missing)
    # The emulator is imported by the first call, not when the provider is built.
    provider = mac.MacOSAnisetteProvider(binary)
    with pytest.raises(mac.MacOSEmulatorError, match=r"failed \(ModuleNotFoundError\)") as raised:
        _ = await provider.get_headers("ignored", "ignored")
    assert "secret" not in str(raised.value)
    await provider.close()


@pytest.mark.parametrize("error", [ValueError, KeyError, TypeError, RuntimeError])
async def test_emulator_that_does_not_start_is_an_emulator_error(
    binary, emulator, monkeypatch, error
):
    # Also when the saved state is valid: an error of the emulator is not damaged data.
    provider = mac.MacOSAnisetteProvider(binary)
    state = provider.to_json()
    await provider.close()

    def broken(**_kwargs):
        detail = "/secret/path"
        raise error(detail)

    monkeypatch.setattr(
        macos, "_IN_PROCESS_EMULATOR_FOR_TESTS", lambda: SimpleNamespace(Adid=broken)
    )
    for build in (lambda: mac.MacOSAnisetteProvider(binary), lambda: _restore(state, binary)):
        # Building the provider starts nothing; the first call boots the emulator.
        started = build()
        with pytest.raises(mac.MacOSEmulatorError, match="emulator failed") as raised:
            _ = await started.get_headers("ignored", "ignored")
        assert error.__name__ in str(raised.value)
        assert "secret" not in str(raised.value)
        await started.close()


def _restore(state, binary):
    return mac.MacOSAnisetteProvider.from_json(state, binary=binary)


async def test_provider_close_never_raises_and_the_account_closes_its_sessions(
    binary, emulator, monkeypatch, caplog
):
    account = mac.MacOSAppleAccount(mac.MacOSAnisetteProvider(binary))
    await account._gsa_http._get_session()
    await account._http._get_session()
    sessions = [account._gsa_http._session, account._http._session]

    async def boom(_self):
        msg = "close failed with /secret/path"
        raise ValueError(msg)

    monkeypatch.setattr(_session.ProvisioningSession, "close", boom)
    with caplog.at_level(logging.WARNING):
        await account.close()
    assert all(session is not None and session.closed for session in sessions)
    assert "ValueError" in caplog.text
    assert "secret" not in caplog.text
    await account._anisette.close()  # idempotent


async def test_closed_provider_refuses_headers(binary, emulator):
    provider = mac.MacOSAnisetteProvider(binary)
    await provider.close()
    with pytest.raises(mac.MacOSBackendError, match="closed"):
        await provider.get_headers("u", "d")


def _account_state(provider, **login):
    return {
        "type": "account",
        "ids": {"uid": "u", "devid": "d"},
        "account": {"username": None, "password": None, "info": None},
        "login": login or {"state": LoginState.LOGGED_OUT.value, "data": {}},
        "anisette": provider.to_json(),
    }


async def test_failed_account_restore_closes_the_provider(binary, emulator, monkeypatch):
    closed = []
    original = _session.ProvisioningSession.close

    async def spy(self):
        closed.append(self)
        await original(self)

    monkeypatch.setattr(_session.ProvisioningSession, "close", spy)
    provider = mac.MacOSAnisetteProvider(binary)
    data = _account_state(provider, state=99, data={})  # not a LoginState
    await provider.close()
    closed.clear()
    with pytest.raises(ValueError, match="99"):
        mac.MacOSAppleAccount.from_json(data, anisette_libs_path=binary)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert len(closed) == 1
    assert not mac._PENDING_CLOSES


def test_failed_account_restore_without_a_loop_marks_the_provider_closed(
    binary, emulator, monkeypatch
):
    built = []
    original = mac.MacOSAnisetteProvider.from_json

    def keep(val, /, *, binary):
        provider = original(val, binary=binary)
        built.append(provider)
        return provider

    provider = mac.MacOSAnisetteProvider(binary)
    data = _account_state(provider)
    del data["ids"]
    monkeypatch.setattr(mac.MacOSAnisetteProvider, "from_json", staticmethod(keep))
    with pytest.raises(KeyError):
        mac.MacOSAppleAccount.from_json(data, anisette_libs_path=binary)
    assert built[0]._session is None


async def test_account_restore_preserves_login_tokens_without_signing_in(binary, emulator):
    provider = mac.MacOSAnisetteProvider(binary)
    account = mac.MacOSAppleAccount(provider)
    account._username = "test@example.com"
    account._set_login_state(
        LoginState.LOGGED_IN,
        {"dsid": "123", "mobileme_data": {"tokens": {"searchPartyToken": "saved-token"}}},
    )
    data = account_module.without_password(account.to_json())
    original = copy.deepcopy(data)
    restored = mac.MacOSAppleAccount.from_json(data, anisette_libs_path=binary)
    assert restored.login_state is LoginState.LOGGED_IN
    assert restored.to_json() == original == data
    await restored.close()
    await account.close()


def test_reauth_reuses_macos_state_without_mutating_saved_session():
    stored = {
        "type": "account",
        "ids": {"uid": "uid", "devid": "devid"},
        "anisette": {"type": mac.MACOS_TYPE, "version": 1, "device": {"UUID": "saved"}},
        "login": {"state": LoginState.LOGGED_IN.value, "data": {"token": "keep"}},
    }
    original = copy.deepcopy(stored)
    identity = config_flow._reusable_identity(stored, None, experimental_macos=True)
    assert identity is not None
    assert identity["anisette"] == stored["anisette"]
    assert identity["login"] == {"state": LoginState.LOGGED_OUT.value, "data": {}}
    assert stored == original
    legacy = copy.deepcopy(stored)
    legacy["anisette"] = {"type": "aniLocal", "prov_data": "old-android-state"}
    assert config_flow._reusable_identity(legacy, None, experimental_macos=True) is None


async def test_provisioning_rejection_exposes_code_without_secrets():
    with pytest.raises(_session.ProvisioningError, match="-29003") as error:
        _session._check_status({"Status": {"ec": -29003, "em": "secret"}, "tk": "trust-secret"})
    assert "secret" not in str(error.value)


@pytest.mark.parametrize("fail_at_start", [True, False])
async def test_real_provisioning_checks_apple_status_before_reading_keys(fail_at_start):
    adi = MagicMock()
    adi.start_provisioning = AsyncMock(return_value=SimpleNamespace(cpim=b"cpim", session=7))
    adi.end_provisioning = AsyncMock()
    session = _session.ProvisioningSession(adi, Device())
    failure = {"Status": {"ec": -29003, "em": "sensitive-response"}}
    replies = [
        {
            "urls": {
                "midStartProvisioning": "https://gsa.apple.com/start",
                "midFinishProvisioning": "https://gsa.apple.com/finish",
            }
        },
        {"Response": failure if fail_at_start else {"spim": base64.b64encode(b"spim").decode()}},
        {"Response": failure},
    ]
    session._http.request = AsyncMock(
        side_effect=[
            httpx.Response(
                200,
                content=plistlib.dumps(data),
                request=httpx.Request("POST", "https://gsa.apple.com"),
            )
            for data in replies
        ]
    )
    try:
        with pytest.raises(_session.ProvisioningError, match="-29003") as error:
            await session.provision()
        assert "sensitive-response" not in str(error.value)
        adi.end_provisioning.assert_not_awaited()
    finally:
        await session.close()


async def test_provider_failure_does_not_expose_emulator_secrets(binary, emulator):
    provider = mac.MacOSAnisetteProvider(binary)
    assert provider._session is not None
    provider._session.request_otp = AsyncMock(side_effect=RuntimeError("provisioning-secret"))
    with pytest.raises(mac.MacOSBackendError) as error:
        await provider.get_headers("ignored", "ignored")
    assert type(error.value) is mac.MacOSBackendError  # after Apple may have been contacted
    assert "provisioning-secret" not in str(error.value)
    assert "RuntimeError" in str(error.value)
    await provider.close()


# --- The account's answers from Apple ----------------------------------------------------


def _mock_provider():
    provider = MagicMock()
    provider.close = AsyncMock()
    provider.client = "<Model> <Mac OS X;26.0;build> <AuthKit>"
    provider.user_agent = "akd/1.0 test-agent"
    provider.get_client_info.return_value = "<matching-device> <AOSKit>"
    provider.get_headers = AsyncMock(return_value={"X-Apple-I-MD": "otp"})
    provider.get_cpd = AsyncMock(
        return_value={
            "X-Apple-I-MD-LU": base64.b64encode(b"local-user").decode(),
            "X-Mme-Device-Id": "DEVICE-UUID",
            "X-Apple-I-MD": "one-otp",
        }
    )
    return provider


def _plist_reply(body, status=200):
    return HttpResponse(status, plistlib.dumps(body))


@pytest.mark.parametrize("au", [None, "secondaryAuth", "trustedDeviceSecondaryAuth"])
@pytest.mark.parametrize("hsc", [409, 200, None])
@pytest.mark.parametrize("operation", ["init", "complete"])
async def test_gsa_shares_provider_identity_and_normalizes_only_missing_2fa(au, hsc, operation):
    provider = _mock_provider()
    account = mac.MacOSAppleAccount(provider)
    status = {"ec": 0}
    if hsc is not None:
        status["hsc"] = hsc
    if au:
        status["au"] = au
    answer = {"Status": status, "spd": b"spd"}
    if operation == "init":
        answer |= {"sp": "s2k", "s": b"salt", "i": 1000, "B": b"B", "c": "cookie"}
    account._gsa_http.post = AsyncMock(return_value=_plist_reply({"Response": answer}))
    result = await account._gsa_request({"o": operation})
    normalized = operation == "complete" and hsc == 409
    assert result["Status"].get("au") == (
        au or ("trustedDeviceSecondaryAuth" if normalized else None)
    )
    provider.get_cpd.assert_awaited_once()
    sent = account._gsa_http.post.call_args.kwargs
    assert plistlib.loads(sent["data"])["Request"]["cpd"] == await provider.get_cpd()
    assert sent["headers"]["X-MMe-Client-Info"] == provider.client
    assert sent["headers"]["User-Agent"] == provider.user_agent
    assert sent["headers"].items() >= APP_HEADERS.items()
    assert (account._uid, account._devid) == ("local-user", "device-uuid")
    await account.close()


_INIT = {"Status": {"ec": 0}, "sp": "s2k", "s": b"salt", "i": 1000, "B": b"B", "c": "secret-c"}
_COMPLETE = {"Status": {"ec": 0, "hsc": 409}, "M2": b"m2", "spd": b"secret-spd"}


def _without(answer, key):
    return {name: value for name, value in answer.items() if name != key}


@pytest.mark.parametrize(
    ("operation", "body", "field"),
    [
        ("init", {}, "'Response'"),
        ("init", {"Response": ["secret"]}, "'Response'"),
        ("init", {"Response": {}}, "'Response.Status'"),
        ("complete", {"Response": {"Status": "secret"}}, "'Response.Status'"),
        ("init", {"Response": {"Status": {}}}, "'Status.ec'"),
        ("init", {"Response": {"Status": {"ec": "0"}}}, "'Status.ec'"),
        ("init", {"Response": {"Status": {"ec": False}}}, "'Status.ec'"),
        ("init", {"Response": {"Status": {"ec": -20101}}}, "'Status.em'"),
        ("complete", {"Response": {"Status": {"ec": 0, "au": 7}, "spd": b"x"}}, "'Status.au'"),
        ("init", {"Response": _without(_INIT, "sp")}, "'sp'"),
        ("init", {"Response": _INIT | {"sp": 7}}, "'sp'"),
        ("init", {"Response": _without(_INIT, "s")}, "'s'"),
        ("init", {"Response": _INIT | {"s": "secret-salt"}}, "'s'"),
        ("init", {"Response": _without(_INIT, "i")}, "'i'"),
        ("init", {"Response": _INIT | {"i": "1000"}}, "'i'"),
        ("init", {"Response": _INIT | {"i": 0}}, "'i'"),
        ("init", {"Response": _INIT | {"i": True}}, "'i'"),
        ("init", {"Response": _without(_INIT, "B")}, "'B'"),
        ("init", {"Response": _without(_INIT, "c")}, "'c'"),
        # A two-factor signal without the data it needs.
        ("complete", {"Response": _without(_COMPLETE, "spd")}, "'spd'"),
        ("complete", {"Response": _COMPLETE | {"spd": "secret-spd"}}, "'spd'"),
    ],
)
async def test_damaged_gsa_answer_names_the_step_and_field_only(operation, body, field):
    account = mac.MacOSAppleAccount(_mock_provider())
    account._gsa_http.post = AsyncMock(return_value=_plist_reply(body))
    try:
        with pytest.raises(mac.UnhandledProtocolError) as error:
            await account._gsa_request({"o": operation})
        assert f"the GSA sign-in ({operation})" in str(error.value)
        assert field in str(error.value)
        assert "secret" not in str(error.value)
    finally:
        await account.close()


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        (HttpResponse(503, b"<html>secret</html>"), "Error response for GSA request: 503"),
        (HttpResponse(200, b"<html><body>secret</body></html>"), "not a property list"),
        (HttpResponse(200, b"\x00\xff secret"), "not a property list"),
        (_plist_reply(["secret"]), "not a property list"),
    ],
)
async def test_gsa_answer_that_is_no_plist_is_a_protocol_error(reply, message):
    account = mac.MacOSAppleAccount(_mock_provider())
    account._gsa_http.post = AsyncMock(return_value=reply)
    try:
        with pytest.raises(mac.UnhandledProtocolError, match=message) as error:
            await account._gsa_request({"o": "init"})
        assert "secret" not in str(error.value)
        assert isinstance(error.value, config_flow._FLOW_ERRORS)
    finally:
        await account.close()


def _authenticated_account():
    account = mac.MacOSAppleAccount(_mock_provider())
    account._username = "test@example.com"
    account._set_login_state(LoginState.AUTHENTICATED, {"adsid": "adsid", "idms_pet": "pet"})
    return account


_DELEGATE = {"status": 0, "service-data": {"tokens": {"searchPartyToken": "token"}}}


async def test_mobileme_uses_provider_model_os_and_user_agent_and_accepts_zero_status():
    provider = _mock_provider()
    provider.user_agent = "akd/1.0 CFNetwork/test Darwin/test"
    account = mac.MacOSAppleAccount(provider)
    account._username = "test@example.com"
    account._set_login_state(LoginState.AUTHENTICATED, {"adsid": "adsid", "idms_pet": "pet"})
    response = {"dsid": "123", "delegates": {"com.apple.mobileme": _DELEGATE}}
    account._http.post = AsyncMock(return_value=_plist_reply(response))
    assert await account._login_mobileme() is LoginState.LOGGED_IN
    headers = account._http.post.call_args.kwargs["headers"]
    assert headers["X-Mme-Client-Info"] == "<matching-device> <AOSKit>"
    assert headers["User-Agent"] == "com.apple.iCloudHelper/282 CFNetwork/test Darwin/test"
    assert account._login_state_data["mobileme_data"]["tokens"]["searchPartyToken"] == "token"
    await account.close()


_ABSENT = object()


@pytest.mark.parametrize(
    ("top", "delegate", "result"),
    [
        (_ABSENT, 0, None),
        (0, 0, None),
        # The released library rejects this success; the earlier override accepted the next.
        (1, 0, "status 1: top message"),
        (0, 5, "status 5: delegate message"),
        (_ABSENT, 5, "status 5: delegate message"),
        (_ABSENT, _ABSENT, "status missing: delegate message"),
        (_ABSENT, False, "status of the wrong type"),
        (_ABSENT, "0", "status of the wrong type"),
        (False, 0, "status of the wrong type"),
    ],
)
async def test_mobileme_succeeds_only_if_delegate_and_answer_agree(top, delegate, result):
    mobileme = dict(_DELEGATE)
    mobileme["status-message"] = "delegate message"
    if delegate is _ABSENT:
        del mobileme["status"]
    else:
        mobileme["status"] = delegate
    body = {
        "dsid": "1",
        "status-message": "top message",
        "delegates": {"com.apple.mobileme": mobileme},
    }
    if top is not _ABSENT:
        body["status"] = top
    account = _authenticated_account()
    account._http.post = AsyncMock(return_value=_plist_reply(body))
    try:
        if result is None:
            assert await account._login_mobileme() is LoginState.LOGGED_IN
        else:
            with pytest.raises(mac.UnhandledProtocolError, match=result):
                await account._login_mobileme()
            assert account.login_state is LoginState.AUTHENTICATED
    finally:
        await account.close()


@pytest.mark.parametrize(
    ("extra", "delegates", "said"),
    [
        # No status at all: without the field this was "'delegates' is missing".
        ({"localizedError": "UNAUTHORIZED"}, None, "status missing: UNAUTHORIZED"),
        (
            {"localizedError": "SOME_CODE", "description": "Accept\nthe terms", "status": 1},
            None,
            "status 1: SOME_CODE (Accept the terms)",
        ),
        (
            {"localizedError": "SOME_CODE", "status": 1, "status-message": "No"},
            None,
            "status 1: No; SOME_CODE",
        ),
        # An answer that would pass otherwise.
        ({"localizedError": "SOME_CODE", "dsid": "1"}, _DELEGATE, "status missing: SOME_CODE"),
        # A description alone is not an error.
        ({"description": "text", "status": 1}, None, "status 1"),
    ],
)
async def test_mobileme_refusal_that_explains_itself_is_quoted(extra, delegates, said):
    body = dict(extra)
    if delegates is not None:
        body["delegates"] = {"com.apple.mobileme": delegates}
    account = _authenticated_account()
    account._http.post = AsyncMock(return_value=_plist_reply(body))
    try:
        with pytest.raises(mac.UnhandledProtocolError) as error:
            await account._login_mobileme()
        assert account.login_state is LoginState.AUTHENTICATED
    finally:
        await account.close()
    assert str(error.value) == f"com.apple.mobileme login failed with {said}"
    assert config_flow._is_mobileme_refusal(error.value)


async def test_mobileme_http_error_quotes_an_answer_of_apple():
    reply = HttpResponse(401, plistlib.dumps({"localizedError": "UNAUTHORIZED", "other": "secret"}))
    account = _authenticated_account()
    account._http.post = AsyncMock(return_value=reply)
    try:
        with pytest.raises(mac.UnhandledProtocolError) as error:
            await account._login_mobileme()
    finally:
        await account.close()
    assert str(error.value) == "Error response for MobileMe login: 401: UNAUTHORIZED"
    assert config_flow._is_mobileme_refusal(error.value)


async def test_mobileme_failure_keeps_apples_message_on_one_short_line():
    # XML cannot carry most control characters; line breaks and Unicode separators it can.
    message = "Account\nlocked" + chr(0x2028) + "by\tApple\r\n" + "x" * 500
    body = {"status": 5, "status-message": message}  # no delegates when all of it fails
    account = _authenticated_account()
    account._http.post = AsyncMock(return_value=_plist_reply(body))
    try:
        with pytest.raises(mac.UnhandledProtocolError) as error:
            await account._login_mobileme()
    finally:
        await account.close()
    text = str(error.value)
    assert text.startswith("com.apple.mobileme login failed with status 5: Account locked")
    assert text.isprintable()
    assert len(text) < len("com.apple.mobileme login failed with status 5: ") + 201
    assert text.endswith("…")


@pytest.mark.parametrize(
    ("body", "field"),
    [
        ({"status": 0, "dsid": "1"}, "'delegates'"),
        ({"status": 0, "dsid": "1", "delegates": ["secret"]}, "'delegates'"),
        ({"status": 0, "dsid": "1", "delegates": {}}, "'delegates.com.apple.mobileme'"),
        ({"dsid": "1", "delegates": {"com.apple.mobileme": "secret"}}, "'delegates.com.apple"),
        ({"delegates": {"com.apple.mobileme": _DELEGATE}}, "'dsid'"),
        ({"dsid": 123, "delegates": {"com.apple.mobileme": _DELEGATE}}, "'dsid'"),
        ({"dsid": "", "delegates": {"com.apple.mobileme": _DELEGATE}}, "'dsid'"),
        ({"dsid": "1", "delegates": {"com.apple.mobileme": {"status": 0}}}, "service-data"),
        (
            {"dsid": "1", "delegates": {"com.apple.mobileme": {"status": 0, "service-data": "s"}}},
            "service-data",
        ),
    ],
)
async def test_damaged_mobileme_answer_names_the_field_only(body, field):
    account = _authenticated_account()
    account._http.post = AsyncMock(return_value=_plist_reply(body))
    try:
        with pytest.raises(mac.UnhandledProtocolError) as error:
            await account._login_mobileme()
    finally:
        await account.close()
    assert "the MobileMe sign-in" in str(error.value)
    assert field in str(error.value)
    assert "secret" not in str(error.value)
    assert isinstance(error.value, config_flow._FLOW_ERRORS)


@pytest.mark.parametrize("status", [429, 503])
async def test_a_refused_request_is_told_apart_in_the_form(status):
    account = _authenticated_account()
    reply = HttpResponse(status, b"<html></html>")
    account._http.post = AsyncMock(return_value=reply)
    account._gsa_http.post = AsyncMock(return_value=reply)
    try:
        with pytest.raises(mac.UnhandledProtocolError) as sign_in:
            await account._gsa_request({"o": "init"})
        with pytest.raises(mac.UnhandledProtocolError) as mobileme:
            await account._login_mobileme()
    finally:
        await account.close()
    assert config_flow._refused_status(sign_in.value) == status
    assert config_flow._refused_status(mobileme.value) == status


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        (HttpResponse(401, b"<html>secret</html>"), "Error response for MobileMe login: 401"),
        (HttpResponse(200, b"<html><body>secret</body></html>"), "not a property list"),
    ],
)
async def test_mobileme_error_page_is_a_protocol_error(reply, message):
    account = _authenticated_account()
    account._http.post = AsyncMock(return_value=reply)
    try:
        with pytest.raises(mac.UnhandledProtocolError, match=message) as error:
            await account._login_mobileme()
    finally:
        await account.close()
    assert "secret" not in str(error.value)


async def test_missing_find_my_token_still_reaches_the_flow_as_the_librarys_key_error():
    mobileme = {"status": 0, "service-data": {"tokens": {}}}
    body = {"dsid": "1", "delegates": {"com.apple.mobileme": mobileme}}
    account = _authenticated_account()
    account._http.post = AsyncMock(return_value=_plist_reply(body))
    try:
        assert await account._login_mobileme() is LoginState.LOGGED_IN
        with pytest.raises(KeyError) as error:
            await account.fetch_raw_reports([])
    finally:
        await account.close()
    assert config_flow._is_missing_find_my_token(error.value)


# --- The provider and the emulator's process -----------------------------------------------


async def test_closing_the_provider_stops_the_emulator(binary, emulator):
    """The emulator runs apart from the provider (E-2) and must not outlive its account.

    Here it is the in-process stand-in; tests/test_macos_emulator_isolation.py proves the same
    for a real child process.
    """
    provider = mac.MacOSAnisetteProvider(binary)
    _ = await provider.get_headers("ignored", "ignored")
    child = provider._adi._current
    assert child is not None
    assert child.alive

    await provider.close()
    await asyncio.wait_for(asyncio.wrap_future(child.finished), 5)

    assert provider._adi._current is None
    # Closing again changes nothing, and a closed provider says so instead of starting anew.
    await provider.close()
    with pytest.raises(mac.MacOSBackendError, match="closed"):
        _ = await provider.get_headers("ignored", "ignored")
    assert len(emulator) == 1


async def test_refused_provisioning_reaches_the_user_in_the_sessions_words(binary, emulator):
    """Its text names the step and the problem already; it is quoted, not wrapped again."""
    provider = mac.MacOSAnisetteProvider(binary)
    assert provider._session is not None
    emulator_answer = "Finishing provisioning failed: Apple's answer has no 'ptm'"
    provider._session.is_provisioned = AsyncMock(return_value=False)
    provider._session.provision = AsyncMock(side_effect=_session.ProvisioningError(emulator_answer))

    with pytest.raises(mac.MacOSBackendError) as error:
        _ = await provider.get_headers("ignored", "ignored")

    assert type(error.value) is mac.MacOSBackendError  # Apple was contacted
    assert str(error.value) == f"Experimental macOS Anisette: {emulator_answer}"
    await provider.close()


async def test_emulator_deadline_is_an_emulator_error_with_its_own_text(binary, emulator):
    """The first use of the emulator in a call: nothing was sent to Apple yet."""
    provider = mac.MacOSAnisetteProvider(binary)
    assert provider._session is not None
    deadline = "The macOS ADI call is_machine_provisioned did not finish within 90 s"
    provider._session.is_provisioned = AsyncMock(side_effect=macos.EmulatorTimeoutError(deadline))

    with pytest.raises(mac.MacOSEmulatorError) as error:
        _ = await provider.get_headers("ignored", "ignored")

    assert str(error.value).startswith(f"The macOS ADI emulator failed ({deadline}) while it")
    assert "docs/EXPERIMENTAL_MACOS.md" in str(error.value)
    await provider.close()


# --- The locale sent to Apple (E-15) -------------------------------------------------------


@pytest.fixture
def host_locale(monkeypatch):
    def use(value):
        mac._host_locale.cache_clear()

        def getlocale(*_args):
            if isinstance(value, Exception):
                raise value
            return value

        monkeypatch.setattr(locale, "getlocale", getlocale)

    yield use
    mac._host_locale.cache_clear()


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        (("de_DE", "UTF-8"), "de_DE"),
        (("en_US", "UTF-8"), "en_US"),
        (("pt_BR", "ISO8859-1"), "pt_BR"),
        (("fil_PH", "UTF-8"), "fil_PH"),
        (("C", "UTF-8"), "en_US"),  # LANG=C.UTF-8 in a container
        (("C", None), "en_US"),
        ((None, None), "en_US"),
        (("German_Germany", "cp1252"), "en_US"),  # a Windows locale name
        (("de", "UTF-8"), "en_US"),  # no region
        (("DE_de", "UTF-8"), "en_US"),
        (("de_DE.UTF-8", None), "en_US"),
        (("de_DE\nX-Injected: 1", None), "en_US"),
        (ValueError("unknown locale: x"), "en_US"),
    ],
    ids=repr,
)
async def test_locale_sent_to_apple_is_the_hosts_only_in_the_form_language_region(
    binary, emulator, host_locale, host, expected
):
    host_locale(host)
    provider = mac.MacOSAnisetteProvider(binary)
    headers = await provider.get_headers("ignored", "ignored")
    assert headers["X-Apple-Locale"] == headers["loc"] == expected
    await provider.close()


async def test_locale_is_computed_once(binary, emulator, host_locale, monkeypatch):
    host_locale(("de_DE", "UTF-8"))
    provider = mac.MacOSAnisetteProvider(binary)
    first = await provider.get_headers("ignored", "ignored")
    hits = mac._host_locale.cache_info().hits
    monkeypatch.setattr(locale, "getlocale", lambda *_args: ("fr_FR", "UTF-8"))
    second = await provider.get_headers("ignored", "ignored")
    assert first["loc"] == second["loc"] == "de_DE"
    assert mac._host_locale.cache_info().hits > hits
    await provider.close()


# --- The status record of the provider -----------------------------------------------------


async def test_status_of_a_new_provider_that_is_already_provisioned(binary, emulator):
    provider = mac.MacOSAnisetteProvider(binary)
    assert provider.status == mac.MacOSProviderStatus(restored=False)
    _ = await provider.get_headers("ignored", "ignored")
    status = provider.status
    assert status.restored is False
    assert status.provisioned is True
    assert (status.provisionings, status.header_requests, status.header_failures) == (0, 1, 0)
    assert status.last_header_at is not None
    assert status.last_header_at.tzinfo is not None
    assert status.last_header_duration is not None
    assert status.last_failure is None
    await provider.close()


async def test_status_counts_a_provisioning_and_its_duration(binary, emulator):
    provider = mac.MacOSAnisetteProvider(binary)
    provider._session.is_provisioned = AsyncMock(return_value=False)
    provider._session.provision = AsyncMock()
    _ = await provider.get_headers("ignored", "ignored")
    _ = await provider.get_headers("ignored", "ignored")
    status = provider.status
    assert status.provisioned is True
    assert status.provisionings == 2  # the stand-in says "not provisioned" both times
    assert status.last_provisioning_duration is not None
    assert status.header_requests == 2
    await provider.close()


async def test_status_of_a_restored_provider_says_so(binary, emulator):
    provider = mac.MacOSAnisetteProvider(binary)
    state = provider.to_json()
    await provider.close()
    restored = mac.MacOSAnisetteProvider.from_json(state, binary=binary)
    assert restored.status.restored is True
    assert restored.status.provisioned is None  # the emulator has not been asked yet
    await restored.close()


APPLE_503 = "Starting provisioning failed: Apple answered with HTTP 503"


@pytest.mark.parametrize(
    ("failure", "step", "text"),
    [
        (
            _session.ProvisioningError(APPLE_503),
            "provisioning",
            f"Experimental macOS Anisette: {APPLE_503}",
        ),
        (
            ValueError("secret detail"),
            "provisioning",
            "Experimental macOS Anisette failed during provisioning: ValueError",
        ),
    ],
    ids=["apple", "other"],
)
async def test_status_keeps_the_latest_failure_with_a_fixed_text(
    binary, emulator, failure, step, text
):
    provider = mac.MacOSAnisetteProvider(binary)
    provider._session.is_provisioned = AsyncMock(return_value=False)
    provider._session.provision = AsyncMock(side_effect=failure)
    with pytest.raises(mac.MacOSBackendError):
        _ = await provider.get_headers("ignored", "ignored")
    status = provider.status
    assert status.header_failures == 1
    assert status.header_requests == 0
    assert status.provisioned is False
    assert status.last_failure is not None
    assert (status.last_failure.step, status.last_failure.text) == (step, text)
    assert status.last_failure.at.tzinfo is not None
    assert "secret" not in status.last_failure.text
    # The next success leaves the failure in place: it is the latest one.
    provider._session.provision = AsyncMock()
    _ = await provider.get_headers("ignored", "ignored")
    assert provider.status.header_requests == 1
    assert provider.status.last_failure == status.last_failure
    await provider.close()


async def test_status_names_the_emulator_step_and_the_one_time_password_step(binary, emulator):
    provider = mac.MacOSAnisetteProvider(binary)
    provider._session.is_provisioned = AsyncMock(side_effect=RuntimeError("secret"))
    with pytest.raises(mac.MacOSEmulatorError):
        _ = await provider.get_headers("ignored", "ignored")
    assert provider.status.last_failure.step == "emulator start"
    assert provider.status.last_failure.text.startswith(
        "The macOS ADI emulator failed (RuntimeError)"
    )
    provider._session.is_provisioned = AsyncMock(return_value=True)
    provider._session.request_otp = AsyncMock(side_effect=OSError("secret"))
    with pytest.raises(mac.MacOSBackendError):
        _ = await provider.get_headers("ignored", "ignored")
    assert provider.status.last_failure.step == "one-time password"
    assert provider.status.header_failures == 2
    await provider.close()


# --- Debug lines ---------------------------------------------------------------------------


def _assert_provider_log_is_clean(text, provider, binary):
    device = provider._device
    for secret in (
        device.device_uuid,
        device.local_user_uuid,
        device.adi_id,
        device.serial,
        base64.b64encode(device.local_user_uuid.encode()).decode(),
        base64.b64encode(b"otp").decode(),
        base64.b64encode(b"machine-id").decode(),
        str(binary.parent),
    ):
        assert secret not in text


async def test_debug_log_of_the_provider_has_steps_and_durations_but_no_identity(
    binary, emulator, caplog
):
    with caplog.at_level(logging.DEBUG, logger=mac.__name__):
        provider = mac.MacOSAnisetteProvider(binary)
        provider._session.is_provisioned = AsyncMock(return_value=False)
        provider._session.provision = AsyncMock()
        _ = await provider.get_headers("ignored", "ignored", with_client_info=True)
        state = provider.to_json()
        restored = mac.MacOSAnisetteProvider.from_json(state, binary=binary)

    text = caplog.text
    assert "made a new identity" in text
    assert "macOS ADI binary: found, 17 bytes, SHA-256 matches: True" in text
    assert "device provisioned: False" in text
    assert "provisioning the device with Apple" in text
    assert "provisioning finished after" in text
    assert "headers made in" in text
    assert "with client info: True" in text
    assert "restored a saved identity, daemon state" in text
    _assert_provider_log_is_clean(text, provider, binary)
    await provider.close()
    await restored.close()


async def test_debug_log_of_a_failed_header_request(binary, emulator, caplog):
    provider = mac.MacOSAnisetteProvider(binary)
    provider._session.is_provisioned = AsyncMock(return_value=False)
    provider._session.provision = AsyncMock(
        side_effect=_session.ProvisioningError(
            "Starting provisioning failed: Apple rejected it (code -1)"
        )
    )
    with caplog.at_level(logging.DEBUG, logger=mac.__name__), pytest.raises(mac.MacOSBackendError):
        _ = await provider.get_headers("ignored", "ignored")
    assert "header request failed during provisioning after" in caplog.text
    assert "Apple rejected it (code -1)" in caplog.text
    _assert_provider_log_is_clean(caplog.text, provider, binary)
    await provider.close()


def test_debug_log_of_the_binary_check_names_no_path(tmp_path, binary, caplog):
    with caplog.at_level(logging.DEBUG, logger=mac.__name__):
        mac.validate_binary(binary)
        with pytest.raises(mac.MacOSBinaryError):
            mac.validate_binary(tmp_path / "missing")
        binary.write_bytes(b"other")
        with pytest.raises(mac.MacOSBinaryError):
            mac.validate_binary(binary)
    assert "found, 17 bytes, SHA-256 matches: True" in caplog.text
    assert "not found or not readable (FileNotFoundError)" in caplog.text
    assert "found, 5 bytes, SHA-256 matches: False" in caplog.text
    assert str(tmp_path) not in caplog.text


async def test_debug_log_of_the_preflight_follows_each_install(hass, ha_installer, caplog):
    ha_installer.fail = {mac.MACOS_REQUIREMENT}
    with caplog.at_level(logging.DEBUG, logger=mac.__name__):
        with pytest.raises(mac.MacOSRequirementsError):
            await mac.async_ensure_binary(hass)
        ha_installer.fail = set()
        await mac.async_ensure_binary(hass)
    text = caplog.text
    assert "macOS preflight: checking the binary, then the emulator" in text
    assert "installed from the pinned archive: False; installing is disabled: False" in text
    assert "install attempt 1 (failed so far: 0 of at most 3) started" in text
    assert "install attempt 1 failed after" in text
    assert "install attempt 2 (failed so far: 1 of at most 3) started" in text
    assert "install attempt 2 succeeded after" in text
    assert "unicorn held at" in text
    assert "macOS preflight: passed" in text
    assert str(hass.config.config_dir) not in text


async def test_preflight_status_counts_failures_and_keeps_the_fixed_text(hass, ha_installer):
    assert mac.preflight_status(hass) == mac.PreflightStatus(0, 3, None)
    ha_installer.fail = {mac.MACOS_REQUIREMENT}
    for _ in range(3):
        with pytest.raises(mac.MacOSBackendError):
            await mac.async_ensure_binary(hass)
    status = mac.preflight_status(hass)
    assert status.failed_installs == 3
    assert status.last_install_failure is not None
    assert status.last_install_failure.startswith(
        "Installing the optional macOS ADI emulator failed 3"
    )


# --- certifi (rest of E-1) -----------------------------------------------------------------


@pytest.fixture
def certifi_upgrade(hass, ha_installer, monkeypatch):
    """The emulator's install upgrades certifi, as `uv pip install --upgrade` may."""
    versions = {"certifi": "2025.4.26", "unicorn": "2.1.4", "macos-adi-emulator": "0.1.0"}
    monkeypatch.setattr(mac, "installed_version", versions.get)
    recorded = ha_requirements._install_requirements_if_missing

    def install(requirements, kwargs):
        for requirement in requirements:
            if requirement == mac.MACOS_REQUIREMENT:
                versions["certifi"] = "2026.1.1"
            elif requirement.startswith("certifi=="):
                versions["certifi"] = requirement.removeprefix("certifi==")
        return recorded(requirements, kwargs)

    monkeypatch.setattr(ha_requirements, "_install_requirements_if_missing", install)
    return versions


async def test_certifi_is_put_back_after_the_emulator_upgraded_it(
    hass, ha_installer, certifi_upgrade, caplog
):
    with caplog.at_level(logging.DEBUG, logger=mac.__name__):
        await mac.async_ensure_binary(hass)
    assert ha_installer.runs == [
        [mac.MACOS_REQUIREMENT],
        [mac._UNICORN_REQUIREMENT],
        ["certifi==2025.4.26"],
    ]
    assert certifi_upgrade["certifi"] == "2025.4.26"
    assert "changed certifi from 2025.4.26 to 2026.1.1, putting it back" in caplog.text
    assert "certifi is at 2025.4.26 again" in caplog.text


async def test_certifi_that_stayed_is_not_installed_again(hass, ha_installer, monkeypatch):
    monkeypatch.setattr(mac, "installed_version", lambda name: "2025.4.26")
    await mac.async_ensure_binary(hass)
    assert ha_installer.runs == [[mac.MACOS_REQUIREMENT], [mac._UNICORN_REQUIREMENT]]


async def test_certifi_that_was_not_installed_is_left_alone(hass, ha_installer, monkeypatch):
    monkeypatch.setattr(
        mac,
        "installed_version",
        lambda name: "2026.1.1" if name == "certifi" and ha_installer.runs else None,
    )
    await mac.async_ensure_binary(hass)
    assert ha_installer.runs == [[mac.MACOS_REQUIREMENT], [mac._UNICORN_REQUIREMENT]]


async def test_failing_certifi_hold_warns_and_does_not_block_the_backend(
    hass, ha_installer, certifi_upgrade, caplog
):
    ha_installer.fail = {"certifi==2025.4.26"}
    with caplog.at_level(logging.WARNING, logger=mac.__name__):
        await mac.async_ensure_binary(hass)
    assert "Could not put certifi back to 2025.4.26" in caplog.text
    assert "stays at 2026.1.1" in caplog.text
    assert "certifi==2025.4.26" not in _manager(hass).install_failure_history
    # The failed install count of the emulator is not touched by the hold.
    assert mac.preflight_status(hass).failed_installs == 0


async def test_certifi_hold_runs_once_per_install_and_not_on_a_failed_install(
    hass, ha_installer, certifi_upgrade
):
    ha_installer.fail = {mac.MACOS_REQUIREMENT}
    with pytest.raises(mac.MacOSRequirementsError):
        await mac.async_ensure_binary(hass)
    assert ha_installer.runs == [[mac.MACOS_REQUIREMENT]]


def test_installed_version_reads_metadata_and_hides_odd_values(monkeypatch):
    assert mac.installed_version("findmy") == importlib.metadata.version("findmy")
    assert mac.installed_version("a-distribution-that-does-not-exist") is None
    monkeypatch.setattr(mac.importlib.metadata, "version", lambda _name: "1.0\nSECRET")
    assert mac.installed_version("anything") == "unreadable"

    def damaged(_name):
        msg = "secret"
        raise ValueError(msg)

    monkeypatch.setattr(mac.importlib.metadata, "version", damaged)
    assert mac.installed_version("anything") == "unreadable"


# --- Error texts say what to do ------------------------------------------------------------


@pytest.mark.parametrize(
    ("key", "value", "reason"),
    [
        ("adi.host_uuid", "abcd", "'host_uuid' has the wrong length"),
        ("adi.host_uuid", "zz" * 16, "'host_uuid' is not hexadecimal"),
        ("adi.host_uuid", None, "'host_uuid' is missing or not text"),
        ("adi.files", [], "'files' is missing or not a mapping"),
        ("adi.files", {"/adi.pb": "not base64!"}, "a file in 'files' is not valid base64"),
        ("adi.routing_information", True, "'routing_information' is not a valid number"),
        ("adi.identifier", "another-device", "it belongs to another device"),
        ("adi.version", 2, "it was not written by this backend or has another version"),
        ("adi_pb", "not base64!", "'adi_pb' is missing or not valid base64"),
        ("device.serial", "", "'serial' is missing or not text"),
        ("device", "not-a-mapping", "'device' is missing or not a mapping"),
        ("type", "aniLocal", "it is not of this backend"),
        ("version", 2, "it has another version"),
    ],
)
async def test_damaged_state_error_names_the_part_that_is_wrong(
    binary, emulator, key, value, reason
):
    provider = mac.MacOSAnisetteProvider(binary)
    state = _damage(provider.to_json(), key, value)
    await provider.close()
    with pytest.raises(mac.MacOSStateError) as error:
        mac.MacOSAnisetteProvider.from_json(state, binary=binary)
    assert reason in str(error.value)
    for secret in (provider._device.serial, provider._device.device_uuid, provider._device.adi_id):
        assert secret not in str(error.value)


def test_binary_error_texts_say_what_to_do(tmp_path):
    path = tmp_path / "CoreADI.x86_64"
    with pytest.raises(mac.MacOSBinaryError) as missing:
        mac.validate_binary(path)
    assert "FileNotFoundError" in str(missing.value)
    assert "Place the supported macOS ADI binary there" in str(missing.value)
    path.write_bytes(b"wrong")
    with pytest.raises(mac.MacOSBinaryError) as wrong:
        mac.validate_binary(path)
    assert "Replace it with the supported file" in str(wrong.value)


async def test_closed_provider_says_to_reload_the_entry(binary, emulator):
    provider = mac.MacOSAnisetteProvider(binary)
    await provider.close()
    with pytest.raises(mac.MacOSBackendError, match="reload the entry"):
        _ = await provider.get_headers("ignored", "ignored")
