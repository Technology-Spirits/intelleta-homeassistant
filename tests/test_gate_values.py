"""Values for things in the home: what the gate asks Home Assistant to do for
each version 2 action, whether the thing can do it now, and when it counts as
changed.

A version 2 request carries a value: a light's brightness or colour, a fan's
speed, a blind's position, a thermostat's target, a player's volume, or one
step up or down. Whether the thing can take it is judged from its own state
and features at that moment, never from what the device believes.

The home here is a fake with the real adapter's doors: read a state and its
attributes, call a service with its data, watch a thing.
"""

from __future__ import annotations

import asyncio

import pytest
from conftest import load

values = load("values")

# Home Assistant's own feature bits (a test in tests_ha holds them equal to
# Home Assistant's enums).
FAN_SET_SPEED = 1
COVER_SET_POSITION = 4
PLAYER_VOLUME_SET = 4
CLIMATE_TARGET_TEMPERATURE = 1


class FakeHome:
    """States with attributes, services with data, and watchers."""

    def __init__(self, entity: str, state: str, attrs: dict, *, effect=None,
                 raises=None, delay=0.0):
        self.entity = entity
        self.states = {entity: state}
        self.attrs = {entity: dict(attrs)}
        self.calls: list[tuple[str, str, str, dict]] = []
        self.effect = effect
        self.raises = raises
        self.delay = delay
        self._watchers: list = []

    def state(self, entity):
        return self.states.get(entity)

    def attributes(self, entity):
        return self.attrs.get(entity)

    def update(self, state=None, **attrs):
        if state is not None:
            self.states[self.entity] = state
        self.attrs[self.entity].update(attrs)
        for callback in list(self._watchers):
            callback(self.states[self.entity])

    def watch(self, entity, callback):
        self._watchers.append(callback)
        return lambda: self._watchers.remove(callback)

    async def call(self, domain, service, entity, data=None):
        self.calls.append((domain, service, entity, dict(data or {})))
        if self.raises:
            raise self.raises
        if self.effect is None:
            return
        change = self.effect(domain, service, dict(data or {}))
        if change is None:
            return
        if self.delay:
            asyncio.get_running_loop().call_later(self.delay, lambda: self.update(**change))
        else:
            self.update(**change)


def act(home, action, value, limit_s=1.0):
    kind = home.entity.split(".", 1)[0]
    return asyncio.run(values.act_value(home, home.entity, kind, action, value, limit_s))


def fits(home, action, value):
    kind = home.entity.split(".", 1)[0]
    return values.Values(home).fits(home.entity, kind, action, value)


# ── a light ─────────────────────────────────────────────────────────────────

DIMMABLE = {"supported_color_modes": ["brightness"], "brightness": 128}
COLOUR = {"supported_color_modes": ["hs", "color_temp"], "brightness": 255,
          "min_color_temp_kelvin": 2000, "max_color_temp_kelvin": 6500}
ONLY_TEMP = {"supported_color_modes": ["color_temp"], "brightness": 255,
             "min_color_temp_kelvin": 2700, "max_color_temp_kelvin": 6500}
ONLY_SWITCHES = {"supported_color_modes": ["onoff"]}


def _light_effect(domain, service, data):
    if service == "turn_off":
        return {"state": "off", "brightness": None}
    if "brightness_pct" in data:
        return {"state": "on", "brightness": round(data["brightness_pct"] * 255 / 100)}
    return {"state": "on"}


def test_a_light_level_sets_its_brightness_percent():
    home = FakeHome("light.lamp", "on", DIMMABLE, effect=_light_effect)
    assert act(home, "level", 40)[0] == "changed"
    assert home.calls == [("light", "turn_on", "light.lamp", {"brightness_pct": 40})]


def test_a_light_level_is_changed_when_home_assistant_reports_within_3():
    def near(domain, service, data):
        return {"state": "on", "brightness": round(43 * 255 / 100)}

    home = FakeHome("light.lamp", "on", DIMMABLE, effect=near)
    assert act(home, "level", 40)[0] == "changed"


