# pyright: basic, reportAttributeAccessIssue=false
"""The diagnostics download of a config entry.

It is built from an allow-list, so the central test builds an entry that is full of
recognisable fake secrets (an Apple ID, a password, tokens, the identity of the emulated Mac,
the saved daemon state, a remote Anisette URL with credentials) and checks that not one of them
reaches the result, however deep. The other tests pin what the result does contain.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from findmy import LoginState
from homeassistant.const import __version__ as HA_VERSION  # noqa: N812

from custom_components.findmy import diagnostics as diagnostics_module
from custom_components.findmy import experimental_macos as mac
from custom_components.findmy._vendor.anisette_macos import macos as vendored_macos
from custom_components.findmy.account import AccountRuntime
from custom_components.findmy.const import DOMAIN
from custom_components.findmy.diagnostics import async_get_config_entry_diagnostics
from custom_components.findmy.storage import RuntimeStorage

from .conftest import make_account_state, make_config_entry, make_mock_account, open_account
from .offline import install_network_guard

if TYPE_CHECKING:
    from pathlib import Path

    from homeassistant.core import HomeAssistant

EMAIL = "secret.person@example.com"
PASSWORD = "hunter2-SECRET-password"  # fake, recognisable in a dump
TOKEN = "search-party-SECRET-token"
REMOTE_URL = "https://remote-user:remote-SECRET-pass@anisette.example.org:6969/path"
EMULATOR_VERSIONS = {
    "macos-adi-emulator": "0.1.0",
    "unicorn": "2.1.4",
    "certifi": "2025.4.26",
}


async def diagnose(hass: HomeAssistant, entry: Any) -> Any:
    """The diagnostics of an entry, typed loosely so that the tests can index into them."""
    return await async_get_config_entry_diagnostics(hass, entry)


@pytest.fixture(autouse=True)
def network_guard(monkeypatch: pytest.MonkeyPatch):
    attempts = install_network_guard(monkeypatch)
    yield
    assert not attempts


@pytest.fixture
def storage(hass: HomeAssistant) -> RuntimeStorage:
    storage = RuntimeStorage(hass)
    hass.data[DOMAIN] = storage  # where the diagnostics look for it
    return storage


@pytest.fixture
def binary(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A stand-in for Apple's binary where the integration looks for it, accepted by its hash."""
    path = mac.binary_path(hass)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"fake-macos-binary")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    monkeypatch.setattr(mac, "BINARY_SHA256", digest)
    monkeypatch.setattr(vendored_macos, "_BINARY_SHA256", digest)
    monkeypatch.setattr(
        mac, "async_process_requirements", AsyncMock(side_effect=AssertionError("installer ran"))
    )
    return path


@pytest.fixture(autouse=True)
def emulator_facts(monkeypatch: pytest.MonkeyPatch) -> None:
    """The versions of what the real emulator install would bring; none of it is installed."""
    real = diagnostics_module.installed_version
    monkeypatch.setattr(
        diagnostics_module,
        "installed_version",
        lambda name: EMULATOR_VERSIONS[name] if name in EMULATOR_VERSIONS else real(name),
    )
    monkeypatch.setattr(diagnostics_module, "emulator_installed", lambda: True)


async def _macos_state(binary: Path) -> dict[str, Any]:
    """Account state with a real provider state of the macOS backend and fake secrets."""
    provider = mac.MacOSAnisetteProvider(binary)
    anisette = provider.to_json()
    await provider.close()
    state: dict[str, Any] = {
        **make_account_state(email=EMAIL, password=PASSWORD, token=TOKEN),
        "anisette": anisette,
    }
    return state


def _leaf_strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for item in value.values() for text in _leaf_strings(item)]
    if isinstance(value, list):
        return [text for item in value for text in _leaf_strings(item)]
    return []


def _assert_no_secret(result: object, data: object) -> None:
    dump = json.dumps(result, default=str)
    for secret in (EMAIL, PASSWORD, TOKEN, "remote-SECRET-pass", "remote-user", "anisette.example"):
        assert secret not in dump
    # Every string of the entry's data that is long enough to identify anything, the
    # identity of the emulated Mac and the saved daemon state included.
    for text in _leaf_strings(data):
        if len(text) >= 8:
            assert text not in dump, text


