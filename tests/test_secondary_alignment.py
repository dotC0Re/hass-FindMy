# pyright: basic, reportArgumentType=false
"""Alignment of an accessory by reports under its secondary keys.

A secondary key is shared by two days of primary indices, so a report under one only shows a
range. FindMy.py 0.10.2 aligns to the highest index of it that was searched, which puts the
alignment up to two days ahead, for good (FindMy.py #273, #275). The search runs through the
pinned library here, with a fake account; nothing talks to Apple.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from typing import override

import pytest
from findmy import KeyPair, KeyPairType
from findmy.reports.reports import LocationReport, LocationReportsFetcher

from custom_components.findmy.key_cache import CachedFindMyAccessory, SearchWindow

STEP = timedelta(minutes=15)
DAY = 96
# LocationReport counts seconds from 2001-01-01.
APPLE_EPOCH = 60 * 60 * 24 * 11323


class FakeReport(LocationReport):
    """A report of a key at a time, without a location to decrypt."""

    def __init__(self, key: KeyPair, seen_at: datetime) -> None:
        payload = (int(seen_at.timestamp()) - APPLE_EPOCH).to_bytes(4, "big")
        super().__init__(payload, key.hashed_adv_key_bytes)

    @override
    def decrypt(self, key: KeyPair) -> None:
        self._decrypted_data = (key, bytes(10))


class FakeAccount:
    """Answers with the reports of the keys it is asked for."""

    def __init__(self, *reports: FakeReport) -> None:
        self.reports = reports
        self.asked: list[tuple[list[str], list[str]]] = []

    async def fetch_raw_reports(self, devices: list[tuple[list[str], list[str]]]) -> list[object]:
        self.asked += devices
        wanted = {key for primary, secondary in devices for key in (*primary, *secondary)}
        return [report for report in self.reports if report.hashed_adv_key_b64 in wanted]


def make_accessory(index: int, at: datetime) -> CachedFindMyAccessory:
    return CachedFindMyAccessory(
        master_key=os.urandom(28),
        skn=os.urandom(32),
        sks=os.urandom(32),
        paired_at=at - index * STEP,
        name="Test tag",
        alignment_date=at,
        alignment_index=index,
    )


def whole_seconds() -> datetime:
    return datetime.now(tz=UTC).replace(microsecond=0)


async def fetch(accessory: CachedFindMyAccessory, now: datetime, *reports: FakeReport) -> None:
    """One location fetch, and its alignment applied as the coordinator does."""
    window = accessory.search_window(now)
    found = await LocationReportsFetcher(FakeAccount(*reports)).fetch_location_history(window)
    assert set(found) == set(reports)
    if window.found_alignment is not None:
        accessory.update_alignment(*window.found_alignment)


@pytest.mark.parametrize("shift", [1, 2])
@pytest.mark.parametrize("start_in_day", [0, 1, 20, 95])
async def test_secondary_reports_never_push_the_alignment_ahead(
    shift: int, start_in_day: int
) -> None:
    """Fetch after fetch finds the same secondary key, each with a late report."""
    start = whole_seconds()
    first = 20 * DAY + start_in_day
    accessory = make_accessory(first, start)

    for step in range(1, 21):
        now = start + step * STEP
        used = first + step
        # Two hours late, which is eight indices.
        secondary = accessory._secondary_gen[(used - 8) // DAY + shift]
        await fetch(accessory, now, FakeReport(secondary, now - 8 * STEP))
        assert accessory.alignment[1] <= used
        assert used <= accessory.get_max_index(now)


@pytest.mark.parametrize("shift", [1, 2])
async def test_secondary_report_brings_a_stale_alignment_close(shift: int) -> None:
    now = whole_seconds()
    used = 40 * DAY + 20
    accessory = make_accessory(used - 6 * DAY, now - timedelta(days=6))
    secondary = accessory._secondary_gen[used // DAY + shift]

    await fetch(accessory, now, FakeReport(secondary, now - timedelta(hours=2)))

    assert used - 2 * DAY <= accessory.alignment[1] <= used
    assert used <= accessory.get_max_index(now) <= used + 2 * DAY


async def test_slowly_rotating_tag_is_not_lost() -> None:
    """The case reported in FindMy.py #275: a tag that changes its key about three times a day."""
    start = whole_seconds()
    used = 17 * DAY + 90
    accessory = make_accessory(used - 4, start - timedelta(days=1))

    for step in range(1, 8):
        now = start + step * timedelta(hours=12)
        used += 1
        secondary = accessory._secondary_gen[used // DAY + 2]
        await fetch(accessory, now, FakeReport(secondary, now - timedelta(minutes=5)))
        assert accessory.alignment[1] <= used
        assert used <= accessory.get_max_index(now)
        window = accessory.search_window(now)
        assert window.lowest <= used <= window.highest


async def test_primary_report_still_aligns_exactly() -> None:
    now = whole_seconds()
    accessory = make_accessory(20 * DAY, now - timedelta(hours=10))
    used = 20 * DAY + 38
    seen_at = now - timedelta(minutes=20)
    primary = accessory._primary_gen[used]
    secondary = accessory._secondary_gen[used // DAY + 2]

    await fetch(
        accessory,
        now,
        FakeReport(secondary, seen_at - timedelta(hours=1)),
        FakeReport(primary, seen_at),
        FakeReport(secondary, seen_at - timedelta(hours=2)),
    )

    assert accessory.alignment == (seen_at, used)


async def test_the_library_asks_for_every_key_of_the_window_once() -> None:
    now = whole_seconds()
    accessory = make_accessory(40 * DAY + 7, now - timedelta(days=8))
    window = accessory.search_window(now)
    account = FakeAccount()

    assert await LocationReportsFetcher(account).fetch_location_history(window) == []

    indices = range(window.lowest, window.highest + 1)
    expected = {key for index in indices for key in window.index_keys(index)}
    primary = [key for request in account.asked for key in request[0]]
    secondary = [key for request in account.asked for key in request[1]]
    assert sorted(primary) == sorted(
        key.hashed_adv_key_b64 for key in expected if key.key_type == KeyPairType.PRIMARY
    )
    assert sorted(secondary) == sorted(
        key.hashed_adv_key_b64 for key in expected if key.key_type == KeyPairType.SECONDARY
    )
    assert len(account.asked) == 3


def test_range_of_a_sighting_moves_the_alignment_only_as_far_as_it_proves() -> None:
    now = whole_seconds()
    date, index = now - timedelta(days=1), 1000

    def after(seen_at: datetime, lowest: int, highest: int) -> tuple[datetime, int] | None:
        window = SearchWindow(make_accessory(index, date), 0, 0, {}, (date, index))
        window.note_sighting(seen_at, lowest, highest)
        return window.found_alignment

    # Nothing new: the index was within the range all along, and the clock limits it further.
    assert after(now, 900, 1200) is None
    # The upper end of the range is nearer than what the clock allows (1096).
    assert after(now, 900, 1050) == (now - 50 * STEP, 1000)
    # The lower end is higher than the alignment; the clock still limits the index to 1096.
    assert after(now, 1050, 1200) == (date + 50 * STEP, 1050)
    # Older than the alignment, or a range that lies below it.
    assert after(date - STEP, 1050, 1200) is None
    assert after(now, 700, 900) is None
    # Ahead of the clock, so the alignment was off: believe the sighting.
    assert after(now, 1200, 1200) == (now, 1200)