def test_a_light_level_further_than_3_away_is_not_changed():
    def far(domain, service, data):
        return {"state": "on", "brightness": round(50 * 255 / 100)}

    home = FakeHome("light.lamp", "on", DIMMABLE, effect=far)
    assert act(home, "level", 40, limit_s=0.05)[0] == "not_changed"


def test_a_light_level_0_turns_it_off():
    home = FakeHome("light.lamp", "on", DIMMABLE, effect=_light_effect)
    assert act(home, "level", 0)[0] == "changed"
    assert home.calls == [("light", "turn_off", "light.lamp", {})]


def test_a_light_already_at_the_asked_level_is_changed_at_once():
    home = FakeHome("light.lamp", "on", {**DIMMABLE, "brightness": 102}, effect=_light_effect)
    assert act(home, "level", 40)[0] == "changed"
    assert home.calls == []


def test_a_light_that_is_off_and_asked_for_a_level_comes_on_at_it():
    home = FakeHome("light.lamp", "off", {**DIMMABLE, "brightness": None}, effect=_light_effect)
    assert act(home, "level", 60)[0] == "changed"
    assert home.calls == [("light", "turn_on", "light.lamp", {"brightness_pct": 60})]


def test_a_light_up_is_20_more():
    home = FakeHome("light.lamp", "on", {**DIMMABLE, "brightness": 102}, effect=_light_effect)
    assert act(home, "up", 0)[0] == "changed"
    assert home.calls == [("light", "turn_on", "light.lamp", {"brightness_pct": 60})]


def test_a_light_up_from_90_stops_at_100():
    home = FakeHome("light.lamp", "on", {**DIMMABLE, "brightness": 230}, effect=_light_effect)
    assert act(home, "up", 0)[0] == "changed"
    assert home.calls[0][3] == {"brightness_pct": 100}


def test_a_light_down_never_goes_to_off():
    home = FakeHome("light.lamp", "on", {**DIMMABLE, "brightness": 38}, effect=_light_effect)  # 15 %
    assert act(home, "down", 0)[0] == "changed"
    assert home.calls == [("light", "turn_on", "light.lamp", {"brightness_pct": 1})]


def test_a_light_already_at_the_top_is_at_top_with_nothing_called():
    home = FakeHome("light.lamp", "on", {**DIMMABLE, "brightness": 255}, effect=_light_effect)
    assert act(home, "up", 0)[0] == "at_top"
    assert home.calls == []


def test_a_light_already_at_the_dimmest_is_at_bottom_with_nothing_called():
    home = FakeHome("light.lamp", "on", {**DIMMABLE, "brightness": 3}, effect=_light_effect)  # 1 %
    assert act(home, "down", 0)[0] == "at_bottom"
    assert home.calls == []


def test_a_light_that_is_off_and_asked_down_is_at_bottom():
    home = FakeHome("light.lamp", "off", {**DIMMABLE, "brightness": None}, effect=_light_effect)
    assert act(home, "down", 0)[0] == "at_bottom"
    assert home.calls == []


def test_a_light_that_is_off_and_asked_up_comes_on_at_20():
    home = FakeHome("light.lamp", "off", {**DIMMABLE, "brightness": None}, effect=_light_effect)
    assert act(home, "up", 0)[0] == "changed"
    assert home.calls[0][3] == {"brightness_pct": 20}


def test_a_step_that_did_not_move_the_asked_way_is_not_changed():
    home = FakeHome("light.lamp", "on", {**DIMMABLE, "brightness": 102}, effect=lambda *a: None)
    assert act(home, "up", 0, limit_s=0.05)[0] == "not_changed"


@pytest.mark.parametrize(
    ("number", "data"),
    [
        (1, {"hs_color": [0, 100]}),
        (2, {"hs_color": [30, 100]}),
        (3, {"hs_color": [60, 100]}),
        (4, {"hs_color": [120, 100]}),
        (5, {"hs_color": [180, 100]}),
        (6, {"hs_color": [240, 100]}),
        (7, {"hs_color": [280, 100]}),
        (8, {"hs_color": [330, 60]}),
        (9, {"color_temp_kelvin": 4000}),
        (10, {"color_temp_kelvin": 2700}),
        (11, {"color_temp_kelvin": 5000}),
        (12, {"color_temp_kelvin": 6500}),
    ],
)
def test_each_colour_of_the_table(number, data):
    home = FakeHome("light.lamp", "off", COLOUR, effect=_light_effect)
    assert act(home, "color", number)[0] == "changed"
    assert home.calls == [("light", "turn_on", "light.lamp", data)]


