# ruff: noqa: EM101 - exceptions carry fixed translation keys, never user data
# pyright: basic
"""One temporary iCloud key-recovery session, owned by a FindMy worker.

The unreleased protocol implementation is isolated from the installed FindMy
library. Only serialized accessories cross that boundary. No keychain membership,
escrow enrolment, rename or delete operation is used here.
"""

from __future__ import annotations

import copy
import logging
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, cast

from ._vendor import findmy_icloud as cloud
from ._vendor.findmy_icloud.icloud import AsyncFindMyClient
from ._vendor.findmy_icloud.keychain.recovery import RecoveryError
from ._vendor.findmy_icloud.keychain.session import KeychainSessionError
from .icloud_flow import CloudImportError
from .icloud_keychain import unlock_compatible

if TYPE_CHECKING:
    from ._vendor.findmy_icloud.keychain.escrow import EscrowRecord
    from ._vendor.findmy_icloud.reports.twofactor import AsyncSecondFactorMethod

_MAX_PASSCODE_ATTEMPTS = 3


class _NoProtocolLogs(logging.Filter):
    """The experimental fork handles account-wide keys; expose no protocol dumps."""

    def filter(self, _record: logging.LogRecord) -> bool:
        return False


# This module is imported lazily on the worker, including this directory scan.
# Logger filters on a parent do not apply to records from children.
for _path in Path(cloud.__file__).parent.rglob("*.py"):
    _parts = _path.relative_to(Path(cloud.__file__).parent).with_suffix("").parts
    _name = ".".join(p for p in (cloud.__name__, *_parts) if p != "__init__")
    logging.getLogger(_name).addFilter(_NoProtocolLogs())


class CloudImportSession:
    """Construct, call and close exclusively on the owning worker."""

    def __init__(self) -> None:
        self.account: cloud.AsyncAppleAccount | None = None
        self.client: AsyncFindMyClient | None = None
        self.methods: list[AsyncSecondFactorMethod] = []
        self.records: list[EscrowRecord] = []
        self.attempts = 0

    async def prepare(
        self,
        url: str,
        identity: cloud.AccountStateMapping | None,
    ) -> cloud.AccountStateMapping:
        await self.close()
        if identity is not None:
            if identity["anisette"].get("url") != url:
                raise CloudImportError("cloud_identity_server_changed")
            self.account = cloud.AsyncAppleAccount.from_json(copy.deepcopy(identity))
        else:
            provider = cloud.RemoteAnisetteProvider(
                url,
                serial=f"HA{uuid.uuid4().hex[:10].upper()}",
                timeout=30,
            )
            self.account = cloud.AsyncAppleAccount(
                provider,
                device_name="Home Assistant FindMy import",
                timeout=30,
            )
        # Called before any network request. This is a logged-out identity, with
        # no account name, password or tokens. Keep it even if sign-in fails.
        return copy.deepcopy(self.account.to_json())

    async def login(self, email: str, password: str) -> bool:
        assert self.account is not None
        try:
            await self.account.login(email, password)
        except cloud.InvalidCredentialsError:
            raise CloudImportError("cloud_invalid_auth") from None
        return self._logged_in()

    async def prepare_macos(self, identity: dict, binary: Path) -> None:
        from .icloud_macos import (  # noqa: PLC0415 - experimental backend only
            ImportMacOSAccount,
            ImportMacOSAnisetteProvider,
        )

        await self.close()
        try:
            state = copy.deepcopy(identity["anisette"])
            device = state["device"]
            # Saved accounts already signed in under these provisioned ids. Use
            # those same ids for GSA, CloudKit and keychain requests alike.
            if identity["ids"]["uid"] != device["localUUID"] or uuid.UUID(
                identity["ids"]["devid"]
            ) != uuid.UUID(device["UUID"]):
                raise CloudImportError("cloud_macos_unavailable")
            provider = ImportMacOSAnisetteProvider(state, binary)
        except ValueError, KeyError, TypeError:
            raise CloudImportError("cloud_macos_unavailable") from None
        try:
            self.account = ImportMacOSAccount(
                provider,
                uid=identity["ids"]["uid"],
                devid=identity["ids"]["devid"],
                device_name="Home Assistant FindMy import",
                timeout=30,
            )
        except Exception:
            await provider.close()
            raise

    def _logged_in(self) -> bool:
        assert self.account is not None
        if self.account.login_state == cloud.LoginState.LOGGED_IN:
            return True
        if self.account.login_state == cloud.LoginState.REQUIRE_2FA:
            return False
        raise CloudImportError("cloud_login_incomplete")

    async def factors(self) -> list[str]:
        assert self.account is not None
        self.methods = []
        labels = []
        for method in await self.account.get_2fa_methods():
            if isinstance(method, cloud.TrustedDeviceSecondFactorMethod):
                labels.append("Trusted Apple device")
            elif isinstance(method, cloud.SmsSecondFactorMethod):
                labels.append(f"SMS: {method.phone_number}")
            else:
                continue
            self.methods.append(cast("AsyncSecondFactorMethod", method))
        if not labels:
            raise CloudImportError("2fa_unavailable")
        return labels

    async def request_code(self, index: int) -> None:
        await self.methods[index].request()

    async def submit_code(self, index: int, code: str) -> bool:
        try:
            await self.methods[index].submit(code)
        except cloud.InvalidCredentialsError:
            raise CloudImportError("2fa_invalid") from None
        return self._logged_in()

    async def recovery_devices(self) -> list[str]:
        assert self.account is not None
        try:
            self.client = await AsyncFindMyClient.open(self.account)
        except KeychainSessionError:
            raise CloudImportError("cloud_keychain_setup_failed") from None
        options = await self.client.recovery_options()
        self.records = list(options.recoverable)
        if not self.records:
            raise CloudImportError("cloud_no_recovery_devices")
        return [r.describe() for r in self.records]

    async def accessories(
        self,
        index: int,
        passcode: str,
        allow_unverified_senders: bool = False,  # noqa: FBT001, FBT002 - worker RPC option
    ) -> list[cloud.FindMyAccessoryMapping]:
        assert self.client is not None
        if self.attempts >= _MAX_PASSCODE_ATTEMPTS:
            raise CloudImportError("cloud_passcode_limit")
        self.attempts += 1
        try:
            keys = (
                await unlock_compatible(self.client, self.records[index], passcode)
                if allow_unverified_senders
                else await self.client.unlock(self.records[index], passcode)
            )
        except RecoveryError:
            error = (
                "cloud_passcode_limit"
                if self.attempts >= _MAX_PASSCODE_ATTEMPTS
                else "cloud_passcode_rejected"
            )
            raise CloudImportError(error) from None
        except KeychainSessionError:
            raise CloudImportError("cloud_keychain_recovery_failed") from None
        if not keys:
            raise CloudImportError("cloud_no_keychain_keys")
        # Serialize only the per-accessory keys. Never serialize the recovered
        # peer, account session, account password or account-wide keychain keys.
        try:
            return [copy.deepcopy(tag.to_json()) for tag in await self.client.accessories()]
        except KeychainSessionError:
            raise CloudImportError("cloud_accessory_decryption_failed") from None

    async def close(self) -> None:
        client, self.client = self.client, None
        account, self.account = self.account, None
        self.methods = []
        self.records = []
        self.attempts = 0
        try:
            if client is not None:
                await client.close()
        finally:
            if account is not None:
                await account.close()
