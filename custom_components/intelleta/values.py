"""Values for things in the home: version 2 of a device's request.

A version 2 request (gate.py reads it) asks for a value instead of a switch:
a light's brightness or colour, a fan's speed, a blind's position, a
thermostat's target, a player's volume, or one step up or down. This module
says, for one thing at one moment:

  * whether the thing can take what is asked (`fits`), judged from its own
    state and features in Home Assistant NOW, never from what the device
    believes. A light that only switches, a blind with no position, a player
    with no volume, a light with no colour, or a kind the table does not list:
    it cannot, and the gate refuses the request with `action`;
  * what Home Assistant is asked to do, and when it counts as changed
    (`act_value`).

The table, from the contract (home control, version 2):

  level  0..100  light: brightness percent, 0 = off. fan: speed percent,
                 0 = off. cover: position, 100 = fully open. media_player:
                 volume percent.
  up/down        light +-20, never down to off (floor 1). fan: one of the
                 fan's own steps (25 where it names none, or where its
                 own step is finer than 10), never down to off.
                 cover +-20 (up = more open). media_player +-10. climate +-1
                 degree. Already at the end: at_top / at_bottom at once,
                 nothing called.
  temp   0..1000 climate: the target, in tenths of a degree. Outside the
                 thermostat's own range the nearest end is set and the answer
                 is at_top / at_bottom, never changed.
  color  1..12   light: the colour of the table below; the light comes on.

Counts as changed: a level within 3 of the one asked (a cover opening or
closing toward it counts at once; a fan with steps of its own, within half a
step, see FAN_LEVEL_SLACK); a step that moved the asked way; a target within
half a degree; a colour Home Assistant accepted, with the light on. A thing
already exactly at the asked value is changed at once, with nothing called.

⚠ THIS MODULE IMPORTS NOTHING OF HOME ASSISTANT, so every rule here is tested
on any machine. Home Assistant's feature bits and service names are written
out below; a test in tests_ha holds the bits equal to Home Assistant's own.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Protocol

# ── Home Assistant's own words ──────────────────────────────────────────────

# Feature bits (supported_features), as Home Assistant numbers them.
FAN_SET_SPEED = 1  # FanEntityFeature.SET_SPEED
COVER_SET_POSITION = 4  # CoverEntityFeature.SET_POSITION
PLAYER_VOLUME_SET = 4  # MediaPlayerEntityFeature.VOLUME_SET
CLIMATE_TARGET_TEMPERATURE = 1  # ClimateEntityFeature.TARGET_TEMPERATURE

# A light's colour modes (supported_color_modes). Any mode but "onoff" dims;
# these take any colour; "color_temp" takes the whites only.
_LIGHT_SWITCH_ONLY = frozenset({"onoff", "unknown"})
_LIGHT_HUE_MODES = frozenset({"hs", "xy", "rgb", "rgbw", "rgbww"})

# ── The table ───────────────────────────────────────────────────────────────

# Which kinds each action fits. A kind not in an action's row takes no value.
ROW: dict[str, frozenset[str]] = {
    "level": frozenset({"light", "fan", "cover", "media_player"}),
    "up": frozenset({"light", "fan", "cover", "media_player", "climate"}),
    "down": frozenset({"light", "fan", "cover", "media_player", "climate"}),
    "temp": frozenset({"climate"}),
    "color": frozenset({"light"}),
}

# The colours, by their number on the wire. 1 to 8 are hues, sent as Home
# Assistant's hue and saturation; 9 to 12 are whites, sent as a colour
# temperature in kelvin (kept inside the light's own range).
HUES: dict[int, tuple[int, int]] = {
    1: (0, 100),    # red
    2: (30, 100),   # orange
    3: (60, 100),   # yellow
    4: (120, 100),  # green
    5: (180, 100),  # cyan
    6: (240, 100),  # blue
    7: (280, 100),  # purple
    8: (330, 60),   # pink
}
WHITES_K: dict[int, int] = {
    9: 4000,    # white
    10: 2700,   # warm white
    11: 5000,   # cool white
    12: 6500,   # daylight
}

# The steps of `up` and `down`.
LIGHT_STEP = 20
LIGHT_FLOOR = 1  # never down to off
FAN_DEFAULT_STEP = 25.0
# A fan's own step finer than this is not a step a person can hear: up and down
# then move by FAN_DEFAULT_STEP.
FAN_FINE_STEP = 10.0
COVER_STEP = 20
PLAYER_STEP = 10
CLIMATE_STEP = 1.0

# Counts as changed.
LEVEL_SLACK = 3
TEMP_SLACK = 0.5
# ⚠ A fan with speeds of its own lands on its nearest speed: a three-speed fan
# asked for 50 reports 67. Within 3 would call that "didn't change" while it
# did, so a fan's level counts within half of its own step (at least 3).
FAN_LEVEL_SLACK_OF_STEP = 0.5

_NO_STATE = ("unavailable",)


class Home(Protocol):
    """What this module needs of Home Assistant (receiver.HassHome)."""

    def state(self, entity: str) -> str | None: ...
    def attributes(self, entity: str) -> Mapping | None: ...
    async def call(self, domain: str, service: str, entity: str, data: dict | None = None) -> None: ...
    def watch(self, entity: str, callback: Callable[[str | None], None]) -> Callable[[], None]: ...


# ── Reading a thing ─────────────────────────────────────────────────────────


def _num(v: object) -> float | None:
    if isinstance(v, bool) or not isinstance(v, int | float) or not math.isfinite(v):
        return None
    return float(v)


def _features(attrs: Mapping) -> int:
    f = attrs.get("supported_features")
    return f if isinstance(f, int) and not isinstance(f, bool) else 0


def _modes(attrs: Mapping) -> frozenset[str]:
    modes = attrs.get("supported_color_modes")
    if not isinstance(modes, list | tuple | set | frozenset):
        return frozenset()
    return frozenset(m for m in modes if isinstance(m, str))


def _light_pct(state: str | None, attrs: Mapping) -> float | None:
    if state == "off":
        return 0.0
    b = _num(attrs.get("brightness"))
    return None if b is None else float(round(b * 100 / 255))


def _fan_pct(state: str | None, attrs: Mapping) -> float | None:
    if state == "off":
        return 0.0
    return _num(attrs.get("percentage"))


def _fan_step(attrs: Mapping) -> float:
    s = _num(attrs.get("percentage_step"))
    return s if s is not None and 0 < s <= 100 else FAN_DEFAULT_STEP


def _cover_pos(_state: str | None, attrs: Mapping) -> float | None:
    return _num(attrs.get("current_position"))


def _volume(_state: str | None, attrs: Mapping) -> float | None:
    v = _num(attrs.get("volume_level"))
    return None if v is None else float(round(v * 100))


def _target(_state: str | None, attrs: Mapping) -> float | None:
    return _num(attrs.get("temperature"))


_PRESENT = {
    "light": _light_pct,
    "fan": _fan_pct,
    "cover": _cover_pos,
    "media_player": _volume,
    "climate": _target,
}


# ── Can it take this now? ───────────────────────────────────────────────────


def fits(kind: str, action: str, value: int, state: str | None, attrs: Mapping | None) -> bool:
    """Whether a thing of this kind, as it is now, can take this action.

    A thing Home Assistant does not have, or that is unavailable, is judged by
    its kind alone: what it can do is unknown, and the attempt answers
    `not_changed` as version 1 does for it.
    """
    if kind not in ROW.get(action, ()):
        return False
    if state is None or state in _NO_STATE:
        return True
    attrs = attrs or {}
    stepped = action in ("up", "down")

    if kind == "light":
        modes = _modes(attrs)
        if action == "color":
            if value in HUES:
                return bool(modes & _LIGHT_HUE_MODES)
            return bool(modes & (_LIGHT_HUE_MODES | {"color_temp"}))
        return bool(modes - _LIGHT_SWITCH_ONLY)
    if kind == "fan":
        if not _features(attrs) & FAN_SET_SPEED:
            return False
        return not stepped or _fan_pct(state, attrs) is not None
    if kind == "cover":
        if not _features(attrs) & COVER_SET_POSITION:
            return False
        return not stepped or _cover_pos(state, attrs) is not None
    if kind == "media_player":
        # A player that reports no volume now (often: one that is off) has
        # none to set.
        return bool(_features(attrs) & PLAYER_VOLUME_SET) and _volume(state, attrs) is not None
    if kind == "climate":
        if not _features(attrs) & CLIMATE_TARGET_TEMPERATURE:
            return False
        return not stepped or _target(state, attrs) is not None
    return False


# ── What to ask, and when it is done ────────────────────────────────────────


@dataclass(frozen=True)
class _Now:
    """Answered at once, with nothing called."""

    outcome: str
    detail: str


@dataclass(frozen=True)
class _Call:
    """One service call, and the test that says it got there."""

    domain: str
    service: str
    data: dict
    done: Callable[[str | None, Mapping], bool]
    outcome: str
    detail: str


def _within(read: Callable, target: float, slack: float) -> Callable[[str | None, Mapping], bool]:
    def done(state: str | None, attrs: Mapping) -> bool:
        now = read(state, attrs)
        return now is not None and abs(now - target) <= slack
    return done


def _moved(read: Callable, start: float, up: bool) -> Callable[[str | None, Mapping], bool]:
    def done(state: str | None, attrs: Mapping) -> bool:
        now = read(state, attrs)
        return now is not None and (now > start if up else now < start)
    return done


def _step_to(start: float, up: bool, step: float, low: float, high: float) -> float | None:
    """The stepped value, or None when already at the end."""
    if up:
        return None if start >= high else min(high, start + step)
    return None if start <= low else max(low, start - step)


def _ends(attrs: Mapping) -> tuple[float | None, float | None]:
    return _num(attrs.get("min_temp")), _num(attrs.get("max_temp"))


def _plan(kind: str, action: str, value: int, state: str | None, attrs: Mapping) -> _Now | _Call:  # noqa: C901, PLR0911, PLR0912
    up = action == "up"
    end_word = "at_top" if up else "at_bottom"

    if kind == "light":
        present = _light_pct(state, attrs)
        if action == "color":
            if value in HUES:
                data: dict = {"hs_color": list(HUES[value])}
            else:
                k = WHITES_K[value]
                lo = _num(attrs.get("min_color_temp_kelvin"))
                hi = _num(attrs.get("max_color_temp_kelvin"))
                if lo is not None:
                    k = max(k, int(lo))
                if hi is not None:
                    k = min(k, int(hi))
                data = {"color_temp_kelvin": k}
            return _Call("light", "turn_on", data, lambda s, _a: s == "on", "changed", f"colour {value}")
        if action == "level":
            if value == 0:
                if state == "off":
                    return _Now("changed", "already off")
                return _Call("light", "turn_off", {}, lambda s, _a: s == "off", "changed", "off")
            if state == "on" and present == value:
                return _Now("changed", f"already {value}")
            return _Call("light", "turn_on", {"brightness_pct": value},
                         _lit_within(value), "changed", f"brightness {value}")
        start = present if present is not None else 0.0
        new = _step_to(start, up, LIGHT_STEP, LIGHT_FLOOR, 100)
        if new is None:
            return _Now(end_word, f"already {int(start)}")
        return _Call("light", "turn_on", {"brightness_pct": int(new)},
                     _lit_moved(start, up), "changed", f"brightness {int(start)} to {int(new)}")

    if kind == "fan":
        present = _fan_pct(state, attrs)
        step = _fan_step(attrs)
        if action == "level":
            if value == 0:
                if state == "off":
                    return _Now("changed", "already off")
                return _Call("fan", "turn_off", {}, lambda s, _a: s == "off", "changed", "off")
            if state == "on" and present == value:
                return _Now("changed", f"already {value}")
            slack = max(LEVEL_SLACK, step * FAN_LEVEL_SLACK_OF_STEP)
            return _Call("fan", "set_percentage", {"percentage": value},
                         _on_and(_within(_fan_pct, value, slack)), "changed", f"speed {value}")
        start = present if present is not None else 0.0
        # A fan that names no speeds reports a step of 1 (100 speeds): "a little
        # faster" must still be heard, so a step finer than FAN_FINE_STEP moves
        # by the default instead (the reader's N-4, 2026-11-29).
        move = step if step >= FAN_FINE_STEP else FAN_DEFAULT_STEP
        speeds = max(1, round(100 / move))
        at = start / move
        if abs(at - round(at)) < 0.1:
            at = float(round(at))
        if up:
            if at >= speeds:
                return _Now("at_top", f"already {int(start)}")
            new = min(100, round((math.floor(at) + 1) * move))
        else:
            if at <= 1:
                return _Now("at_bottom", f"already {int(start)}")
            new = max(round(move), round((math.ceil(at) - 1) * move))
        return _Call("fan", "set_percentage", {"percentage": new},
                     _on_and(_moved(_fan_pct, start, up)), "changed", f"speed {int(start)} to {new}")

    if kind == "cover":
        present = _cover_pos(state, attrs)
        if action == "level":
            if present == value:
                return _Now("changed", f"already {value}")
            toward = None if present is None else ("opening" if value > present else "closing")
            near = _within(_cover_pos, value, LEVEL_SLACK)
            return _Call("cover", "set_cover_position", {"position": value},
                         lambda s, a: near(s, a) or (toward is not None and s == toward),
                         "changed", f"position {value}")
        start = present if present is not None else 0.0
        new = _step_to(start, up, COVER_STEP, 0, 100)
        if new is None:
            return _Now(end_word, f"already {int(start)}")
        moved = _moved(_cover_pos, start, up)
        moving = "opening" if up else "closing"
        return _Call("cover", "set_cover_position", {"position": int(new)},
                     lambda s, a: moved(s, a) or s == moving,
                     "changed", f"position {int(start)} to {int(new)}")

    if kind == "media_player":
        present = _volume(state, attrs)
        if action == "level":
            if present == value:
                return _Now("changed", f"already {value}")
            return _Call("media_player", "volume_set", {"volume_level": value / 100},
                         _within(_volume, value, LEVEL_SLACK), "changed", f"volume {value}")
        start = present if present is not None else 0.0
        new = _step_to(start, up, PLAYER_STEP, 0, 100)
        if new is None:
            return _Now(end_word, f"already {int(start)}")
        return _Call("media_player", "volume_set", {"volume_level": int(new) / 100},
                     _moved(_volume, start, up), "changed", f"volume {int(start)} to {int(new)}")

    if kind == "climate":
        present = _target(state, attrs)
        lo, hi = _ends(attrs)
        if action == "temp":
            asked = value / 10
            outcome = "changed"
            if hi is not None and asked > hi:
                asked, outcome = hi, "at_top"
            elif lo is not None and asked < lo:
                asked, outcome = lo, "at_bottom"
            if present == asked:
                return _Now(outcome, f"already {asked}")
            return _Call("climate", "set_temperature", {"temperature": asked},
                         _within(_target, asked, TEMP_SLACK), outcome, f"target {asked}")
        start = present if present is not None else 0.0
        new = _step_to(start, up,
                       CLIMATE_STEP,
                       lo if lo is not None else -math.inf,
                       hi if hi is not None else math.inf)
        if new is None:
            return _Now(end_word, f"already {start}")
        return _Call("climate", "set_temperature", {"temperature": new},
                     _moved(_target, start, up), "changed", f"target {start} to {new}")

    return _Now("not_changed", "the action does not fit the kind")


def _on_and(done: Callable[[str | None, Mapping], bool]) -> Callable[[str | None, Mapping], bool]:
    return lambda s, a: s == "on" and done(s, a)


def _lit_within(value: int) -> Callable[[str | None, Mapping], bool]:
    return _on_and(_within(_light_pct, value, LEVEL_SLACK))


def _lit_moved(start: float, up: bool) -> Callable[[str | None, Mapping], bool]:
    return _on_and(_moved(_light_pct, start, up))


# ── Doing it ────────────────────────────────────────────────────────────────


async def act_value(
    home: Home, entity: str, kind: str, action: str, value: int, limit_s: float
) -> tuple[str, str]:
    """Do it, watch it, and say what happened: (outcome, the reason for the log).

    The outcome is `changed`, `not_changed`, `at_top` or `at_bottom`. A thing
    that is unavailable, a call Home Assistant refused, or a change that did
    not come in time is `not_changed`, and the reason says which.
    """
    state = home.state(entity)
    if state is None or state in _NO_STATE:
        return "not_changed", "unavailable"
    plan = _plan(kind, action, value, state, home.attributes(entity) or {})
    if isinstance(plan, _Now):
        return plan.outcome, plan.detail

    def there() -> bool:
        return plan.done(home.state(entity), home.attributes(entity) or {})

    arrived = asyncio.Event()

    def on_change(_new_state: str | None) -> None:
        if there():
            arrived.set()

    # Watched before the call, so a change during the call is not missed.
    unwatch = home.watch(entity, on_change)
    try:
        async with asyncio.timeout(limit_s):
            try:
                await home.call(plan.domain, plan.service, entity, plan.data)
            except TimeoutError:
                raise
            except Exception as err:  # noqa: BLE001
                return "not_changed", f"refused by Home Assistant: {err}"
            if not there():
                await arrived.wait()
    except TimeoutError:
        return "not_changed", f"not in time ({plan.detail})"
    finally:
        unwatch()
    return plan.outcome, plan.detail


def whole_outcome(outcomes: list[str]) -> str:
    """The one outcome of a whole device, from its lights' outcomes.

    ⛔ "CHANGED" MEANS NONE OF THEM IS AS IT WAS ASKED NOT TO BE: one light
    that did not get there makes the whole `not_changed`, as with on and off
    (`sharing.whole_state`). All at the same end: that end. Some moved and
    some were already at the end: `changed`.
    """
    if not outcomes or "not_changed" in outcomes:
        return "not_changed"
    return outcomes[0] if len(set(outcomes)) == 1 else "changed"


class Values:
    """The gate's door to values on one Home Assistant: `fits` for step 9 of
    the order of checks, `act` for step 10.

    ⭐ A WHOLE DEVICE (0.4.1) is asked light by light. The home says which
    lights and switches it stands for (`members`); a level, a colour or a
    step fits when at least one of its lights can take it, and goes to each
    light that can. Its switches, and lights that cannot take it, are left
    as they are. A home that has no `members` has no whole devices.
    """

    def __init__(self, home: Home) -> None:
        self._home = home

    def _lights(self, entity: str) -> list[str] | None:
        """The lights of a whole device; None for an ordinary thing."""
        members = getattr(self._home, "members", None)
        found = members(entity) if callable(members) else None
        if found is None:
            return None
        return [m for m in found if isinstance(m, str) and m.startswith("light.")]

    def _fitting(self, lights: list[str], action: str, value: int) -> list[str]:
        return [
            m for m in lights
            if fits("light", action, value, self._home.state(m), self._home.attributes(m))
        ]

    def fits(self, entity: str, kind: str, action: str, value: int) -> bool:
        lights = self._lights(entity)
        if lights is None:
            return fits(kind, action, value, self._home.state(entity), self._home.attributes(entity))
        return kind == "light" and bool(self._fitting(lights, action, value))

    async def act(self, entity: str, kind: str, action: str, value: int, limit_s: float) -> tuple[str, str]:
        lights = self._lights(entity)
        if lights is None:
            return await act_value(self._home, entity, kind, action, value, limit_s)
        asked = self._fitting(lights, action, value) if kind == "light" else []
        if not asked:
            return "not_changed", "no light on it can take this"
        # Every light is asked, at the same time, each watched for itself.
        results = await asyncio.gather(
            *(act_value(self._home, m, "light", action, value, limit_s) for m in asked),
            return_exceptions=True,
        )
        outcomes = [r[0] if isinstance(r, tuple) else "not_changed" for r in results]
        return whole_outcome(outcomes), f"{len(asked)} light(s): " + ", ".join(outcomes)