def test_a_white_is_kept_inside_the_lights_own_range():
    home = FakeHome("light.lamp", "on", {**COLOUR, "max_color_temp_kelvin": 5000}, effect=_light_effect)
    assert act(home, "color", 12)[0] == "changed"
    assert home.calls[0][3] == {"color_temp_kelvin": 5000}


def test_a_colour_is_changed_once_home_assistant_accepted_it_and_the_light_is_on():
    home = FakeHome("light.lamp", "off", COLOUR, effect=lambda *a: None)
    assert act(home, "color", 1, limit_s=0.05)[0] == "not_changed", "accepted, but never came on"


def test_a_colour_home_assistant_refused_is_not_changed():
    home = FakeHome("light.lamp", "on", COLOUR, raises=RuntimeError("bad colour"))
    outcome, detail = act(home, "color", 1)
    assert outcome == "not_changed"
    assert "refused" in detail


@pytest.mark.parametrize(
    ("attrs", "action", "value", "expected"),
    [
        (DIMMABLE, "level", 40, True),
        (DIMMABLE, "up", 0, True),
        (DIMMABLE, "color", 1, False),
        (DIMMABLE, "color", 9, False),
        (ONLY_SWITCHES, "level", 40, False),
        (ONLY_SWITCHES, "level", 0, False),
        (ONLY_SWITCHES, "up", 0, False),
        (ONLY_SWITCHES, "down", 0, False),
        (ONLY_SWITCHES, "color", 1, False),
        ({}, "level", 40, False),
        (COLOUR, "color", 1, True),
        (COLOUR, "color", 12, True),
        (ONLY_TEMP, "color", 1, False),
        (ONLY_TEMP, "color", 10, True),
        (COLOUR, "temp", 215, False),
    ],
)
def test_what_a_light_can_take_is_judged_from_its_own_features(attrs, action, value, expected):
    assert fits(FakeHome("light.lamp", "on", attrs), action, value) is expected


# ── a fan ───────────────────────────────────────────────────────────────────

FAN = {"supported_features": FAN_SET_SPEED, "percentage": 50, "percentage_step": 25}
FAN_3 = {"supported_features": FAN_SET_SPEED, "percentage": 67, "percentage_step": 100 / 3}


def _fan_effect(domain, service, data):
    if service == "turn_off":
        return {"state": "off", "percentage": 0}
    return {"state": "on", "percentage": data["percentage"]}


def test_a_fan_level_sets_its_speed_percent():
    home = FakeHome("fan.ceiling", "on", FAN, effect=_fan_effect)
    assert act(home, "level", 75)[0] == "changed"
    assert home.calls == [("fan", "set_percentage", "fan.ceiling", {"percentage": 75})]


def test_a_fan_level_0_turns_it_off():
    home = FakeHome("fan.ceiling", "on", FAN, effect=_fan_effect)
    assert act(home, "level", 0)[0] == "changed"
    assert home.calls == [("fan", "turn_off", "fan.ceiling", {})]


def test_a_stepped_fan_that_lands_on_its_nearest_speed_is_changed():
    def nearest(domain, service, data):
        return {"state": "on", "percentage": 67}

    home = FakeHome("fan.ceiling", "on", {**FAN_3, "percentage": 33}, effect=nearest)
    assert act(home, "level", 60)[0] == "changed"


def test_a_fan_up_is_one_of_its_own_steps():
    home = FakeHome("fan.ceiling", "on", FAN_3, effect=_fan_effect)
    assert act(home, "up", 0)[0] == "changed"
    assert home.calls[0][3] == {"percentage": 100}


