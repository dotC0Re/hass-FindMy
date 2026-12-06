# pyright: basic, reportAttributeAccessIssue=false
"""Setting up an account of the experimental macOS backend that cannot be used.

Review finding E-3: a failure of the backend while the account is opened on the worker escaped
as a generic setup error, without the reason and without a retry. Every such failure must end as
ConfigEntryError with the error's text, except a failed installation of the emulator, which Home
Assistant retries (ConfigEntryNotReady).

The binary is a stand-in accepted by its hash, the emulator is not installed, and nothing
reaches Apple.
"""

from __future__ import annotations

import copy
import hashlib
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady

from custom_components.findmy import account as account_module
from custom_components.findmy import experimental_macos as mac
from custom_components.findmy._vendor.anisette_macos import macos as vendored_macos
from custom_components.findmy.account import AccountRuntime, async_local_anisette_libs
from custom_components.findmy.experimental_macos import (
    MacOSBackendError,
    MacOSBinaryError,
    MacOSEmulatorError,
    MacOSRequirementsError,
    MacOSStateError,
)
from custom_components.findmy.storage import RuntimeStorage

from .conftest import make_account_state, make_config_entry
from .offline import install_network_guard

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from findmy import AccountStateMapping
    from homeassistant.core import HomeAssistant

MACOS_STATE = {
    "type": mac.MACOS_TYPE,
    "version": 1,
    "device": {
        "clientInfo": "<MacBookPro16,2> <Mac OS X;26.0;25A354> <com.apple.AuthKit/1>",
        "userAgent": "akd/1.0 CFNetwork/1.0",
        "UUID": "MAC-DEVICE-UUID",
        "identifier": "MAC-ADI-ID",
        "localUUID": "MAC-LOCAL-UUID",
        "serial": "C02TESTSERIAL",
    },
    "adi_pb": None,
}


