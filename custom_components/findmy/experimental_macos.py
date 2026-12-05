# ruff: noqa: PLC0415  # emulator imports must remain lazy for existing accounts
# pyright: basic
"""Opt-in macOS Anisette and account adapter for FindMy.py PR #279.

The released FindMy/anisette packages remain installed for existing sessions.
Only accounts marked aniMacOSExperimental use this adapter. No monkey patches,
implicit migration, binary downloads, or process-wide environment changes.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import importlib.metadata
import io
import json
import locale
import plistlib
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self, Unpack, cast
from urllib.parse import urlsplit

import aiohttp
from homeassistant.exceptions import HomeAssistantError
from homeassistant.requirements import (
    RequirementsNotFound,
    async_clear_install_history,
    async_process_requirements,
)

from findmy import AccountStateMapping, AsyncAppleAccount, LoginState, UnhandledProtocolError, util
from findmy.reports.anisette import BaseAnisetteProvider

from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from findmy.util.http import _HttpRequestOptions

MACOS_TYPE = "aniMacOSExperimental"
_EMULATOR_DISTRIBUTION = "macos-adi-emulator"
_EMULATOR_ARCHIVE = (
    "https://github.com/sacca97/os-findmy-e/archive/d4d2a832baf47d1cf43d989879950ac2aec45f47.zip"
)
MACOS_REQUIREMENT = (
    f"{_EMULATOR_DISTRIBUTION} @ {_EMULATOR_ARCHIVE}#subdirectory=macOS-ADI-emulator"
)
BINARY_SHA256 = "4b6b320f08edcf5d65ed1141399b76a8d9323fee2045c577c5d2f30f35a5dae1"
_MAX_BINARY_SIZE = 32 * 1024 * 1024
_2FA_REQUIRED = 409
type _JsonInput = str | Path | io.TextIOBase | io.BufferedIOBase | Mapping[str, Any]

type _JsonDestination = str | Path | io.TextIOBase | None


class MacOSBackendError(HomeAssistantError):
    """The experimental backend cannot be used safely.

    The subclasses tell the causes apart that need different words and different handling
    (review findings E-3 and E-8). Raised as this class itself: a failure after Apple was
    contacted, such as a refused provisioning.
    """


class MacOSRequirementsError(MacOSBackendError):
    """The optional emulator could not be installed. Trying again later may work."""


class MacOSBinaryError(MacOSBackendError):
    """Apple's ADI binary is missing or is not the supported one. Nothing was sent to Apple."""


class MacOSEmulatorError(MacOSBackendError):
    """The emulator is missing, cannot be imported or did not start.

    Nothing was sent to Apple, and trying again does not help until the installation changes.
    """


class MacOSStateError(MacOSBackendError):
    """The saved state of the emulated device is missing or damaged.

    Nothing was sent to Apple. The entry has to be removed and the account added again, which
    registers a new emulated device.
    """


def uses_macos(account_data: object) -> bool:
    if not isinstance(account_data, dict):
        return False
    anisette = account_data.get("anisette")
    return isinstance(anisette, dict) and anisette.get("type") == MACOS_TYPE


def binary_path(hass: HomeAssistant) -> Path:
    return Path(hass.config.path(".storage", "findmy", "CoreADI.x86_64"))


def validate_binary(path: Path) -> None:
    """Fail before creating a device or sending anything to Apple."""
    try:
        if path.stat().st_size > _MAX_BINARY_SIZE:
            msg = "The supplied macOS ADI binary is too large"
            raise MacOSBackendError(msg)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as err:
        msg = f"Place the supported macOS ADI binary at {path}; see docs/EXPERIMENTAL_MACOS.md"
        raise MacOSBackendError(msg) from err
    if digest != BINARY_SHA256:
        msg = f"The macOS ADI binary at {path} has an unsupported SHA-256; expected {BINARY_SHA256}"
        raise MacOSBackendError(msg)


