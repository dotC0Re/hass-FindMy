"""The one place that writes the data of device entries back to their config entries.

Purpose
-------
The config entry of a rolling-key accessory holds its alignment: the moment and the key index
of the latest sighting. The alignment moves all the time, with every key rotation heard over
Bluetooth and with every fetch that brought a report, and every save of one entry makes Home
Assistant rewrite ``.storage/core.config_entries``, the file that holds the entries of all
integrations. Before this module each tracker saved on its own: once an hour while its tag was
heard, and after every refresh of the coordinator (review finding R18).

A saved alignment does not have to be current. The key index advances with the clock, at most
once per 15 minutes, so an older pair of moment and index still says where the index of the
accessory is now: between the saved index and the saved index plus the quarter hours that
have passed. That is the range FindMy.py searches after a fetch and the local matching
generates keys for. What has to reach the entry soon is only an alignment outside that range:
the index of a tag that was found again after its keys were lost, or that jumped ahead.

What it does
------------
Entities report that the device of an entry may differ from the entry
(:meth:`DeviceEntrySaver.async_request`). The saver then writes

* at once, if the entry differs by more than an alignment in the range its saved one leads to
  (with ``_PREDICTION_TOLERANCE`` indices on top). Such saves keep ``MIN_SAVE_SPACING``
  between them; one that comes earlier waits for the rest of that time.
* otherwise ``SAVE_INTERVAL`` after the first change that is waiting,
* when the entry is unloaded (reload, disabling, removal) and when Home Assistant stops, in
  time for its final write.

Every timed save writes all entries that wait, so that Home Assistant, which delays its own
write by a second, rewrites the file once for all of them. The number of rewrites per day no
longer depends on the number of accessories: 24 hours / ``SAVE_INTERVAL`` in normal operation,
and at most 24 hours / ``MIN_SAVE_SPACING`` whatever is advertised nearby.

Limits
------
* After a crash or a power cut, the entry of an accessory can be up to ``SAVE_INTERVAL`` behind.
  The alignment is then computed from the older pair, which the local matching covers with its
  key window (12 hours ahead of the computed index) and a fetch with its search range.
* The key chain checkpoints (key_checkpoints.py) are saved on their own and are not affected.

Troubleshooting
---------------
With debug logging for ``custom_components.findmy.entry_saver`` every save says why it
happened and for how many entries, and every request that brings a save forward says so.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from datetime import datetime, timedelta
from time import monotonic
from typing import TYPE_CHECKING, cast, final

from homeassistant.core import callback
from homeassistant.helpers.event import async_call_later

from findmy import FindMyAccessory, KeyPair

if TYPE_CHECKING:
    from homeassistant.core import CALLBACK_TYPE, HomeAssistant

    from .config_flow import DeviceEntryData
    from .coordinator import FindMyDevice

_LOGGER = logging.getLogger(__name__)

# How long a change that the saved entry predicts may wait, in seconds. Below the 12 hours for
# which the local key window covers an old alignment without extra keys (key_cache.py).
SAVE_INTERVAL = 6 * 60 * 60
# The least time between two timed saves, in seconds. Anyone in radio range can make a tag
# advertise, and nothing received over the air may decide how often the file is rewritten.
MIN_SAVE_SPACING = 60 * 60

# The key index advances at most once per this time (FindMyAccessory.interval).
_KEY_INTERVAL = timedelta(minutes=15)
# How far the index of an alignment may be above the highest one the saved alignment leads to
# before it is saved at once. One hour: a tag does not rotate exactly on the quarter hours of
# the alignment's moment, and the pair is only updated once a minute. The local matching
# generates keys up to 12 hours ahead, so this is far on the safe side.
_PREDICTION_TOLERANCE = 4
_ALIGNMENT_KEYS = frozenset({"alignment_date", "alignment_index"})


def device_entry_data(device: FindMyDevice) -> DeviceEntryData:
    """What the config entry of a device holds for the device as it is now."""
    if isinstance(device, KeyPair):
        return {"type": "device_static", "data": device.to_json()}
    if isinstance(device, FindMyAccessory):
        return {"type": "device_rolling_derived", "data": device.to_json()}
    return {"type": "device_rolling_pre_generated", "data": device.to_json()}


def _alignment(data: Mapping[str, object]) -> tuple[datetime, int] | None:
    """The alignment in the data of an accessory, or None if there is no usable one."""
    date, index = data.get("alignment_date"), data.get("alignment_index")
    if not isinstance(date, str) or not isinstance(index, int) or isinstance(index, bool):
        return None
    try:
        return datetime.fromisoformat(date), index
    except ValueError:
        return None


def can_wait(saved: object, current: Mapping[str, object]) -> bool:
    """Whether the saved data of a device still leads to the device as it is now.

    True only if the two differ in nothing but the alignment, and the current index lies
    between the saved one and the highest one the saved alignment allows for the current
    moment (one more per 15 minutes, plus ``_PREDICTION_TOLERANCE``). An index below that
    maximum is normal, a tag may rotate more slowly than the clock. Anything else (a device
    without alignment, data in an older format, an index that jumped ahead) is a change
    that only the entry can bring back after a restart.
    """
    if not isinstance(saved, Mapping):
        return False
    saved_data = cast("Mapping[str, object]", saved)
    before, now = _alignment(saved_data), _alignment(current)
    if before is None or now is None:
        return False
    if {key: value for key, value in saved_data.items() if key not in _ALIGNMENT_KEYS} != {
        key: value for key, value in current.items() if key not in _ALIGNMENT_KEYS
    }:
        return False
    try:
        highest = before[1] + max((now[0] - before[0]) // _KEY_INTERVAL, 0)
    except TypeError:
        # One moment with a time zone and one without: not written by this integration.
        return False
    return before[1] <= now[1] <= highest + _PREDICTION_TOLERANCE


@final
class DeviceEntrySaver:
    """Collects the devices whose entries are out of date and saves them together.

    Used from the event loop only. See the module docstring for when it saves.
    """

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        # The device to save per config entry id, as the entity that asked knows it.
        self._waiting: dict[str, FindMyDevice] = {}
        self._cancel_timer: CALLBACK_TYPE | None = None
        # Monotonic time the timer is set for; infinite while there is none.
        self._due = math.inf
        # Monotonic time of the latest timed save that changed an entry. Never, rather than
        # 0.0: the monotonic clock counts from the boot of the host, and a tag found in the
        # first hour after a power cut must not wait for the host to have been up an hour.
        self._last_save = -math.inf

    @property
    def waiting(self) -> frozenset[str]:
        """The ids of the entries with a change that is not saved yet."""
        return frozenset(self._waiting)

    @callback
    def async_request(self, entry_id: str, device: FindMyDevice) -> None:
        """Note that the device of an entry may have changed; save now or later.

        Cheap enough for every coordinator update and every alignment a tracker applies: it
        serialises the device and compares it with the entry, and writes nothing by itself
        unless the change cannot wait.
        """
        entry = self._hass.config_entries.async_get_entry(entry_id)
        if entry is None:
            _LOGGER.error("Config entry %s of a device disappeared; not saved", entry_id)
            return
        data = device_entry_data(device)
        if entry.data == data:
            # Nothing to save, and nothing left of an earlier request either.
            _ = self._waiting.pop(entry_id, None)
            return

        self._waiting[entry_id] = device
        now = monotonic()
        if can_wait(entry.data.get("data"), data["data"]):
            due = now + SAVE_INTERVAL
        else:
            due = max(now, self._last_save + MIN_SAVE_SPACING)
            if due > now:
                _LOGGER.debug(
                    "Entry %s changed in a way its saved data does not predict; saved in %.0f s",
                    entry_id,
                    due - now,
                )
        if due <= now:
            self._save_waiting("a change the saved data does not predict")
        elif due < self._due:
            self._set_timer(due, now)

    @callback
    def async_save_entry(self, entry_id: str) -> None:
        """Save the entry of a device that is being unloaded, if a change waits for it.

        Not counted as a timed save: a reload is something the user does, not the radio.
        """
        device = self._waiting.pop(entry_id, None)
        if device is not None:
            _LOGGER.debug("Saving entry %s before it is unloaded", entry_id)
            _ = self._write(entry_id, device)
        if not self._waiting:
            self._clear_timer()

    @callback
    def async_save_all(self) -> None:
        """Save every entry that waits; called when Home Assistant stops."""
        self._save_waiting("Home Assistant stops")

    def _set_timer(self, due: float, now: float) -> None:
        self._clear_timer()
        self._due = due
        self._cancel_timer = async_call_later(self._hass, due - now, self._async_timer_due)

    def _clear_timer(self) -> None:
        if self._cancel_timer is not None:
            self._cancel_timer()
            self._cancel_timer = None
        self._due = math.inf

    @callback
    def _async_timer_due(self, _now: datetime) -> None:
        self._cancel_timer = None
        self._save_waiting("changes waited long enough")

    def _save_waiting(self, reason: str) -> None:
        self._clear_timer()
        waiting, self._waiting = self._waiting, {}
        if not waiting:
            return
        changed = sum(self._write(entry_id, device) for entry_id, device in waiting.items())
        if changed:
            self._last_save = monotonic()
        _LOGGER.debug(
            "Saved %d of %d device entries that waited (%s)", changed, len(waiting), reason
        )

    def _write(self, entry_id: str, device: FindMyDevice) -> bool:
        """Write one entry; True if Home Assistant found it changed and will save it."""
        entry = self._hass.config_entries.async_get_entry(entry_id)
        if entry is None:
            _LOGGER.debug("Config entry %s is gone; its device is not saved", entry_id)
            return False
        return self._hass.config_entries.async_update_entry(entry, data=device_entry_data(device))
