"""When the data of a device is written back to its config entry (entry_saver.py).

Every write of an entry makes Home Assistant rewrite the file with the entries of all
integrations. These tests pin how few writes there are, and that the ones that matter still
happen: an alignment the saved one does not lead to, an unload, and the stop of Home Assistant.

The saver is driven directly, with real config entries and accessories; the tracker that asks
it in the integration is covered by test_entity_bluetooth.py and test_availability.py.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, final

import pytest
from homeassistant.const import EVENT_HOMEASSISTANT_STOP

from custom_components.findmy.entry_saver import (
    MIN_SAVE_SPACING,
    SAVE_INTERVAL,
    DeviceEntrySaver,
    can_wait,
)
from custom_components.findmy.storage import RuntimeStorage

from .conftest import make_config_entry

if TYPE_CHECKING:
    from findmy import FindMyAccessory
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

    from .conftest import AccessoryFactory, KeyPairFactory
    from .ha_platforms import VirtualClock

# The virtual clock patches the entity modules, which import Home Assistant's Bluetooth.
pytestmark = pytest.mark.requires_bluetooth

INDEX = 1000
SAVED_AT = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
MINUTE = timedelta(minutes=1)


def _data(moment: datetime | None, index: object, **other: object) -> dict[str, object]:
    data: dict[str, object] = {"name": "Tag", **other}
    if moment is not None:
        data["alignment_date"] = moment.isoformat()
    if index is not None:
        data["alignment_index"] = index
    return data


@pytest.mark.parametrize(
    ("minutes_later", "index", "waits"),
    [
        pytest.param(1, INDEX, True, id="same index a minute later"),
        pytest.param(60, INDEX + 4, True, id="one index per quarter hour"),
        pytest.param(60, INDEX, True, id="a tag that did not rotate at all"),
        pytest.param(24 * 60, INDEX + 50, True, id="a tag slower than the clock"),
        pytest.param(60, INDEX + 8, True, id="at the edge of the tolerance"),
        pytest.param(60, INDEX + 9, False, id="ahead of what the time allows"),
        pytest.param(0, INDEX + 5, False, id="a jump at the same moment"),
        pytest.param(60, INDEX - 1, False, id="below the saved index"),
        pytest.param(-60, INDEX + 5, False, id="ahead, with a moment before the saved one"),
    ],
)
def test_only_an_index_the_saved_alignment_leads_to_can_wait(
    minutes_later: int, index: int, waits: bool
) -> None:
    saved = _data(SAVED_AT, INDEX)
    current = _data(SAVED_AT + minutes_later * MINUTE, index)

    assert can_wait(saved, current) is waits


@pytest.mark.parametrize(
    ("saved", "current"),
    [
        pytest.param(None, _data(SAVED_AT, INDEX), id="nothing saved"),
        pytest.param(_data(None, INDEX), _data(SAVED_AT, INDEX), id="saved without a moment"),
        pytest.param(_data(SAVED_AT, None), _data(SAVED_AT, INDEX), id="saved without an index"),
        pytest.param(_data(SAVED_AT, True), _data(SAVED_AT, INDEX), id="an index that is no int"),
        pytest.param(
            {"name": "Tag", "alignment_date": "soon", "alignment_index": INDEX},
            _data(SAVED_AT, INDEX),
            id="a moment that is no date",
        ),
        pytest.param(
            _data(SAVED_AT.replace(tzinfo=None), INDEX),
            _data(SAVED_AT + MINUTE, INDEX),
            id="one moment without time zone",
        ),
        pytest.param(
            _data(SAVED_AT, INDEX),
            _data(SAVED_AT + MINUTE, INDEX, name="Renamed"),
            id="something else changed too",
        ),
        pytest.param({"name": "Key"}, {"name": "Key", "new": 1}, id="a device without alignment"),
    ],
)
def test_anything_but_a_predicted_alignment_cannot_wait(
    saved: object, current: dict[str, object]
) -> None:
    assert can_wait(saved, current) is False


@pytest.fixture
def writes(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The ids of the entries Home Assistant found changed, in the order of the updates."""
    changed: list[str] = []
    update = hass.config_entries.async_update_entry

    def recording_update(entry: ConfigEntry, **kwargs: Any) -> bool:
        result = update(entry, **kwargs)
        if result:
            changed.append(entry.entry_id)
        return result

    monkeypatch.setattr(hass.config_entries, "async_update_entry", recording_update)
    return changed


