# ruff: noqa: PLC0415  # emulator imports must remain lazy for existing accounts
# pyright: basic
"""Opt-in macOS Anisette and account adapter for FindMy.py PR #279.

The released FindMy/anisette packages remain installed for existing sessions.
Only accounts marked aniMacOSExperimental use this adapter. No monkey patches,
implicit migration, binary downloads, or process-wide environment changes.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import copy
import hashlib
import importlib
import importlib.metadata
import io
import json
import locale
import logging
import os
import plistlib
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self, Unpack, cast
from urllib.parse import urlsplit

import aiohttp
from homeassistant import requirements as ha_requirements
from homeassistant.exceptions import HomeAssistantError
from homeassistant.requirements import RequirementsNotFound, async_process_requirements

from findmy import AccountStateMapping, AsyncAppleAccount, LoginState, UnhandledProtocolError, util
from findmy.reports.anisette import BaseAnisetteProvider

from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from findmy.util.http import _HttpRequestOptions

_LOGGER = logging.getLogger(__name__)

MACOS_TYPE = "aniMacOSExperimental"
_EMULATOR_DISTRIBUTION = "macos-adi-emulator"
# The module the vendored transport imports the emulator from (_vendor/anisette_macos/macos.py).
_EMULATOR_MODULE = "macos_adi_emulator.adi"
_EMULATOR_ARCHIVE = (
    "https://github.com/sacca97/os-findmy-e/archive/d4d2a832baf47d1cf43d989879950ac2aec45f47.zip"
)
# SHA-256 of the archive above, downloaded twice on 2026-12-06 with identical bytes
# (1,653,948 bytes; its zip comment is the commit id). Home Assistant installs with uv, which
# checks this hash before it unpacks or builds anything, so an archive with other bytes is
# refused before any of its code runs: a wrong answer for the URL from GitHub, a proxy or a
# CDN node cannot reach the Home Assistant process this way. It does not cover what the
# install pulls from PyPI besides (setuptools for the build, unicorn, certifi), and it says
# nothing about whether the pinned commit is trustworthy, only that it is the one reviewed.
# GitHub promises stable file contents for a commit archive, not stable archive bytes: if it
# ever packs archives differently, the install fails closed with a hash mismatch, and this
# hash has to be updated in a release after checking the new archive's contents.
_EMULATOR_ARCHIVE_SHA256 = "427a76d56c5c180ca93b536ed958e6c0a869c110f587ad47d566adc90246b18f"
# uv records the URL without the fragment in direct_url.json, so emulator_installed() keeps
# comparing against _EMULATOR_ARCHIVE.
MACOS_REQUIREMENT = (
    f"{_EMULATOR_DISTRIBUTION} @ {_EMULATOR_ARCHIVE}"
    f"#sha256={_EMULATOR_ARCHIVE_SHA256}&subdirectory=macOS-ADI-emulator"
)
# The emulator declares unicorn>=2.1.4, and Home Assistant installs it with
# `uv pip install --upgrade`, which takes the newest unicorn on PyPI. Home Assistant runs one
# such command per requirement (homeassistant/requirements.py, _install_requirements_if_missing,
# and util/package.py, install_package), so a separate install of this pin after the
# emulator's own install has finished leaves exactly this version in place. 2.1.4 is the
# version the emulator was written against and also satisfies anisette 1.2.4
# (unicorn>=2.1.1), which shares the package.
_UNICORN_REQUIREMENT = "unicorn==2.1.4"
BINARY_SHA256 = "4b6b320f08edcf5d65ed1141399b76a8d9323fee2045c577c5d2f30f35a5dae1"
_MAX_BINARY_SIZE = 32 * 1024 * 1024
# Failed installs of the emulator in one run of Home Assistant before the preflight stops
# running the installer. Each one is up to three uv runs under Home Assistant's global install
# lock, and the runtime retries a failed setup for as long as Home Assistant runs.
_MAX_FAILED_INSTALLS = 3
_PREFLIGHT_DATA = f"{DOMAIN}_macos_preflight"
_2FA_REQUIRED = 409
# Longest part of Apple's status message that goes into an error text.
_MAX_STATUS_MESSAGE = 200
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
    """Fail before creating a device or sending anything to Apple.

    The file is opened once, and the size check and the hash are about the same bytes. Only a
    regular file is read, and never more than the size limit plus one byte, so that a FIFO or
    a device at the path can neither block this thread nor fill the memory.
    """
    try:
        # Non-blocking, because opening a FIFO for reading would otherwise wait for a writer.
        # A regular file ignores the flag. Symlinks are followed: the hash decides.
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
        with os.fdopen(fd, "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode):
                msg = f"The macOS ADI binary at {path} is not a regular file"
                raise MacOSBinaryError(msg)
            if info.st_size > _MAX_BINARY_SIZE:
                msg = "The supplied macOS ADI binary is too large"
                raise MacOSBinaryError(msg)
            data = file.read(_MAX_BINARY_SIZE + 1)
    except OSError as err:
        msg = f"Place the supported macOS ADI binary at {path}; see docs/EXPERIMENTAL_MACOS.md"
        raise MacOSBinaryError(msg) from err
    if len(data) > _MAX_BINARY_SIZE:  # the file grew after fstat
        msg = "The supplied macOS ADI binary is too large"
        raise MacOSBinaryError(msg)
    if hashlib.sha256(data).hexdigest() != BINARY_SHA256:
        msg = f"The macOS ADI binary at {path} has an unsupported SHA-256; expected {BINARY_SHA256}"
        raise MacOSBinaryError(msg)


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


def emulator_import_failure() -> str | None:
    """Import the emulator and return the type of the error, or None if it imports.

    The metadata can say installed while the package cannot be used: an aborted install, or a
    native library of unicorn that does not load on the host. Blocking; run in an executor.
    """
    # The installer may have added files after this process last looked at sys.path.
    importlib.invalidate_caches()
    try:
        module = importlib.import_module(_EMULATOR_MODULE)
        _ = module.Adid  # the name the vendored transport uses
    except Exception as err:  # noqa: BLE001  # any failure means the same: not usable
        return type(err).__name__
    return None


@dataclass
class _Preflight:
    """State of the preflight for one run of Home Assistant."""

    # Two experimental accounts that start together run the installer once.
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    failed_installs: int = 0


def _preflight(hass: HomeAssistant) -> _Preflight:
    preflight = hass.data.get(_PREFLIGHT_DATA)
    if not isinstance(preflight, _Preflight):
        preflight = hass.data[_PREFLIGHT_DATA] = _Preflight()
    return preflight


def _installing_disabled(hass: HomeAssistant) -> bool:
    # Home Assistant silently drops a requirement named in --skip-pip-packages.
    return hass.config.skip_pip or _EMULATOR_DISTRIBUTION in hass.config.skip_pip_packages


def _forget_requirement(hass: HomeAssistant, attribute: str, requirement: str) -> bool:
    """Remove one requirement from a cache of Home Assistant's requirements manager.

    Home Assistant offers no public way to forget a single requirement (its
    async_clear_install_history forgets the failed installs of every integration). The manager
    is stored in hass.data under DATA_REQUIREMENTS_MANAGER, and its caches are sets of
    requirement strings. If any of that changed, nothing is forgotten and False is returned.
    """
    key = getattr(ha_requirements, "DATA_REQUIREMENTS_MANAGER", None)
    manager = hass.data.get(key) if isinstance(key, str) else None
    entries = getattr(manager, attribute, None)
    if not isinstance(entries, set):
        return False
    entries.discard(requirement)
    return True


def _install_failure(preflight: _Preflight) -> MacOSBackendError:
    """The error for a failed install, by how often the install failed in this run."""
    if preflight.failed_installs >= _MAX_FAILED_INSTALLS:
        msg = (
            f"Installing the optional macOS ADI emulator failed {_MAX_FAILED_INSTALLS} times; "
            "it is not tried again until Home Assistant restarts. Check GitHub/PyPI access and "
            "the Home Assistant dependency installation log"
        )
        return MacOSEmulatorError(msg)
    msg = (
        "Could not install the optional macOS ADI emulator; check GitHub/PyPI access "
        "and the Home Assistant dependency installation log"
    )
    return MacOSRequirementsError(msg)


async def _async_install(hass: HomeAssistant, preflight: _Preflight) -> None:
    """Run Home Assistant's installer for the emulator, a bounded number of times per run."""
    if preflight.failed_installs >= _MAX_FAILED_INSTALLS:
        raise _install_failure(preflight)
    try:
        await async_process_requirements(hass, DOMAIN, [MACOS_REQUIREMENT], is_built_in=False)
    except RequirementsNotFound as err:
        preflight.failed_installs += 1
        # Home Assistant refuses a requirement whose install failed until it restarts. Below the
        # bound, forget only this one, so that the next setup attempt or retry installs again.
        # At the bound Home Assistant's refusal stays, which is what is wanted. If forgetting
        # is not possible, the next attempts fail at once and reach the bound.
        if preflight.failed_installs < _MAX_FAILED_INSTALLS and not _forget_requirement(
            hass, "install_failure_history", MACOS_REQUIREMENT
        ):
            _LOGGER.warning(
                "Cannot reset Home Assistant's failed install of the macOS ADI emulator; "
                "it is installed again after a restart"
            )
        raise _install_failure(preflight) from err
    await _async_hold_unicorn(hass)


