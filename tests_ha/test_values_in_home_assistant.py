"""Version 2 values inside a real Home Assistant: real states with their
attributes, real service calls with their data, real state-change events.

⚠ Written on Windows, where Home Assistant's test harness does not run. These
have NOT been run yet; run them on Linux (docs/maintaining.md).
"""

from __future__ import annotations

from homeassistant.components.climate import ClimateEntityFeature
from homeassistant.components.cover import CoverEntityFeature
from homeassistant.components.fan import FanEntityFeature
from homeassistant.components.media_player import MediaPlayerEntityFeature
from homeassistant.core import HomeAssistant, ServiceCall

from custom_components.intelleta import receiver, values


def test_the_feature_bits_are_home_assistants_own():
    assert values.FAN_SET_SPEED == FanEntityFeature.SET_SPEED
    assert values.COVER_SET_POSITION == CoverEntityFeature.SET_POSITION
    assert values.PLAYER_VOLUME_SET == MediaPlayerEntityFeature.VOLUME_SET
    assert values.CLIMATE_TARGET_TEMPERATURE == ClimateEntityFeature.TARGET_TEMPERATURE


def _service(hass: HomeAssistant, domain: str, service: str, apply, calls: list):
    async def handler(call: ServiceCall) -> None:
        calls.append((domain, service, {k: v for k, v in call.data.items() if k != "entity_id"}))
        entity_id = call.data["entity_id"]
        old = hass.states.get(entity_id)
        state, attrs = apply(old.state, dict(old.attributes), call.data)
        hass.states.async_set(entity_id, state, attrs)

    hass.services.async_register(domain, service, handler)


async def test_a_light_level_reaches_home_assistant_as_brightness_pct(hass: HomeAssistant):
    calls: list = []
    _service(hass, "light", "turn_on",
             lambda s, a, d: ("on", {**a, "brightness": round(d["brightness_pct"] * 255 / 100)}), calls)
    hass.states.async_set("light.living_lamp", "on",
                          {"supported_color_modes": ["brightness"], "brightness": 128})
    home = receiver.HassHome(hass)
    assert values.Values(home).fits("light.living_lamp", "light", "level", 40)
    outcome, _ = await values.act_value(home, "light.living_lamp", "light", "level", 40, 2)
    assert outcome == "changed"
    assert calls == [("light", "turn_on", {"brightness_pct": 40})]


async def test_a_light_that_only_switches_cannot_take_a_level(hass: HomeAssistant):
    hass.states.async_set("light.porch", "on", {"supported_color_modes": ["onoff"]})
    assert not values.Values(receiver.HassHome(hass)).fits("light.porch", "light", "level", 40)


async def test_a_cover_position_is_set_with_its_own_service(hass: HomeAssistant):
    calls: list = []
    _service(hass, "cover", "set_cover_position",
             lambda s, a, d: ("opening", {**a, "current_position": a["current_position"]}), calls)
    hass.states.async_set("cover.curtain", "open",
                          {"supported_features": int(CoverEntityFeature.SET_POSITION), "current_position": 20})
    outcome, _ = await values.act_value(receiver.HassHome(hass), "cover.curtain", "cover", "level", 80, 2)
    assert outcome == "changed"
    assert calls == [("cover", "set_cover_position", {"position": 80})]


async def test_a_thermostat_target_outside_its_range_sets_the_end(hass: HomeAssistant):
    calls: list = []
    _service(hass, "climate", "set_temperature",
             lambda s, a, d: (s, {**a, "temperature": d["temperature"]}), calls)
    hass.states.async_set("climate.hall", "heat", {
        "supported_features": int(ClimateEntityFeature.TARGET_TEMPERATURE),
        "temperature": 20.0, "min_temp": 7.0, "max_temp": 30.0,
    })
    outcome, _ = await values.act_value(receiver.HassHome(hass), "climate.hall", "climate", "temp", 450, 2)
    assert outcome == "at_top"
    assert calls == [("climate", "set_temperature", {"temperature": 30.0})]


async def test_a_whole_device_takes_no_value(hass: HomeAssistant):
    home = receiver.HassHome(hass)
    assert home.attributes("switch.intelleta_whole_abc123") is None
    assert not values.Values(home).fits("switch.intelleta_whole_abc123", "switch", "level", 40)


# ── a whole device, light by light (0.4.1) ──────────────────────────────────


def _lamp_device(hass: HomeAssistant, lights: dict, switches: tuple = ()):
    """One Home Assistant device holding these lights and switches."""
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.intelleta import sharing

    owner = MockConfigEntry(domain="test")
    owner.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=owner.entry_id, identifiers={("test", "drawing")}, name="Drawing Lamp"
    )
    ids = {}
    for key, (state, attrs) in lights.items():
        entry = er.async_get(hass).async_get_or_create(
            "light", "test", f"drawing-{key}", device_id=device.id, suggested_object_id=f"drawing_{key}"
        )
        hass.states.async_set(entry.entity_id, state, attrs)
        ids[key] = entry.entity_id
    for key in switches:
        entry = er.async_get(hass).async_get_or_create(
            "switch", "test", f"drawing-{key}", device_id=device.id, suggested_object_id=f"drawing_{key}"
        )
        hass.states.async_set(entry.entity_id, "on")
        ids[key] = entry.entity_id
    return sharing.whole_device_entity(device.id), ids


async def test_a_whole_device_is_dimmed_light_by_light(hass: HomeAssistant):
    calls: list = []
    _service(hass, "light", "turn_on",
             lambda s, a, d: ("on", {**a, "brightness": round(d["brightness_pct"] * 255 / 100)}), calls)
    whole, ids = _lamp_device(
        hass,
        {
            "a": ("on", {"supported_color_modes": ["brightness"], "brightness": 255}),
            "b": ("off", {"supported_color_modes": ["hs"]}),
            "plain": ("on", {"supported_color_modes": ["onoff"]}),
        },
        switches=("plug",),
    )
    home = receiver.HassHome(hass)
    door = values.Values(home)
    assert home.kind(whole) == "light"
    assert door.fits(whole, "light", "level", 40)

    outcome, _ = await door.act(whole, "light", "level", 40, 2)
    assert outcome == "changed"
    assert sorted(calls) == [("light", "turn_on", {"brightness_pct": 40})] * 2
    assert hass.states.get(ids["a"]).attributes["brightness"] == 102
    assert hass.states.get(ids["b"]).state == "on"
    # the light that only switches and the plug are as they were
    assert "brightness" not in hass.states.get(ids["plain"]).attributes
    assert hass.states.get(ids["plug"]).state == "on"


async def test_a_whole_device_with_no_light_that_dims_cannot_take_a_level(hass: HomeAssistant):
    whole, _ = _lamp_device(hass, {"plain": ("on", {"supported_color_modes": ["onoff"]})}, switches=("plug",))
    door = values.Values(receiver.HassHome(hass))
    assert not door.fits(whole, "light", "level", 40)
    assert not door.fits(whole, "light", "color", 1)
