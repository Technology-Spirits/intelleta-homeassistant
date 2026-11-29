"""The gate's rules for version 2, a request that carries a value.

Every check of the order runs for version 2 in the same order as for version
1, and stops at the first that fails. The two owner rulings proven by test for
version 1 are proven again here: a thing that is not shared is refused, and a
shared thing that is not on the asking device's own list is refused. An
answer carries the `v` of the request it answers.

Whether the thing can take the value is judged from what the thing is in Home
Assistant now (values.py); here that door is a fake that says yes or no.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging

import pytest
from conftest import load
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

gate = load("gate")

KITCHEN = "aqm-A1B2C3D4E5F6"
BEDROOM = "aqm-0000000000B2"
SOURCE = ("192.168.1.50", 50123)
START_WALL_MS = 1_763_658_000_000


def _b64_public(private) -> str:
    return base64.b64encode(
        private.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    ).decode("ascii")


DEVICE_KEYS = {
    KITCHEN: rsa.generate_private_key(public_exponent=65537, key_size=2048),
    BEDROOM: rsa.generate_private_key(public_exponent=65537, key_size=2048),
}
STRANGER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
GATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
GATE_PUBLIC = gate.load_public_key(_b64_public(GATE_KEY))

SHARED = {"light.living_lamp", "light.floor", "cover.curtain", "climate.hall", "switch.kettle"}
LISTS = {
    KITCHEN: ("light.living_lamp", "cover.curtain", "climate.hall", "switch.kettle"),
    BEDROOM: ("light.floor",),
}


def control(device=KITCHEN, *, t=None, id="0f" * 16, entity="light.living_lamp",
            action="level", value=40, v=2, key=None) -> bytes:
    body = gate.control_body(
        device=device, t=START_WALL_MS + 40_000 if t is None else t, id=id,
        entity=entity, action=action, v=v, value=value if v == 2 else None,
    )
    sig = gate.sign(key or DEVICE_KEYS[device], gate.LABEL + body)
    return gate.with_sig(body, base64.b64encode(sig))


class FakeValues:
    """The values door: says whether a thing can take it, and does it."""

    def __init__(self, outcome=("changed", "brightness 40"), can=True) -> None:
        self.outcome = outcome
        self.can = can
        self.asked: list[tuple] = []
        self.acted: list[tuple] = []

    def fits(self, entity, kind, action, value):
        self.asked.append((entity, kind, action, value))
        return self.can(entity, kind, action, value) if callable(self.can) else self.can

    async def act(self, entity, kind, action, value, limit_s):
        self.acted.append((entity, kind, action, value, limit_s))
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


class Clock:
    def __init__(self) -> None:
        self.wall = START_WALL_MS
        self.mono = 1000.0

    def advance(self, seconds: float) -> None:
        self.wall += int(seconds * 1000)
        self.mono += seconds


class Harness:
    def __init__(self, *, values=None, started=True, shared=SHARED, lists=LISTS,
                 recheck=None, no_values=False) -> None:
        self.clock = Clock()
        self.sent: list[tuple[bytes, tuple]] = []
        self.acted_v1: list[tuple] = []
        self.values = None if no_values else (values or FakeValues())
        records = {
            device: gate.device_record(_b64_public(DEVICE_KEYS[device]), lists[device], shared)
            for device in lists
        }

        async def act(entity, kind, action, limit_s):
            self.acted_v1.append((entity, kind, action, limit_s))
            return ("changed", f"reached {action}")

        async def no_sleep(_s):
            return None

        self.gate = gate.Gate(
            GATE_KEY,
            lookup=records.get,
            act=act,
            send=lambda data, addr: self.sent.append((data, addr)),
            wall_ms=lambda: self.clock.wall,
            mono=lambda: self.clock.mono,
            sleep=no_sleep,
            recheck=recheck,
            values=self.values,
        )
        if started:
            self.clock.advance(gate.STARTING_S + 10)

    def handle(self, data: bytes, addr=SOURCE) -> None:
        asyncio.run(self.gate.handle(data, addr))

    def answers(self) -> list[dict]:
        out = []
        for data, _addr in self.sent:
            signed, sig = gate.split_signed(data)
            assert gate.verify(GATE_PUBLIC, signed, sig), "every answer is signed by the gate"
            out.append(json.loads(data))
        return out

    @property
    def acted(self) -> list[tuple]:
        return [] if self.values is None else self.values.acted


def _refusal(h: Harness) -> str:
    [answer] = h.answers()
    assert answer["kind"] == "refused"
    assert answer["v"] == 2, "an answer carries the v of the request"
    assert h.acted == [] and h.acted_v1 == [], "a refusal never acts"
    return answer["why"]


# ── the two owner rulings, again for version 2 ──────────────────────────────


def test_v2_an_unshared_thing_is_refused():
    """On the device's list, but the customer no longer shares it."""
    h = Harness(shared=SHARED - {"light.living_lamp"})
    h.handle(control(entity="light.living_lamp"))
    assert _refusal(h) == "not_shared"


