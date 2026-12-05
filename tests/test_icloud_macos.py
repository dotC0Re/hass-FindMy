"""Import uses the working Mac backend without changing the existing account."""

from __future__ import annotations

import copy
import plistlib
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.findmy import experimental_macos as mac
from custom_components.findmy._vendor import findmy_icloud as cloud
from custom_components.findmy.config_flow import InitialSetupConfigFlow
from custom_components.findmy.icloud_flow import CloudImportError
from custom_components.findmy.icloud_import import CloudImportSession
from custom_components.findmy.icloud_macos import ImportMacOSAnisetteProvider

from .conftest import make_config_entry
from .offline import install_network_guard
from .test_experimental_macos import binary as binary  # noqa: PLC0414 - shared pytest fixture
from .test_experimental_macos import emulator as emulator  # noqa: PLC0414 - shared pytest fixture


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    attempts = install_network_guard(monkeypatch)
    yield
    assert not attempts


@pytest.fixture
async def identity(binary, emulator):
    provider = mac.MacOSAnisetteProvider(binary)
    state = provider.to_json()
    await provider.close()
    return {
        "type": "account",
        "ids": {"uid": state["device"]["localUUID"], "devid": state["device"]["UUID"].lower()},
        "anisette": state,
        "account": {"username": "person@example.com", "password": "OLD-PASSWORD", "info": None},
        "login": {"state": 3, "data": {"token": "EXISTING-REPORT-TOKEN"}},
    }


async def finish(flow, result):
    if result["type"] == "show_progress":
        await flow._cloud_task
        await flow.async_step_cloud_wait()
    return await flow.async_step_cloud_result()


async def test_empty_url_reuses_matching_mac_account(hass, monkeypatch, identity, binary):
    entry = make_config_entry(hass, {"type": "account", "account_data": identity})
    before = copy.deepcopy(dict(entry.data))
    flow = InitialSetupConfigFlow()
    flow.hass = hass
    flow.context = {"source": "user"}
    flow._cloud_call = AsyncMock(side_effect=[None, False, ["Trusted device"]])
    ensure = AsyncMock(return_value=binary)
    monkeypatch.setattr("custom_components.findmy.icloud_flow.async_ensure_binary", ensure)
    remote_store = MagicMock(side_effect=AssertionError("must not create remote identity"))
    monkeypatch.setattr("custom_components.findmy.icloud_flow.Store", remote_store)
    result = await finish(
        flow,
        await flow.async_step_cloud_login(
            {"email": "Person@Example.com", "password": "NEW-PASSWORD"},
        ),
    )
    assert result["step_id"] == "cloud_factor"
    action, snapshot, path = flow._cloud_call.await_args_list[0].args
    assert action == "prepare_macos"
    assert path == binary
    assert snapshot["ids"] == identity["ids"]
    assert snapshot["anisette"] == identity["anisette"]
    assert snapshot["account"]["password"] is None
    assert snapshot["account"]["username"] is None
    assert snapshot["login"] == {"state": 0, "data": {}}
    assert entry.data == before
    flow.async_remove()


async def test_blank_url_does_not_use_another_accounts_backend(hass, identity):
    make_config_entry(hass, {"type": "account", "account_data": identity})
    flow = InitialSetupConfigFlow()
    flow.hass = hass
    result = await finish(
        flow,
        await flow.async_step_cloud_login(
            {"email": "someoneelse@example.com", "password": "password", "anisette_url": ""},
        ),
    )
    assert result["errors"]["base"] == "cloud_backend_required"
    assert flow._cloud_worker is None
    flow.async_remove()


async def test_mac_provider_preserves_identity_otp_and_closes(binary, emulator, identity):
    provider = ImportMacOSAnisetteProvider(identity["anisette"], binary)
    assert provider.identity.platform == "<MacBookPro16,2> <Mac OS X;26.0;25A354>"
    assert provider.user_agent == identity["anisette"]["device"]["userAgent"]
    assert provider.serial == identity["anisette"]["device"]["serial"]
    assert provider.provider._session is not None
    provider.provider._session.provision = AsyncMock(
        side_effect=AssertionError("must not provision")
    )
    headers = await provider.get_headers("ignored", "ignored", with_client_info=True)
    assert headers["X-Apple-I-SRL-NO"] == provider.serial
    assert headers["X-Mme-Device-Id"].lower() == identity["ids"]["devid"]
    assert headers["X-Apple-I-MD"]
    assert headers["X-Apple-I-MD-M"]
    assert provider.to_json() == identity["anisette"]
    await provider.close()
    assert provider.provider._session is None


