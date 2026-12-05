# pyright: basic, reportAttributeAccessIssue=false, reportArgumentType=false
"""Offline boundary tests: no Apple executable or account is required."""

from __future__ import annotations

import base64
import copy
import hashlib
import importlib.metadata
import json
import plistlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from findmy import LoginState
from homeassistant import requirements as ha_requirements
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady

from custom_components.findmy import account as account_module
from custom_components.findmy import config_flow
from custom_components.findmy import experimental_macos as mac
from custom_components.findmy._vendor.anisette_macos import _session, macos
from custom_components.findmy._vendor.anisette_macos._device import Device

from .offline import install_network_guard


@pytest.fixture(autouse=True)
def network_guard(monkeypatch):
    attempts = install_network_guard(monkeypatch)
    yield
    assert not attempts


_emulator_installed = mac.emulator_installed


@pytest.fixture(autouse=True)
def emulator_missing(monkeypatch):
    monkeypatch.setattr(mac, "emulator_installed", lambda: False)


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
        daemon.stubs.files = {"/adi.pb": bytearray(b"provisioning-secret")}
        daemon.is_machine_provisioned.return_value = True
        daemon.request_otp.return_value = (b"machine-id", b"otp")
        instances.append(daemon)
        return daemon

    monkeypatch.setattr(macos, "Adid", create)
    return instances


def test_binary_rejects_missing_wrong_and_large_files_before_emulation(tmp_path):
    path = tmp_path / "CoreADI.x86_64"
    with pytest.raises(mac.MacOSBackendError, match="Place the supported"):
        mac.validate_binary(path)
    path.write_bytes(b"wrong")
    with pytest.raises(mac.MacOSBackendError, match="unsupported SHA-256"):
        mac.validate_binary(path)
    with path.open("wb") as file:
        file.truncate(33 * 1024 * 1024)
    with pytest.raises(mac.MacOSBackendError, match="too large"):
        mac.validate_binary(path)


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
        install.assert_awaited_once_with(hass, "findmy", [mac.MACOS_REQUIREMENT], is_built_in=False)
    else:
        install.assert_not_called()


async def test_installed_emulator_skips_the_installer(hass, monkeypatch, binary):
    hass.config.skip_pip = False
    install = AsyncMock()
    monkeypatch.setattr(mac, "async_process_requirements", install)
    monkeypatch.setattr(mac, "binary_path", lambda _: binary)
    monkeypatch.setattr(mac, "emulator_installed", lambda: True)
    assert await mac.async_ensure_binary(hass) == binary
    install.assert_not_called()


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


async def test_missing_binary_does_not_install_emulator(hass, monkeypatch):
    hass.config.skip_pip = False
    install = AsyncMock()
    monkeypatch.setattr(mac, "async_process_requirements", install)
    with pytest.raises(mac.MacOSBackendError, match="Place the supported"):
        await mac.async_ensure_binary(hass)
    install.assert_not_called()


async def test_emulator_install_failure_retries_account_restore(hass, monkeypatch, binary):
    hass.config.skip_pip = False
    monkeypatch.setattr(mac, "binary_path", lambda _: binary)
    # Keep HA's real requirements manager, including its failed-install cache.
    install = MagicMock(
        side_effect=[
            (set(), {mac.MACOS_REQUIREMENT}),
            ({mac.MACOS_REQUIREMENT}, set()),
        ],
    )
    monkeypatch.setattr(ha_requirements, "_install_requirements_if_missing", install)
    data = {"anisette": {"type": mac.MACOS_TYPE}}
    with pytest.raises(ConfigEntryNotReady, match="Could not install the optional"):
        await account_module.async_local_anisette_libs(hass, data)
    assert await account_module.async_local_anisette_libs(hass, data) == binary
    assert install.call_count == 2


async def test_experimental_backend_respects_skip_pip(hass, monkeypatch, binary):
    hass.config.skip_pip = True
    install = AsyncMock()
    monkeypatch.setattr(mac, "async_process_requirements", install)
    monkeypatch.setattr(mac, "binary_path", lambda _: binary)
    assert await mac.async_ensure_binary(hass) == binary
    install.assert_not_called()


