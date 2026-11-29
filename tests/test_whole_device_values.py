"""A whole device takes values when it holds a light (0.4.1).

The owner, 2026-11-29: a lamp shared as a whole device "is not controlling
dimming, only acting as a switch". A whole device was always the kind
`switch`, so a device refused "set it to 40 percent" before asking the gate.

Now: a whole device that holds at least one light is reported, and judged, as
a `light`. Its id does not change (the account keeps a pick by the id). On and
off still go to every light and switch on it. A level, a colour or a step goes
to each of its lights that can take it; its switches, and lights that only
switch, are left as they are.
"""

from __future__ import annotations

import asyncio
import json

import test_gate_v2 as v2
from conftest import load

gate = load("gate")
sharing = load("sharing")
values = load("values")

WHOLE = "switch.intelleta_whole_abc123"
DIM = {"supported_color_modes": ["brightness"]}
HUE = {"supported_color_modes": ["hs", "color_temp"]}
WHITE = {"supported_color_modes": ["color_temp"]}
ONOFF = {"supported_color_modes": ["onoff"]}


class WholeHome:
    """Several things with their own states, and one whole device over them."""

    def __init__(self, things: dict[str, tuple[str, dict]], *, stuck: tuple[str, ...] = (),
                 raises: tuple[str, ...] = ()) -> None:
        self.states = {e: s for e, (s, _a) in things.items()}
        self.attrs = {e: dict(a) for e, (_s, a) in things.items()}
        self.calls: list[tuple[str, str, str, dict]] = []
        self.stuck = stuck
        self.raises = raises
        self._watchers: dict[str, list] = {}

    def members(self, entity):
        return sorted(self.states) if entity == WHOLE else None

    def kind(self, entity):
        m = self.members(entity)
        return entity.split(".", 1)[0] if m is None else sharing.whole_kind(m)

    def state(self, entity):
        return self.states.get(entity)

    def attributes(self, entity):
        return None if entity == WHOLE else self.attrs.get(entity)

    def watch(self, entity, callback):
        self._watchers.setdefault(entity, []).append(callback)
        return lambda: self._watchers[entity].remove(callback)

    async def call(self, domain, service, entity, data=None):
        data = dict(data or {})
        self.calls.append((domain, service, entity, data))
        if entity in self.raises:
            raise RuntimeError("refused")
        if entity in self.stuck:
            return
        if service == "turn_off":
            self.states[entity] = "off"
        else:
            self.states[entity] = "on"
            if "brightness_pct" in data:
                self.attrs[entity]["brightness"] = round(data["brightness_pct"] * 255 / 100)
        for callback in list(self._watchers.get(entity, [])):
            callback(self.states[entity])

    def called(self) -> dict[str, tuple[str, dict]]:
        return {entity: (service, data) for _d, service, entity, data in self.calls}


def lit(pct: int, attrs: dict) -> tuple[str, dict]:
    return ("on", {**attrs, "brightness": round(pct * 255 / 100)})


def act(home, action, value=0, limit_s=1.0):
    return asyncio.run(values.Values(home).act(WHOLE, home.kind(WHOLE), action, value, limit_s))


def fits(home, action, value=0):
    return values.Values(home).fits(WHOLE, home.kind(WHOLE), action, value)


# ── what a whole device is reported as ──────────────────────────────────────


def test_a_whole_device_with_a_light_is_a_light_and_without_one_a_switch():
    assert sharing.whole_kind(["light.a", "switch.b"]) == "light"
    assert sharing.whole_kind(["light.a"]) == "light"
    assert sharing.whole_kind(["switch.a", "switch.b"]) == "switch"
    assert sharing.whole_kind([]) == "switch"


def test_the_account_is_told_the_kind_and_the_id_stays_the_same():
    body = sharing.build_shared_body(
        integration_version="0.4.1",
        gate_addr="192.168.1.10",
        gate_port=sharing.GATE_UDP_PORT,
        gate_pubkey="A" * 392,
        things=[
            {"entity": WHOLE, "name": "Drawing Lamp", "room": "Drawing Room", "kind": "light"},
            {"entity": "switch.intelleta_whole_def456", "name": "Wall switch", "room": None},
            {"entity": "switch.intelleta_whole_0a0a0a", "name": "Odd", "room": None, "kind": "cover"},
            # An ordinary thing's kind is its own, whatever it is handed.
            {"entity": "switch.kettle", "name": "Kettle", "room": None, "kind": "light"},
        ],
    )
    kinds = {t["entity"]: t["kind"] for t in body["things"]}
    assert kinds == {
        WHOLE: "light",
        "switch.intelleta_whole_def456": "switch",
        "switch.intelleta_whole_0a0a0a": "switch",
        "switch.kettle": "switch",
    }