async def _async_hold_unicorn(hass: HomeAssistant) -> None:
    """Put unicorn back to the version the emulator was written for.

    Best effort: the emulator works with the newer version uv may have installed, and a
    failure here (for example a Home Assistant release that constrains unicorn differently)
    must not make the backend unusable.
    """
    # Home Assistant skips a requirement it has seen installed in this run, also when the
    # emulator's install has upgraded unicorn since.
    _forget_requirement(hass, "is_installed_cache", _UNICORN_REQUIREMENT)
    try:
        await async_process_requirements(hass, DOMAIN, [_UNICORN_REQUIREMENT], is_built_in=False)
    except RequirementsNotFound:
        _forget_requirement(hass, "install_failure_history", _UNICORN_REQUIREMENT)
        _LOGGER.warning(
            "Could not install %s for the macOS ADI emulator; it uses the unicorn version that "
            "is installed",
            _UNICORN_REQUIREMENT,
        )


async def _async_ensure_emulator(hass: HomeAssistant, preflight: _Preflight) -> None:
    """Make sure the emulator can be imported, installing it if needed and allowed."""
    installed = await hass.async_add_executor_job(emulator_installed)
    disabled = _installing_disabled(hass)
    # Without the pinned install the import is tried only when nothing will be installed:
    # a module imported now would stay loaded in place of the one the installer brings.
    if installed or disabled:
        failure = await hass.async_add_executor_job(emulator_import_failure)
        if failure is None:
            return
        if disabled:
            if installed:
                msg = (
                    f"The optional macOS ADI emulator is installed but cannot be imported "
                    f"({failure}), and Home Assistant is set not to install packages"
                )
            else:
                msg = (
                    "The optional macOS ADI emulator is not installed, and Home Assistant is "
                    "set not to install packages; install it by hand, see "
                    "docs/EXPERIMENTAL_MACOS.md"
                )
            raise MacOSEmulatorError(msg)
    # Not installed, or installed but not importable: run the installer once.
    await _async_install(hass, preflight)
    failure = await hass.async_add_executor_job(emulator_import_failure)
    if failure is not None:
        msg = f"The optional macOS ADI emulator is installed but cannot be imported ({failure})"
        raise MacOSEmulatorError(msg)