def test_a_fan_down_is_one_of_its_own_steps():
    home = FakeHome("fan.ceiling", "on", FAN_3, effect=_fan_effect)
    assert act(home, "down", 0)[0] == "changed"
    assert home.calls[0][3] == {"percentage": 33}


def test_a_fan_that_names_no_step_moves_25():
    home = FakeHome("fan.ceiling", "on", {"supported_features": FAN_SET_SPEED, "percentage": 50},
                    effect=_fan_effect)
    assert act(home, "up", 0)[0] == "changed"
    assert home.calls[0][3] == {"percentage": 75}


def test_a_fan_with_steps_of_one_percent_moves_25_not_1():
    # The reader's N-4: Home Assistant reports percentage_step 1 for a fan that names no speeds.
    fine = {"supported_features": FAN_SET_SPEED, "percentage": 50, "percentage_step": 1}
    home = FakeHome("fan.ceiling", "on", fine, effect=_fan_effect)
    assert act(home, "up", 0)[0] == "changed"
    assert home.calls[0][3] == {"percentage": 75}
    home = FakeHome("fan.ceiling", "on", fine, effect=_fan_effect)
    assert act(home, "down", 0)[0] == "changed"
    assert home.calls[0][3] == {"percentage": 25}
    home = FakeHome("fan.ceiling", "on", {**fine, "percentage": 100}, effect=_fan_effect)
    assert act(home, "up", 0)[0] == "at_top"
    home = FakeHome("fan.ceiling", "on", {**fine, "percentage": 20}, effect=_fan_effect)
    assert act(home, "down", 0)[0] == "at_bottom"
    assert home.calls == []


def test_a_fan_with_ten_speeds_still_moves_one_of_its_own():
    home = FakeHome("fan.ceiling", "on", {"supported_features": FAN_SET_SPEED, "percentage": 50, "percentage_step": 10},
                    effect=_fan_effect)
    assert act(home, "up", 0)[0] == "changed"
    assert home.calls[0][3] == {"percentage": 60}


def test_a_fan_down_never_goes_to_off():
    home = FakeHome("fan.ceiling", "on", {**FAN, "percentage": 25}, effect=_fan_effect)
    assert act(home, "down", 0)[0] == "at_bottom"
    assert home.calls == []


def test_a_fan_at_full_speed_asked_up_is_at_top():
    home = FakeHome("fan.ceiling", "on", {**FAN, "percentage": 100}, effect=_fan_effect)
    assert act(home, "up", 0)[0] == "at_top"
    assert home.calls == []


def test_a_fan_that_is_off_asked_up_comes_on_at_its_first_step():
    home = FakeHome("fan.ceiling", "off", {**FAN, "percentage": 0}, effect=_fan_effect)
    assert act(home, "up", 0)[0] == "changed"
    assert home.calls[0][3] == {"percentage": 25}


@pytest.mark.parametrize(("features", "expected"), [(FAN_SET_SPEED, True), (0, False), (None, False)])
def test_a_fan_without_speeds_cannot_take_a_level(features, expected):
    home = FakeHome("fan.ceiling", "on", {"supported_features": features, "percentage": None})
    assert fits(home, "level", 50) is expected
    assert fits(home, "color", 1) is False


# ── a cover ─────────────────────────────────────────────────────────────────

BLIND = {"supported_features": COVER_SET_POSITION | 3, "current_position": 40}


def _cover_effect(domain, service, data):
    return {"current_position": data["position"]}


def test_a_cover_level_sets_its_position():
    home = FakeHome("cover.blind", "open", BLIND, effect=_cover_effect)
    assert act(home, "level", 100)[0] == "changed"
    assert home.calls == [("cover", "set_cover_position", "cover.blind", {"position": 100})]


@pytest.mark.parametrize(("target", "moving"), [(80, "opening"), (10, "closing")])
def test_a_cover_moving_toward_the_level_counts_at_once(target, moving):
    home = FakeHome("cover.blind", "open", BLIND, effect=lambda *a: {"state": moving})
    assert act(home, "level", target)[0] == "changed"


