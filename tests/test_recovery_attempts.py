"""Durable escrow guard: no Apple requests and no passcodes in storage."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util.file import write_utf8_file_atomic

from custom_components.findmy import recovery_attempts as history
from custom_components.findmy.config_flow import InitialSetupConfigFlow
from custom_components.findmy.icloud_flow import CloudImportError


def make_flow(hass, email="person@example.com"):
    flow = InitialSetupConfigFlow()
    flow.hass = hass
    flow.context = {"source": "user"}
    flow._cloud_recovery_account_id = history.recovery_account_id(email)
    flow._cloud_devices = ["My iPhone", "My iPad"]
    flow._cloud_call = AsyncMock(side_effect=CloudImportError("cloud_passcode_rejected"))
    return cast("Any", flow)


async def test_attempts_survive_new_home_assistant_instance(hass):
    account = history.recovery_account_id(" Person@Example.com ")
    assert account == history.recovery_account_id("person@example.com")
    assert await history.async_recovery_attempts(hass, account) == 0
    assert await history.async_recovery_attempts(hass, account, reserve=True) == 1
    restarted = HomeAssistant(hass.config.config_dir)
    try:
        assert await history.async_recovery_attempts(restarted, account) == 1
        assert await history.async_recovery_attempts(restarted, account, reserve=True) == 2
    finally:
        await restarted.async_stop(force=True)
    other = history.recovery_account_id("other@example.com")
    assert await history.async_recovery_attempts(hass, other) == 0
    payload = await asyncio.to_thread(
        Path(hass.config.path(".storage", history.STORAGE_KEY)).read_text
    )
    assert "person@example.com" not in payload.lower()
    assert len(json.loads(payload)["accounts"][account]) == 2


async def test_concurrent_flows_cannot_exceed_budget(hass):
    account = history.recovery_account_id("person@example.com")
    results = await asyncio.gather(
        *(history.async_recovery_attempts(hass, account, reserve=True) for _ in range(6)),
        return_exceptions=True,
    )
    assert sorted(result for result in results if isinstance(result, int)) == [1, 2, 3]
    assert sum(isinstance(result, history.RecoveryLimitError) for result in results) == 3


@pytest.mark.parametrize(
    "payload",
    [
        "not JSON",
        "null",
        '{"version": 2, "accounts": {}}',
        '{"version": true, "accounts": {}}',
        '{"version": 1}',
        '{"version": 1, "accounts": {"bad-id": []}}',
        json.dumps({"version": 1, "accounts": {"a" * 64: 0}}),
        json.dumps({"version": 1, "accounts": {"a" * 64: ["bad-timestamp"]}}),
    ],
)
async def test_corrupt_or_unknown_history_is_preserved_and_blocks_recovery(hass, payload):
    path = Path(hass.config.path(".storage", history.STORAGE_KEY))
    await asyncio.to_thread(path.parent.mkdir, exist_ok=True)
    await asyncio.to_thread(path.write_text, payload)
    account = history.recovery_account_id("person@example.com")
    with pytest.raises(history.RecoveryHistoryError):
        await history.async_recovery_attempts(hass, account, reserve=True)
    assert await asyncio.to_thread(path.read_text) == payload


async def test_warning_requires_acknowledgement_before_passcode_entry(hass):
    flow = make_flow(hass)
    result = await flow.async_step_cloud_device({"device": "0"})
    assert result["step_id"] == "cloud_recovery_warning"
    assert "passcode" not in result["data_schema"].schema
    assert result["description_placeholders"]["remaining"] == "3"
    result = await flow.async_step_cloud_recovery_warning({"acknowledge": False})
    assert result["errors"]["base"] == "cloud_recovery_ack_required"
    # Even a direct submission cannot bypass the warning.
    result = await flow._async_cloud_passcode({"passcode": "DO-NOT-SUBMIT"})
    assert result["step_id"] == "cloud_recovery_warning"
    flow._cloud_call.assert_not_called()
    result = await flow.async_step_cloud_recovery_warning({"acknowledge": True})
    assert result["step_id"] == "cloud_passcode"
    result = await flow.async_step_cloud_device({"device": "1"})
    assert result["step_id"] == "cloud_recovery_warning"
    assert not flow._cloud_recovery_acknowledged


async def test_flows_and_device_changes_share_limit_and_save_before_apple(hass):
    account = history.recovery_account_id("person@example.com")
    calls = []
    for expected in range(1, 5):
        flow = make_flow(hass, " Person@Example.com ")
        flow._cloud_recovery_acknowledged = True
        flow._cloud_record_index = expected % 2

        async def apple(*_args):
            path = Path(hass.config.path(".storage", history.STORAGE_KEY))
            data = json.loads(await asyncio.to_thread(path.read_text))
            calls.append(len(data["accounts"][account]))
            key = "cloud_passcode_rejected"
            raise CloudImportError(key)

        flow._cloud_call = AsyncMock(side_effect=apple)
        result = await flow._async_cloud_passcode({"passcode": "PRIVATE-DEVICE-PIN"})
        if expected >= history.MAX_RECOVERY_ATTEMPTS:
            assert result["errors"]["base"] == "cloud_passcode_limit"
        else:
            assert result["description_placeholders"]["remaining"] == str(3 - expected)
        flow.async_remove()
    assert calls == [1, 2, 3]
    path = Path(hass.config.path(".storage", history.STORAGE_KEY))
    assert "PRIVATE-DEVICE-PIN" not in await asyncio.to_thread(path.read_text)


async def test_history_write_failure_never_submits_passcode(hass, monkeypatch, caplog):
    flow = make_flow(hass)
    flow._cloud_recovery_acknowledged = True
    monkeypatch.setattr(history, "write_utf8_file_atomic", MagicMock(side_effect=OSError("disk")))
    result = await flow._async_cloud_passcode({"passcode": "PRIVATE-DEVICE-PIN"})
    assert result["errors"]["base"] == "cloud_recovery_history_unavailable"
    flow._cloud_call.assert_not_called()
    assert "PRIVATE-DEVICE-PIN" not in caplog.text


async def test_history_read_failure_blocks_passcode_form(hass, monkeypatch):
    flow = make_flow(hass)
    monkeypatch.setattr(history, "_read", MagicMock(side_effect=PermissionError("unreadable")))
    result = await flow.async_step_cloud_recovery_warning()
    assert result["step_id"] == "cloud_login"
    assert result["errors"]["base"] == "cloud_recovery_history_unavailable"
    flow._cloud_call.assert_not_called()


async def test_real_flow_manager_requires_warning_before_passcode(hass, monkeypatch):
    flow = make_flow(hass)
    flow.init_step = "user"
    manager = hass.config_entries.flow
    monkeypatch.setattr(manager, "async_create_flow", AsyncMock(return_value=flow))
    store = MagicMock(async_load=AsyncMock(return_value=None), async_save=AsyncMock())
    monkeypatch.setattr("custom_components.findmy.icloud_flow.Store", lambda *_: store)
    gate = asyncio.Event()

    async def call(action, *_args):
        if action == "prepare":
            return {"ids": {"uid": "u", "devid": "d"}}
        if action == "login":
            await gate.wait()
            return True
        assert action == "recovery_devices"
        return ["My iPhone"]

    flow._cloud_call = AsyncMock(side_effect=call)
    result = await manager.async_init("findmy", context={"source": "user"})
    flow_id = result["flow_id"]
    try:
        await manager.async_configure(flow_id, {"next_step_id": "start_dev"})
        await manager.async_configure(flow_id, {"device_type": "icloud"})
        await manager.async_configure(
            flow_id,
            {
                "email": "person@example.com",
                "password": "APPLE-PASSWORD",
                "anisette_url": "https://anisette.invalid",
            },
        )
        gate.set()
        await flow._cloud_task
        await hass.async_block_till_done()
        result = await manager.async_configure(flow_id)
        assert result["step_id"] == "cloud_device"
        result = await manager.async_configure(flow_id, {"device": "0"})
        assert result["step_id"] == "cloud_recovery_warning"
        result = await manager.async_configure(flow_id, {"acknowledge": False})
        assert result["step_id"] == "cloud_recovery_warning"
        result = await manager.async_configure(flow_id, {"acknowledge": True})
        assert result["step_id"] == "cloud_passcode"
        assert flow._cloud_call.await_count == 3
    finally:
        manager.async_abort(flow_id)


@pytest.mark.parametrize(
    "outcome", [[], TimeoutError(), CloudImportError("cloud_no_keychain_keys")]
)
async def test_success_and_ambiguous_failures_are_not_refunded(hass, outcome):
    flow = make_flow(hass)
    flow._cloud_recovery_acknowledged = True
    flow._cloud_call = (
        AsyncMock(side_effect=outcome)
        if isinstance(outcome, Exception)
        else AsyncMock(return_value=[])
    )
    await flow._async_cloud_passcode({"passcode": "DEVICE-PIN"})
    assert await history.async_recovery_attempts(hass, flow._cloud_recovery_account_id) == 1


async def test_cancellation_during_save_keeps_reservation_and_lock(hass, monkeypatch):
    started = asyncio.Event()
    release = threading.Event()
    write = write_utf8_file_atomic

    def blocked_write(*args, **kwargs):
        hass.loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        write(*args, **kwargs)

    monkeypatch.setattr(history, "write_utf8_file_atomic", blocked_write)
    account = history.recovery_account_id("person@example.com")
    first = asyncio.create_task(history.async_recovery_attempts(hass, account, reserve=True))
    second = None
    try:
        await asyncio.wait_for(started.wait(), 2)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        second = asyncio.create_task(history.async_recovery_attempts(hass, account, reserve=True))
        await asyncio.sleep(0)
        assert not second.done()
    finally:
        release.set()
    assert second is not None
    assert await second == 2
