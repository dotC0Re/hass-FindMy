"""Mac-free import: real serialization, fake Apple endpoints, no credentials."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import threading
import tomllib
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from findmy import FindMyAccessory
from google.protobuf import descriptor_pool
from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResultType
from packaging.requirements import Requirement

from custom_components.findmy import icloud_import as importer
from custom_components.findmy._vendor import findmy_icloud as cloud
from custom_components.findmy._vendor.findmy_icloud.cloudkit.proto import cloudkit_pb2
from custom_components.findmy._vendor.findmy_icloud.icloud import AsyncFindMyClient
from custom_components.findmy._vendor.findmy_icloud.keychain.recovery import RecoveryError
from custom_components.findmy.config_flow import InitialSetupConfigFlow
from custom_components.findmy.icloud_flow import CloudImportError
from custom_components.findmy.recovery_attempts import recovery_account_id

from .conftest import make_config_entry
from .offline import install_network_guard


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    attempts = install_network_guard(monkeypatch)
    yield
    assert not attempts


@pytest.fixture
def flow(hass):
    flow = InitialSetupConfigFlow()
    flow.hass = hass
    flow.context = {"source": "user"}
    flow.flow_id = "cloud-test"
    # These direct passcode-step tests start after login and warning acknowledgement.
    flow._cloud_recovery_account_id = recovery_account_id("person@example.com")
    flow._cloud_recovery_acknowledged = True

    # Direct step tests drive the same progress -> progress_done -> next form
    # handshake that Home Assistant's flow manager normally drives.
    def wrap(step):
        async def submit(info=None):
            result = await step(info)
            if result["type"] == FlowResultType.SHOW_PROGRESS:
                assert flow._cloud_task is not None
                await flow._cloud_task
                done = await flow.async_step_cloud_wait()
                assert done.get("type") == FlowResultType.SHOW_PROGRESS_DONE
                result = await flow.async_step_cloud_result()
            elif result["type"] == FlowResultType.SHOW_PROGRESS_DONE:
                result = await flow.async_step_cloud_result()
            return result

        return submit

    for name in ("login", "factor", "code", "passcode", "tag"):
        method = f"async_step_cloud_{name}"
        setattr(flow, method, wrap(getattr(flow, method)))
    return flow


async def test_device_type_enters_cloud_login(flow):
    result = await flow.async_step_dev_choose({"device_type": "icloud"})
    assert result["step_id"] == "cloud_login"


async def test_identity_saved_before_login_without_secrets(flow, monkeypatch):
    store = MagicMock()
    store.async_load = AsyncMock(return_value=None)
    store.async_save = AsyncMock()
    monkeypatch.setattr("custom_components.findmy.icloud_flow.Store", lambda *_: store)
    identity = {"ids": {"uid": "u", "devid": "d"}}

    async def call(action, *args):
        if action == "prepare":
            return identity
        if action == "login":
            store.async_save.assert_awaited_once_with(identity)
            assert args == ("person@example.com", "APPLE-PASSWORD")
            return False
        assert action == "factors"
        return ["Trusted device"]

    flow._cloud_call = call
    result = await flow.async_step_cloud_login(
        {
            "email": "person@example.com",
            "password": "APPLE-PASSWORD",
            "anisette_url": "https://anisette.invalid",
        },
    )
    assert result["step_id"] == "cloud_factor"
    assert "APPLE-PASSWORD" not in json.dumps(store.async_save.call_args.args)


async def test_invalid_url_never_starts_worker(flow):
    result = await flow.async_step_cloud_login(
        {"email": "test@example.com", "password": "secret", "anisette_url": "file:///etc/test"},
    )
    assert result["errors"]["base"] == "invalid_anisette_url"
    assert flow._cloud_worker is None


async def test_factor_and_code_route_to_recovery(flow):
    flow._cloud_labels = ["Trusted device", "SMS"]
    flow._cloud_call = AsyncMock(side_effect=[None, True, ["My iPhone"]])
    result = await flow.async_step_cloud_factor({"factor": "1"})
    assert result["step_id"] == "cloud_code"
    flow._cloud_call.assert_awaited_with("request_code", 1)
    result = await flow.async_step_cloud_code({"code": "123456"})
    assert result["step_id"] == "cloud_device"
    assert flow._cloud_devices == ["My iPhone"]


async def test_forged_selection_does_not_call_apple(flow):
    flow._cloud_labels = ["Trusted device"]
    flow._cloud_call = AsyncMock()
    result = await flow.async_step_cloud_factor({"factor": "-1"})
    assert result["step_id"] == "cloud_factor"
    flow._cloud_call.assert_not_called()


async def test_passcode_then_real_library_roundtrip(flow, accessory_factory):
    original = accessory_factory(name="Keys").to_json()
    # Construct with the fork's actual serializer and consume with installed FindMy.
    tag = cloud.FindMyAccessory.from_json(copy.deepcopy(original)).to_json()
    flow._cloud_devices = ["My iPhone"]
    flow._cloud_call = AsyncMock(return_value=[tag])
    flow._cloud_close = AsyncMock()
    result = await flow.async_step_cloud_passcode({"passcode": "DEVICE-PIN"})
    assert result["step_id"] == "cloud_tag"
    flow._cloud_call.assert_awaited_once_with("accessories", 0, "DEVICE-PIN", False)
    flow._cloud_close.assert_awaited_once()
    result = await flow.async_step_cloud_tag({"tag": "0"})
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"]["type"] == "device_rolling_derived"
    restored = FindMyAccessory.from_json(result["data"]["data"])
    assert restored.identifier == original["identifier"]
    assert restored.to_json()["alignment_index"] == original["alignment_index"]
    assert "DEVICE-PIN" not in json.dumps(result["data"])
    assert not flow._cloud_tags


async def test_file_imported_duplicate_is_not_added(flow, hass, accessory_factory):
    tag = accessory_factory().to_json()
    entry = make_config_entry(hass, {"type": "device_rolling_derived", "data": tag})
    assert entry is not None
    flow._cloud_tags = [tag]
    result = await flow.async_step_cloud_tag({"tag": "0"})
    assert result["reason"] == "already_configured"


def install_tracker_import(hass, monkeypatch):
    async def create(domain, *, context, data):
        assert domain == "findmy"
        assert context == {"source": "import"}
        child = InitialSetupConfigFlow()
        child.hass = hass
        child.context = context
        result = await child.async_step_import(data)
        if result.get("type") == FlowResultType.CREATE_ENTRY:
            make_config_entry(hass, dict(result.get("data") or {}))
        child.async_remove()
        return result

    mock = AsyncMock(side_effect=create)
    monkeypatch.setattr(hass.config_entries.flow, "async_init", mock)
    return mock


async def test_multiple_selected_trackers_need_no_additional_auth(
    flow,
    hass,
    monkeypatch,
    accessory_factory,
):
    tags = [accessory_factory(name=f"Tag {i}").to_json() for i in range(3)]
    flow._cloud_tags = tags
    flow._cloud_call = AsyncMock(side_effect=AssertionError("no further Apple requests"))
    imported = install_tracker_import(hass, monkeypatch)
    result = await flow.async_step_cloud_tag({"tag": ["0", "1", "2"]})
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"]["data"]["identifier"] == tags[0]["identifier"]
    assert imported.await_count == 2
    assert len(hass.config_entries.async_entries("findmy")) == 2
    assert {call.kwargs["data"]["identifier"] for call in imported.await_args_list} == {
        tags[1]["identifier"],
        tags[2]["identifier"],
    }
    flow._cloud_call.assert_not_called()
    assert flow._cloud_worker is None
    assert not flow._cloud_tags


async def test_batch_skips_already_added_and_duplicate_keys(
    flow,
    hass,
    monkeypatch,
    accessory_factory,
):
    existing = accessory_factory(name="Existing").to_json()
    first = accessory_factory(name="New").to_json()
    second = accessory_factory(name="Other").to_json()
    make_config_entry(hass, {"type": "device_rolling_derived", "data": existing})
    flow._cloud_tags = [existing, first, second, copy.deepcopy(first)]
    imported = install_tracker_import(hass, monkeypatch)
    result = await flow.async_step_cloud_tag({"tag": ["0", "1", "2", "3", "1"]})
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"]["data"]["identifier"] == first["identifier"]
    imported.assert_awaited_once()
    assert imported.call_args.kwargs["data"]["identifier"] == second["identifier"]


@pytest.mark.parametrize("selection", [[], ["0", "99"], ["-1"]])
async def test_invalid_batch_selection_keeps_retrieved_keys(
    flow,
    hass,
    monkeypatch,
    accessory_factory,
    selection,
):
    tags = [accessory_factory().to_json()]
    flow._cloud_tags = tags
    imported = install_tracker_import(hass, monkeypatch)
    result = await flow.async_step_cloud_tag({"tag": selection})
    assert result["step_id"] == "cloud_tag"
    assert result["errors"]["base"] == "cloud_select_devices"
    assert flow._cloud_tags == tags
    imported.assert_not_called()


async def test_batch_validates_every_device_before_creating_entries(
    flow,
    hass,
    monkeypatch,
    accessory_factory,
):
    tags = [accessory_factory().to_json() for _ in range(3)]
    del tags[-1]["master_key"]
    flow._cloud_tags = tags
    imported = install_tracker_import(hass, monkeypatch)
    result = await flow.async_step_cloud_tag({"tag": ["0", "1", "2"]})
    assert result["reason"] == "cloud_invalid_accessory"
    imported.assert_not_called()
    assert not hass.config_entries.async_entries("findmy")


async def test_partial_batch_can_retry_without_auth_or_duplicates(
    flow,
    hass,
    monkeypatch,
    accessory_factory,
    caplog,
):
    tags = [accessory_factory().to_json() for _ in range(3)]
    flow._cloud_tags = tags
    importer_mock = install_tracker_import(hass, monkeypatch)
    create = importer_mock.side_effect
    fail = True

    async def partial(domain, *, context, data):
        nonlocal fail
        if data["identifier"] == tags[2]["identifier"] and fail:
            fail = False
            message = "SECRET-KEY-DATA"
            raise RuntimeError(message)
        return await create(domain, context=context, data=data)

    importer_mock.side_effect = partial
    result = await flow.async_step_cloud_tag({"tag": ["0", "1", "2"]})
    assert result["errors"]["base"] == "cloud_bulk_import_failed"
    assert flow._cloud_tags == tags
    assert len(hass.config_entries.async_entries("findmy")) == 1
    assert "SECRET-KEY-DATA" not in caplog.text
    result = await flow.async_step_cloud_tag({"tag": ["0", "1", "2"]})
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert len(hass.config_entries.async_entries("findmy")) == 2
    assert importer_mock.await_count == 3


async def test_actual_flow_manager_adds_all_selected_trackers(hass, monkeypatch, accessory_factory):
    tags = [accessory_factory(name=f"Tag {i}").to_json() for i in range(3)]
    created_flows = []

    async def factory(_domain, *, context, data):
        child = InitialSetupConfigFlow()
        child.init_step = "cloud_tag" if context["source"] == "user" else "import"
        if context["source"] == "user":
            child._cloud_tags = copy.deepcopy(tags)
        created_flows.append(child)
        return child

    async def add(entry):
        # Exercise HA's real entry creation and deduplication, without loading
        # Bluetooth platforms or starting network location polling in this test.
        hass.config_entries._entries[entry.entry_id] = entry

    manager = hass.config_entries.flow
    monkeypatch.setattr(manager, "async_create_flow", factory)
    monkeypatch.setattr(hass.config_entries, "async_add", add)
    monkeypatch.setattr(
        config_entries, "_support_single_config_entry_only", AsyncMock(return_value=False)
    )
    result = await manager.async_init("findmy", context={"source": "user"})
    flow_id = result["flow_id"]
    result = await manager.async_configure(flow_id, {"tag": ["0", "1", "2"]})
    if result["type"] == FlowResultType.SHOW_PROGRESS:
        assert result["progress_action"] == "cloud_add_devices"
        await created_flows[0]._cloud_task
        await hass.async_block_till_done()
        result = await manager.async_configure(flow_id)
    assert result["type"] == FlowResultType.CREATE_ENTRY
    entries = hass.config_entries.async_entries("findmy")
    assert len(entries) == 3
    assert len({entry.unique_id for entry in entries}) == 3
    assert {entry.data["data"]["identifier"] for entry in entries} == {
        t["identifier"] for t in tags
    }
    assert sum(entry.source == "import" for entry in entries) == 2
    assert all(f._cloud_worker is None for f in created_flows)


async def test_import_step_cannot_be_used_as_user_step(flow, accessory_factory):
    result = await flow.async_step_import(accessory_factory().to_json())
    assert result.get("reason") == "cloud_invalid_accessory"


async def test_import_step_rejects_bad_keys_and_existing_tracker(flow, hass, accessory_factory):
    flow.context = {"source": "import"}
    bad = accessory_factory().to_json()
    del bad["master_key"]
    result = await flow.async_step_import(bad)
    assert result.get("reason") == "cloud_invalid_accessory"
    tag = accessory_factory().to_json()
    make_config_entry(hass, {"type": "device_rolling_derived", "data": tag})
    result = await flow.async_step_import(tag)
    assert result.get("reason") == "already_configured"
    assert len(hass.config_entries.async_entries("findmy")) == 1


async def test_passcode_rejection_does_not_retry(flow):
    flow._cloud_devices = ["My iPhone"]
    flow._cloud_call = AsyncMock(side_effect=CloudImportError("cloud_passcode_rejected"))
    result = await flow.async_step_cloud_passcode({"passcode": "bad"})
    assert result["errors"]["base"] == "cloud_passcode_rejected"
    assert flow._cloud_call.await_count == 1


async def test_raw_error_is_not_logged_or_shown(flow, caplog):
    flow._cloud_devices = ["My iPhone"]
    flow._cloud_call = AsyncMock(side_effect=ValueError("SECRET-KEY DEVICE-PIN"))
    result = await flow.async_step_cloud_passcode({"passcode": "DEVICE-PIN"})
    assert result["errors"]["base"] == "cloud_import_failed"
    assert "SECRET-KEY" not in caplog.text
    assert "DEVICE-PIN" not in caplog.text
    assert "SECRET-KEY" not in str(result)


async def test_empty_results_close_session(flow):
    flow._cloud_devices = ["My iPhone"]
    flow._cloud_call = AsyncMock(return_value=[])
    flow._cloud_close = AsyncMock()
    result = await flow.async_step_cloud_passcode({"passcode": "pin"})
    assert result["reason"] == "cloud_no_accessories"
    flow._cloud_close.assert_awaited_once()


async def test_empty_key_recovery_stays_on_passcode_form(flow, caplog):
    flow._cloud_devices = ["My iPhone"]
    flow._cloud_call = AsyncMock(side_effect=CloudImportError("cloud_no_keychain_keys"))
    flow._cloud_close = AsyncMock()
    result = await flow.async_step_cloud_passcode({"passcode": "PRIVATE-PIN"})
    assert result["step_id"] == "cloud_passcode"
    assert result["errors"]["base"] == "cloud_no_keychain_keys"
    assert "cloud_no_keychain_keys" in caplog.text
    assert "PRIVATE-PIN" not in caplog.text
    assert flow._cloud_call.await_count == 1
    flow._cloud_close.assert_not_called()


async def test_compatibility_requires_explicit_checkbox(flow):
    flow._cloud_devices = ["My iPhone"]
    flow._cloud_call = AsyncMock(return_value=[])
    flow._cloud_close = AsyncMock()
    await flow.async_step_cloud_passcode(
        {"passcode": "PRIVATE-PIN", "allow_unverified_senders": True},
    )
    flow._cloud_call.assert_awaited_once_with("accessories", 0, "PRIVATE-PIN", True)


async def test_empty_unlock_never_proceeds_to_accessory_decryption():
    session = importer.CloudImportSession()
    client = MagicMock(
        unlock=AsyncMock(return_value=[]), accessories=AsyncMock(), close=AsyncMock()
    )
    session.client = client
    session.records = [MagicMock()]
    with pytest.raises(CloudImportError, match="cloud_no_keychain_keys"):
        await session.accessories(0, "PRIVATE-PIN")
    client.accessories.assert_not_awaited()
    assert session.attempts == 1
    await session.close()


async def test_identity_is_logged_out_and_reused():
    session = importer.CloudImportSession()
    try:
        first = await session.prepare("https://anisette.invalid", None)
        assert first["account"]["password"] is None
        assert not first["login"]["data"]
        assert first["account"]["username"] is None
        second = await session.prepare("https://anisette.invalid", first)
        assert second["ids"] == first["ids"]
        assert second["anisette"].get("serial") == first["anisette"].get("serial")
        with pytest.raises(CloudImportError, match="cloud_identity_server_changed"):
            await session.prepare("https://different.invalid", first)
    finally:
        await session.close()


async def test_recovery_is_read_only_and_attempts_bounded(monkeypatch, accessory_factory):
    session = importer.CloudImportSession()
    account = MagicMock()
    account.close = AsyncMock()
    session.account = account
    client = MagicMock()
    record = MagicMock()
    record.describe.return_value = "My iPhone"
    client.recovery_options = AsyncMock(return_value=MagicMock(recoverable=[record]))
    client.unlock = AsyncMock(side_effect=RecoveryError("secret upstream response"))
    client.close = AsyncMock()
    monkeypatch.setattr(AsyncFindMyClient, "open", AsyncMock(return_value=client))
    assert await session.recovery_devices() == ["My iPhone"]
    for error_key in ("cloud_passcode_rejected", "cloud_passcode_rejected", "cloud_passcode_limit"):
        with pytest.raises(CloudImportError, match=error_key):
            await session.accessories(0, "wrong")
    with pytest.raises(CloudImportError, match="cloud_passcode_limit"):
        await session.accessories(0, "wrong")
    assert client.unlock.await_count == 3
    client.join.assert_not_called()
    client.rename.assert_not_called()
    client.delete_record.assert_not_called()
    await session.close()
    client.close.assert_awaited_once()
    account.close.assert_awaited_once()
    assert session.account is None
    assert session.client is None


async def test_worker_stops_on_cancel(flow, monkeypatch):
    class Session:
        def __init__(self):
            self.closed: bool = False

        async def ping(self):
            return threading.current_thread().name

        async def close(self):
            self.closed = True

    monkeypatch.setattr(importer, "CloudImportSession", Session)
    assert await flow._cloud_call("ping") == "findmy-icloud-import"
    worker = flow._cloud_worker
    session = flow._cloud_session
    flow.async_remove()
    await flow.hass.async_block_till_done()
    assert not worker.is_running
    assert session.closed
    assert flow._cloud_session is None


def test_experimental_logs_cannot_dump_keys(caplog):
    with caplog.at_level(logging.DEBUG):
        logging.getLogger(cloud.__name__ + ".keychain.recovery").warning("RAW-KEY")
        logging.getLogger(cloud.__name__ + ".reports.account").debug("PASSWORD")
    assert "RAW-KEY" not in caplog.text
    assert "PASSWORD" not in caplog.text


def test_vendored_classes_do_not_replace_tracking_library():
    assert cloud.FindMyAccessory is not FindMyAccessory
    assert FindMyAccessory.__module__ == "findmy.accessory"


async def test_progress_waits_without_blocking_home_assistant(hass):
    flow = InitialSetupConfigFlow()
    flow.hass = hass
    gate = asyncio.Event()

    async def work():
        await gate.wait()
        return flow.async_show_form(step_id="cloud_factor")

    result = await flow._cloud_begin(work())
    assert result.get("type") == FlowResultType.SHOW_PROGRESS
    assert result.get("step_id") == "cloud_wait"
    task = result.get("progress_task")
    assert task is not None
    assert not task.done()
    gate.set()
    await task
    result = await flow.async_step_cloud_wait()
    assert result.get("type") == FlowResultType.SHOW_PROGRESS_DONE
    result = await flow.async_step_cloud_result()
    assert result.get("step_id") == "cloud_factor"
    flow.async_remove()


async def test_pending_progress_is_cancelled_with_flow(hass):
    flow = InitialSetupConfigFlow()
    flow.hass = hass
    gate = asyncio.Event()

    async def work():
        await gate.wait()
        pytest.fail("a removed flow must not finish its import")

    result = await flow._cloud_begin(work())
    task = result.get("progress_task")
    assert task is not None
    flow.async_remove()
    await hass.async_block_till_done()
    assert task.cancelled()


async def test_real_flow_manager_handles_progress_and_next_form(hass, monkeypatch):
    flow = InitialSetupConfigFlow()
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
            return False
        assert action == "factors"
        return ["Trusted device"]

    flow._cloud_call = call
    result = await manager.async_init("findmy", context={"source": "user"})
    flow_id = result["flow_id"]
    await manager.async_configure(flow_id, {"next_step_id": "start_dev"})
    result = await manager.async_configure(flow_id, {"device_type": "icloud"})
    assert result["step_id"] == "cloud_login"
    result = await manager.async_configure(
        flow_id,
        {
            "email": "person@example.com",
            "password": "APPLE-PASSWORD",
            "anisette_url": "https://anisette.invalid",
        },
    )
    assert result["type"] == FlowResultType.SHOW_PROGRESS
    gate.set()
    assert flow._cloud_task is not None
    await flow._cloud_task
    await hass.async_block_till_done()
    result = await manager.async_configure(flow_id)
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "cloud_factor"
    assert "APPLE-PASSWORD" not in str(manager.async_progress())
    manager.async_abort(flow_id)
    await hass.async_block_till_done()


async def test_recovered_account_keys_are_not_in_export(accessory_factory):
    session = importer.CloudImportSession()
    client = MagicMock()
    client.unlock = AsyncMock(return_value=[b"ACCOUNT-WIDE-KEY"])
    client.accessories = AsyncMock(return_value=[accessory_factory()])
    client.close = AsyncMock()
    session.client = client
    session.records = [MagicMock()]
    result = await session.accessories(0, "DEVICE-PIN")
    assert result[0]["type"] == "accessory"
    assert "ACCOUNT-WIDE-KEY" not in json.dumps(result)
    assert "DEVICE-PIN" not in json.dumps(result)
    await session.close()


def test_protobuf_wire_schema_is_unchanged_and_pool_is_private():
    assert cloudkit_pb2.DESCRIPTOR.package == "findmy.cloudkit"
    assert cloudkit_pb2.Identifier(name="test").SerializeToString() == b"\x0a\x04test"
    with pytest.raises(KeyError):
        descriptor_pool.Default().FindFileByName(cloudkit_pb2.DESCRIPTOR.name)


@pytest.mark.parametrize("runtime", ["5.28.1", "6.32.0", "7.36.0"])
def test_protobuf_requirement_allows_home_assistant_runtime(runtime):
    root = Path(__file__).parents[1]
    manifest = json.loads((root / "custom_components/findmy/manifest.json").read_text())
    project = tomllib.loads((root / "pyproject.toml").read_text())
    requirement = next(
        Requirement(value)
        for value in manifest["requirements"]
        if Requirement(value).name == "protobuf"
    )
    project_requirement = next(
        Requirement(value)
        for value in project["project"]["dependencies"]
        if Requirement(value).name == "protobuf"
    )
    assert runtime in requirement.specifier
    assert requirement.specifier == project_requirement.specifier
    assert not any(spec.operator in {"==", "==="} for spec in requirement.specifier)
    assert "5.27.0" not in requirement.specifier
    assert "8.0.0" not in requirement.specifier


def test_every_cloud_form_has_translation():
    strings = json.loads(
        (Path(__file__).parents[1] / "custom_components/findmy/translations/en.json").read_text(),
    )
    for step in ("login", "factor", "code", "device", "recovery_warning", "passcode", "tag"):
        assert f"cloud_{step}" in strings["config"]["step"]