# ── whether it can take a value ─────────────────────────────────────────────


def test_it_fits_when_one_of_its_lights_can_take_it():
    home = WholeHome({"light.a": lit(40, DIM), "light.b": ("on", ONOFF), "switch.c": ("on", {})})
    assert fits(home, "level", 40)
    assert fits(home, "up")
    assert fits(home, "down")
    assert not fits(home, "color", 1), "no light on it takes a colour"
    assert fits(WholeHome({"light.a": lit(40, HUE)}), "color", 1)
    assert fits(WholeHome({"light.a": lit(40, WHITE)}), "color", 10)
    assert not fits(WholeHome({"light.a": lit(40, WHITE)}), "color", 1)


def test_it_does_not_fit_when_none_of_its_lights_dims_or_it_holds_none():
    assert not fits(WholeHome({"light.a": ("on", ONOFF), "switch.c": ("on", {})}), "level", 40)
    only_switches = WholeHome({"switch.a": ("on", {}), "switch.b": ("off", {})})
    assert only_switches.kind(WHOLE) == "switch"
    assert not fits(only_switches, "level", 40)
    assert not fits(only_switches, "up")


def test_a_temperature_never_fits_a_whole_device():
    assert not fits(WholeHome({"light.a": lit(40, DIM)}), "temp", 215)


# ── doing it ────────────────────────────────────────────────────────────────


def test_a_level_goes_to_each_light_that_dims_and_to_nothing_else():
    home = WholeHome({
        "light.a": lit(80, DIM), "light.b": ("off", HUE),
        "light.only_switches": ("on", ONOFF), "switch.c": ("on", {}),
    })
    assert act(home, "level", 40)[0] == "changed"
    assert home.called() == {
        "light.a": ("turn_on", {"brightness_pct": 40}),
        "light.b": ("turn_on", {"brightness_pct": 40}),
    }
    assert home.states["switch.c"] == "on"
    assert home.states["light.only_switches"] == "on"


def test_one_light_that_did_not_get_there_means_it_did_not_change():
    home = WholeHome({"light.a": lit(80, DIM), "light.b": lit(80, DIM)}, stuck=("light.b",))
    assert act(home, "level", 40, limit_s=0.05)[0] == "not_changed"
    home = WholeHome({"light.a": lit(80, DIM), "light.b": lit(80, DIM)}, raises=("light.a",))
    assert act(home, "level", 40)[0] == "not_changed"
    # every light was still asked
    assert set(home.called()) == {"light.a", "light.b"}


def test_a_step_moves_the_lights_that_can_move_and_names_the_end_only_when_all_are_there():
    home = WholeHome({"light.a": lit(100, DIM), "light.b": lit(40, DIM)})
    assert act(home, "up")[0] == "changed"
    assert home.called() == {"light.b": ("turn_on", {"brightness_pct": 60})}

    top = WholeHome({"light.a": lit(100, DIM), "light.b": lit(100, DIM)})
    assert act(top, "up")[0] == "at_top"
    assert top.calls == []
    bottom = WholeHome({"light.a": lit(1, DIM)})
    assert act(bottom, "down")[0] == "at_bottom"


def test_a_colour_goes_only_to_the_lights_that_take_that_colour():
    home = WholeHome({"light.rgb": lit(50, HUE), "light.white": lit(50, WHITE), "switch.c": ("on", {})})
    assert act(home, "color", 1)[0] == "changed"
    assert home.called() == {"light.rgb": ("turn_on", {"hs_color": [0, 100]})}
    # a white goes to both
    home = WholeHome({"light.rgb": lit(50, HUE), "light.white": lit(50, WHITE)})
    assert act(home, "color", 10)[0] == "changed"
    assert set(home.called()) == {"light.rgb", "light.white"}