async def _macos_entry(
    hass: HomeAssistant, storage: RuntimeStorage, binary: Path
) -> tuple[Any, AccountRuntime]:
    state = await _macos_state(binary)
    entry = make_config_entry(hass, {"type": "account", "account_data": state})
    runtime = await AccountRuntime.async_load(
        storage.worker, entry.entry_id, cast("Any", state), anisette_libs_path=binary
    )
    storage._entries[entry.entry_id] = runtime
    return entry, runtime


# --- Nothing secret -----------------------------------------------------------------------


async def test_macos_diagnostics_contain_none_of_the_entrys_secrets(
    hass: HomeAssistant, storage: RuntimeStorage, binary: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry, runtime = await _macos_entry(hass, storage, binary)
    # The report of the ADI object is another module's work; hostile content in it is filtered.
    adi_secret = "0123456789abcdef0123456789abcdef"
    monkeypatch.setattr(
        vendored_macos.MacOSADI,
        "diagnostics",
        lambda self: {"identifier": adi_secret, "raw": b"bytes", "note": f"{EMAIL} {TOKEN}"},
        raising=False,
    )
    # A failure with the fixed texts, and a success.
    provider = runtime._account._anisette
    provider._session.is_provisioned = AsyncMock(side_effect=RuntimeError(f"{PASSWORD} {TOKEN}"))
    with pytest.raises(mac.MacOSEmulatorError):
        await storage.worker.run(lambda: provider.get_headers("x", "y"))

    result = await diagnose(hass, entry)

    _assert_no_secret(result, entry.data)
    assert adi_secret not in json.dumps(result)
    assert result["experimental_macos"]["adi"] == {
        "identifier": "<hidden>",
        "raw": "<hidden>",
        "note": "<hidden>",
    }
    await runtime.async_close()


async def test_remote_url_is_reported_as_set_and_never_shown(
    hass: HomeAssistant, storage: RuntimeStorage
) -> None:
    state = {
        **make_account_state(email=EMAIL, password=PASSWORD, token=TOKEN),
        "anisette": {"type": "aniRemote", "url": REMOTE_URL},
    }
    entry = make_config_entry(hass, {"type": "account", "account_data": state})

    result = await diagnose(hass, entry)

    _assert_no_secret(result, entry.data)
    assert result["entry"]["anisette_backend"] == "remote"
    assert result["entry"]["remote_anisette_url_set"] is True
    assert "experimental_macos" not in result


@pytest.mark.parametrize(
    ("anisette", "backend", "url_set"),
    [
        ({"type": "aniRemote", "url": ""}, "remote", False),
        ({"type": "aniLocal", "prov_data": "SECRET-" * 10}, "integrated", None),
        ({"type": "aniSomethingNew", "url": REMOTE_URL}, "unknown", None),
        ("garbage SECRET-text-garbage", None, None),
        (None, None, None),
    ],
)
async def test_anisette_backend_comes_from_the_type_alone(
    hass: HomeAssistant, anisette: object, backend: str | None, url_set: bool | None
) -> None:
    state = {**make_account_state(), "anisette": anisette}
    entry = make_config_entry(hass, {"type": "account", "account_data": state})

    result = await diagnose(hass, entry)

    assert result["entry"]["anisette_backend"] == backend
    assert result["entry"]["remote_anisette_url_set"] is url_set
    assert "SECRET" not in json.dumps(result)
    assert "remote-SECRET-pass" not in json.dumps(result)


@pytest.mark.parametrize("account_data", [None, "SECRET-garbage-text", ["SECRET"], {"x": 1}])
async def test_damaged_entry_data_does_not_break_or_leak(
    hass: HomeAssistant, account_data: object
) -> None:
    entry = make_config_entry(
        hass, {"type": "SECRET-type-name", "account_data": account_data, "secret_key": "SECRET"}
    )

    result = await diagnose(hass, entry)

    assert result["entry"]["kind"] == "unknown"
    assert "SECRET" not in json.dumps(result)


# --- What it contains ---------------------------------------------------------------------


async def test_versions_and_counts(hass: HomeAssistant, storage: RuntimeStorage) -> None:
    account = make_config_entry(hass, {"type": "account", "account_data": make_account_state()})
    make_config_entry(hass, {"type": "device_static", "data": {"name": "SECRET-tag"}})
    make_config_entry(hass, {"type": "device_rolling_derived", "data": {}})

    result = await diagnose(hass, account)

    manifest = json.loads(
        (diagnostics_module.Path(diagnostics_module.__file__).parent / "manifest.json").read_text()
    )
    versions = result["versions"]
    assert versions["integration"] == manifest["version"]
    assert versions["home_assistant"] == HA_VERSION
    assert versions["findmy"] == "0.10.2"
    assert versions["anisette"] == "1.2.4"
    assert set(versions) == {
        "integration",
        "home_assistant",
        "python",
        "platform",
        "machine",
        "findmy",
        "anisette",
    }
    assert result["entry"]["kind"] == "account"
    assert result["entry"]["account_entries"] == 1
    assert result["entry"]["device_entries"] == 2
    assert result["entry"]["anisette_backend"] == "remote"
    assert "SECRET" not in json.dumps(result)


async def test_device_entry_has_no_account_parts(hass: HomeAssistant) -> None:
    entry = make_config_entry(hass, {"type": "device_static", "data": {"name": "SECRET-tag"}})

    result = await diagnose(hass, entry)

    assert result["entry"]["kind"] == "device_static"
    assert result["entry"]["anisette_backend"] is None
    assert result["entry"]["fetch"] is None
    assert "experimental_macos" not in result
    assert "SECRET" not in json.dumps(result)


async def test_fetch_state_names_the_error_type_only(
    hass: HomeAssistant, storage: RuntimeStorage
) -> None:
    library = make_mock_account(email=EMAIL)
    library.fetch_location = AsyncMock(side_effect=ValueError(f"{TOKEN} from Apple"))
    runtime = await open_account(storage, "entry-fetch", library)
    entry = make_config_entry(
        hass,
        {"type": "account", "account_data": make_account_state(email=EMAIL)},
        entry_id="entry-fetch",
    )

    before = (await diagnose(hass, entry))["entry"]
    assert before["loaded"] is True
    assert before["fetch"]["last_fetch"] is None
    assert before["fetch"]["last_fetch_error_type"] is None
    assert before["fetch"]["login_state"] == LoginState.LOGGED_IN.name

    runtime.fetch_started()
    with pytest.raises(ValueError, match="from Apple"):
        await runtime.async_fetch([], timeout=5)
    runtime.fetch_finished(success=False)

    result = await diagnose(hass, entry)

    fetch = result["entry"]["fetch"]
    assert fetch["last_fetch_result"] == "error"
    assert fetch["last_fetch_error_type"] == "ValueError"
    assert datetime.fromisoformat(fetch["last_fetch"]).tzinfo is not None
    assert fetch["last_fetch_duration_seconds"] is not None
    assert TOKEN not in json.dumps(result)

    library.fetch_location = AsyncMock(return_value={})
    await runtime.async_fetch([], timeout=5)
    runtime.fetch_finished(success=True)
    again = await diagnose(hass, entry)
    assert again["entry"]["fetch"]["last_fetch_result"] == "success"
    assert again["entry"]["fetch"]["last_fetch_error_type"] is None


async def test_macos_section_of_an_entry_that_is_not_loaded(
    hass: HomeAssistant, binary: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The case the diagnostics are most needed for: the setup failed."""
    state = await _macos_state(binary)
    entry = make_config_entry(hass, {"type": "account", "account_data": state})
    monkeypatch.setattr(diagnostics_module, "emulator_installed", lambda: False)

    result = await diagnose(hass, entry)

    macos = result["experimental_macos"]
    assert macos["binary"] == {"present": True, "size": 17, "hash_matches": True}
    assert macos["emulator"] == {
        "installed_from_pinned_archive": False,
        "distribution_version": "0.1.0",
        "unicorn_version": "2.1.4",
        "certifi_version": "2025.4.26",
    }
    assert macos["preflight"] == {
        "failed_installs": 0,
        "max_failed_installs": mac._MAX_FAILED_INSTALLS,
        "last_install_failure": None,
    }
    assert macos["provider"] is None
    assert macos["adi"] is None
    assert result["entry"]["loaded"] is False
    _assert_no_secret(result, entry.data)


async def test_binary_facts_for_a_missing_and_a_wrong_binary(
    hass: HomeAssistant, binary: Path
) -> None:
    state = await _macos_state(binary)
    entry = make_config_entry(hass, {"type": "account", "account_data": state})

    await hass.async_add_executor_job(binary.write_bytes, b"another file")
    wrong = (await diagnose(hass, entry))["experimental_macos"]["binary"]
    await hass.async_add_executor_job(binary.unlink)
    missing = (await diagnose(hass, entry))["experimental_macos"]["binary"]

    assert wrong == {"present": True, "size": 12, "hash_matches": False}
    assert missing == {"present": False, "size": None, "hash_matches": None}


async def test_preflight_state_reports_a_failed_install(
    hass: HomeAssistant, binary: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = await _macos_state(binary)
    entry = make_config_entry(hass, {"type": "account", "account_data": state})
    preflight = mac._preflight(hass)
    preflight.failed_installs = 2
    mac._install_failure(preflight)

    macos = (await diagnose(hass, entry))["experimental_macos"]

    assert macos["preflight"]["failed_installs"] == 2
    assert macos["preflight"]["last_install_failure"].startswith("Could not install the optional")


async def test_provider_status_and_adi_report_of_a_loaded_account(
    hass: HomeAssistant, storage: RuntimeStorage, binary: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry, runtime = await _macos_entry(hass, storage, binary)
    monkeypatch.setattr(
        vendored_macos.MacOSADI,
        "diagnostics",
        lambda self: {
            "emulator_alive": True,
            "calls": 3,
            "last_call": "request_otp",
            "nested": {"deadline_seconds": 90.0, "ids": [1, 2]},
            "huge": 1 << 70,
            "bad key!": 1,
        },
        raising=False,
    )

    macos = (await diagnose(hass, entry))["experimental_macos"]

    assert macos["provider"] == {
        "restored_identity": True,
        "provisioned": None,
        "provisionings_in_this_run": 0,
        "last_provisioning_duration_seconds": None,
        "header_requests": 0,
        "header_failures": 0,
        "last_header_at": None,
        "last_header_duration_seconds": None,
        "last_failure": None,
    }
    assert macos["adi"] == {
        "emulator_alive": True,
        "calls": 3,
        "last_call": "request_otp",
        "nested": {"deadline_seconds": 90.0, "ids": [1, 2]},
        "huge": "<hidden>",
    }
    await runtime.async_close()


async def test_sentences_of_the_adi_report_are_shown_and_data_in_them_is_hidden(
    hass: HomeAssistant, storage: RuntimeStorage, binary: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The failure text and the crash frames are what a diagnosis needs; they must survive."""
    entry, runtime = await _macos_entry(hass, storage, binary)
    failure = (
        "The macOS ADI call request_otp did not finish within 90 s; its emulator process was killed"
    )
    frames = [
        "Windows fatal exception: access violation",
        "Current thread 0x00001a2c [findmy-adi-pipe] (most recent call first):",
        '  File "adi.py", line 391 in call',
        "findmy-adi-child: uncaught ValueError",
    ]
    crash = "exit code 0xC0000409 (STATUS_STACK_BUFFER_OVERRUN)"
    report = {
        "last_failure": failure,
        "stderr_tail": [
            *frames,
            crash,
            f"mail {EMAIL}",
            "0123456789abcdef0123456789abcdef",
            "blob QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo0NTY3",
            "x" * 401,
        ],
        # Sentences are accepted under the two named fields only.
        "last_operation": {"name": "request_otp", "outcome": failure},
    }
    monkeypatch.setattr(vendored_macos.MacOSADI, "diagnostics", lambda self: report, raising=False)

    adi = (await diagnose(hass, entry))["experimental_macos"]["adi"]

    assert adi["last_failure"] == failure
    assert adi["stderr_tail"] == [*frames, crash, "<hidden>", "<hidden>", "<hidden>", "<hidden>"]
    assert adi["last_operation"] == {"name": "request_otp", "outcome": "<hidden>"}
    await runtime.async_close()


async def test_the_real_adi_report_passes_the_filter_whole(
    hass: HomeAssistant, storage: RuntimeStorage, binary: Path
) -> None:
    """What the vendored module reports after a failed call is shown, not hidden."""
    entry, runtime = await _macos_entry(hass, storage, binary)
    provider = runtime._account._anisette
    with pytest.raises(mac.MacOSEmulatorError):
        # No stand-in emulator and none installed: a real child process fails to import it.
        await storage.worker.run(lambda: provider.get_headers("x", "y"))

    adi = (await diagnose(hass, entry))["experimental_macos"]["adi"]

    assert adi["isolation"] == "child process"
    assert adi["children_started"] == 1
    assert adi["last_failure"].startswith("Importing the macOS ADI emulator failed (")
    assert adi["last_operation"]["name"] == "is_machine_provisioned"
    assert "<hidden>" not in json.dumps(adi)
    await runtime.async_close()


async def test_an_adi_report_that_raises_is_reported_by_type(
    hass: HomeAssistant, storage: RuntimeStorage, binary: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry, runtime = await _macos_entry(hass, storage, binary)

    def broken(self: object) -> dict[str, object]:
        msg = f"{PASSWORD} in the text"
        raise RuntimeError(msg)

    monkeypatch.setattr(vendored_macos.MacOSADI, "diagnostics", broken, raising=False)

    result = await diagnose(hass, entry)

    assert result["experimental_macos"]["adi"] == {"error": "RuntimeError"}
    assert PASSWORD not in json.dumps(result)
    await runtime.async_close()


async def test_a_provider_without_an_adi_report_gives_none(
    hass: HomeAssistant, storage: RuntimeStorage, binary: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry, runtime = await _macos_entry(hass, storage, binary)
    # The report is the vendored ADI object's to offer; without it the section says nothing.
    monkeypatch.delattr(vendored_macos.MacOSADI, "diagnostics", raising=False)

    result = await diagnose(hass, entry)

    assert result["experimental_macos"]["adi"] is None
    await runtime.async_close()


async def test_status_is_the_workers_record_and_survives_failures(
    hass: HomeAssistant, storage: RuntimeStorage, binary: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed header request shows up in the record with a fixed text, and no secret."""
    entry, runtime = await _macos_entry(hass, storage, binary)
    provider = runtime._account._anisette
    session = provider._session
    session.is_provisioned = AsyncMock(return_value=True)
    session.request_otp = AsyncMock(side_effect=ValueError(f"{PASSWORD} detail"))

    with pytest.raises(mac.MacOSBackendError):
        await storage.worker.run(lambda: provider.get_headers("x", "y"))
    result = await diagnose(hass, entry)

    status = result["experimental_macos"]["provider"]
    assert status["header_failures"] == 1
    assert status["provisioned"] is True
    failure = status["last_failure"]
    assert failure["step"] == "one-time password"
    assert (
        failure["text"] == "Experimental macOS Anisette failed during one-time password: ValueError"
    )
    assert datetime.fromisoformat(failure["at"]).tzinfo is not None
    assert PASSWORD not in json.dumps(result)
    await runtime.async_close()


def test_status_record_is_immutable_and_replaced_not_changed() -> None:
    record = mac.MacOSProviderStatus(restored=False)
    with pytest.raises(AttributeError):
        record.provisioned = True
    failure = mac.MacOSFailure(step="s", text="t", at=datetime.now(UTC))
    with pytest.raises(AttributeError):
        failure.text = "other"


def test_no_status_for_accounts_of_other_backends() -> None:
    assert mac.provider_status(make_mock_account()) is None
    assert mac.provider_status(MagicMock(_anisette=MagicMock())) is None
    assert mac.provider_adi_diagnostics(make_mock_account()) is None


async def test_diagnostics_do_not_log_secrets(
    hass: HomeAssistant, storage: RuntimeStorage, binary: Path, caplog: pytest.LogCaptureFixture
) -> None:
    entry, runtime = await _macos_entry(hass, storage, binary)
    with caplog.at_level(logging.DEBUG):
        _ = await diagnose(hass, entry)
    _assert_no_secret(caplog.text, copy.deepcopy(dict(entry.data)))
    await runtime.async_close()
