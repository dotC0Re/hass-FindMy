"""Diagnostics download of a config entry: what to attach to an issue.

The result is built from an allow-list. Every value in it is put in on purpose: nothing is
copied from the entry's data, its options, the account state or an object and cleaned up
afterwards, because a cleaning step only protects what its author thought of. Whatever the
entry holds is read for exactly the facts below: the kind of entry, which Anisette backend an
account uses, whether a remote URL is set (never the URL), and counts, times, durations, sizes,
versions, error type names and the fixed texts of the experimental macOS backend.

Never in it: Apple ID, password, tokens, keys, one-time passwords, device identifiers, serial
numbers, the saved state of the emulated device, answers or headers of Apple, Anisette URLs.
"""

from __future__ import annotations

import json
import platform
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, cast

from homeassistant.const import __version__ as HA_VERSION  # noqa: N812

from .account import AccountRuntime
from .const import DOMAIN
from .experimental_macos import (
    MACOS_TYPE,
    MacOSFailure,
    MacOSProviderStatus,
    binary_facts,
    binary_path,
    emulator_installed,
    installed_version,
    preflight_status,
)
from .storage import RuntimeStorage

if TYPE_CHECKING:
    from datetime import datetime

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

    from .config_flow import EntryData

# The names of the entry kinds the config flow creates; anything else is reported as unknown.
_ENTRY_TYPES = frozenset(
    {"account", "device_static", "device_rolling_derived", "device_rolling_pre_generated"}
)
_ANISETTE_BACKENDS = {
    "aniLocal": "integrated",
    "aniRemote": "remote",
    MACOS_TYPE: "experimental_macos",
}
# Packages whose versions are reported, by distribution name.
_PACKAGES = ("FindMy", "anisette")
_EMULATOR_PACKAGES = ("macos-adi-emulator", "unicorn", "certifi")