def emulator_installed() -> bool:
    """Whether the emulator is installed from the pinned archive.

    Home Assistant never treats a URL requirement as installed and would run the
    installer, which needs GitHub, on every start. pip and uv record the source of a URL
    install in direct_url.json (PEP 610); without it the installer runs as before.
    """
    try:
        direct_url = importlib.metadata.distribution(_EMULATOR_DISTRIBUTION).read_text(
            "direct_url.json"
        )
    except importlib.metadata.PackageNotFoundError:
        return False
    if direct_url is None:
        return False
    try:
        source = json.loads(direct_url)
    except ValueError:
        return False
    return isinstance(source, dict) and source.get("url") == _EMULATOR_ARCHIVE


async def async_ensure_binary(hass: HomeAssistant) -> Path:
    """Validate the user-supplied binary, then prepare the optional backend.

    All experimental setup and restoration paths await this before opening a worker
    account. Legacy and remote accounts never reach the dependency installer.
    """
    path = binary_path(hass)
    await hass.async_add_executor_job(validate_binary, path)
    if not hass.config.skip_pip and not await hass.async_add_executor_job(emulator_installed):
        try:
            await async_process_requirements(hass, DOMAIN, [MACOS_REQUIREMENT], is_built_in=False)
        except RequirementsNotFound as err:
            # Home Assistant skips a requirement whose install failed until it restarts.
            # Forget that, so the next setup attempt or retry installs again.
            async_clear_install_history(hass)
            msg = (
                "Could not install the optional macOS ADI emulator; check GitHub/PyPI access "
                "and the Home Assistant dependency installation log"
            )
            raise MacOSRequirementsError(msg) from err
    return path