async def async_ensure_binary(hass: HomeAssistant) -> Path:
    """Validate the user-supplied binary, then make sure the emulator can be imported.

    All experimental setup and restoration paths await this before opening a worker
    account. Legacy and remote accounts never reach the dependency installer.

    Raises MacOSBinaryError for the binary; MacOSRequirementsError if an install failed and a
    later attempt may work; MacOSEmulatorError if the emulator cannot be used and trying again
    in this run of Home Assistant does not help.
    """
    preflight = _preflight(hass)
    failed_before = preflight.failed_installs
    path = binary_path(hass)
    await hass.async_add_executor_job(validate_binary, path)
    async with preflight.lock:
        if preflight.failed_installs != failed_before:
            # An install ran and failed while this call was under way. Running it again at
            # once would fail the same way; report that failure instead.
            raise _install_failure(preflight)
        await _async_ensure_emulator(hass, preflight)
    return path


def _is_int(value: object) -> bool:
    # A plist boolean is a Python bool, which is an int too.
    return isinstance(value, int) and not isinstance(value, bool)


def _require_identity(device_state: Mapping[str, Any]) -> None:
    # Do not silently synthesize missing identities during restoration.
    for key in ("clientInfo", "userAgent", "UUID", "identifier", "localUUID", "serial"):
        value = device_state.get(key)
        if not isinstance(value, str) or not value:
            msg = "Incomplete saved macOS device identity"
            raise MacOSStateError(msg)