def test_level_zero_turns_its_lights_off_and_leaves_its_switches():
    home = WholeHome({"light.a": lit(80, DIM), "light.b": ("off", DIM), "switch.c": ("on", {})})
    assert act(home, "level", 0)[0] == "changed"
    assert home.called() == {"light.a": ("turn_off", {})}
    assert home.states["switch.c"] == "on"


def test_an_ordinary_thing_is_judged_exactly_as_before():
    home = WholeHome({"light.a": lit(80, DIM)})
    door = values.Values(home)
    assert door.fits("light.a", "light", "level", 40)
    assert asyncio.run(door.act("light.a", "light", "level", 40, 1.0))[0] == "changed"
    assert home.called() == {"light.a": ("turn_on", {"brightness_pct": 40})}


# ── the gate asks what kind a thing is ──────────────────────────────────────


def _kind_told(entity: str) -> str:
    return "light" if entity == WHOLE else entity.split(".", 1)[0]


def _gate(*, kind_of=None, door=None):
    clock = v2.Clock()
    sent: list[bytes] = []
    acted_v1: list[tuple] = []
    door = door or v2.FakeValues()
    lists = {v2.KITCHEN: (WHOLE, "light.living_lamp")}
    shared = {WHOLE, "light.living_lamp"}
    records = {
        d: gate.device_record(v2._b64_public(v2.DEVICE_KEYS[d]), lists[d], shared) for d in lists
    }

    async def act_v1(entity, kind, action, limit_s):
        acted_v1.append((entity, kind, action))
        return ("changed", "reached")

    async def no_sleep(_s):
        return None

    extra = {} if kind_of is None else {"kind_of": kind_of}
    g = gate.Gate(
        v2.GATE_KEY, lookup=records.get, act=act_v1, send=lambda data, _addr: sent.append(data),
        wall_ms=lambda: clock.wall, mono=lambda: clock.mono, sleep=no_sleep, values=door, **extra,
    )
    clock.advance(gate.STARTING_S + 10)
    return g, sent, door, acted_v1


def _sign_with_own_gate(**kw) -> bytes:
    """A request built and signed with THIS file's copy of the gate module
    (each test file loads its own), with the shared test device's key."""
    import base64

    body = gate.control_body(
        device=v2.KITCHEN, t=v2.START_WALL_MS + 40_000, id="0f" * 16,
        entity=kw["entity"], action=kw["action"], v=kw.get("v", 2),
        value=kw.get("value", 0) if kw.get("v", 2) == 2 else None,
    )
    sig = gate.sign(v2.DEVICE_KEYS[v2.KITCHEN], gate.LABEL + body)
    return gate.with_sig(body, base64.b64encode(sig))


def _taken_then_changed(sent: list[bytes]) -> None:
    """Taken, then the result (the gate sends a result more than once)."""
    answers = [json.loads(d) for d in sent]
    assert answers[0]["kind"] == "taken"
    assert len(answers) > 1
    assert {a["kind"] for a in answers[1:]} == {"result"}
    assert {a["outcome"] for a in answers[1:]} == {"changed"}


def test_the_gate_judges_a_whole_device_by_the_kind_it_is_told():
    g, sent, door, _ = _gate(kind_of=_kind_told)
    asyncio.run(g.handle(_sign_with_own_gate(entity=WHOLE, action="level", value=40), v2.SOURCE))
    _taken_then_changed(sent)
    assert door.asked == [(WHOLE, "light", "level", 40)]
    assert door.acted[0][:4] == (WHOLE, "light", "level", 40)


def test_on_and_off_still_reach_a_whole_device_that_is_now_a_light():
    g, sent, _door, acted_v1 = _gate(kind_of=_kind_told)
    asyncio.run(g.handle(_sign_with_own_gate(entity=WHOLE, action="on", v=1), v2.SOURCE))
    _taken_then_changed(sent)
    assert acted_v1 == [(WHOLE, "light", "on")]


def test_without_being_told_the_gate_reads_the_kind_from_the_id_as_before():
    g, sent, door, _ = _gate()
    asyncio.run(g.handle(_sign_with_own_gate(entity=WHOLE, action="level", value=40), v2.SOURCE))
    assert door.asked == [(WHOLE, "switch", "level", 40)]
    g, sent, door, _ = _gate()
    asyncio.run(
        g.handle(_sign_with_own_gate(entity="light.living_lamp", action="level", value=40), v2.SOURCE)
    )
    assert door.asked == [("light.living_lamp", "light", "level", 40)]