class MacOSAnisetteProvider(BaseAnisetteProvider):
    """Adapt the isolated macOS ADI backend to FindMy 0.10.2's provider API.

    Construct, use, serialize and close only on the owning FindMy worker.
    Emulator calls stay on that worker instead of the HA event loop.
    """

    def __init__(self, path: Path, state: dict | None = None) -> None:
        super().__init__()
        self._session = None
        # Lazy imports keep the emulator out of all existing authentication paths.
        from ._vendor.anisette_macos._device import (
            Device,  # load only for experimental accounts
        )
        from ._vendor.anisette_macos._session import (
            ProvisioningSession,  # load only for experimental accounts
        )
        from ._vendor.anisette_macos.macos import (
            MacOSADI,  # load only for experimental accounts
        )

        validate_binary(path)
        self._path = path
        self._session = None
        self._headers: dict[str, str] = {}
        if state is not None:
            if state.get("type") != MACOS_TYPE or state.get("version") != 1:
                msg = "Unsupported experimental macOS provider state"
                raise ValueError(msg)
            device_state = state["device"]
            # Do not silently synthesize missing identities during restoration.
            for key in ("clientInfo", "userAgent", "UUID", "identifier", "localUUID", "serial"):
                if not isinstance(device_state.get(key), str) or not device_state[key]:
                    msg = "Incomplete saved macOS device identity"
                    raise ValueError(msg)
            self._device = Device.from_json(device_state)
            encoded = state.get("adi_pb")
            adi_pb = base64.b64decode(encoded, validate=True) if encoded is not None else None
        else:
            # Apple's edge currently expects the Mac OS X spelling (see SideStore #1745).
            self._device = Device(
                client_info=(
                    "<MacBookPro16,2> <Mac OS X;26.0;25A354> "
                    "<com.apple.AuthKit/1 (com.apple.akd/1.0)>"
                )
            )
            adi_pb = None
        try:
            self._adi = MacOSADI(self._device.adi_id, adi_pb, str(path))
        except ValueError, KeyError, TypeError:
            msg = "Invalid saved macOS ADI state"
            raise ValueError(msg) from None
        except Exception as err:  # noqa: BLE001  # sanitize emulator/HTTP boundary failures
            msg = f"macOS ADI initialization failed ({type(err).__name__})"
            raise MacOSBackendError(msg) from None
        self._session = ProvisioningSession(self._adi, self._device)

    @classmethod
    def from_json(cls, val: _JsonInput, /, *, binary: Path | None = None) -> Self:
        if binary is None:
            msg = "Restoring macOS Anisette requires the validated binary path"
            raise MacOSBackendError(msg)
        return cls(binary, dict(util.files.read_data_json(val)))

    def to_json(self, dst: _JsonDestination = None, /) -> dict[str, Any]:
        adi_pb = self._adi.adi_pb
        state = {
            "type": MACOS_TYPE,
            "version": 1,
            "device": self._device.to_json(),
            "adi_pb": base64.b64encode(adi_pb).decode() if adi_pb is not None else None,
        }
        return util.files.save_and_return_json(state, dst)

    @property
    def client(self) -> str:
        return self._device.client_info

    @property
    def user_agent(self) -> str:
        return self._device.user_agent

    def get_client_info(self, application: str) -> str:
        return f"{self.client.rsplit(' <', 1)[0]} <{application}>"

    @property
    def otp(self) -> str:
        return self._headers.get("X-Apple-I-MD", "")

    @property
    def machine(self) -> str:
        return self._headers.get("X-Apple-I-MD-M", "")

    async def get_headers(  # signature follows FindMy's provider interface
        self,
        user_id: str,
        device_id: str,
        serial: str = "0",
        with_client_info: bool = False,  # noqa: FBT001, FBT002
    ) -> dict[str, str]:
        _ = user_id, device_id, serial  # identity comes from the provisioned Mac
        if self._session is None:
            msg = "The macOS Anisette provider is closed"
            raise MacOSBackendError(msg)
        try:
            if not await self._session.is_provisioned():
                await self._session.provision()
            otp = await self._session.request_otp()
        except Exception as err:  # noqa: BLE001  # sanitize emulator/HTTP boundary failures
            # Preserve safe provisioning status; other errors expose only their type.
            from ._vendor.anisette_macos._session import (
                ProvisioningError,  # load only for experimental accounts
            )

            detail = str(err) if isinstance(err, ProvisioningError) else type(err).__name__
            msg = f"Experimental macOS Anisette failed: {detail}"
            raise MacOSBackendError(msg) from None
        self._headers = {
            "X-Apple-I-Client-Time": datetime.now().astimezone().replace(microsecond=0).isoformat(),
            "X-Apple-I-MD": base64.b64encode(bytes(otp.otp)).decode(),
            "X-Apple-I-MD-M": base64.b64encode(bytes(otp.machine_id)).decode(),
            "X-Apple-I-MD-LU": base64.b64encode(self._device.local_user_uuid.encode()).decode(),
            "X-Apple-I-MD-RINFO": str(self._adi.routing_information or 17106176),
            "X-Mme-Device-Id": self._device.device_uuid,
            "X-Apple-I-SRL-NO": self._device.serial,
            "X-Apple-I-TimeZone": str(datetime.now().astimezone().tzinfo),
            "X-Apple-Locale": locale.getlocale()[0] or "en_US",
            "loc": locale.getlocale()[0] or "en_US",
        }
        headers = dict(self._headers)
        if with_client_info:
            headers.update(
                {
                    "X-Mme-Client-Info": self.get_client_info(
                        "com.apple.AOSKit/282 (com.apple.dt.Xcode/3594.4.19)"
                    ),
                    "X-Apple-App-Info": "com.apple.gs.xcode.auth",
                    "X-Xcode-Version": "11.2 (11B41)",
                }
            )
        return headers

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None


class _GSAHttpSession(util.http.HttpSession):
    """PR #279: keep GSA cookies but use a fresh connection for each request."""

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._closed:
            msg = "GSA HTTP session is closed"
            raise RuntimeError(msg)
        if self._session is None:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=5),
                connector=aiohttp.TCPConnector(force_close=True),
            )
        return self._session


class _MacOSHttpSession(util.http.HttpSession):
    """Apply PR #279's host routing to sign-in and 2FA, keeping report pooling."""

    def __init__(self) -> None:
        super().__init__()
        self.gsa = _GSAHttpSession()

    async def request(
        self, method: str, url: str, **kwargs: Unpack[_HttpRequestOptions]
    ) -> util.http.HttpResponse:
        if urlsplit(url).hostname == "gsa.apple.com":
            return await self.gsa.request(method, url, **kwargs)
        return await super().request(method, url, **kwargs)

    async def close(self) -> None:
        try:
            await self.gsa.close()
        finally:
            await super().close()


