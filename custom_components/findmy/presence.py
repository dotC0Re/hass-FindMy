"""Presence and signal strength of rolling-key accessories heard over local Bluetooth.

The entities are added by the binary_sensor and sensor platforms.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from functools import cached_property
from typing import TYPE_CHECKING, cast, override

from homeassistant.components import bluetooth
from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import SIGNAL_STRENGTH_DECIBELS_MILLIWATT, STATE_ON, EntityCategory
from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from ._entity import build_device_info, device_unique_id
from .const import (
    CONF_AWAY_TIMEOUT,
    CONF_SOURCES,
    DEFAULT_AWAY_TIMEOUT_MINUTES,
    signal_local_observation,
    signal_local_rssi,
)
from .local_bluetooth import newest_from_sources
from .storage import RuntimeStorage

if TYPE_CHECKING:
    from homeassistant.helpers.device_registry import DeviceInfo

    from findmy import FindMyAccessory

    from .local_bluetooth import LocalObservation

# How often the Bluetooth history is checked for newer advertisements.
_REFRESH_INTERVAL = timedelta(seconds=30)
# Attribute-only updates are rate-limited so that recorder is not written every refresh.
_ATTRIBUTE_UPDATE_DELAY = timedelta(minutes=5)
# The signal strength sensor follows changes of at least this many dB right away and smaller
# ones with the attribute updates, so that the recorder is not written every refresh.
_RSSI_UPDATE_THRESHOLD = 3
_MAX_RECORDED_GAP = timedelta(hours=2)


class FindMyPresenceBinarySensor(BinarySensorEntity, RestoreEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """On while the accessory is heard by Home Assistant Bluetooth, with an away timeout.

    Only local Bluetooth is used, unlike the device tracker, which follows location reports.

    Home Assistant only runs advertisement callbacks when the payload changes, which for an
    accessory happens once per key rotation (15 minutes). The callback therefore only tells
    the current rolling address; how recently that address was heard is read from the
    Bluetooth history, which is updated for every advertisement.
    """

    _attr_has_entity_name: bool = True
    _attr_name: str | None = "Bluetooth presence"
    _attr_device_class: BinarySensorDeviceClass | None = BinarySensorDeviceClass.PRESENCE  # pyright: ignore[reportIncompatibleVariableOverride]
    _attr_should_poll: bool = False
    _unrecorded_attributes: frozenset[str] = frozenset(
        {"last_seen", "rssi", "source", "mac_address", "local_state", "max_gap"},
    )

    def __init__(self, device: FindMyAccessory, entry_id: str) -> None:
        self._device: FindMyAccessory = device
        self._entry_id: str = entry_id

        self._identifier: str = device_unique_id(device)

        self._is_on: bool = False
        self._extra_state_attributes: dict[str, object] = {}

        self._mac_address: str | None = None
        # Time of the tracker observation that provided the current rolling address.
        self._observed_at: datetime | None = None
        self._last_seen: datetime | None = None
        self._rssi: int | None = None
        self._source: str | None = None
        self._local_state: str | None = None
        self._battery: str | None = None
        # Longest silence between two advertisements heard since startup, in seconds.
        self._max_gap: float = 0.0
        # False until an advertisement is heard in this run; the restored last_seen is a guess.
        self._gap_tracking: bool = False
        self._last_write: datetime | None = None

    @cached_property
    @override
    def unique_id(self) -> str:
        return f"{self._identifier}_present"

    @cached_property
    @override
    def device_info(self) -> DeviceInfo:
        return build_device_info(self._device)

    @property
    @override
    def is_on(self) -> bool:  # pyright: ignore[reportIncompatibleVariableOverride]
        return self._is_on

    @property
    @override
    def extra_state_attributes(self) -> dict[str, object]:  # pyright: ignore[reportIncompatibleVariableOverride]
        return self._extra_state_attributes

    @property
    def _away_timeout(self) -> timedelta:
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        minutes = DEFAULT_AWAY_TIMEOUT_MINUTES
        if entry is not None:
            configured: object = entry.options.get(CONF_AWAY_TIMEOUT)
            if isinstance(configured, int | float):
                minutes = int(configured)
        return timedelta(minutes=minutes)

    @property
    def _sources(self) -> frozenset[str]:
        """The Bluetooth scanners whose advertisements count; empty means all of them."""
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        configured: object = entry.options.get(CONF_SOURCES) if entry is not None else None
        if isinstance(configured, list | tuple):
            return frozenset(
                source for source in cast("list[object]", configured) if isinstance(source, str)
            )
        return frozenset()

    def _counts(self, source: str | None) -> bool:
        """Whether an advertisement heard by this scanner counts for presence."""
        sources = self._sources
        return not sources or source in sources

    @override
    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()

        stored = RuntimeStorage.get(self.hass).local_observations.get(self._identifier)
        if stored is not None:
            # Heard in this run already: the entry was reloaded. What was heard is known, so
            # the guess from the restored state is not needed. It would even hide what is
            # known: its "seen now" is newer than the match, whose signal strength and source
            # were then dropped until a newer advertisement came in.
            _ = self._take_observation(*stored)
            self._read_history()
            self._update_state(force_write=True)
        else:
            await self._async_restore()

        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                signal_local_observation(self._identifier),
                self._handle_observation,
            ),
        )
        self.async_on_remove(
            async_track_time_interval(self.hass, self._async_refresh, _REFRESH_INTERVAL),
        )

    async def _async_restore(self) -> None:
        """Start from the state before the restart, when nothing was heard in this run yet."""
        now = datetime.now(tz=UTC)
        last_state = await self.async_get_last_state()
        if last_state is not None and last_state.state == STATE_ON:
            # Assume the accessory is still here until the away timeout passes without it.
            self._is_on = True
            self._last_seen = now
        elif last_state is not None:
            last_seen: object = last_state.attributes.get("last_seen")
            if isinstance(last_seen, str):
                self._last_seen = dt_util.parse_datetime(last_seen)

    @callback
    def _handle_observation(self, observation: LocalObservation, source: str | None) -> None:
        """Take over a new rolling address matched by the device tracker."""
        if self._take_observation(observation, source):
            self._update_state(force_write=True)

    def _take_observation(self, observation: LocalObservation, source: str | None) -> bool:
        """Remember a match unless it is older than the current one; returns whether it was."""
        if self._observed_at is not None and observation.detected_at < self._observed_at:
            return False
        self._observed_at = observation.detected_at
        self._mac_address = observation.mac_address
        self._local_state = observation.state
        if observation.battery_level is not None:
            # DULT advertisements carry no battery level; keep the last Offline Finding one.
            self._battery = observation.battery_level
        # The address, the state and the battery are known whoever heard them; only a sighting
        # by a chosen scanner shows that the accessory is here.
        if self._counts(source):
            self._mark_seen(observation.detected_at, observation.rssi, source)
        return True

    @callback
    def _async_refresh(self, _now: datetime | None = None) -> None:
        self._read_history()
        self._update_state(force_write=False)

    def _read_history(self) -> None:
        """Take over when the current address was last heard, from the Bluetooth history."""
        if self._mac_address is None:
            return
        sources = self._sources
        if sources:
            # The history of the best scanner may be one that is not chosen; ask each scanner.
            newest = newest_from_sources(
                bluetooth.async_scanner_devices_by_address(
                    self.hass,
                    self._mac_address,
                    connectable=False,
                ),
                sources,
            )
            if newest is not None:
                heard, rssi, source = newest
                age = max(0.0, bluetooth.MONOTONIC_TIME() - heard)
                self._mark_seen(datetime.now(tz=UTC) - timedelta(seconds=age), rssi, source)
            return
        service_info = bluetooth.async_last_service_info(
            self.hass,
            self._mac_address,
            connectable=False,
        )
        if service_info is not None:
            age = max(0.0, bluetooth.MONOTONIC_TIME() - service_info.time)
            heard_at = datetime.now(tz=UTC) - timedelta(seconds=age)
            self._mark_seen(heard_at, service_info.rssi, service_info.source)

    @callback
    def _mark_seen(self, heard_at: datetime, rssi: int | None, source: str | None) -> None:
        if self._last_seen is not None:
            if heard_at <= self._last_seen:
                return
            gap = heard_at - self._last_seen
            # Gaps are recorded regardless of the away timeout so they can be used to tune it;
            # silences longer than _MAX_RECORDED_GAP are treated as the accessory having left.
            if self._gap_tracking and gap <= _MAX_RECORDED_GAP:
                self._max_gap = max(self._max_gap, gap.total_seconds())
        self._gap_tracking = True
        self._last_seen = heard_at
        self._rssi = rssi
        self._source = source

    @callback
    def _update_state(self, *, force_write: bool) -> None:
        now = datetime.now(tz=UTC)
        is_on = self._last_seen is not None and now - self._last_seen <= self._away_timeout

        state_changed = is_on != self._is_on
        self._is_on = is_on

        # An accessory that is away has no signal strength.
        storage = RuntimeStorage.get(self.hass)
        rssi = self._rssi if is_on else None
        changed = storage.local_rssi.get(self._identifier) != rssi
        storage.local_rssi[self._identifier] = rssi
        # Also while the value stays the same: the signal strength sensor holds a small change
        # back until its own update delay has passed. Told only about changes, it never heard
        # of the value again once the signal settled, and kept showing the one before.
        if changed or rssi is not None:
            async_dispatcher_send(self.hass, signal_local_rssi(self._identifier))

        attributes_due = (
            self._last_write is None or now - self._last_write >= _ATTRIBUTE_UPDATE_DELAY
        )
        if state_changed or force_write or attributes_due:
            self._last_write = now
            self._extra_state_attributes = self._state_attributes()
            self.async_write_ha_state()

    def _state_attributes(self) -> dict[str, object]:
        return {
            "last_seen": self._last_seen,
            "rssi": self._rssi,
            "source": self._source,
            "mac_address": self._mac_address,
            "local_state": self._local_state,
            "battery": self._battery,
            "max_gap": round(self._max_gap),
            "away_timeout": int(self._away_timeout.total_seconds() // 60),
            "sources": sorted(self._sources),
        }


class FindMySignalStrengthSensor(SensorEntity):
    """Signal strength of the accessory's last local advertisement, fed by the presence sensor."""

    _attr_has_entity_name: bool = True
    _attr_name: str | None = "Signal strength"
    _attr_device_class: SensorDeviceClass | None = SensorDeviceClass.SIGNAL_STRENGTH
    _attr_native_unit_of_measurement: str | None = SIGNAL_STRENGTH_DECIBELS_MILLIWATT
    _attr_state_class: SensorStateClass | None = SensorStateClass.MEASUREMENT
    _attr_entity_category: EntityCategory | None = EntityCategory.DIAGNOSTIC
    _attr_should_poll: bool = False

    def __init__(self, device: FindMyAccessory) -> None:
        self._identifier: str = device_unique_id(device)
        self._device: FindMyAccessory = device
        self._rssi: int | None = None
        self._last_write: datetime | None = None

    @cached_property
    @override
    def unique_id(self) -> str:
        return f"{self._identifier}_signal_strength"

    @cached_property
    @override
    def device_info(self) -> DeviceInfo:
        return build_device_info(self._device)

    @property
    @override
    def native_value(self) -> int | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        return self._rssi

    @override
    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._rssi = RuntimeStorage.get(self.hass).local_rssi.get(self._identifier)
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                signal_local_rssi(self._identifier),
                self._handle_rssi,
            ),
        )

    @callback
    def _handle_rssi(self) -> None:
        rssi = RuntimeStorage.get(self.hass).local_rssi.get(self._identifier)
        previous = self._rssi
        now = datetime.now(tz=UTC)
        due = self._last_write is None or now - self._last_write >= _ATTRIBUTE_UPDATE_DELAY
        changed = rssi is None or previous is None or abs(rssi - previous) >= _RSSI_UPDATE_THRESHOLD
        if rssi == previous or not (changed or due):
            return
        self._rssi = rssi
        self._last_write = now
        self.async_write_ha_state()