def _check_saved_adi_state(adi_pb: bytes, identifier: str) -> None:
    """Check the saved daemon state as the vendored MacOSADI reads it, before it is built.

    MacOSADI raises ValueError, KeyError and TypeError both for damaged state and from the
    emulator it starts. Checking the state here first tells the two apart: a failure while
    building MacOSADI after this passed comes from the emulator.
    """
    msg = "Invalid saved macOS ADI state"
    try:
        state = json.loads(adi_pb)
    except ValueError:
        raise MacOSStateError(msg) from None
    if (
        not isinstance(state, dict)
        or state.get("provider") != "macos"
        or state.get("version") != 1
        or state.get("identifier") != identifier
    ):
        raise MacOSStateError(msg)
    host_uuid = state.get("host_uuid")
    files = state.get("files")
    routing = state.get("routing_information")
    if not isinstance(host_uuid, str) or not isinstance(files, dict):
        raise MacOSStateError(msg)
    if routing is not None and not (_is_int(routing) and 0 <= routing < 1 << 64):
        raise MacOSStateError(msg)
    try:
        if len(bytes.fromhex(host_uuid)) != 16:  # noqa: PLR2004  # a UUID
            raise MacOSStateError(msg)
        for contents in files.values():
            base64.b64decode(contents, validate=True)
    except ValueError, TypeError:
        raise MacOSStateError(msg) from None


# Provider closes started from synchronous code; kept until done so they are not collected.
_PENDING_CLOSES: set[asyncio.Task[None]] = set()