async def test_roundtrip_keeps_device_daemon_files_host_uuid_and_routing(binary, emulator):
    provider = mac.MacOSAnisetteProvider(binary)
    assert provider._session is not None
    provider._session.provision = AsyncMock(side_effect=AssertionError("must not provision"))
    await provider._adi.set_idms_routing(50660608)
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
    assert emulator[1].stubs.files["/adi.pb"] == b"provisioning-secret"
    await provider.close()
    await restored.close()


async def test_corrupt_state_does_not_create_a_replacement_device(binary, emulator):
    provider = mac.MacOSAnisetteProvider(binary)
    state = provider.to_json()
    state["adi_pb"] = base64.b64encode(b'{"provider":"android"}').decode()
    with pytest.raises(ValueError, match="Invalid saved macOS"):
        mac.MacOSAnisetteProvider.from_json(state, binary=binary)
    assert len(emulator) == 1
    del state["device"]["UUID"]
    with pytest.raises(ValueError, match="Incomplete saved"):
        mac.MacOSAnisetteProvider.from_json(state, binary=binary)
    assert len(emulator) == 1
    await provider.close()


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


@pytest.mark.parametrize("au", [None, "secondaryAuth", "trustedDeviceSecondaryAuth"])
async def test_gsa_shares_provider_identity_and_normalizes_only_missing_2fa(au):
    provider = MagicMock()
    provider.close = AsyncMock()
    provider.client = "<Model> <Mac OS X;26.0;build> <AuthKit>"
    provider.user_agent = "akd/1.0 test-agent"
    cpd = {
        "X-Apple-I-MD-LU": base64.b64encode(b"local-user").decode(),
        "X-Mme-Device-Id": "DEVICE-UUID",
        "X-Apple-I-MD": "one-otp",
    }
    provider.get_cpd = AsyncMock(return_value=cpd)
    account = mac.MacOSAppleAccount(provider)
    status = {"ec": 0, "hsc": 409}
    if au:
        status["au"] = au
    response = SimpleNamespace(ok=True, plist=lambda: {"Response": {"Status": status}})
    account._gsa_http.post = AsyncMock(return_value=response)
    result = await account._gsa_request({"o": "complete"})
    assert result["Status"]["au"] == (au or "trustedDeviceSecondaryAuth")
    provider.get_cpd.assert_awaited_once()
    sent = account._gsa_http.post.call_args.kwargs
    assert plistlib.loads(sent["data"])["Request"]["cpd"] == cpd
    assert sent["headers"]["X-MMe-Client-Info"] == provider.client
    assert sent["headers"]["User-Agent"] == provider.user_agent
    assert (account._uid, account._devid) == ("local-user", "device-uuid")
    await account.close()


async def test_mobileme_uses_provider_model_os_and_user_agent_and_accepts_zero_status():
    provider = MagicMock()
    provider.close = AsyncMock()
    provider.user_agent = "akd/1.0 CFNetwork/test Darwin/test"
    provider.get_client_info.return_value = "<matching-device> <AOSKit>"
    provider.get_headers = AsyncMock(return_value={"X-Apple-I-MD": "otp"})
    account = mac.MacOSAppleAccount(provider)
    account._username = "test@example.com"
    account._set_login_state(LoginState.AUTHENTICATED, {"adsid": "adsid", "idms_pet": "pet"})
    response = {
        "dsid": "123",
        "delegates": {
            "com.apple.mobileme": {
                "status": 0,
                "service-data": {"tokens": {"searchPartyToken": "token"}},
            }
        },
    }
    account._http.post = AsyncMock(return_value=SimpleNamespace(plist=lambda: response))
    assert await account._login_mobileme() is LoginState.LOGGED_IN
    headers = account._http.post.call_args.kwargs["headers"]
    assert headers["X-Mme-Client-Info"] == "<matching-device> <AOSKit>"
    assert headers["User-Agent"] == "com.apple.iCloudHelper/282 CFNetwork/test Darwin/test"
    assert account._login_state_data["mobileme_data"]["tokens"]["searchPartyToken"] == "token"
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
                "midStartProvisioning": "https://example.invalid/start",
                "midFinishProvisioning": "https://example.invalid/finish",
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
                request=httpx.Request("POST", "https://example.invalid"),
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
    assert "provisioning-secret" not in str(error.value)
    assert "RuntimeError" in str(error.value)
    await provider.close()
