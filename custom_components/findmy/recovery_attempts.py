"""Durable, account-wide guard for iCloud escrow recovery submissions.

This is a local limit, not a measurement of Apple's remaining allowance. Every
reservation counts, even if cancelled or unsuccessful. History never expires or
resets automatically. No passcode, Apple tokens or recovery keys are stored.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, cast

from homeassistant.util.file import WriteError, write_utf8_file_atomic
from homeassistant.util.hass_dict import HassKey

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

MAX_RECOVERY_ATTEMPTS = 3
STORAGE_KEY = "findmy.icloud_recovery_attempts"
_LOCK: HassKey[asyncio.Lock] = HassKey("findmy_icloud_recovery_attempts_lock")
_ACCOUNT_ID = re.compile(r"[0-9a-f]{64}")


class RecoveryHistoryError(Exception):
    """The attempt history cannot be read or durably saved. Stop recovery."""


class RecoveryLimitError(Exception):
    """The account's persistent local recovery budget is exhausted."""


def recovery_account_id(email: str) -> str:
    """Keep the email out of storage; aliases and other HA instances remain unknown."""
    normalized = email.strip().casefold()
    return hashlib.sha256(f"findmy-icloud-recovery:{normalized}".encode()).hexdigest()


def _read(path: Path) -> dict[str, list[str]]:
    try:
        raw = cast("object", json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return {}
    if not isinstance(raw, dict):
        raise RecoveryHistoryError
    data = cast("dict[str, object]", raw)
    if type(data.get("version")) is not int or data["version"] != 1:
        raise RecoveryHistoryError
    accounts = data.get("accounts")
    if not isinstance(accounts, dict):
        raise RecoveryHistoryError
    parsed: dict[str, list[str]] = {}
    for account, entries in cast("dict[str, object]", accounts).items():
        if not _ACCOUNT_ID.fullmatch(account) or not isinstance(entries, list):
            raise RecoveryHistoryError
        timestamps: list[str] = []
        for timestamp in cast("list[object]", entries):
            if not isinstance(timestamp, str) or datetime.fromisoformat(timestamp).tzinfo is None:
                raise RecoveryHistoryError
            timestamps.append(timestamp)
        parsed[account] = timestamps
    return parsed


def _attempts(path: Path, account: str, *, reserve: bool) -> int:
    try:
        if not _ACCOUNT_ID.fullmatch(account):
            raise RecoveryHistoryError
        accounts = _read(path)
        attempts = accounts.get(account, [])
        if len(attempts) >= MAX_RECOVERY_ATTEMPTS:
            raise RecoveryLimitError
        if reserve:
            attempts = [*attempts, datetime.now(UTC).isoformat()]
            accounts[account] = attempts
            path.parent.mkdir(parents=True, exist_ok=True)
            # Store.async_save logs and swallows write failures. This guard must
            # instead confirm an atomic, fsynced write before contacting Apple.
            write_utf8_file_atomic(
                str(path), json.dumps({"version": 1, "accounts": accounts}), private=True
            )
    except OSError, ValueError, WriteError:
        raise RecoveryHistoryError from None
    return len(attempts)


async def async_recovery_attempts(
    hass: HomeAssistant, account: str, *, reserve: bool = False
) -> int:
    """Read or reserve an attempt; serialize flows and survive caller cancellation."""
    path = Path(hass.config.path(".storage", STORAGE_KEY))

    async def locked() -> int:
        async with hass.data.setdefault(_LOCK, asyncio.Lock()):
            return await hass.async_add_executor_job(
                lambda: _attempts(path, account, reserve=reserve)
            )

    # Keep the lock held until the disk operation finishes even if the flow is
    # cancelled. A reserved but unused attempt is deliberately not refunded.
    task = hass.async_create_task(locked(), "findmy recovery attempt history")
    return await asyncio.shield(task)
