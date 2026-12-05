# pyright: basic
"""Home Assistant forms for temporary, Mac-free iCloud accessory import."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import logging
from typing import TYPE_CHECKING, Any, NotRequired, TypedDict
from urllib.parse import urlsplit

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import HassJob, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .experimental_macos import MACOS_TYPE, MacOSBackendError, async_ensure_binary
from .recovery_attempts import (
    MAX_RECOVERY_ATTEMPTS,
    RecoveryHistoryError,
    RecoveryLimitError,
    async_recovery_attempts,
    recovery_account_id,
)
from .redaction import credentials_are_recognised
from .worker import FindMyWorker

if TYPE_CHECKING:
    from collections.abc import Coroutine

    from findmy import FindMyAccessoryMapping

    from .icloud_import import CloudImportSession

_LOGGER = logging.getLogger(__name__)
_TIMEOUT = 180.0
CLOUD_ERROR_KEYS = frozenset(
    {
        "cloud_import_failed",
        "cloud_invalid_auth",
        "cloud_login_incomplete",
        "cloud_identity_server_changed",
        "cloud_no_recovery_devices",
        "cloud_passcode_rejected",
        "cloud_passcode_limit",
        "cloud_recovery_history_unavailable",
        "cloud_recovery_ack_required",
        "cloud_backend_required",
        "cloud_macos_unavailable",
        "cloud_no_keychain_keys",
        "cloud_keychain_setup_failed",
        "cloud_keychain_recovery_failed",
        "cloud_accessory_decryption_failed",
        "cloud_select_devices",
        "cloud_bulk_import_failed",
    }
)


class CloudImportError(Exception):
    """An enumerated error key that contains no upstream secret material."""


class PasscodeInput(TypedDict):
    passcode: str
    allow_unverified_senders: NotRequired[bool]


class TagSelectionInput(TypedDict):
    tag: list[str] | str


_LOGIN_SCHEMA = vol.Schema(
    {
        vol.Required("email"): str,
        vol.Required("password"): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
        vol.Optional("anisette_url"): str,
    },
)
_PASSCODE_SCHEMA = vol.Schema(
    {
        vol.Required("passcode"): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
        vol.Optional("allow_unverified_senders", default=False): bool,
    },
)


def _choice_schema(field: str, labels: list[str], *, multiple: bool = False) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(field): SelectSelector(
                SelectSelectorConfig(
                    options=[{"value": str(i), "label": label} for i, label in enumerate(labels)],
                    multiple=multiple,
                ),
            ),
        },
    )


async def _stop(worker: FindMyWorker) -> None:
    try:
        async with asyncio.timeout(15):
            await worker.async_stop()
    except TimeoutError:
        _LOGGER.warning("The iCloud import worker is still stopping")


class CloudImportConfigFlow(config_entries.ConfigFlow):
    """Base flow kept separate from normal account authentication."""

    def __init__(self) -> None:
        super().__init__()
        self._cloud_worker: FindMyWorker | None = None
        self._cloud_session: CloudImportSession | None = None
        self._cloud_shutdown_remove = None
        self._cloud_removed = False
        self._cloud_labels: list[str] = []
        self._cloud_index = 0
        self._cloud_devices: list[str] = []
        self._cloud_record_index = 0
        self._cloud_recovery_account_id: str | None = None
        self._cloud_recovery_acknowledged = False
        self._cloud_tags: list[FindMyAccessoryMapping] = []
        self._cloud_task: asyncio.Task | None = None
        self._cloud_result: config_entries.ConfigFlowResult | None = None
        self._cloud_progress_action = "cloud_import"

    async def _cloud_begin(
        self,
        job: Coroutine[Any, Any, config_entries.ConfigFlowResult],
        *,
        action: str = "cloud_import",
    ) -> config_entries.ConfigFlowResult:
        self._cloud_progress_action = action
        self._cloud_task = self.hass.async_create_task(job, "findmy iCloud import step")
        return await self.async_step_cloud_wait()

    async def async_step_cloud_wait(
        self,
        _info: dict[str, str] | None = None,
    ) -> config_entries.ConfigFlowResult:
        assert self._cloud_task is not None
        if not self._cloud_task.done():
            return self.async_show_progress(
                step_id="cloud_wait",
                progress_action=self._cloud_progress_action,
                progress_task=self._cloud_task,
            )
        self._cloud_result = self._cloud_task.result()
        self._cloud_task = None
        return self.async_show_progress_done(next_step_id="cloud_result")

    async def async_step_cloud_result(
        self,
        _info: dict[str, str] | None = None,
    ) -> config_entries.ConfigFlowResult:
        assert self._cloud_result is not None
        result, self._cloud_result = self._cloud_result, None
        return result

    async def _cloud_call(self, action: str, *args) -> Any:  # noqa: ANN401 - worker RPC boundary
        if self._cloud_removed or self.hass.is_stopping:
            message = "The iCloud import flow has ended"
            raise RuntimeError(message)
        if self._cloud_worker is None:
            worker = FindMyWorker("findmy-icloud-import")
            worker.start()
            self._cloud_worker = worker
            self._cloud_shutdown_remove = self.hass.async_add_shutdown_job(
                HassJob(self._cloud_shutdown, "findmy iCloud import shutdown"),
            )

        async def run() -> Any:  # noqa: ANN401 - worker RPC boundary
            if self._cloud_session is None:
                # Imported on the worker: loads the isolated fork and installs
                # its protocol-log protections before any network request.
                from .icloud_import import CloudImportSession  # noqa: PLC0415

                self._cloud_session = CloudImportSession()
                assert self._cloud_worker is not None
                self._cloud_worker.add_stop_callback(self._cloud_session.close)
            return await getattr(self._cloud_session, action)(*args)

        try:
            return await self._cloud_worker.run(run, timeout=_TIMEOUT)
        except Exception as error:
            _LOGGER.warning("iCloud import operation %s failed (%s)", action, type(error).__name__)
            raise

    def _cloud_detach(self) -> FindMyWorker | None:
        worker, self._cloud_worker = self._cloud_worker, None
        self._cloud_session = None
        if self._cloud_shutdown_remove is not None:
            self._cloud_shutdown_remove()
            self._cloud_shutdown_remove = None
        return worker

    async def _cloud_close(self) -> None:
        if (worker := self._cloud_detach()) is not None:
            await _stop(worker)

    async def _cloud_shutdown(self) -> None:
        self._cloud_shutdown_remove = None
        self._cloud_removed = True
        self._cloud_tags = []
        if self._cloud_task is not None:
            self._cloud_task.cancel()
        await self._cloud_close()

    @callback
    def async_remove(self) -> None:
        self._cloud_removed = True
        self._cloud_tags = []
        self._cloud_result = None
        if self._cloud_task is not None:
            self._cloud_task.cancel()
        if (worker := self._cloud_detach()) is not None:
            self.hass.async_create_task(_stop(worker), "findmy iCloud import cleanup")
        super().async_remove()

    async def _cloud_failure(self, error: Exception) -> config_entries.ConfigFlowResult:
        # Upstream errors can quote account-wide secrets. Never log the exception
        # message, traceback or form input; only our own enumerated error keys.
        allowed = CLOUD_ERROR_KEYS | {"2fa_unavailable", "2fa_invalid"}
        key = (
            str(error)
            if isinstance(error, CloudImportError) and str(error) in allowed
            else "cloud_import_failed"
        )
        if isinstance(error, MacOSBackendError):
            key = "cloud_macos_unavailable"
        _LOGGER.warning(
            "iCloud accessory import stopped (%s; reason=%s)", type(error).__name__, key
        )
        self._cloud_tags = []
        await self._cloud_close()
        return self.async_show_form(
            step_id="cloud_login",
            data_schema=_LOGIN_SCHEMA,
            errors={"base": key},
        )

    async def async_step_cloud_login(
        self,
        info: dict[str, str] | None = None,
    ) -> config_entries.ConfigFlowResult:
        if info is not None:
            return await self._cloud_begin(self._async_cloud_login(info))
        return await self._async_cloud_login(None)

    async def _async_cloud_login(
        self, info: dict[str, str] | None
    ) -> config_entries.ConfigFlowResult:
        if info is None:
            return self.async_show_form(step_id="cloud_login", data_schema=_LOGIN_SCHEMA)
        email = info["email"].strip()
        self._cloud_recovery_account_id = recovery_account_id(email)
        self._cloud_recovery_acknowledged = False
        saved = self._cloud_existing_identity(email)
        url = info.get("anisette_url", "").strip()
        use_saved_macos = not url and saved is not None and saved["anisette"]["type"] == MACOS_TYPE
        if not url and not use_saved_macos:
            if saved is not None and saved["anisette"]["type"] == "aniRemote":
                url = saved["anisette"].get("url", "")
            if not url:
                return self.async_show_form(
                    step_id="cloud_login",
                    data_schema=_LOGIN_SCHEMA,
                    errors={"base": "cloud_backend_required"},
                )
        if use_saved_macos:
            assert saved is not None
            return await self._async_cloud_login_macos(email, info["password"], saved)
        return await self._async_cloud_login_remote(email, info["password"], url, saved)

    async def _async_cloud_login_remote(
        self,
        email: str,
        password: str,
        url: str,
        saved: dict | None,
    ) -> config_entries.ConfigFlowResult:
        try:
            parsed = urlsplit(url)
            valid = (
                parsed.scheme in {"http", "https"}
                and bool(parsed.hostname)
                and credentials_are_recognised(url)
                and not parsed.fragment
            )
            _ = parsed.port
        except ValueError:
            valid = False
        if not valid:
            return self.async_show_form(
                step_id="cloud_login",
                data_schema=_LOGIN_SCHEMA,
                errors={"base": "invalid_anisette_url"},
            )
        account_id = hashlib.sha256(email.lower().encode()).hexdigest()
        await self.async_set_unique_id(f"icloud_import:{account_id}")
        store = Store(self.hass, 1, f"findmy.icloud_identity_{account_id}")
        try:
            identity = await store.async_load()
            if identity is None and saved is not None and saved["anisette"].get("url") == url:
                identity = saved
            identity = await self._cloud_call("prepare", url, identity)
            await store.async_save(identity)
            ready = await self._cloud_call("login", email, password)
            if ready:
                return await self._cloud_recovery()
            self._cloud_labels = await self._cloud_call("factors")
        except Exception as error:  # noqa: BLE001 - secret-safe protocol boundary
            return await self._cloud_failure(error)
        return await self.async_step_cloud_factor()

    def _cloud_existing_identity(self, email: str) -> dict | None:
        """Copy only device identity from the matching account; never its tokens."""
        for entry in self._async_current_entries():
            if entry.data.get("type") != "account":
                continue
            data = entry.data.get("account_data")
            if not isinstance(data, dict):
                continue
            account = data.get("account", {})
            address = account.get("username") or entry.unique_id
            if not isinstance(address, str) or address.strip().lower() != email.lower():
                continue
            ids, provider = data.get("ids"), data.get("anisette")
            if not isinstance(ids, dict) or not isinstance(provider, dict):
                continue
            return {
                "type": "account",
                "ids": copy.deepcopy(ids),
                "anisette": copy.deepcopy(provider),
                "account": {"username": None, "password": None, "info": None},
                "login": {"state": 0, "data": {}},
            }
        return None

    async def _async_cloud_login_macos(
        self,
        email: str,
        password: str,
        identity: dict,
    ) -> config_entries.ConfigFlowResult:
        account_id = hashlib.sha256(email.lower().encode()).hexdigest()
        await self.async_set_unique_id(f"icloud_import:{account_id}")
        try:
            binary = await async_ensure_binary(self.hass)
            await self._cloud_call("prepare_macos", identity, binary)
            ready = await self._cloud_call("login", email, password)
            if ready:
                return await self._cloud_recovery()
            self._cloud_labels = await self._cloud_call("factors")
        except Exception as error:  # noqa: BLE001 - secret-safe protocol boundary
            return await self._cloud_failure(error)
        return await self.async_step_cloud_factor()

    async def async_step_cloud_factor(
        self,
        info: dict[str, str] | None = None,
    ) -> config_entries.ConfigFlowResult:
        if info is not None:
            return await self._cloud_begin(self._async_cloud_factor(info))
        return await self._async_cloud_factor(None)

    async def _async_cloud_factor(
        self, info: dict[str, str] | None
    ) -> config_entries.ConfigFlowResult:
        if not self._cloud_labels:
            return await self.async_step_cloud_login()
        if info is not None and info.get("factor", "") in map(str, range(len(self._cloud_labels))):
            self._cloud_index = int(info["factor"])
            try:
                await self._cloud_call("request_code", self._cloud_index)
            except Exception as error:  # noqa: BLE001
                return await self._cloud_failure(error)
            return await self.async_step_cloud_code()
        return self.async_show_form(
            step_id="cloud_factor",
            data_schema=_choice_schema("factor", self._cloud_labels),
        )

    async def async_step_cloud_code(
        self,
        info: dict[str, str] | None = None,
    ) -> config_entries.ConfigFlowResult:
        if info is not None:
            return await self._cloud_begin(self._async_cloud_code(info))
        return await self._async_cloud_code(None)

    async def _async_cloud_code(
        self, info: dict[str, str] | None
    ) -> config_entries.ConfigFlowResult:
        if info is not None:
            try:
                ready = await self._cloud_call("submit_code", self._cloud_index, info["code"])
                if ready:
                    return await self._cloud_recovery()
            except Exception as error:  # noqa: BLE001
                return await self._cloud_failure(error)
        return self.async_show_form(
            step_id="cloud_code",
            data_schema=vol.Schema({vol.Required("code"): str}),
        )

    async def _cloud_recovery(self) -> config_entries.ConfigFlowResult:
        self._cloud_devices = await self._cloud_call("recovery_devices")
        return await self.async_step_cloud_device()

    async def async_step_cloud_device(
        self,
        info: dict[str, str] | None = None,
    ) -> config_entries.ConfigFlowResult:
        if info is not None and info.get("device", "") in map(str, range(len(self._cloud_devices))):
            self._cloud_record_index = int(info["device"])
            self._cloud_recovery_acknowledged = False
            return await self.async_step_cloud_recovery_warning()
        return self.async_show_form(
            step_id="cloud_device",
            data_schema=_choice_schema("device", self._cloud_devices),
        )

    async def _cloud_attempt_count(self, *, reserve: bool = False) -> int:
        if self._cloud_recovery_account_id is None or self._cloud_removed or self.hass.is_stopping:
            key = "cloud_recovery_history_unavailable"
            raise CloudImportError(key)
        try:
            return await async_recovery_attempts(
                self.hass, self._cloud_recovery_account_id, reserve=reserve
            )
        except RecoveryLimitError:
            key = "cloud_passcode_limit"
            raise CloudImportError(key) from None
        except RecoveryHistoryError:
            key = "cloud_recovery_history_unavailable"
            raise CloudImportError(key) from None

    async def async_step_cloud_recovery_warning(
        self, info: dict[str, bool] | None = None
    ) -> config_entries.ConfigFlowResult:
        try:
            attempts = await self._cloud_attempt_count()
        except CloudImportError as error:
            return await self._cloud_failure(error)
        if info is not None and info.get("acknowledge") is True:
            self._cloud_recovery_acknowledged = True
            return await self.async_step_cloud_passcode()
        return self.async_show_form(
            step_id="cloud_recovery_warning",
            data_schema=vol.Schema({vol.Required("acknowledge", default=False): bool}),
            errors={"base": "cloud_recovery_ack_required"} if info is not None else {},
            description_placeholders={
                "attempts": str(attempts),
                "remaining": str(MAX_RECOVERY_ATTEMPTS - attempts),
                "limit": str(MAX_RECOVERY_ATTEMPTS),
            },
        )

    async def async_step_cloud_passcode(
        self,
        info: PasscodeInput | None = None,
    ) -> config_entries.ConfigFlowResult:
        if info is not None:
            return await self._cloud_begin(self._async_cloud_passcode(info))
        return await self._async_cloud_passcode(None)

    async def _async_cloud_passcode(  # noqa: PLR0911 - guard, recovery, and success forms
        self,
        info: PasscodeInput | None,
    ) -> config_entries.ConfigFlowResult:
        if not self._cloud_recovery_acknowledged:
            return await self.async_step_cloud_recovery_warning()
        try:
            attempts = await self._cloud_attempt_count(reserve=info is not None)
        except CloudImportError as error:
            return await self._cloud_failure(error)
        errors = {}
        if info is not None:
            try:
                tags = await self._cloud_call(
                    "accessories",
                    self._cloud_record_index,
                    info["passcode"],
                    info.get("allow_unverified_senders", False),
                )
            except Exception as error:  # noqa: BLE001
                if isinstance(error, CloudImportError) and str(error) in {
                    "cloud_passcode_rejected",
                    "cloud_no_keychain_keys",
                }:
                    errors["base"] = str(error)
                    _LOGGER.warning("iCloud key recovery: %s", str(error))
                    if attempts >= MAX_RECOVERY_ATTEMPTS:
                        return await self._cloud_failure(CloudImportError("cloud_passcode_limit"))
                else:
                    return await self._cloud_failure(error)
            else:
                # Close the account and discard all account-wide keys before
                # the user chooses which per-accessory keys to keep.
                await self._cloud_close()
                if not tags:
                    return self.async_abort(reason="cloud_no_accessories")
                self._cloud_tags = tags
                return await self.async_step_cloud_tag()
        return self.async_show_form(
            step_id="cloud_passcode",
            data_schema=_PASSCODE_SCHEMA,
            errors=errors,
            description_placeholders={
                "device": self._cloud_devices[self._cloud_record_index],
                "attempts": str(attempts),
                "remaining": str(MAX_RECOVERY_ATTEMPTS - attempts),
                "limit": str(MAX_RECOVERY_ATTEMPTS),
            },
        )

    async def async_step_cloud_tag(
        self,
        info: TagSelectionInput | None = None,
    ) -> config_entries.ConfigFlowResult:
        if not self._cloud_tags:
            return await self.async_step_cloud_login()
        if info is not None:
            chosen = info.get("tag", [])
            chosen = [chosen] if isinstance(chosen, str) else chosen
            valid = {str(i) for i in range(len(self._cloud_tags))}
            if not chosen or any(i not in valid for i in chosen):
                return self._cloud_show_tags("cloud_select_devices")
            return await self._cloud_begin(
                self._async_cloud_add_tags([self._cloud_tags[int(i)] for i in chosen]),
                action="cloud_add_devices",
            )
        return self._cloud_show_tags()

    def _cloud_show_tags(self, error: str | None = None) -> config_entries.ConfigFlowResult:
        labels = [
            f"{t.get('name') or 'Unnamed'} ({t.get('identifier') or str(i + 1)})"
            for i, t in enumerate(self._cloud_tags)
        ]
        return self.async_show_form(
            step_id="cloud_tag",
            data_schema=_choice_schema("tag", labels, multiple=True),
            errors={"base": error} if error else {},
        )

    def _cloud_configured_keys(self) -> set[str]:
        # Older file-upload flows did not assign config-entry unique ids.
        return {
            entry.data["data"]["master_key"]
            for entry in self._async_current_entries()
            if entry.data.get("type") == "device_rolling_derived"
            and isinstance(entry.data.get("data"), dict)
            and isinstance(entry.data["data"].get("master_key"), str)
        }

    async def _cloud_validate_tags(
        self,
        tags: list[FindMyAccessoryMapping],
    ) -> list[FindMyAccessoryMapping]:
        def validate() -> list[FindMyAccessoryMapping]:
            from findmy import FindMyAccessory  # noqa: PLC0415

            return [FindMyAccessory.from_json(tag).to_json() for tag in tags]

        return await self.hass.async_add_executor_job(validate)

    async def _async_cloud_add_tags(
        self,
        tags: list[FindMyAccessoryMapping],
    ) -> config_entries.ConfigFlowResult:
        # Validate the whole selection before creating any entries. The Apple
        # session is already closed; this uses only keys held by the flow.
        try:
            validated = await self._cloud_validate_tags(tags)
        except ValueError, KeyError, TypeError, AssertionError:
            self._cloud_tags = []
            return self.async_abort(reason="cloud_invalid_accessory")
        configured = self._cloud_configured_keys()
        pending = {}
        for tag in validated:
            if tag["master_key"] not in configured:
                pending.setdefault(tag["master_key"], tag)
        if not pending:
            self._cloud_tags = []
            return self.async_abort(reason="already_configured")
        first, *others = pending.values()
        for tag in others:
            try:
                result = await self.hass.config_entries.flow.async_init(
                    DOMAIN,
                    context={"source": config_entries.SOURCE_IMPORT},
                    data=tag,
                )
            except Exception as error:  # noqa: BLE001 - never expose key data
                _LOGGER.warning("Adding an imported accessory failed (%s)", type(error).__name__)
                return self._cloud_show_tags("cloud_bulk_import_failed")
            if result.get("type") != FlowResultType.CREATE_ENTRY and not (
                result.get("type") == FlowResultType.ABORT
                and result.get("reason") == "already_configured"
            ):
                return self._cloud_show_tags("cloud_bulk_import_failed")
        self._cloud_tags = []
        return await self._cloud_create_tracker(first)

    async def _cloud_create_tracker(
        self,
        data: FindMyAccessoryMapping,
    ) -> config_entries.ConfigFlowResult:
        if data["master_key"] in self._cloud_configured_keys():
            return self.async_abort(reason="already_configured")
        unique = hashlib.sha256(data["master_key"].encode()).hexdigest()
        await self.async_set_unique_id(f"icloud_accessory:{unique}")
        self._abort_if_unique_id_configured()
        data["name"] = data.get("name") or "Unknown"
        return self.async_create_entry(
            title=f"Device (Rolling, derived): {data['name']}",
            data={"type": "device_rolling_derived", "data": data},
        )

    async def async_step_import(
        self,
        data: FindMyAccessoryMapping | None = None,
    ) -> config_entries.ConfigFlowResult:
        """Create one additional selected tracker, with no Apple sign-in."""
        if self.context.get("source") != config_entries.SOURCE_IMPORT or data is None:
            return self.async_abort(reason="cloud_invalid_accessory")
        try:
            [validated] = await self._cloud_validate_tags([data])
        except ValueError, KeyError, TypeError, AssertionError:
            return self.async_abort(reason="cloud_invalid_accessory")
        return await self._cloud_create_tracker(validated)