class MacOSAnisetteProvider(BaseAnisetteProvider):
    """Adapt the isolated macOS ADI backend to FindMy 0.10.2's provider API.

    Construct, use, serialize and close only on the owning FindMy worker. The emulator
    itself runs in a thread of its own (see _vendor/anisette_macos/macos.py), so that neither
    the worker's loop nor Home Assistant's waits for emulation, and it is built on first use,
    not here.
    """

    def __init__(self, path: Path, state: Mapping[str, Any] | None = None) -> None:
        """Build a new emulated Mac, or restore one from ``state``.

        Raises MacOSBinaryError for the binary and MacOSStateError for a missing or damaged
        ``state``. The emulator is imported and started by the first call of get_headers,
        which raises MacOSEmulatorError if that fails.
        """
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
        self._headers: dict[str, str] = {}
        if state is not None:
            if not isinstance(state, Mapping):
                msg = "The saved macOS provider state is not a mapping"
                raise MacOSStateError(msg)
            if state.get("type") != MACOS_TYPE or state.get("version") != 1:
                msg = "Unsupported experimental macOS provider state"
                raise MacOSStateError(msg)
            device_state = state.get("device")
            if not isinstance(device_state, Mapping):
                msg = "Incomplete saved macOS device identity"
                raise MacOSStateError(msg)
            _require_identity(device_state)
            self._device = Device.from_json(cast("Any", device_state))
            # to_json always writes the daemon state; without it the restored device would
            # silently start unprovisioned under the saved identity.
            encoded = state.get("adi_pb")
            try:
                adi_pb = base64.b64decode(cast("Any", encoded), validate=True)
            except binascii.Error, ValueError, TypeError:
                msg = "Invalid saved macOS ADI state"
                raise MacOSStateError(msg) from None
            _check_saved_adi_state(adi_pb, self._device.adi_id)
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
            # Checks the saved state and the binary once more; no emulator is built yet.
            self._adi = MacOSADI(self._device.adi_id, adi_pb, str(path))
        except Exception as err:  # noqa: BLE001  # sanitize emulator boundary failures
            # The state passed the checks above, so this is not damaged data.
            msg = f"The macOS ADI emulator could not be set up ({type(err).__name__})"
            raise MacOSEmulatorError(msg) from None
        self._session = ProvisioningSession(self._adi, self._device)

    @classmethod
    def from_json(cls, val: _JsonInput, /, *, binary: Path | None = None) -> Self:
        if binary is None:
            msg = "Restoring macOS Anisette requires the validated binary path"
            raise MacOSBinaryError(msg)
        try:
            state = util.files.read_data_json(val)
        except (OSError, ValueError) as err:
            msg = f"The saved macOS provider state cannot be read ({type(err).__name__})"
            raise MacOSStateError(msg) from None
        if not isinstance(state, Mapping):
            msg = "The saved macOS provider state is not a mapping"
            raise MacOSStateError(msg)
        return cls(binary, dict(state))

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
        from ._vendor.anisette_macos._session import (
            ProvisioningError,  # load only for experimental accounts
        )
        from ._vendor.anisette_macos.macos import (
            EmulatorError,  # load only for experimental accounts
        )

        try:
            # The first use of the emulator in this call: on the very first one it is
            # imported and the emulated daemon is booted. Apple has not been contacted yet.
            provisioned = await self._session.is_provisioned()
        except Exception as err:  # noqa: BLE001  # sanitize emulator boundary failures
            # The texts of the vendored EmulatorError (a deadline, a thread that does not
            # stop) carry no state; of anything else only the type is safe to show.
            detail = str(err) if isinstance(err, EmulatorError) else type(err).__name__
            msg = f"The macOS ADI emulator failed ({detail})"
            raise MacOSEmulatorError(msg) from None
        try:
            if not provisioned:
                await self._session.provision()
            otp = await self._session.request_otp()
        except ProvisioningError as err:
            # Its text names the step and the problem in fixed words, see _session.py.
            msg = f"Experimental macOS Anisette: {err}"
            raise MacOSBackendError(msg) from None
        except Exception as err:  # noqa: BLE001  # sanitize emulator/HTTP boundary failures
            detail = str(err) if isinstance(err, EmulatorError) else type(err).__name__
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
        """Close the provider. Idempotent, and never raises.

        AsyncAppleAccount.close catches only three error types from here; anything else would
        skip the close of the account's HTTP sessions, and its closed flag makes every later
        close a no-op.
        """
        session, self._session = self._session, None
        self._close_emulator()
        if session is None:
            return
        try:
            await session.close()
        except Exception as err:  # noqa: BLE001  # the account must still close its sessions
            _LOGGER.warning("Closing the macOS Anisette provider failed (%s)", type(err).__name__)

    def _close_emulator(self) -> None:
        """Stop the emulator's thread and drop the emulator. Idempotent, and never raises."""
        adi = getattr(self, "_adi", None)  # missing if the constructor failed before it
        if adi is None:
            return
        try:
            adi.close()
        except Exception as err:  # noqa: BLE001  # closing must go on
            _LOGGER.warning("Stopping the macOS ADI emulator failed (%s)", type(err).__name__)

    def close_soon(self) -> None:
        """Close from synchronous code, for a provider whose owner could not be built.

        On a running loop the close is scheduled there. Without one the provider is only
        marked closed: nothing has been sent yet, so its HTTP client holds no connection.
        """
        if self._session is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._session = None
            self._close_emulator()
            return
        task = loop.create_task(self.close())
        _PENDING_CLOSES.add(task)
        task.add_done_callback(_PENDING_CLOSES.discard)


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