def test_v2_a_thing_never_shared_is_refused_even_if_the_list_names_it():
    lists = dict(LISTS)
    lists[KITCHEN] = LISTS[KITCHEN] + ("fan.never_shared",)
    h = Harness(lists=lists)
    h.handle(control(entity="fan.never_shared", action="up", value=0))
    assert _refusal(h) == "not_shared"


def test_v2_a_shared_thing_that_is_not_on_the_asking_devices_list_is_refused():
    """light.floor is shared and on the bedroom device's list, not the kitchen's."""
    h = Harness()
    h.handle(control(KITCHEN, entity="light.floor"))
    assert _refusal(h) == "not_on_list"

    h.sent.clear()
    h.handle(control(BEDROOM, id="ab" * 16, entity="light.floor"))
    assert h.answers()[0]["kind"] == "taken"


def test_v2_a_thing_picked_a_moment_ago_is_taken_after_one_more_look():
    async def recheck(device):
        return gate.device_record(
            _b64_public(DEVICE_KEYS[device]), LISTS[device] + ("light.floor",), SHARED
        )

    h = Harness(recheck=recheck)
    h.handle(control(KITCHEN, entity="light.floor"))
    assert h.answers()[0]["kind"] == "taken"


# ── the order of checks, for version 2 ──────────────────────────────────────


def test_v2_a_bad_signature_gets_no_answer(caplog):
    h = Harness()
    with caplog.at_level(logging.WARNING):
        h.handle(control(key=STRANGER_KEY))
    assert h.sent == []
    assert h.acted == []
    assert h.values.asked == [], "nothing is asked of Home Assistant for an unverified request"


def test_v2_a_stranger_is_dropped_before_any_key_work(monkeypatch):
    h = Harness()

    def no_key_work(*_a):
        raise AssertionError("public-key work for a device the gate holds no key for")

    monkeypatch.setattr(gate, "verify", no_key_work)
    h.handle(control("aqm-FFFFFFFFFFFF", key=STRANGER_KEY))
    assert h.sent == []


def test_v2_for_the_first_30_seconds_the_gate_answers_starting():
    h = Harness(started=False)
    h.handle(control(t=h.clock.wall))
    assert _refusal(h) == "starting"


@pytest.mark.parametrize("skew_ms", [30_001, -30_001])
def test_v2_a_clock_more_than_30_seconds_out_is_refused(skew_ms):
    h = Harness()
    h.handle(control(t=h.clock.wall + skew_ms))
    assert _refusal(h) == "clock"


def test_v2_a_request_older_than_one_already_taken_is_refused():
    h = Harness()
    h.handle(control(id="01" * 16, t=h.clock.wall))
    h.sent.clear()
    h.handle(control(id="02" * 16, t=h.clock.wall - 1))
    assert _refusal_after_take(h) == "clock"


def _refusal_after_take(h: Harness) -> str:
    [answer] = h.answers()
    assert answer["kind"] == "refused"
    assert answer["v"] == 2
    return answer["why"]


def test_the_clock_is_one_line_for_both_versions():
    """A version 1 request taken moves the device's last time for version 2
    too: a recording cannot be played back under the other version."""
    h = Harness()
    h.handle(control(id="01" * 16, t=h.clock.wall, v=1, action="on"))
    h.sent.clear()
    h.handle(control(id="02" * 16, t=h.clock.wall - 1))
    assert _refusal_after_take(h) == "clock"


def test_v2_a_repeat_acts_once_and_gets_the_same_bytes():
    h = Harness()
    request = control()
    h.handle(request)
    first = list(h.sent)
    h.handle(request)
    h.handle(request)
    assert len(h.acted) == 1
    result = first[-1][0]
    assert json.loads(result)["kind"] == "result"
    assert [d for d, _ in h.sent[len(first):]] == [result, result]


def test_the_same_id_under_the_other_version_is_dropped():
    h = Harness()
    h.handle(control(v=1, action="on"))
    sent = len(h.sent)
    h.handle(control(v=2))
    assert len(h.sent) == sent, "same device, same id, other bytes: dropped"
    assert h.acted == []