def test_a_cover_moving_away_from_the_level_does_not_count():
    home = FakeHome("cover.blind", "open", BLIND, effect=lambda *a: {"state": "closing"})
    assert act(home, "level", 80, limit_s=0.05)[0] == "not_changed"


def test_a_cover_up_is_20_more_open_and_down_20_less():
    home = FakeHome("cover.blind", "open", BLIND, effect=_cover_effect)
    assert act(home, "up", 0)[0] == "changed"
    assert home.calls[-1][3] == {"position": 60}
    assert act(home, "down", 0)[0] == "changed"
    assert home.calls[-1][3] == {"position": 40}


def test_a_cover_can_be_closed_fully_by_a_step():
    home = FakeHome("cover.blind", "open", {**BLIND, "current_position": 10}, effect=_cover_effect)
    assert act(home, "down", 0)[0] == "changed"
    assert home.calls[-1][3] == {"position": 0}


@pytest.mark.parametrize(("position", "action", "outcome"), [(100, "up", "at_top"), (0, "down", "at_bottom")])
def test_a_cover_already_at_an_end(position, action, outcome):
    home = FakeHome("cover.blind", "open", {**BLIND, "current_position": position}, effect=_cover_effect)
    assert act(home, action, 0)[0] == outcome
    assert home.calls == []


def test_a_blind_with_no_position_cannot_take_a_level():
    home = FakeHome("cover.blind", "open", {"supported_features": 3})
    assert fits(home, "level", 50) is False
    assert fits(home, "up", 0) is False


# ── a media player ──────────────────────────────────────────────────────────

PLAYER = {"supported_features": PLAYER_VOLUME_SET, "volume_level": 0.3}


def _volume_effect(domain, service, data):
    return {"volume_level": data["volume_level"]}


def test_a_player_level_sets_its_volume():
    home = FakeHome("media_player.tv", "playing", PLAYER, effect=_volume_effect)
    assert act(home, "level", 55)[0] == "changed"
    assert home.calls == [("media_player", "volume_set", "media_player.tv", {"volume_level": 0.55})]


def test_a_player_up_and_down_are_10():
    home = FakeHome("media_player.tv", "playing", PLAYER, effect=_volume_effect)
    assert act(home, "up", 0)[0] == "changed"
    assert home.calls[-1][3] == {"volume_level": 0.4}
    assert act(home, "down", 0)[0] == "changed"
    assert home.calls[-1][3] == {"volume_level": 0.3}


@pytest.mark.parametrize(("volume", "action", "outcome"), [(1.0, "up", "at_top"), (0.0, "down", "at_bottom")])
def test_a_player_already_at_an_end(volume, action, outcome):
    home = FakeHome("media_player.tv", "playing", {**PLAYER, "volume_level": volume}, effect=_volume_effect)
    assert act(home, action, 0)[0] == outcome
    assert home.calls == []


@pytest.mark.parametrize(
    "attrs",
    [{"supported_features": 0, "volume_level": 0.3}, {"supported_features": PLAYER_VOLUME_SET}],
)
def test_a_player_with_no_volume_now_cannot_take_a_level(attrs):
    home = FakeHome("media_player.tv", "off", attrs)
    assert fits(home, "level", 50) is False
    assert fits(home, "up", 0) is False


# ── a thermostat ────────────────────────────────────────────────────────────

THERMOSTAT = {"supported_features": CLIMATE_TARGET_TEMPERATURE, "temperature": 20.0,
              "min_temp": 7.0, "max_temp": 30.0}


def _target_effect(domain, service, data):
    return {"temperature": data["temperature"]}


def test_a_thermostat_temp_sets_its_target_in_tenths():
    home = FakeHome("climate.hall", "heat", THERMOSTAT, effect=_target_effect)
    assert act(home, "temp", 215)[0] == "changed"
    assert home.calls == [("climate", "set_temperature", "climate.hall", {"temperature": 21.5})]


def test_a_thermostat_target_within_half_a_degree_counts():
    home = FakeHome("climate.hall", "heat", THERMOSTAT, effect=lambda *a: {"temperature": 21.0})
    assert act(home, "temp", 215)[0] == "changed"