# The steps of the sign-in as error texts name them, by the "o" value the library sends.
_GSA_STEPS = {"init": "the GSA sign-in (init)", "complete": "the GSA sign-in (complete)"}
_MOBILEME_STEP = "the MobileMe sign-in"
# Fields of the decrypted spd that FindMy's _gsa_authenticate reads by key.
_SPD_FIELDS = frozenset({"adsid", "GsIdmsToken"})


def _answer_error(step: str, name: str) -> UnhandledProtocolError:
    # Only the name of the field: values in Apple's answer may be tokens or personal data.
    return UnhandledProtocolError(
        f"Unexpected answer from Apple during {step}: '{name}' is missing or has the wrong type"
    )


def _read_plist(response: util.http.HttpResponse, step: str) -> dict[Any, Any]:
    try:
        return response.plist()
    except Exception:  # noqa: BLE001  # the plist parser raises many types for bad input
        msg = f"Unexpected answer from Apple during {step}: not a property list"
        raise UnhandledProtocolError(msg) from None


# What FindMy's _gsa_authenticate reads from the answer to its first request, by type.
_GSA_INIT_FIELDS: tuple[tuple[str, type | tuple[type, ...]], ...] = (
    ("sp", str),
    ("s", bytes),
    ("i", int),
    ("B", bytes),
)


def _check_gsa_init(answer: Mapping[Any, Any], step: str) -> None:
    for name, kind in _GSA_INIT_FIELDS:
        if not isinstance(answer.get(name), kind) or isinstance(answer[name], bool):
            raise _answer_error(step, name)
    if answer["i"] <= 0:
        raise _answer_error(step, "i")
    if "c" not in answer:
        raise _answer_error(step, "c")


def _check_gsa_answer(result: Mapping[Any, Any], operation: object, step: str) -> dict[str, Any]:
    """Check the fields FindMy's _gsa_authenticate reads from a GSA answer.

    Types only. Values are left to the library, so that its own checks, the SRP proof (M2)
    above all, stay in force.
    """
    answer = result.get("Response")
    if not isinstance(answer, dict):
        raise _answer_error(step, "Response")
    status = answer.get("Status")
    if not isinstance(status, dict):
        raise _answer_error(step, "Response.Status")
    if not _is_int(status.get("ec")):
        raise _answer_error(step, "Status.ec")
    if status["ec"] != 0:
        # The library raises InvalidCredentialsError with Apple's text appended to its own.
        if not isinstance(status.get("em"), str):
            raise _answer_error(step, "Status.em")
        return answer
    if status.get("au") is not None and not isinstance(status["au"], str):
        raise _answer_error(step, "Status.au")
    if operation == "init":
        _check_gsa_init(answer, step)
    elif operation == "complete" and not isinstance(answer.get("spd"), bytes):
        # Also for a two-factor signal: its account id and token are in spd.
        raise _answer_error(step, "spd")
    return answer


def _is_zero(status: object) -> bool:
    return _is_int(status) and status == 0


def _one_line(text: object) -> str:
    """Apple's status message as one line of printable characters, cut to a sensible length."""
    if not isinstance(text, str):
        return ""
    line = " ".join("".join(char if char.isprintable() else " " for char in text).split())
    if len(line) > _MAX_STATUS_MESSAGE:
        line = line[: _MAX_STATUS_MESSAGE - 1].rstrip() + "…"
    return line