def test_the_same_id_with_another_value_is_dropped():
    h = Harness()
    h.handle(control(value=40))
    sent = len(h.sent)
    h.handle(control(value=90))
    assert len(h.sent) == sent
    assert len(h.acted) == 1


# ── step 9: can the thing take it, as it is now ─────────────────────────────


def test_a_thing_that_cannot_take_the_value_now_is_refused_action():
    values = FakeValues(can=False)
    h = Harness(values=values)
    h.handle(control(entity="light.living_lamp", action="color", value=1))
    assert _refusal(h) == "action"
    assert values.asked == [("light.living_lamp", "light", "color", 1)]


def test_step_9_is_judged_after_shared_and_on_the_list():
    values = FakeValues(can=False)
    h = Harness(values=values, shared=SHARED - {"light.living_lamp"})
    h.handle(control())
    assert _refusal(h) == "not_shared"
    assert values.asked == [], "an unshared thing is never looked at"


def test_a_gate_with_no_values_door_refuses_every_value_action():
    h = Harness(no_values=True)
    h.handle(control())
    assert _refusal(h) == "action"


def test_a_values_door_that_fails_while_judging_is_a_refusal_not_an_error():
    def broken(*_a):
        raise RuntimeError("no state")

    h = Harness(values=FakeValues(can=broken))
    h.handle(control())
    assert _refusal(h) == "action"


# ── step 10: taken, acted on with the value, answered with v 2 ──────────────


def test_v2_taken_then_result_each_carry_v_2_and_the_value_reaches_home_assistant():
    h = Harness()
    h.handle(control(entity="climate.hall", action="temp", value=215))
    kinds = [(a["kind"], a["v"]) for a in h.answers()]
    assert kinds == [("taken", 2)] + [("result", 2)] * 3
    assert h.answers()[1]["outcome"] == "changed"
    assert h.acted == [("climate.hall", "climate", "temp", 215, gate.CONTROL_LIMIT_MS / 1000)]
    assert h.acted_v1 == [], "a value request never goes down the version 1 road"


@pytest.mark.parametrize("outcome", ["at_top", "at_bottom", "not_changed"])
def test_v2_the_outcomes_of_version_2_are_answered_as_they_are(outcome):
    h = Harness(values=FakeValues(outcome=(outcome, "detail")))
    h.handle(control(action="up", value=0))
    assert h.answers()[1]["outcome"] == outcome


def test_v2_an_outcome_no_version_knows_is_answered_not_changed():
    h = Harness(values=FakeValues(outcome=("done!", "detail")))
    h.handle(control())
    assert h.answers()[1]["outcome"] == "not_changed"


def test_v2_an_error_while_acting_is_answered_not_changed():
    h = Harness(values=FakeValues(outcome=RuntimeError("boom")))
    h.handle(control())
    assert h.answers()[1]["outcome"] == "not_changed"


def test_a_version_1_request_is_answered_with_v_1_and_never_asks_the_values_door():
    h = Harness()
    h.handle(control(v=1, action="on"))
    assert [a["v"] for a in h.answers()] == [1, 1, 1, 1]
    assert h.values.asked == [] and h.values.acted == []
    assert h.acted_v1 == [("light.living_lamp", "light", "on", gate.CONTROL_LIMIT_MS / 1000)]


def test_a_version_1_act_that_says_at_top_is_still_not_changed():
    """The new outcomes exist only on version 2 answers."""
    h = Harness()

    async def act(*_a):
        return ("at_top", "detail")

    h.gate._act = act
    h.handle(control(v=1, action="on"))
    assert h.answers()[1]["outcome"] == "not_changed"


def test_v2_one_log_line_per_request_with_no_name_or_address(caplog):
    h = Harness()
    with caplog.at_level(logging.INFO):
        h.handle(control(entity="cover.curtain", action="level", value=70))
    lines = [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]
    assert len(lines) == 1
    assert KITCHEN in lines[0] and "cover.curtain" in lines[0] and "level 70" in lines[0]
    assert SOURCE[0] not in lines[0]


def test_v2_a_refusal_is_one_log_line_too(caplog):
    h = Harness(values=FakeValues(can=False))
    with caplog.at_level(logging.INFO):
        h.handle(control(action="color", value=3))
    lines = [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]
    assert len(lines) == 1
    assert "refused (action)" in lines[0] and "color 3" in lines[0]