class MacOSAppleAccount(AsyncAppleAccount):
    """PR #279's account changes, confined to experimental accounts.

    Normalize 2FA in the request response so the released SRP implementation
    retains its proof verification and state handling unchanged.
    """

    def __init__(
        self, anisette: MacOSAnisetteProvider, *, state_info: AccountStateMapping | None = None
    ) -> None:
        super().__init__(anisette, state_info=state_info)
        transport = _MacOSHttpSession()
        self._http = transport
        self._gsa_http = transport.gsa

    @classmethod
    def from_json(cls, val: _JsonInput, /, *, anisette_libs_path: str | Path | None = None) -> Self:
        data = copy.deepcopy(util.files.read_data_json(val))
        if data.get("type") != "account" or not uses_macos(data):
            msg = "Not an experimental macOS account"
            raise ValueError(msg)
        if anisette_libs_path is None:
            msg = "The experimental backend needs its validated macOS binary"
            raise MacOSBackendError(msg)
        provider = MacOSAnisetteProvider.from_json(
            data["anisette"], binary=Path(anisette_libs_path)
        )
        return cls(provider, state_info=cast("AccountStateMapping", data))

    async def _gsa_request(self, parameters: dict[str, Any]) -> dict[str, Any]:
        provider = cast("MacOSAnisetteProvider", self._anisette)
        cpd = await provider.get_cpd(self._uid, self._devid)
        try:
            self._uid = base64.b64decode(cpd["X-Apple-I-MD-LU"], validate=True).decode()
            self._devid = cpd["X-Mme-Device-Id"].lower()
        except KeyError, UnicodeDecodeError, ValueError:
            msg = "The macOS provider returned an invalid identity"
            raise UnhandledProtocolError(msg) from None
        response = await self._gsa_http.post(
            self._ENDPOINT_GSA,
            headers={
                "Content-Type": "text/x-xml-plist",
                "Accept": "*/*",
                "User-Agent": provider.user_agent,
                "X-MMe-Client-Info": self._anisette.client,
            },
            data=plistlib.dumps(
                {"Header": {"Version": "1.0.1"}, "Request": {"cpd": cpd, **parameters}}
            ),
        )
        if not response.ok:
            msg = f"Error response for GSA request: {response.status_code}"
            raise UnhandledProtocolError(msg)
        result = response.plist()["Response"]
        status = result["Status"]
        if (
            parameters.get("o") == "complete"
            and status.get("hsc") == _2FA_REQUIRED
            and not status.get("au")
        ):
            status["au"] = "trustedDeviceSecondaryAuth"
        return result

    async def _login_mobileme(self) -> LoginState:
        if self.login_state != LoginState.AUTHENTICATED:
            msg = "MobileMe login requires an authenticated account"
            raise UnhandledProtocolError(msg)
        provider = cast("MacOSAnisetteProvider", self._anisette)
        headers = {
            "X-Apple-ADSID": self._login_state_data["adsid"],
            "User-Agent": provider.user_agent.replace("akd/1.0", "com.apple.iCloudHelper/282", 1),
            "X-Mme-Client-Info": provider.get_client_info(
                "com.apple.AOSKit/282 (com.apple.accountsd/113)"
            ),
        }
        headers.update(await self.get_anisette_headers())
        response = await self._http.post(
            self._ENDPOINT_LOGIN_MOBILEME,
            auth=(self._username or "", self._login_state_data["idms_pet"]),
            headers=headers,
            data=plistlib.dumps(
                {
                    "apple-id": self._username,
                    "delegates": {"com.apple.mobileme": {}},
                    "password": self._login_state_data["idms_pet"],
                    "client-id": self._uid,
                }
            ),
        )
        data = response.plist()
        mobileme = data.get("delegates", {}).get("com.apple.mobileme", {})
        status = mobileme.get("status", data.get("status"))
        if status != 0:
            msg = f"com.apple.mobileme login failed with status {status}"
            raise UnhandledProtocolError(msg)
        return self._set_login_state(
            LoginState.LOGGED_IN, {"dsid": data["dsid"], "mobileme_data": mobileme["service-data"]}
        )