@pytest.fixture
def saver(hass: HomeAssistant, virtual_clock: VirtualClock, writes: list[str]) -> DeviceEntrySaver:
    return DeviceEntrySaver(hass)


@final
class _Tag:
    """An accessory with its config entry, aligned to ``INDEX`` an hour ago."""

    def __init__(self, hass: HomeAssistant, factory: AccessoryFactory, entry_id: str) -> None:
        self.aligned_at = datetime.now(UTC) - timedelta(hours=1)
        self.accessory: FindMyAccessory = factory(
            name=entry_id, alignment_date=self.aligned_at, alignment_index=INDEX
        )
        self.entry = make_config_entry(
            hass,
            {"type": "device_rolling_derived", "data": self.accessory.to_json()},
            entry_id=entry_id,
        )
        self.minutes = 0

    def heard(self, index: int) -> None:
        """Align the accessory to ``index``, a minute after its last alignment."""
        self.minutes += 1
        self.accessory.update_alignment(self.aligned_at + self.minutes * MINUTE, index)

    @property
    def saved_index(self) -> int:
        return self.entry.data["data"]["alignment_index"]


@pytest.fixture
def tag(hass: HomeAssistant, accessory_factory: AccessoryFactory) -> _Tag:
    return _Tag(hass, accessory_factory, "tag")


@pytest.fixture
def other_tag(hass: HomeAssistant, accessory_factory: AccessoryFactory) -> _Tag:
    return _Tag(hass, accessory_factory, "other-tag")


async def test_an_alignment_the_entry_leads_to_is_saved_after_the_interval(
    hass: HomeAssistant,
    saver: DeviceEntrySaver,
    virtual_clock: VirtualClock,
    tag: _Tag,
    writes: list[str],
) -> None:
    tag.heard(INDEX + 1)
    saver.async_request("tag", tag.accessory)
    assert writes == []
    assert saver.waiting == {"tag"}

    # Further alignments in the meantime neither write nor move the save.
    await virtual_clock.async_advance(hass, timedelta(seconds=SAVE_INTERVAL - 60))
    tag.heard(INDEX + 2)
    saver.async_request("tag", tag.accessory)
    assert writes == []

    await virtual_clock.async_advance(hass, timedelta(seconds=60))
    assert writes == ["tag"]
    # The device as it is at the save, not as it was when the save was asked for.
    assert tag.saved_index == INDEX + 2
    assert saver.waiting == frozenset()

    # Nothing waits, so nothing is written later on.
    await virtual_clock.async_advance(hass, timedelta(seconds=SAVE_INTERVAL))
    assert writes == ["tag"]


async def test_entries_that_wait_are_saved_together(  # noqa: PLR0917
    hass: HomeAssistant,
    saver: DeviceEntrySaver,
    virtual_clock: VirtualClock,
    tag: _Tag,
    other_tag: _Tag,
    writes: list[str],
) -> None:
    """Home Assistant delays its own write by a second, so the file is rewritten once."""
    tag.heard(INDEX + 1)
    saver.async_request("tag", tag.accessory)
    await virtual_clock.async_advance(hass, timedelta(hours=2))
    other_tag.heard(INDEX + 1)
    saver.async_request("other-tag", other_tag.accessory)

    await virtual_clock.async_advance(hass, timedelta(seconds=SAVE_INTERVAL) - timedelta(hours=2))
    assert writes == ["tag", "other-tag"]

    await virtual_clock.async_advance(hass, timedelta(seconds=SAVE_INTERVAL))
    assert writes == ["tag", "other-tag"]


