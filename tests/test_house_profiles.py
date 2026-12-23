"""House profiles: named sets of week plans for the whole house, for good or for a period."""

from __future__ import annotations

from datetime import timedelta

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util
import pytest

from custom_components.shuttermanager.const import DOMAIN
from custom_components.shuttermanager.manager import ShutterManager

from .test_init import LEFT, RIGHT, tick
from .test_plan import ALL_DAYS, DAY_PLAN, make, until

SELECT = "select.shuttermanager_profile"
LATE_PLAN = {d: [{"from": "10:00", "to": "22:00", "position": 100}] for d in ALL_DAYS}


def at(text: str):
    return dt_util.parse_datetime(f"{text}-08:00")


async def two_profiles(hass: HomeAssistant, freezer: FrozenDateTimeFactory):
    """It is Tuesday 2026-11-17, 11:00. "Early" applies, "Late" exists."""
    manager, covers = await make(hass, freezer)
    day = manager.save_profile({"name": "Day", "week": DAY_PLAN})
    late = manager.save_profile({"name": "Sleep in", "week": LATE_PLAN})
    first = manager.active_house
    manager.save_house_profile({"name": "Early", "rooms": {"r1": day}}, first)
    second = manager.save_house_profile({"name": "Late", "rooms": {"r1": late}})
    await hass.async_block_till_done()
    return manager, covers, first, second


def next_hour(manager: ShutterManager) -> int:
    return manager.runtime["r1"].next_edge[0].hour


async def test_old_assignments_become_the_first_profile(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, hass_storage
) -> None:
    manager, _ = await make(hass, freezer)
    entry = manager.entry
    pid = manager.save_profile({"name": "Day", "week": DAY_PLAN})
    assert await hass.config_entries.async_unload(entry.entry_id)
    # what 0.3.x stored
    old = {"profiles": manager.profiles, "assignments": {"r1": pid, "gone": pid}}
    hass_storage[f"{DOMAIN}.{entry.entry_id}"] = {"version": 1, "key": f"{DOMAIN}.{entry.entry_id}", "data": old}
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    manager = entry.runtime_data
    assert manager.assignments == {"r1": pid}
    assert len(manager.house_profiles) == 1
    assert next_hour(manager) == 20
    # the first profile has no fixed name either
    manager.save_house_profile({**manager.house_profiles[manager.house_base], "name": "Schulzeit"}, manager.house_base)
    await hass.async_block_till_done()
    assert hass.states.get(SELECT).state == "Schulzeit"
    assert manager.assignments == {"r1": pid}


async def test_switching_changes_the_plan_of_every_room(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    manager, covers, _first, second = await two_profiles(hass, freezer)
    assert hass.states.get(SELECT).attributes["options"] == ["Early", "Late"]
    assert next_hour(manager) == 20
    await hass.services.async_call("select", "select_option", {"entity_id": SELECT, "option": "Late"}, blocking=True)
    assert manager.active_house == second
    assert next_hour(manager) == 22
    await until(hass, freezer, "20:00")
    assert covers.calls == []
    await until(hass, freezer, "22:00")
    assert sorted(covers.summary()) == [("set_cover_position", LEFT, 0), ("set_cover_position", RIGHT, 0)]


async def test_room_choice_only_changes_the_active_profile(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    manager, _, first, second = await two_profiles(hass, freezer)
    manager.set_assignment("r1", "manual")
    assert manager.house_profiles[first]["rooms"]["r1"] == "manual"
    assert manager.house_profiles[second]["rooms"]["r1"] == "sleep_in"
    manager.delete_profile("sleep_in")
    assert manager.house_profiles[second]["rooms"]["r1"] == "manual"


async def test_period_starts_and_ends_by_itself(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    manager, covers, first, second = await two_profiles(hass, freezer)
    manager.add_period(second, at("2026-11-18T00:00:00"), at("2026-11-20T00:00:00"))
    assert manager.active_house == first
    await until(hass, freezer, "20:00")
    assert len(covers.calls) == 2
    await until(hass, freezer, "00:00")
    assert hass.states.get(SELECT).state == "Late"
    assert hass.states.get(SELECT).attributes["usual_profile"] == "Early"
    await until(hass, freezer, "08:00")
    assert len(covers.calls) == 2
    await until(hass, freezer, "10:00")
    assert len(covers.calls) == 4
    await tick(hass, freezer, 2 * 86400)
    assert hass.states.get(SELECT).state == "Early"
    assert manager.periods == []


async def test_period_survives_a_restart(hass: HomeAssistant, freezer: FrozenDateTimeFactory, hass_storage) -> None:
    manager, _, _first, second = await two_profiles(hass, freezer)
    manager.add_period(second, None, at("2026-11-20T00:00:00"))
    entry = manager.entry
    await tick(hass, freezer, 5)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.active_house == second
    assert next_hour(entry.runtime_data) == 22
    # Home Assistant was off when the period ended
    assert await hass.config_entries.async_unload(entry.entry_id)
    freezer.tick(timedelta(days=5))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(SELECT).state == "Early"


async def test_overlaps_and_wrong_ranges_are_refused(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    manager, _, first, second = await two_profiles(hass, freezer)
    planned = manager.add_period(second, at("2026-12-01T00:00:00"), at("2026-12-10T00:00:00"))
    with pytest.raises(ValueError, match="overlaps"):
        manager.add_period(first, None, at("2026-12-02T00:00:00"))
    with pytest.raises(ValueError):
        manager.add_period(second, at("2027-01-02T00:00:00"), at("2027-01-01T00:00:00"))
    with pytest.raises(ValueError):
        manager.add_period(second, None, at("2026-11-01T00:00:00"))
    # right after another one is fine
    manager.add_period(first, at("2026-12-10T00:00:00"), at("2026-12-11T00:00:00"))
    # a period that starts now replaces the running one
    manager.add_period(second, None, at("2026-11-20T00:00:00"))
    manager.add_period(second, None, at("2026-11-25T00:00:00"))
    assert len(manager.periods) == 3
    # switching for good ends the running period only
    manager.set_house_profile(first)
    assert manager.active_house == first
    assert planned in [p.id for p in manager.periods]
    manager.remove_period(planned)
    assert len(manager.periods) == 1


async def test_deleting_profiles(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    manager, _, first, second = await two_profiles(hass, freezer)
    with pytest.raises(ValueError, match="in use"):
        manager.delete_house_profile(first)
    with pytest.raises(ValueError, match="already used"):
        manager.save_house_profile({"name": "early"})
    manager.add_period(second, None, at("2026-11-20T00:00:00"))
    manager.delete_house_profile(second)
    assert manager.active_house == first
    assert manager.periods == []


async def test_action(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    manager, _, first, second = await two_profiles(hass, freezer)
    data = {"profile": "late", "until": "2026-11-20 00:00:00"}
    await hass.services.async_call(DOMAIN, "set_profile", data, blocking=True)
    assert manager.active_house == second and manager.house_base == first
    await hass.services.async_call(DOMAIN, "set_profile", {"profile": "Late"}, blocking=True)
    assert manager.house_base == second and manager.periods == []
    for bad in ({"profile": "nope"}, {"profile": "Late", "from": "2026-12-01 00:00:00"}):
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(DOMAIN, "set_profile", bad, blocking=True)