async def test_mac_import_preserves_working_gsa_headers_and_drops_tokens(
    binary, emulator, identity
):
    original = copy.deepcopy(identity)
    session = CloudImportSession()
    await session.prepare_macos(identity, binary)
    account = session.account
    assert account is not None
    assert account.login_state == cloud.LoginState.LOGGED_OUT
    assert account.local_user_uuid == identity["ids"]["uid"]
    assert account.device_uuid.lower() == identity["ids"]["devid"]
    assert account.to_json()["account"]["password"] is None
    assert not account.to_json()["login"]["data"]
    response = MagicMock(ok=True)
    response.plist.return_value = {"Response": {"Status": {"hsc": 409}}}
    account._http.post = AsyncMock(return_value=response)
    result = await account._gsa_request({"o": "complete"})
    assert result["Status"]["au"] == "trustedDeviceSecondaryAuth"
    sent = account._http.post.call_args.kwargs
    assert sent["headers"]["User-Agent"] == identity["anisette"]["device"]["userAgent"]
    assert sent["headers"]["X-MMe-Client-Info"] == identity["anisette"]["device"]["clientInfo"]
    cpd = plistlib.loads(sent["data"])["Request"]["cpd"]
    assert cpd["X-Mme-Device-Id"].lower() == identity["ids"]["devid"]
    assert identity == original
    await session.close()


async def test_damaged_saved_mac_identity_never_creates_replacement(binary, emulator, identity):
    session = CloudImportSession()
    identity["ids"]["devid"] = "broken"
    count = len(emulator)
    with pytest.raises(CloudImportError, match="cloud_macos_unavailable"):
        await session.prepare_macos(identity, binary)
    assert len(emulator) == count
    assert session.account is None


async def test_missing_binary_is_reported_before_sign_in(hass, monkeypatch, identity):
    make_config_entry(hass, {"type": "account", "account_data": identity})
    flow = InitialSetupConfigFlow()
    flow.hass = hass
    flow.context = {"source": "user"}
    ensure = AsyncMock(side_effect=mac.MacOSBackendError("unavailable"))
    monkeypatch.setattr("custom_components.findmy.icloud_flow.async_ensure_binary", ensure)
    flow._cloud_call = AsyncMock()
    result = await finish(
        flow,
        await flow.async_step_cloud_login(
            {"email": "person@example.com", "password": "password"},
        ),
    )
    assert result["errors"]["base"] == "cloud_macos_unavailable"
    flow._cloud_call.assert_not_called()
    flow.async_remove()


async def test_unprovisioned_saved_mac_never_provisions(binary, emulator, identity):
    identity["anisette"]["adi_pb"] = None
    session = CloudImportSession()
    before = len(emulator)
    with pytest.raises(CloudImportError, match="cloud_macos_unavailable"):
        await session.prepare_macos(identity, binary)
    assert len(emulator) == before
    assert session.account is None


async def test_backend_lost_provisioning_never_registers_a_new_device(binary, emulator, identity):
    provider = ImportMacOSAnisetteProvider(identity["anisette"], binary)
    emulator[-1].is_machine_provisioned.return_value = False
    assert provider.provider._session is not None
    provision = AsyncMock(side_effect=AssertionError("must not register a new device"))
    provider.provider._session.provision = provision
    with pytest.raises(mac.MacOSBackendError, match="no longer provisioned"):
        await provider.get_headers("ignored", "ignored")
    provision.assert_not_called()
    await provider.close()


async def test_blank_url_reuses_saved_remote_server(hass, monkeypatch, identity):
    identity["anisette"] = {"type": "aniRemote", "url": "https://anisette.invalid"}
    original = copy.deepcopy(identity)
    entry = make_config_entry(hass, {"type": "account", "account_data": identity})
    flow = InitialSetupConfigFlow()
    flow.hass = hass
    flow.context = {"source": "user"}
    store = MagicMock(async_load=AsyncMock(return_value=None), async_save=AsyncMock())
    monkeypatch.setattr("custom_components.findmy.icloud_flow.Store", lambda *_: store)
    snapshot = flow._cloud_existing_identity("person@example.com")
    flow._cloud_call = AsyncMock(side_effect=[snapshot, False, ["Trusted device"]])
    result = await finish(
        flow,
        await flow.async_step_cloud_login(
            {"email": "person@example.com", "password": "NEW-PASSWORD"},
        ),
    )
    assert result["step_id"] == "cloud_factor"
    flow._cloud_call.assert_any_await("prepare", "https://anisette.invalid", snapshot)
    assert entry.data["account_data"] == original
    flow.async_remove()


async def test_explicit_url_overrides_existing_mac_backend(hass, monkeypatch, identity):
    make_config_entry(hass, {"type": "account", "account_data": identity})
    flow = InitialSetupConfigFlow()
    flow.hass = hass
    flow.context = {"source": "user"}
    store = MagicMock(async_load=AsyncMock(return_value=None), async_save=AsyncMock())
    monkeypatch.setattr("custom_components.findmy.icloud_flow.Store", lambda *_: store)
    ensure = AsyncMock(side_effect=AssertionError("must not restore Mac backend"))
    monkeypatch.setattr("custom_components.findmy.icloud_flow.async_ensure_binary", ensure)
    remote_identity = {"ids": {"uid": "u", "devid": "d"}}
    flow._cloud_call = AsyncMock(side_effect=[remote_identity, False, ["Trusted device"]])
    result = await finish(
        flow,
        await flow.async_step_cloud_login(
            {
                "email": "person@example.com",
                "password": "NEW-PASSWORD",
                "anisette_url": "https://chosen.invalid",
            },
        ),
    )
    assert result["step_id"] == "cloud_factor"
    flow._cloud_call.assert_any_await("prepare", "https://chosen.invalid", None)
    ensure.assert_not_called()
    flow.async_remove()