async def test_an_index_that_jumped_is_saved_at_once_with_everything_that_waits(  # noqa: PLR0917
    hass: HomeAssistant,
    saver: DeviceEntrySaver,
    virtual_clock: VirtualClock,
    tag: _Tag,
    other_tag: _Tag,
    writes: list[str],
) -> None:
    tag.heard(INDEX + 1)
    saver.async_request("tag", tag.accessory)
    assert writes == []

    # Found again far above what the saved alignment leads to.
    other_tag.heard(INDEX + 500)
    saver.async_request("other-tag", other_tag.accessory)
    assert writes == ["tag", "other-tag"]
    assert other_tag.saved_index == INDEX + 500
    assert saver.waiting == frozenset()

    # The timer of the first request went with the save.
    await virtual_clock.async_advance(hass, timedelta(seconds=SAVE_INTERVAL))
    assert writes == ["tag", "other-tag"]


async def test_jumps_keep_an_hour_between_their_saves(
    hass: HomeAssistant,
    saver: DeviceEntrySaver,
    virtual_clock: VirtualClock,
    tag: _Tag,
    writes: list[str],
) -> None:
    """Nothing received over the air decides how often the file is rewritten."""
    tag.heard(INDEX + 500)
    saver.async_request("tag", tag.accessory)
    assert writes == ["tag"]

    await virtual_clock.async_advance(hass, timedelta(minutes=10))
    tag.heard(INDEX + 1000)
    saver.async_request("tag", tag.accessory)
    tag.heard(INDEX + 1500)
    saver.async_request("tag", tag.accessory)
    assert writes == ["tag"]

    await virtual_clock.async_advance(hass, timedelta(seconds=MIN_SAVE_SPACING - 660))
    assert writes == ["tag"]
    await virtual_clock.async_advance(hass, timedelta(seconds=60))
    assert writes == ["tag", "tag"]
    assert tag.saved_index == INDEX + 1500

    # Long after the last save, the next jump is saved at once again.
    await virtual_clock.async_advance(hass, timedelta(seconds=MIN_SAVE_SPACING))
    tag.heard(INDEX + 2000)
    saver.async_request("tag", tag.accessory)
    assert writes == ["tag", "tag", "tag"]


async def test_a_jump_brings_the_save_of_what_waits_forward(  # noqa: PLR0917
    hass: HomeAssistant,
    saver: DeviceEntrySaver,
    virtual_clock: VirtualClock,
    tag: _Tag,
    other_tag: _Tag,
    writes: list[str],
) -> None:
    tag.heard(INDEX + 500)
    saver.async_request("tag", tag.accessory)
    other_tag.heard(INDEX + 1)
    saver.async_request("other-tag", other_tag.accessory)
    assert writes == ["tag"]
    assert saver.waiting == {"other-tag"}

    # Twenty minutes after the save: the jump waits for the rest of the hour, not for the
    # six hours the other entry would have waited.
    await virtual_clock.async_advance(hass, timedelta(minutes=20))
    tag.heard(INDEX + 1000)
    saver.async_request("tag", tag.accessory)
    await virtual_clock.async_advance(hass, timedelta(minutes=39))
    assert writes == ["tag"]
    await virtual_clock.async_advance(hass, timedelta(minutes=1))
    assert writes == ["tag", "other-tag", "tag"]


async def test_a_device_that_matches_its_entry_is_never_written(  # noqa: PLR0917
    hass: HomeAssistant,
    saver: DeviceEntrySaver,
    virtual_clock: VirtualClock,
    tag: _Tag,
    keypair_factory: KeyPairFactory,
    writes: list[str],
) -> None:
    """What every refresh of the coordinator asks for, for every device."""
    key = keypair_factory()
    _ = make_config_entry(hass, {"type": "device_static", "data": key.to_json()}, entry_id="key")

    for _attempt in range(3):
        saver.async_request("tag", tag.accessory)
        saver.async_request("key", key)

    assert saver.waiting == frozenset()
    await virtual_clock.async_advance(hass, timedelta(seconds=SAVE_INTERVAL))
    assert writes == []