def _mobileme_failure(
    status: object, primary: Mapping[Any, Any], secondary: Mapping[Any, Any]
) -> UnhandledProtocolError:
    """The error for a refused MobileMe sign-in, with Apple's status and message.

    The message is Apple's explanation (an account that is locked, for example), the only hint
    a user gets; FindMy includes it too. It is reduced to one line so that it cannot forge log
    lines, and cut so that a long page cannot flood the form.
    """
    code = "missing" if status is None else "of the wrong type"
    if _is_int(status):
        code = str(status)
    message = _one_line(primary.get("status-message")) or _one_line(secondary.get("status-message"))
    msg = f"com.apple.mobileme login failed with status {code}"
    return UnhandledProtocolError(f"{msg}: {message}" if message else msg)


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
            raise MacOSBinaryError(msg)
        provider = MacOSAnisetteProvider.from_json(
            data["anisette"], binary=Path(anisette_libs_path)
        )
        try:
            return cls(provider, state_info=cast("AccountStateMapping", data))
        except BaseException:
            # A damaged account part (ids, login state) fails here, after the provider was
            # built; the caller never sees the provider and could not close it.
            provider.close_soon()
            raise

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
        operation = parameters.get("o")
        step = _GSA_STEPS.get(str(operation), "a GSA request")
        result = _check_gsa_answer(_read_plist(response, step), operation, step)
        status = result["Status"]
        if operation == "complete" and status.get("hsc") == _2FA_REQUIRED and not status.get("au"):
            status["au"] = "trustedDeviceSecondaryAuth"
        return result

    async def _gsa_authenticate(
        self, username: str | None = None, password: str | None = None
    ) -> LoginState:
        """Run FindMy's sign-in unchanged, but without a bare KeyError for a damaged answer.

        _gsa_request has checked the plain fields by then. What remains are the fields of the
        encrypted spd, which only the library decrypts and reads by key; one that is missing
        would otherwise end the config flow as "Unknown error".
        """
        try:
            return await super()._gsa_authenticate(username, password)
        except KeyError as err:
            name = err.args[0] if err.args and err.args[0] in _SPD_FIELDS else "a field"
            raise _answer_error(_GSA_STEPS["complete"], f"spd.{name}") from None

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
        if not response.ok:
            msg = f"Error response for MobileMe login: {response.status_code}"
            raise UnhandledProtocolError(msg)
        data = _read_plist(response, _MOBILEME_STEP)
        # The sign-in succeeded only if the MobileMe delegate reports status 0 and the answer
        # as a whole reports 0 or nothing. FindMy 0.10.2 takes the first non-zero of the two
        # (`delegate or top-level`), which rejects a successful answer without a top-level
        # status; the earlier `delegate.get("status", top-level)` accepted a top-level failure
        # whenever the delegate said 0. Neither side may fail.
        top_status = data.get("status")
        if top_status is not None and not _is_zero(top_status):
            # Apple may omit the delegates when the whole sign-in fails.
            delegates = data.get("delegates")
            delegate = delegates.get("com.apple.mobileme") if isinstance(delegates, dict) else None
            raise _mobileme_failure(
                top_status, data, delegate if isinstance(delegate, dict) else {}
            )
        delegates = data.get("delegates")
        if not isinstance(delegates, dict):
            raise _answer_error(_MOBILEME_STEP, "delegates")
        mobileme = delegates.get("com.apple.mobileme")
        if not isinstance(mobileme, dict):
            raise _answer_error(_MOBILEME_STEP, "delegates.com.apple.mobileme")
        if not _is_zero(mobileme.get("status")):
            raise _mobileme_failure(mobileme.get("status"), mobileme, data)
        dsid = data.get("dsid")
        # The report fetch sends dsid as the user name of Basic authentication.
        if not isinstance(dsid, str) or not dsid:
            raise _answer_error(_MOBILEME_STEP, "dsid")
        service_data = mobileme.get("service-data")
        if not isinstance(service_data, dict):
            raise _answer_error(_MOBILEME_STEP, "com.apple.mobileme.service-data")
        # The Find My token inside is not checked here: FindMy reads it when fetching and
        # raises KeyError('searchPartyToken'), which the config flow recognises.
        return self._set_login_state(
            LoginState.LOGGED_IN, {"dsid": dsid, "mobileme_data": service_data}
        )