def _timestamp(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat(timespec="seconds")


def _seconds(value: float | None) -> float | None:
    return None if value is None else round(value, 3)


def _manifest_version() -> str | None:
    """The version in the integration's manifest. Blocking; run in an executor."""
    try:
        manifest = cast(
            "Mapping[str, object]",
            json.loads(Path(__file__).with_name("manifest.json").read_text("utf-8")),
        )
        version = manifest["version"]
    except OSError, ValueError, KeyError, TypeError:
        return None
    return version if isinstance(version, str) and len(version) <= 40 else None  # noqa: PLR2004


def _installed_versions() -> dict[str, str | None]:
    """The versions of the installed packages the diagnostics name. Blocking."""
    return {name: installed_version(name) for name in (*_PACKAGES, *_EMULATOR_PACKAGES)}


def _versions(
    versions: Mapping[str, str | None], manifest_version: str | None
) -> dict[str, object]:
    return {
        "integration": manifest_version,
        "home_assistant": HA_VERSION,
        "python": platform.python_version(),
        "platform": sys.platform,
        "machine": platform.machine(),
        "findmy": versions["FindMy"],
        "anisette": versions["anisette"],
    }


def _anisette_section(entry: ConfigEntry[EntryData]) -> tuple[str | None, bool | None]:
    """Which Anisette backend an account entry uses, and whether a remote URL is set.

    Only the type and whether the URL is non-empty are read; the URL itself never leaves here.
    """
    account_data = entry.data.get("account_data")
    if not isinstance(account_data, Mapping):
        return None, None
    anisette = cast("Mapping[str, object]", account_data).get("anisette")
    if not isinstance(anisette, Mapping):
        return None, None
    values = cast("Mapping[str, object]", anisette)
    kind = values.get("type")
    backend = _ANISETTE_BACKENDS.get(kind) if isinstance(kind, str) else None
    if backend is None:
        return "unknown", None
    url_set = bool(values.get("url")) if backend == "remote" else None
    return backend, url_set


def _fetch_section(item: AccountRuntime) -> dict[str, object]:
    result = item.last_fetch_result
    duration = item.last_fetch_duration
    return {
        "login_state": item.login_state.name,
        "reauth_required": item.reauth_required,
        "last_fetch": _timestamp(item.last_fetch),
        "last_fetch_result": None if result is None else result.value,
        "last_fetch_duration_seconds": None
        if duration is None
        else _seconds(duration.total_seconds()),
        # The type name only; the texts of the library's errors can carry Apple's messages.
        "last_fetch_error_type": item.last_fetch_error,
    }


def _failure_section(failure: MacOSFailure | None) -> dict[str, object] | None:
    if failure is None:
        return None
    return {"step": failure.step, "text": failure.text, "at": _timestamp(failure.at)}


def _provider_section(status: MacOSProviderStatus) -> dict[str, object]:
    return {
        "restored_identity": status.restored,
        "provisioned": status.provisioned,
        "provisionings_in_this_run": status.provisionings,
        "last_provisioning_duration_seconds": _seconds(status.last_provisioning_duration),
        "header_requests": status.header_requests,
        "header_failures": status.header_failures,
        "last_header_at": _timestamp(status.last_header_at),
        "last_header_duration_seconds": _seconds(status.last_header_duration),
        "last_failure": _failure_section(status.last_failure),
    }


# What the ADI object's own report may contain. It is the work of another module, so it is
# filtered here: plain values only, short names, no long opaque strings, no large numbers.
_MAX_ITEMS = 50
_MAX_DEPTH = 3
_KEY = re.compile(r"[A-Za-z0-9_.-]{1,40}")
_TEXT = re.compile(r"[A-Za-z0-9_.:/() +-]{0,80}")
# A long run of token characters is an identifier or a key, whatever it is called.
_OPAQUE = re.compile(r"[A-Za-z0-9+/=_-]{24,}")
_MAX_NUMBER = 1 << 40
_HIDDEN = "<hidden>"
# Fields of the vendored ADI report that hold sentences: its last failure text and the kept
# lines of the emulator process's stderr (frames of a crash, without directories). The
# vendored module builds both from fixed words, type names, file names and numbers, so they
# need more punctuation than a short plain value. They stay bounded, and a long run of token
# characters with a digit in it is still taken for an identifier or a key and hidden; without
# a digit it is a name such as STATUS_STACK_BUFFER_OVERRUN.
_SENTENCE_KEYS = frozenset({"last_failure", "stderr_tail"})
_SENTENCE = re.compile(r"""[A-Za-z0-9_.:;,/()<>\[\]'"!? +-]{0,400}""")
_OPAQUE_IN_SENTENCE = re.compile(r"(?=[A-Za-z+/=_-]*[0-9])[A-Za-z0-9+/=_-]{24,}")


def _plain_scalar(value: object, *, sentence: bool = False) -> object:
    """A number, a flag, nothing or a short plain text as it is; everything else is hidden.

    ``sentence`` is for the values of _SENTENCE_KEYS.
    """
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value if abs(value) < _MAX_NUMBER else _HIDDEN
    if isinstance(value, float):
        return round(value, 3)
    if not isinstance(value, str):
        return _HIDDEN
    if sentence:
        shown = _SENTENCE.fullmatch(value) and not _OPAQUE_IN_SENTENCE.search(value)
    else:
        shown = _TEXT.fullmatch(value) and not _OPAQUE.search(value)
    return value if shown else _HIDDEN


def _plain(value: object, depth: int = 0, *, sentence: bool = False) -> object:
    """A copy of a report that holds only what is safe to show; the rest is hidden."""
    if isinstance(value, Mapping) and depth < _MAX_DEPTH:
        items = list(cast("Mapping[object, object]", value).items())[:_MAX_ITEMS]
        return {
            key: _plain(item, depth + 1, sentence=key in _SENTENCE_KEYS)
            for key, item in items
            if isinstance(key, str) and _KEY.fullmatch(key)
        }
    if (
        isinstance(value, Sequence)
        and not isinstance(value, str | bytes | bytearray)
        and depth < _MAX_DEPTH
    ):
        sequence = list(cast("Sequence[object]", value))[:_MAX_ITEMS]
        return [_plain(item, depth + 1, sentence=sentence) for item in sequence]
    return _plain_scalar(cast("object", value), sentence=sentence)


async def _macos_section(
    hass: HomeAssistant, item: object, versions: Mapping[str, str | None]
) -> dict[str, object]:
    binary = await hass.async_add_executor_job(binary_facts, binary_path(hass))
    installed = await hass.async_add_executor_job(emulator_installed)
    preflight = preflight_status(hass)
    section: dict[str, object] = {
        "binary": {
            "present": binary.present,
            "size": binary.size,
            "hash_matches": binary.hash_matches,
        },
        "emulator": {
            "installed_from_pinned_archive": installed,
            "distribution_version": versions["macos-adi-emulator"],
            "unicorn_version": versions["unicorn"],
            "certifi_version": versions["certifi"],
        },
        "preflight": {
            "failed_installs": preflight.failed_installs,
            "max_failed_installs": preflight.max_failed_installs,
            "last_install_failure": preflight.last_install_failure,
        },
        "provider": None,
        "adi": None,
    }
    if isinstance(item, AccountRuntime):
        status = item.macos_status
        if status is not None:
            section["provider"] = _provider_section(status)
        adi = item.macos_adi_report()
        section["adi"] = None if adi is None else _plain(adi)
    return section


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry[EntryData]
) -> dict[str, object]:
    """The diagnostics of one entry. See the module docstring for what is, and is not, in it."""
    manifest_version = await hass.async_add_executor_job(_manifest_version)
    versions = await hass.async_add_executor_job(_installed_versions)

    entries = hass.config_entries.async_entries(DOMAIN)
    kinds = [entry_.data.get("type") for entry_ in entries]
    kind = entry.data.get("type")
    backend, remote_url_set = _anisette_section(entry)

    storage = hass.data.get(DOMAIN)
    item = storage.get_item(entry.entry_id) if isinstance(storage, RuntimeStorage) else None

    section: dict[str, object] = {
        "kind": kind if isinstance(kind, str) and kind in _ENTRY_TYPES else "unknown",
        "state": cast("str", entry.state.value),
        "anisette_backend": backend,
        "remote_anisette_url_set": remote_url_set,
        # What all entries of the integration add up to, not only this one.
        "account_entries": sum(1 for other in kinds if other == "account"),
        "device_entries": sum(
            1 for other in kinds if isinstance(other, str) and other.startswith("device_")
        ),
        "loaded": item is not None,
        "fetch": _fetch_section(item) if isinstance(item, AccountRuntime) else None,
    }
    result: dict[str, object] = {
        "versions": _versions(versions, manifest_version),
        "entry": section,
    }
    if backend == "experimental_macos":
        result["experimental_macos"] = await _macos_section(hass, item, versions)
    return result