@pytest.mark.parametrize(
    ("asked", "end", "outcome"), [(450, 30.0, "at_top"), (20, 7.0, "at_bottom")]
)
def test_a_target_outside_the_thermostats_range_sets_the_nearest_end(asked, end, outcome):
    home = FakeHome("climate.hall", "heat", THERMOSTAT, effect=_target_effect)
    assert act(home, "temp", asked)[0] == outcome
    assert home.calls == [("climate", "set_temperature", "climate.hall", {"temperature": end})]


def test_a_target_outside_the_range_is_never_changed_even_when_already_at_the_end():
    home = FakeHome("climate.hall", "heat", {**THERMOSTAT, "temperature": 30.0}, effect=_target_effect)
    assert act(home, "temp", 450)[0] == "at_top"


def test_a_thermostat_up_and_down_are_one_degree():
    home = FakeHome("climate.hall", "heat", THERMOSTAT, effect=_target_effect)
    assert act(home, "up", 0)[0] == "changed"
    assert home.calls[-1][3] == {"temperature": 21.0}
    assert act(home, "down", 0)[0] == "changed"
    assert home.calls[-1][3] == {"temperature": 20.0}


@pytest.mark.parametrize(("target", "action", "outcome"), [(30.0, "up", "at_top"), (7.0, "down", "at_bottom")])
def test_a_thermostat_already_at_an_end(target, action, outcome):
    home = FakeHome("climate.hall", "heat", {**THERMOSTAT, "temperature": target}, effect=_target_effect)
    assert act(home, action, 0)[0] == outcome
    assert home.calls == []


def test_a_thermostat_without_a_target_cannot_take_one():
    home = FakeHome("climate.hall", "heat", {"supported_features": 0, "temperature": 20.0})
    assert fits(home, "temp", 215) is False
    assert fits(home, "up", 0) is False
    assert fits(home, "level", 50) is False


def test_a_thermostat_in_a_range_mode_with_no_single_target_cannot_be_stepped():
    home = FakeHome("climate.hall", "heat_cool",
                    {"supported_features": CLIMATE_TARGET_TEMPERATURE, "temperature": None})
    assert fits(home, "up", 0) is False


# ── kinds the row does not list, and things that are not there ──────────────


@pytest.mark.parametrize("entity", ["switch.kettle", "lock.front_door", "scene.movie_time",
                                    "switch.intelleta_whole_abc123", "sensor.anything"])
@pytest.mark.parametrize(("action", "value"), [("level", 50), ("up", 0), ("down", 0),
                                               ("temp", 215), ("color", 1)])
def test_a_kind_the_row_does_not_list_takes_no_value(entity, action, value):
    home = FakeHome(entity, "on", {"supported_features": 255, "supported_color_modes": ["hs"]})
    assert fits(home, action, value) is False


@pytest.mark.parametrize("action", ["on", "off", "open", "close", "lock", "unlock", "run"])
def test_a_version_1_action_is_never_a_value_action(action):
    assert fits(FakeHome("light.lamp", "on", COLOUR), action, 0) is False


def test_an_unavailable_thing_is_not_changed_and_nothing_is_called():
    home = FakeHome("light.lamp", "unavailable", DIMMABLE, effect=_light_effect)
    assert act(home, "level", 40)[0] == "not_changed"
    assert home.calls == []


def test_a_thing_home_assistant_does_not_know_is_not_changed():
    home = FakeHome("light.lamp", "on", DIMMABLE, effect=_light_effect)
    home.states.clear()
    assert act(home, "level", 40)[0] == "not_changed"
    assert home.calls == []


def test_a_change_that_arrives_after_the_call_is_watched_for():
    home = FakeHome("light.lamp", "on", DIMMABLE, effect=_light_effect, delay=0.02)
    assert act(home, "level", 70)[0] == "changed"


def test_a_change_that_never_arrives_is_not_changed_in_time():
    home = FakeHome("light.lamp", "on", DIMMABLE, effect=lambda *a: None)
    outcome, detail = act(home, "level", 70, limit_s=0.05)
    assert outcome == "not_changed"
    assert "in time" in detail