async def test_unloading_saves_the_entry_and_does_not_count_as_a_timed_save(  # noqa: PLR0917
    hass: HomeAssistant,
    saver: DeviceEntrySaver,
    virtual_clock: VirtualClock,
    tag: _Tag,
    other_tag: _Tag,
    writes: list[str],
) -> None:
    tag.heard(INDEX + 1)
    saver.async_request("tag", tag.accessory)
    other_tag.heard(INDEX + 1)
    saver.async_request("other-tag", other_tag.accessory)

    saver.async_save_entry("tag")
    assert writes == ["tag"]
    assert tag.saved_index == INDEX + 1
    assert saver.waiting == {"other-tag"}
    # An entry nothing waits for: nothing happens.
    saver.async_save_entry("tag")
    assert writes == ["tag"]

    # A reload is no reason to hold back a jump that follows it.
    other_tag.heard(INDEX + 500)
    saver.async_request("other-tag", other_tag.accessory)
    assert writes == ["tag", "other-tag"]

    await virtual_clock.async_advance(hass, timedelta(seconds=SAVE_INTERVAL))
    assert writes == ["tag", "other-tag"]


async def test_unloading_the_last_entry_that_waits_clears_the_timer(
    hass: HomeAssistant,
    saver: DeviceEntrySaver,
    virtual_clock: VirtualClock,
    tag: _Tag,
    writes: list[str],
) -> None:
    tag.heard(INDEX + 1)
    saver.async_request("tag", tag.accessory)
    saver.async_save_entry("tag")
    assert writes == ["tag"]

    # A new change starts a new interval instead of using what was left of the old one.
    await virtual_clock.async_advance(hass, timedelta(seconds=SAVE_INTERVAL - 60))
    tag.heard(INDEX + 2)
    saver.async_request("tag", tag.accessory)
    await virtual_clock.async_advance(hass, timedelta(seconds=120))
    assert writes == ["tag"]
    await virtual_clock.async_advance(hass, timedelta(seconds=SAVE_INTERVAL - 120))
    assert writes == ["tag", "tag"]


async def test_stopping_home_assistant_saves_everything_that_waits(
    hass: HomeAssistant,
    virtual_clock: VirtualClock,
    tag: _Tag,
    other_tag: _Tag,
    writes: list[str],
) -> None:
    """The storage hooks the saver up; Home Assistant's final write follows the stop."""
    storage = RuntimeStorage.attach(hass)
    tag.heard(INDEX + 1)
    storage.entry_saver.async_request("tag", tag.accessory)
    other_tag.heard(INDEX + 2)
    storage.entry_saver.async_request("other-tag", other_tag.accessory)
    assert writes == []

    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()

    assert writes == ["tag", "other-tag"]
    assert (tag.saved_index, other_tag.saved_index) == (INDEX + 1, INDEX + 2)
    assert storage.entry_saver.waiting == frozenset()


async def test_an_entry_that_is_gone_is_reported_and_skipped(  # noqa: PLR0917
    hass: HomeAssistant,
    saver: DeviceEntrySaver,
    virtual_clock: VirtualClock,
    tag: _Tag,
    writes: list[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    tag.heard(INDEX + 1)
    saver.async_request("tag", tag.accessory)
    del hass.config_entries._entries["tag"]

    # Asked for by an entity whose entry is gone: an error, and nothing waits for it.
    with caplog.at_level(logging.ERROR, logger="custom_components.findmy.entry_saver"):
        saver.async_request("no-such-entry", tag.accessory)
    assert "no-such-entry" in caplog.text
    assert saver.waiting == {"tag"}

    # Gone while it waited: the save goes on without it.
    await virtual_clock.async_advance(hass, timedelta(seconds=SAVE_INTERVAL))
    assert writes == []
    assert saver.waiting == frozenset()


async def test_every_save_says_in_the_debug_log_why_it_happened(
    hass: HomeAssistant,
    saver: DeviceEntrySaver,
    virtual_clock: VirtualClock,
    tag: _Tag,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="custom_components.findmy.entry_saver")

    tag.heard(INDEX + 500)
    saver.async_request("tag", tag.accessory)
    assert "Saved 1 of 1 device entries that waited (a change the saved data" in caplog.text

    caplog.clear()
    tag.heard(INDEX + 1000)
    saver.async_request("tag", tag.accessory)
    assert "Entry tag changed in a way its saved data does not predict; saved in 3600 s" in (
        caplog.text
    )

    caplog.clear()
    await virtual_clock.async_advance(hass, timedelta(seconds=MIN_SAVE_SPACING))
    assert "Saved 1 of 1 device entries that waited (changes waited long enough)" in caplog.text
    # Neither a key nor an identifier of the accessory.
    assert tag.accessory.to_json()["master_key"] not in caplog.text