@pytest.fixture(autouse=True)
def network_guard(monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    attempts = install_network_guard(monkeypatch)
    yield
    assert not attempts, f"the network was used: {attempts}"


@pytest.fixture
def storage(hass: HomeAssistant) -> RuntimeStorage:
    return RuntimeStorage(hass)


@pytest.fixture
def binary(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A stand-in for Apple's binary where the integration looks for it, accepted by its hash."""
    path = mac.binary_path(hass)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"fake-macos-binary")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    monkeypatch.setattr(mac, "BINARY_SHA256", digest)
    monkeypatch.setattr(vendored_macos, "_BINARY_SHA256", digest)
    # The emulator counts as installed and importable, as after a successful preparation;
    # the tests of a missing emulator replace this again.
    monkeypatch.setattr(mac, "emulator_installed", lambda: True)
    monkeypatch.setattr(mac, "emulator_import_failure", lambda: None)
    # The conftest's hass skips the installer; it must not run either way.
    monkeypatch.setattr(
        mac, "async_process_requirements", AsyncMock(side_effect=AssertionError("installer ran"))
    )
    return path


def macos_account_state() -> AccountStateMapping:
    state: dict[str, Any] = {**make_account_state(), "anisette": copy.deepcopy(MACOS_STATE)}
    return cast("AccountStateMapping", state)


def damaged(kind: str) -> AccountStateMapping:
    state = macos_account_state()
    anisette = cast("dict[str, Any]", state["anisette"])
    if kind == "device-is-a-string":
        anisette["device"] = "garbage"
    elif kind == "no-device":
        del anisette["device"]
    elif kind == "incomplete-device":
        del anisette["device"]["serial"]
    elif kind == "adi-pb-not-base64":
        anisette["adi_pb"] = "!!!"
    elif kind == "unknown-version":
        anisette["version"] = 2
    return state


# What the preparation and the restore raise, and what Home Assistant must be told.
BACKEND_FAILURES = [
    pytest.param(MacOSBinaryError("binary"), ConfigEntryError, id="binary"),
    pytest.param(MacOSEmulatorError("emulator"), ConfigEntryError, id="emulator"),
    pytest.param(MacOSStateError("state"), ConfigEntryError, id="state"),
    pytest.param(MacOSBackendError("other"), ConfigEntryError, id="base-class"),
    pytest.param(MacOSRequirementsError("install"), ConfigEntryNotReady, id="install"),
]


@pytest.mark.parametrize(("error", "raised"), BACKEND_FAILURES)
async def test_failed_preparation_tells_home_assistant_why(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    error: MacOSBackendError,
    raised: type[Exception],
) -> None:
    monkeypatch.setattr(account_module, "async_ensure_binary", AsyncMock(side_effect=error))

    with pytest.raises(raised) as caught:
        _ = await async_local_anisette_libs(hass, macos_account_state())

    assert type(caught.value) is raised
    # A damaged state gets the way out appended; every other text is passed on as it is.
    assert str(caught.value).startswith(str(error))
    assert (str(caught.value) == str(error)) is not isinstance(error, MacOSStateError)


@pytest.mark.parametrize(("error", "raised"), BACKEND_FAILURES)
async def test_failed_restore_tells_home_assistant_why(
    storage: RuntimeStorage,
    binary: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: MacOSBackendError,
    raised: type[Exception],
) -> None:
    """The emulator starts on the worker, where the account is restored."""
    monkeypatch.setattr(account_module.MacOSAppleAccount, "from_json", MagicMock(side_effect=error))

    with pytest.raises(raised) as caught:
        _ = await AccountRuntime.async_load(
            storage.worker, "entry-1", macos_account_state(), anisette_libs_path=binary
        )

    assert type(caught.value) is raised
    # A damaged state gets the way out appended; every other text is passed on as it is.
    assert str(caught.value).startswith(str(error))
    assert (str(caught.value) == str(error)) is not isinstance(error, MacOSStateError)
    assert storage.worker._stop_callbacks == {}


@pytest.mark.parametrize(
    "error",
    [ValueError("v"), KeyError("k"), TypeError("t"), AttributeError("a")],
    ids=lambda error: type(error).__name__,
)
async def test_plain_errors_of_a_macos_restore_are_damaged_data(
    storage: RuntimeStorage, binary: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """Whatever experimental_macos.py raises for damaged state, today or once it says so."""
    monkeypatch.setattr(account_module.MacOSAppleAccount, "from_json", MagicMock(side_effect=error))

    with pytest.raises(ConfigEntryError, match="cannot be restored") as caught:
        _ = await AccountRuntime.async_load(
            storage.worker, "entry-1", macos_account_state(), anisette_libs_path=binary
        )

    assert "add the account again" in str(caught.value)
    assert "new emulated device" in str(caught.value)


@pytest.mark.parametrize(
    "kind",
    [
        "device-is-a-string",
        "no-device",
        "incomplete-device",
        "adi-pb-not-base64",
        "unknown-version",
    ],
)
async def test_damaged_macos_state_fails_the_setup_with_instructions(
    hass: HomeAssistant, storage: RuntimeStorage, binary: Path, kind: str
) -> None:
    """The real account and provider; the reviewer's shapes of damage (E-8, L2)."""
    state = damaged(kind)

    path = await async_local_anisette_libs(hass, state)
    with pytest.raises(ConfigEntryError) as caught:
        _ = await AccountRuntime.async_load(
            storage.worker, "entry-1", state, anisette_libs_path=path
        )

    text = str(caught.value)
    assert "add the account again" in text or "remove" in text.lower()
    assert "C02TESTSERIAL" not in text
    assert storage.worker._stop_callbacks == {}


async def test_missing_emulator_fails_the_setup_with_the_reason(
    hass: HomeAssistant, storage: RuntimeStorage, binary: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With --skip-pip, or an install that did not land: the preparation says so (E-3).

    The emulator is only built when the account first needs it, so nothing but the
    preparation can find it missing while the entry is set up.
    """
    hass.config.skip_pip = True
    monkeypatch.setattr(mac, "emulator_installed", lambda: False)
    monkeypatch.setattr(mac, "emulator_import_failure", lambda: "ModuleNotFoundError")

    with pytest.raises(ConfigEntryError, match="not installed"):
        _ = await async_local_anisette_libs(hass, macos_account_state())

    assert storage.worker._stop_callbacks == {}


@pytest.mark.parametrize(
    ("where", "error", "raised"),
    [
        ("preparation", MacOSRequirementsError("install"), ConfigEntryNotReady),
        ("preparation", MacOSBinaryError("binary"), ConfigEntryError),
        ("restore", MacOSEmulatorError("emulator"), ConfigEntryError),
        ("restore", MacOSStateError("state"), ConfigEntryError),
    ],
)
async def test_storage_passes_the_reason_on_and_keeps_nothing(  # noqa: PLR0917
    hass: HomeAssistant,
    storage: RuntimeStorage,
    binary: Path,
    monkeypatch: pytest.MonkeyPatch,
    where: str,
    error: MacOSBackendError,
    raised: type[Exception],
) -> None:
    """The one place that sets an account up; __init__.py raises what it raises."""
    if where == "preparation":
        monkeypatch.setattr(account_module, "async_ensure_binary", AsyncMock(side_effect=error))
    else:
        monkeypatch.setattr(
            account_module.MacOSAppleAccount, "from_json", MagicMock(side_effect=error)
        )
    entry = make_config_entry(hass, {"type": "account", "account_data": macos_account_state()})

    with pytest.raises(raised, match=str(error)):
        _ = await storage.add_entry(entry)

    assert storage.accounts == []
