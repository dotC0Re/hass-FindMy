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
import functools
import hashlib
import importlib
import importlib.metadata
import io
import json
import locale
import logging
import os
import plistlib
import re
import stat
import time
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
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
from .gsa import APP_HEADERS, keep_error_code

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from findmy.util.http import _HttpRequestOptions

_LOGGER = logging.getLogger(__name__)

MACOS_TYPE = "aniMacOSExperimental"
_EMULATOR_DISTRIBUTION = "macos-adi-emulator"
# The module the vendored transport imports the emulator from (_vendor/anisette_macos/macos.py).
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
#
# The setuptools that builds the archive cannot be pinned from here. Home Assistant's installer
# passes its constraints (package_constraints.txt, which does pin setuptools) with uv's
# `--constraint`, and that applies to the packages that get installed, not to the isolated
# environment uv builds a source archive in: that would need `--build-constraint`, which
# Home Assistant does not pass and a requirement string cannot carry. The archive's hash covers
# the emulator's own code; the build backend is whatever PyPI serves at install time.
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
# A package the emulator's install may upgrade inside Home Assistant, and is put back if it did.
# Home Assistant constrains it only from below (`certifi>=2021.5.30` in its
# package_constraints.txt), and installs with `uv pip install --upgrade`.
_CERTIFI = "certifi"
_PREFLIGHT_DATA = f"{DOMAIN}_macos_preflight"
_TOO_LARGE = (
    f"The macOS ADI binary is too large (more than {_MAX_BINARY_SIZE >> 20} MiB), so it is not "
    "the supported file; replace it, see docs/EXPERIMENTAL_MACOS.md"
)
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
    # The debug lines name no path: the error texts show it where the user needs it.
    try:
        # Non-blocking, because opening a FIFO for reading would otherwise wait for a writer.
        # A regular file ignores the flag. Symlinks are followed: the hash decides.
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
        with os.fdopen(fd, "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode):
                _LOGGER.debug("macOS ADI binary: found, but it is not a regular file")
                msg = (
                    f"The macOS ADI binary at {path} is not a regular file; "
                    "replace it with the supported file, see docs/EXPERIMENTAL_MACOS.md"
                )
                raise MacOSBinaryError(msg)
            if info.st_size > _MAX_BINARY_SIZE:
                _LOGGER.debug(
                    "macOS ADI binary: found, %d bytes, over the size limit", info.st_size
                )
                raise MacOSBinaryError(_TOO_LARGE)
            data = file.read(_MAX_BINARY_SIZE + 1)
    except OSError as err:
        _LOGGER.debug("macOS ADI binary: not found or not readable (%s)", type(err).__name__)
        msg = (
            f"The macOS ADI binary cannot be read at {path} ({type(err).__name__}). "
            "Place the supported macOS ADI binary there; see docs/EXPERIMENTAL_MACOS.md"
        )
        raise MacOSBinaryError(msg) from err
    if len(data) > _MAX_BINARY_SIZE:  # the file grew after fstat
        _LOGGER.debug("macOS ADI binary: found, grew past the size limit while it was read")
        raise MacOSBinaryError(_TOO_LARGE)
    matches = hashlib.sha256(data).hexdigest() == BINARY_SHA256
    _LOGGER.debug("macOS ADI binary: found, %d bytes, SHA-256 matches: %s", len(data), matches)
    if not matches:
        msg = (
            f"The macOS ADI binary at {path} has an unsupported SHA-256; expected {BINARY_SHA256}. "
            "Replace it with the supported file, see docs/EXPERIMENTAL_MACOS.md"
        )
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


_VERSION = re.compile(r"[0-9A-Za-z.+!_-]{1,40}")


def installed_version(distribution: str) -> str | None:
    """The version an installed distribution's metadata states, or None if it is not installed.

    Only the metadata is read, nothing is imported. A version that does not look like one
    comes back as "unreadable", so that whatever damaged metadata holds never reaches a log
    line or a diagnostics file. Blocking; run in an executor.
    """
    try:
        version = importlib.metadata.version(distribution)
    except importlib.metadata.PackageNotFoundError:
        return None
    except Exception:  # noqa: BLE001  # damaged metadata raises many types
        return "unreadable"
    return version if version and _VERSION.fullmatch(version) else "unreadable"


def emulator_import_failure() -> str | None:
    """Try to import the emulator in a child process; None if it imports, else a short reason.

    The metadata can say installed while the package cannot be used: an aborted install, or a
    native library of unicorn that does not load on the host. The import runs in a child
    process, never in this one: it loads Unicorn's native library, and a library that crashes
    while it loads must end the check, not Home Assistant. The reason is the type of the
    error or how the child ended ("the check process ended (SIGSEGV)", "no answer within
    60 s"), never a text of the emulator. Blocking for up to a minute; run in an executor.
    """
    from ._vendor.anisette_macos import (
        macos as vendored,  # load only for experimental accounts
    )

    check = vendored.emulator_import_check()
    _LOGGER.debug(
        "macOS ADI emulator: import check in a child process took %.2f s: %s",
        check.seconds,
        check.failure or "imports",
    )
    return check.failure


@dataclass
class _Preflight:
    """State of the preflight for one run of Home Assistant."""

    # Two experimental accounts that start together run the installer once.
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    failed_installs: int = 0
    # One of the fixed texts of _install_failure, for the diagnostics.
    last_install_failure: str | None = None


@dataclass(frozen=True, slots=True)
class PreflightStatus:
    """What the diagnostics report about the preflight: plain values, no secrets."""

    failed_installs: int
    max_failed_installs: int
    last_install_failure: str | None


def preflight_status(hass: HomeAssistant) -> PreflightStatus:
    """The state of the preflight in this run of Home Assistant. Read-only; loop only."""
    preflight = hass.data.get(_PREFLIGHT_DATA)
    if not isinstance(preflight, _Preflight):
        return PreflightStatus(0, _MAX_FAILED_INSTALLS, None)
    return PreflightStatus(
        preflight.failed_installs, _MAX_FAILED_INSTALLS, preflight.last_install_failure
    )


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
    """The error for a failed install, by how often the install failed in this run.

    The text is one of two fixed ones, and is kept for the diagnostics.
    """
    if preflight.failed_installs >= _MAX_FAILED_INSTALLS:
        msg = (
            f"Installing the optional macOS ADI emulator failed {_MAX_FAILED_INSTALLS} times; "
            "it is not tried again until Home Assistant restarts. Check GitHub/PyPI access and "
            "the Home Assistant dependency installation log"
        )
        error: MacOSBackendError = MacOSEmulatorError(msg)
    else:
        msg = (
            "Could not install the optional macOS ADI emulator; check GitHub/PyPI access "
            "and the Home Assistant dependency installation log"
        )
        error = MacOSRequirementsError(msg)
    preflight.last_install_failure = msg
    return error


async def _async_install(hass: HomeAssistant, preflight: _Preflight) -> None:
    """Run Home Assistant's installer for the emulator, a bounded number of times per run."""
    if preflight.failed_installs >= _MAX_FAILED_INSTALLS:
        _LOGGER.debug(
            "macOS ADI emulator: install not tried, the limit of failed installs is reached"
        )
        raise _install_failure(preflight)
    attempt = preflight.failed_installs + 1
    certifi_before = await hass.async_add_executor_job(installed_version, _CERTIFI)
    _LOGGER.debug(
        "macOS ADI emulator: install attempt %d (failed so far: %d of at most %d) started",
        attempt,
        preflight.failed_installs,
        _MAX_FAILED_INSTALLS,
    )
    started = time.perf_counter()
    try:
        await async_process_requirements(hass, DOMAIN, [MACOS_REQUIREMENT], is_built_in=False)
    except RequirementsNotFound as err:
        _LOGGER.debug(
            "macOS ADI emulator: install attempt %d failed after %.1f s",
            attempt,
            time.perf_counter() - started,
        )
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
    _LOGGER.debug(
        "macOS ADI emulator: install attempt %d succeeded after %.1f s",
        attempt,
        time.perf_counter() - started,
    )
    await _async_hold_unicorn(hass)
    await _async_restore_certifi(hass, certifi_before)


async def _async_put_back(hass: HomeAssistant, requirement: str) -> bool:
    """Install one pinned requirement again, after the emulator's install changed it.

    Home Assistant installs each requirement with a uv run of its own, so this leaves exactly
    the pinned version in place. Returns whether it worked; a failure is reported by the caller.
    """
    # Home Assistant skips a requirement it has seen installed in this run, also when the
    # emulator's install has changed the package since.
    _forget_requirement(hass, "is_installed_cache", requirement)
    try:
        await async_process_requirements(hass, DOMAIN, [requirement], is_built_in=False)
    except RequirementsNotFound:
        _forget_requirement(hass, "install_failure_history", requirement)
        return False
    return True


async def _async_hold_unicorn(hass: HomeAssistant) -> None:
    """Put unicorn back to the version the emulator was written for.

    Best effort: the emulator works with the newer version uv may have installed, and a
    failure here (for example a Home Assistant release that constrains unicorn differently)
    must not make the backend unusable.
    """
    if await _async_put_back(hass, _UNICORN_REQUIREMENT):
        version = await hass.async_add_executor_job(installed_version, "unicorn")
        _LOGGER.debug("macOS ADI emulator: unicorn held at %s", version)
        return
    _LOGGER.warning(
        "Could not install %s for the macOS ADI emulator; it uses the unicorn version that "
        "is installed",
        _UNICORN_REQUIREMENT,
    )


async def _async_restore_certifi(hass: HomeAssistant, before: str | None) -> None:
    """Put certifi back to the version that was installed before the emulator's install.

    The emulator pulls certifi in, Home Assistant only constrains it from below and installs
    with `--upgrade`, so the install can replace the CA bundle every TLS connection of Home
    Assistant uses. Best effort, like the unicorn hold, and never repeated: a failure leaves
    the newer version in place, which is what Home Assistant would have installed anyway.
    """
    after = await hass.async_add_executor_job(installed_version, _CERTIFI)
    if before in {None, "unreadable", after}:
        _LOGGER.debug("macOS ADI emulator: %s stays at %s", _CERTIFI, after)
        return
    _LOGGER.debug(
        "macOS ADI emulator: the install changed %s from %s to %s, putting it back",
        _CERTIFI,
        before,
        after,
    )
    requirement = f"{_CERTIFI}=={before}"
    if await _async_put_back(hass, requirement):
        restored = await hass.async_add_executor_job(installed_version, _CERTIFI)
        _LOGGER.debug("macOS ADI emulator: %s is at %s again", _CERTIFI, restored)
        return
    _LOGGER.warning(
        "Could not put %s back to %s after installing the macOS ADI emulator; it stays at %s",
        _CERTIFI,
        before,
        after,
    )


async def _async_ensure_emulator(hass: HomeAssistant, preflight: _Preflight) -> None:
    """Make sure the emulator can be imported, installing it if needed and allowed."""
    installed = await hass.async_add_executor_job(emulator_installed)
    disabled = _installing_disabled(hass)
    _LOGGER.debug(
        "macOS ADI emulator: installed from the pinned archive: %s; installing is disabled: %s",
        installed,
        disabled,
    )
    # Without the pinned install the import is tried only when nothing will be installed:
    # whatever imports then is not the pinned emulator, and the installer replaces it anyway.
    if installed or disabled:
        failure = await hass.async_add_executor_job(emulator_import_failure)
        if failure is None:
            await _async_log_versions(hass)
            return
        _LOGGER.debug("macOS ADI emulator: import failed (%s)", failure)
        if disabled:
            if installed:
                msg = (
                    f"The optional macOS ADI emulator is installed but cannot be imported "
                    f"({failure}), and Home Assistant is set not to install packages "
                    "(--skip-pip): reinstall it by hand, see docs/EXPERIMENTAL_MACOS.md"
                )
            else:
                msg = (
                    "The optional macOS ADI emulator is not installed, and Home Assistant is "
                    "set not to install packages (--skip-pip); install it by hand, see "
                    "docs/EXPERIMENTAL_MACOS.md"
                )
            raise MacOSEmulatorError(msg)
    # Not installed, or installed but not importable: run the installer once.
    await _async_install(hass, preflight)
    failure = await hass.async_add_executor_job(emulator_import_failure)
    if failure is not None:
        _LOGGER.debug("macOS ADI emulator: import after the install failed (%s)", failure)
        msg = (
            f"The optional macOS ADI emulator is installed but cannot be imported ({failure}); "
            "see the Home Assistant log for the installation of macos-adi-emulator and unicorn"
        )
        raise MacOSEmulatorError(msg)
    await _async_log_versions(hass)


async def _async_log_versions(hass: HomeAssistant) -> None:
    """Log the versions the emulator will run with, if anyone reads debug lines."""
    if not _LOGGER.isEnabledFor(logging.DEBUG):
        return
    emulator, unicorn = await hass.async_add_executor_job(
        lambda: (installed_version(_EMULATOR_DISTRIBUTION), installed_version("unicorn"))
    )
    _LOGGER.debug("macOS ADI emulator: ready, emulator %s, unicorn %s", emulator, unicorn)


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
    _LOGGER.debug("macOS preflight: checking the binary, then the emulator")
    await hass.async_add_executor_job(validate_binary, path)
    async with preflight.lock:
        if preflight.failed_installs != failed_before:
            # An install ran and failed while this call was under way. Running it again at
            # once would fail the same way; report that failure instead.
            _LOGGER.debug("macOS preflight: an install failed while this call waited")
            raise _install_failure(preflight)
        await _async_ensure_emulator(hass, preflight)
    _LOGGER.debug("macOS preflight: passed")
    return path


def _is_int(value: object) -> bool:
    # A plist boolean is a Python bool, which is an int too.
    return isinstance(value, int) and not isinstance(value, bool)


def _require_identity(device_state: Mapping[str, Any]) -> None:
    # Do not silently synthesize missing identities during restoration.
    for key in ("clientInfo", "userAgent", "UUID", "identifier", "localUUID", "serial"):
        value = device_state.get(key)
        if not isinstance(value, str) or not value:
            # The name of the field only, never what it holds.
            msg = f"Incomplete saved macOS device identity: '{key}' is missing or not text"
            raise MacOSStateError(msg)


def _adi_state_header_problem(state: object, identifier: str) -> str | None:
    """Why the top level of a saved daemon state is wrong, in fixed words, or None."""
    if not isinstance(state, dict):
        return "it is not a mapping"
    values = cast("dict[str, Any]", state)
    if values.get("provider") != "macos" or values.get("version") != 1:
        return "it was not written by this backend or has another version"
    if values.get("identifier") != identifier:
        return "it belongs to another device"
    routing = values.get("routing_information")
    if routing is not None and not (_is_int(routing) and 0 <= routing < 1 << 64):
        return "'routing_information' is not a valid number"
    return None


def _adi_state_content_problem(state: Mapping[str, Any]) -> str | None:
    """Why the host id or the files of a saved daemon state are wrong, or None."""
    host_uuid = state.get("host_uuid")
    files = state.get("files")
    if not isinstance(host_uuid, str):
        return "'host_uuid' is missing or not text"
    if not isinstance(files, dict):
        return "'files' is missing or not a mapping"
    try:
        host_id = bytes.fromhex(host_uuid)
    except ValueError:
        return "'host_uuid' is not hexadecimal"
    if len(host_id) != 16:  # noqa: PLR2004  # a UUID
        return "'host_uuid' has the wrong length"
    try:
        for contents in cast("dict[str, Any]", files).values():
            base64.b64decode(contents, validate=True)
    except ValueError, TypeError:
        return "a file in 'files' is not valid base64"
    return None


def _check_saved_adi_state(adi_pb: bytes, identifier: str) -> None:
    """Check the saved daemon state as the vendored MacOSADI reads it, before it is built.

    MacOSADI raises ValueError, KeyError and TypeError both for damaged state and from the
    emulator it starts. Checking the state here first tells the two apart: a failure while
    building MacOSADI after this passed comes from the emulator. The error names what is
    wrong in fixed words, never a value of the state.
    """
    try:
        state = json.loads(adi_pb)
    except ValueError:
        problem: str | None = "it is not JSON"
    else:
        problem = _adi_state_header_problem(state, identifier)
        if problem is None:
            problem = _adi_state_content_problem(state)
    if problem is not None:
        msg = f"Invalid saved macOS ADI state: {problem}"
        raise MacOSStateError(msg)


# Provider closes started from synchronous code; kept until done so they are not collected.
_PENDING_CLOSES: set[asyncio.Task[None]] = set()

# The longest failure text kept in the status record. The texts are fixed words plus a status
# code or a field name; the cut only guards against one that is not.
_MAX_FAILURE_TEXT = 300

_LOCALE_FORM = re.compile(r"[a-z]{2,3}_[A-Z]{2}")


@functools.cache
def _host_locale() -> str:
    """The host's locale if it has the form language_REGION (de_DE), otherwise en_US.

    A container with LANG=C.UTF-8 reports "C", which no Mac sends. Computed once: the locale
    of a running Home Assistant does not change.

    The other values of the identity sent to Apple (the client info that says macOS 26.0, the
    Xcode headers of the two-factor requests, the time zone, the user agent) are deliberately
    left as the upstream pull requests send them. Users report sign-ins working with them,
    nothing can be tested against Apple from here, and a value changed on a guess could break
    an account that works. Review finding E-15 stays open for them.
    """
    try:
        language = locale.getlocale()[0]
    except ValueError:  # an unknown locale name in the environment
        language = None
    return language if language and _LOCALE_FORM.fullmatch(language) else "en_US"


@dataclass(frozen=True, slots=True)
class MacOSFailure:
    """The latest failure of the provider: where, in fixed words, and when."""

    step: str
    text: str
    at: datetime


@dataclass(frozen=True, slots=True)
class MacOSProviderStatus:
    """What the provider knows about itself, for the diagnostics.

    An immutable record of plain values that the worker replaces as a whole whenever something
    happens, so Home Assistant's loop can read the attribute that holds it at any time without
    a lock and never sees a half-updated state. Nothing in it identifies the device: counts,
    times, durations and fixed texts only.
    """

    # Whether this provider restored a saved identity, as opposed to making a new one.
    restored: bool
    # None until the emulator has been asked, which happens with the first header request.
    provisioned: bool | None = None
    # Provisionings that ran to the end in this run (a restored device needs none).
    provisionings: int = 0
    last_provisioning_duration: float | None = None
    header_requests: int = 0
    header_failures: int = 0
    last_header_at: datetime | None = None
    last_header_duration: float | None = None
    last_failure: MacOSFailure | None = None


class MacOSAnisetteProvider(BaseAnisetteProvider):
    """Adapt the isolated macOS ADI backend to FindMy 0.10.2's provider API.

    Construct, use, serialize and close only on the owning FindMy worker. The emulator
    itself runs in a child process of its own (see _vendor/anisette_macos/macos.py): neither
    the worker's loop nor Home Assistant's waits for emulation, and a crash or a hang of the
    emulator ends that process, not Home Assistant. The process is started on first use, not
    here.
    """

    def __init__(self, path: Path, state: Mapping[str, Any] | None = None) -> None:
        """Build a new emulated Mac, or restore one from ``state``.

        Raises MacOSBinaryError for the binary and MacOSStateError for a missing or damaged
        ``state``. The emulator is imported and started by the first call of get_headers,
        which raises MacOSEmulatorError if that fails.
        """
        super().__init__()
        self._session = None
        # Replaced as a whole by the worker, read by Home Assistant's loop: see the class.
        self._status = MacOSProviderStatus(restored=state is not None)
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
            if state.get("type") != MACOS_TYPE:
                msg = "Unsupported experimental macOS provider state: it is not of this backend"
                raise MacOSStateError(msg)
            if state.get("version") != 1:
                msg = "Unsupported experimental macOS provider state: it has another version"
                raise MacOSStateError(msg)
            device_state = state.get("device")
            if not isinstance(device_state, Mapping):
                msg = "Incomplete saved macOS device identity: 'device' is missing or not a mapping"
                raise MacOSStateError(msg)
            _require_identity(device_state)
            self._device = Device.from_json(cast("Any", device_state))
            # to_json always writes the daemon state; without it the restored device would
            # silently start unprovisioned under the saved identity.
            encoded = state.get("adi_pb")
            try:
                adi_pb = base64.b64decode(cast("Any", encoded), validate=True)
            except binascii.Error, ValueError, TypeError:
                msg = "Invalid saved macOS ADI state: 'adi_pb' is missing or not valid base64"
                raise MacOSStateError(msg) from None
            _check_saved_adi_state(adi_pb, self._device.adi_id)
            # Sizes and a yes/no only: the identity and the daemon state are secrets.
            _LOGGER.debug(
                "macOS Anisette: restored a saved identity, daemon state %d bytes", len(adi_pb)
            )
        else:
            # Apple's edge currently expects the Mac OS X spelling (see SideStore #1745).
            self._device = Device(
                client_info=(
                    "<MacBookPro16,2> <Mac OS X;26.0;25A354> "
                    "<com.apple.AuthKit/1 (com.apple.akd/1.0)>"
                )
            )
            adi_pb = None
            _LOGGER.debug("macOS Anisette: made a new identity, not provisioned yet")
        try:
            # Checks the saved state and the binary once more; no emulator is built yet.
            self._adi = MacOSADI(self._device.adi_id, adi_pb, str(path))
        except Exception as err:  # noqa: BLE001  # sanitize emulator boundary failures
            # The state passed the checks above, so this is not damaged data.
            _LOGGER.debug(
                "macOS Anisette: setting up the ADI object failed (%s)", type(err).__name__
            )
            msg = (
                f"The macOS ADI emulator could not be set up ({type(err).__name__}); "
                "check the binary and the installed emulator, see docs/EXPERIMENTAL_MACOS.md"
            )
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

    @property
    def status(self) -> MacOSProviderStatus:
        """What this provider knows about itself. Safe to read from any thread, see the class."""
        return self._status

    def _record_failure(self, step: str, text: str, started: float) -> None:
        """Keep the failure in the status record and say it at debug level.

        ``text`` is one of the fixed texts of this module or the vendored code, never a value
        of Apple's answer.
        """
        text = text[:_MAX_FAILURE_TEXT]
        self._status = replace(
            self._status,
            header_failures=self._status.header_failures + 1,
            last_failure=MacOSFailure(step=step, text=text, at=datetime.now(UTC)),
        )
        _LOGGER.debug(
            "macOS Anisette: header request failed during %s after %.2f s: %s",
            step,
            time.perf_counter() - started,
            text,
        )

    async def get_headers(  # signature follows FindMy's provider interface
        self,
        user_id: str,
        device_id: str,
        serial: str = "0",
        with_client_info: bool = False,  # noqa: FBT001, FBT002
    ) -> dict[str, str]:
        _ = user_id, device_id, serial  # identity comes from the provisioned Mac
        if self._session is None:
            msg = (
                "The macOS Anisette provider is closed, so it cannot make headers any more; "
                "reload the entry"
            )
            raise MacOSBackendError(msg)
        from ._vendor.anisette_macos._session import (
            ProvisioningError,  # load only for experimental accounts
        )
        from ._vendor.anisette_macos.macos import (
            EmulatorError,  # load only for experimental accounts
        )

        started = time.perf_counter()
        step = "emulator start"
        try:
            # The first use of the emulator in this call: on the very first one it is
            # imported and the emulated daemon is booted. Apple has not been contacted yet.
            provisioned = await self._session.is_provisioned()
        except Exception as err:  # noqa: BLE001  # sanitize emulator boundary failures
            # The texts of the vendored EmulatorError (a deadline, a process that crashed or
            # could not be started) carry no state; of anything else only the type is safe.
            detail = str(err) if isinstance(err, EmulatorError) else type(err).__name__
            msg = (
                f"The macOS ADI emulator failed ({detail}) while it was asked whether the "
                "device is provisioned; check the emulator installation, see "
                "docs/EXPERIMENTAL_MACOS.md"
            )
            self._record_failure(step, msg, started)
            raise MacOSEmulatorError(msg) from None
        _LOGGER.debug(
            "macOS Anisette: the emulator answered after %.2f s, device provisioned: %s",
            time.perf_counter() - started,
            provisioned,
        )
        self._status = replace(self._status, provisioned=provisioned)
        try:
            if not provisioned:
                step = "provisioning"
                provisioning_started = time.perf_counter()
                _LOGGER.debug("macOS Anisette: provisioning the device with Apple")
                await self._session.provision()
                duration = time.perf_counter() - provisioning_started
                _LOGGER.debug("macOS Anisette: provisioning finished after %.2f s", duration)
                self._status = replace(
                    self._status,
                    provisioned=True,
                    provisionings=self._status.provisionings + 1,
                    last_provisioning_duration=duration,
                )
            step = "one-time password"
            otp = await self._session.request_otp()
        except ProvisioningError as err:
            # Its text names the step and the problem in fixed words, see _session.py.
            msg = f"Experimental macOS Anisette: {err}"
            self._record_failure(step, msg, started)
            raise MacOSBackendError(msg) from None
        except Exception as err:  # noqa: BLE001  # sanitize emulator/HTTP boundary failures
            detail = str(err) if isinstance(err, EmulatorError) else type(err).__name__
            msg = f"Experimental macOS Anisette failed during {step}: {detail}"
            self._record_failure(step, msg, started)
            raise MacOSBackendError(msg) from None
        # Only the locale is normalised; _host_locale says why the rest of the identity is not.
        locale_name = _host_locale()
        self._headers = {
            "X-Apple-I-Client-Time": datetime.now().astimezone().replace(microsecond=0).isoformat(),
            "X-Apple-I-MD": base64.b64encode(bytes(otp.otp)).decode(),
            "X-Apple-I-MD-M": base64.b64encode(bytes(otp.machine_id)).decode(),
            "X-Apple-I-MD-LU": base64.b64encode(self._device.local_user_uuid.encode()).decode(),
            "X-Apple-I-MD-RINFO": str(self._adi.routing_information or 17106176),
            "X-Mme-Device-Id": self._device.device_uuid,
            "X-Apple-I-SRL-NO": self._device.serial,
            "X-Apple-I-TimeZone": str(datetime.now().astimezone().tzinfo),
            "X-Apple-Locale": locale_name,
            "loc": locale_name,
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
        elapsed = time.perf_counter() - started
        self._status = replace(
            self._status,
            provisioned=True,
            header_requests=self._status.header_requests + 1,
            last_header_at=datetime.now(UTC),
            last_header_duration=elapsed,
        )
        _LOGGER.debug(
            "macOS Anisette: headers made in %.2f s (with client info: %s, %d fields)",
            elapsed,
            with_client_info,
            len(headers),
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
        """Kill the emulator's process and drop the emulator. Idempotent, and never raises."""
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


# Names of fields in Apple's answers that may appear in a debug line. Anything else is only
# counted: a name comes from the server, and the log is not the place for what it chooses.
_KNOWN_FIELDS = frozenset(
    {
        "B",
        "M2",
        "Response",
        "Status",
        "au",
        "c",
        "dsid",
        "ec",
        "em",
        "hsc",
        "i",
        "np",
        "s",
        "sp",
        "spd",
        "status",
        "status-message",
        "delegates",
        "service-data",
        "com.apple.mobileme",
        "localizedError",
        "description",
    }
)


def _field_names(mapping: object) -> str:
    """The names of the fields of an answer for a debug line: known ones, then a count."""
    if not isinstance(mapping, Mapping):
        return "none (not a mapping)"
    answer = cast("Mapping[object, object]", mapping)
    known = sorted(name for name in answer if isinstance(name, str) and name in _KNOWN_FIELDS)
    other = len(answer) - len(known)
    names = ", ".join(known) or "none"
    return f"{names} (+{other} others)" if other else names


def _code(value: object) -> str:
    """A numeric status code of Apple's for a debug line; anything else is only named."""
    if _is_int(value) and -(1 << 63) <= cast("int", value) < 1 << 64:
        return str(value)
    return "missing" if value is None else "not a number"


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
    said = _mobileme_says(primary, secondary)
    msg = f"com.apple.mobileme login failed with status {code}"
    return UnhandledProtocolError(f"{msg}: {said}" if said else msg)


def _mobileme_says(primary: Mapping[Any, Any], secondary: Mapping[Any, Any]) -> str:
    """What Apple says about a refused MobileMe sign-in, or nothing if it does not say.

    There are two places for it: the message next to a status, and ``localizedError``, a code
    such as UNAUTHORIZED, with a ``description`` in words. The second one does not need a
    status, so an answer may explain itself there only.
    """
    message = _one_line(primary.get("status-message")) or _one_line(secondary.get("status-message"))
    for answer in (primary, secondary):
        code = _one_line(answer.get("localizedError"))
        description = _one_line(answer.get("description"))
        if code:
            explained = f"{code} ({description})" if description else code
            return f"{message}; {explained}" if message else explained
    return message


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
        operation = parameters.get("o")
        step = _GSA_STEPS.get(str(operation), "a GSA request")
        cpd = await provider.get_cpd(self._uid, self._devid)
        try:
            self._uid = base64.b64decode(cpd["X-Apple-I-MD-LU"], validate=True).decode()
            self._devid = cpd["X-Mme-Device-Id"].lower()
        except KeyError, UnicodeDecodeError, ValueError:
            msg = (
                f"The macOS provider returned an invalid identity for {step}; "
                "the emulated device's saved state may be damaged"
            )
            raise UnhandledProtocolError(msg) from None
        started = time.perf_counter()
        response = await self._gsa_http.post(
            self._ENDPOINT_GSA,
            headers={
                "Content-Type": "text/x-xml-plist",
                "Accept": "*/*",
                "User-Agent": provider.user_agent,
                "X-MMe-Client-Info": self._anisette.client,
                **APP_HEADERS,
            },
            data=plistlib.dumps(
                {"Header": {"Version": "1.0.1"}, "Request": {"cpd": cpd, **parameters}}
            ),
        )
        _LOGGER.debug(
            "%s: HTTP %s after %.2f s", step, response.status_code, time.perf_counter() - started
        )
        if not response.ok:
            msg = f"Error response for GSA request: {response.status_code} (during {step})"
            raise UnhandledProtocolError(msg)
        answer = _read_plist(response, step)
        result = _check_gsa_answer(answer, operation, step)
        status = result["Status"]
        _LOGGER.debug(
            "%s: Apple's status ec=%s hsc=%s; fields of the answer: %s",
            step,
            _code(status.get("ec")),
            _code(status.get("hsc")),
            _field_names(result),
        )
        keep_error_code(status)
        if operation == "complete" and status.get("hsc") == _2FA_REQUIRED and not status.get("au"):
            _LOGGER.debug("%s: normalising the two-factor signal (hsc %d)", step, _2FA_REQUIRED)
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
        _LOGGER.debug("The GSA sign-in starts")
        try:
            state = await super()._gsa_authenticate(username, password)
        except KeyError as err:
            name = err.args[0] if err.args and err.args[0] in _SPD_FIELDS else "a field"
            _LOGGER.debug("The GSA sign-in ended: the decrypted spd has no usable '%s'", name)
            raise _answer_error(_GSA_STEPS["complete"], f"spd.{name}") from None
        except Exception as err:
            # Only the type: the text of the library's errors can carry Apple's message.
            _LOGGER.debug("The GSA sign-in ended with %s", type(err).__name__)
            raise
        _LOGGER.debug("The GSA sign-in ended, login state %s", state.name)
        return state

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
        started = time.perf_counter()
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
        _LOGGER.debug(
            "%s: HTTP %s after %.2f s",
            _MOBILEME_STEP,
            response.status_code,
            time.perf_counter() - started,
        )
        if not response.ok:
            msg = f"Error response for MobileMe login: {response.status_code}"
            try:
                said = _mobileme_says(_read_plist(response, _MOBILEME_STEP), {})
            except UnhandledProtocolError:
                said = ""  # an error page, not an answer
            raise UnhandledProtocolError(f"{msg}: {said}" if said else msg)
        data = _read_plist(response, _MOBILEME_STEP)
        delegates_found = data.get("delegates")
        delegate_found = (
            delegates_found.get("com.apple.mobileme") if isinstance(delegates_found, dict) else None
        )
        _LOGGER.debug(
            "%s: status %s, delegate status %s; fields of the answer: %s; of the delegate: %s",
            _MOBILEME_STEP,
            _code(data.get("status")),
            _code(delegate_found.get("status")) if isinstance(delegate_found, dict) else "missing",
            _field_names(data),
            _field_names(delegate_found),
        )
        # The sign-in succeeded only if the MobileMe delegate reports status 0 and the answer
        # as a whole reports 0 or nothing. FindMy 0.10.2 takes the first non-zero of the two
        # (`delegate or top-level`), which rejects a successful answer without a top-level
        # status; the earlier `delegate.get("status", top-level)` accepted a top-level failure
        # whenever the delegate said 0. Neither side may fail.
        # An answer with a localizedError is a refusal as well, whatever the statuses say.
        top_status = data.get("status")
        if data.get("localizedError") or (top_status is not None and not _is_zero(top_status)):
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
        _LOGGER.debug("%s: accepted, the answer has the fields it needs", _MOBILEME_STEP)
        return self._set_login_state(
            LoginState.LOGGED_IN, {"dsid": dsid, "mobileme_data": service_data}
        )


def provider_status(account: object) -> MacOSProviderStatus | None:
    """The status record of the provider of a library account, or None if it has none.

    None for every account that does not use the experimental backend. Reads one attribute of
    the account and one of the provider and touches nothing else, so Home Assistant's loop may
    call it while the worker runs a job with the account; see MacOSProviderStatus.
    """
    provider = getattr(account, "_anisette", None)
    return provider.status if isinstance(provider, MacOSAnisetteProvider) else None


@dataclass(frozen=True, slots=True)
class BinaryFacts:
    """What the diagnostics report about the user's copy of Apple's binary."""

    present: bool
    size: int | None
    # None if the file could not be read as a regular file of acceptable size.
    hash_matches: bool | None


def binary_facts(path: Path) -> BinaryFacts:
    """Look at the binary the way validate_binary does, but report instead of raise.

    One open, a regular file only, never more than the size limit plus one byte. Blocking; run
    in an executor.
    """
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
        with os.fdopen(fd, "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode):
                return BinaryFacts(present=True, size=None, hash_matches=None)
            if info.st_size > _MAX_BINARY_SIZE:
                return BinaryFacts(present=True, size=info.st_size, hash_matches=None)
            data = file.read(_MAX_BINARY_SIZE + 1)
    except OSError:
        return BinaryFacts(present=False, size=None, hash_matches=None)
    if len(data) > _MAX_BINARY_SIZE:
        return BinaryFacts(present=True, size=len(data), hash_matches=None)
    return BinaryFacts(
        present=True,
        size=len(data),
        hash_matches=hashlib.sha256(data).hexdigest() == BINARY_SHA256,
    )


def provider_adi_diagnostics(account: object) -> object | None:
    """What the ADI object of an account's provider reports about itself, if it can.

    None if the account has no experimental provider or its ADI object has no ``diagnostics``
    method (the vendored one gets it with the emulator's process isolation). A method that
    raises is reported as the name of the error type. The caller filters the result.
    """
    provider = getattr(account, "_anisette", None)
    if not isinstance(provider, MacOSAnisetteProvider):
        return None
    report = getattr(getattr(provider, "_adi", None), "diagnostics", None)
    if not callable(report):
        return None
    try:
        return report()
    except Exception as err:  # noqa: BLE001  # diagnostics must never fail because of this
        return {"error": type(err).__name__}
