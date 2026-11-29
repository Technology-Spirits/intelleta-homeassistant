"""Version 2 of the home-control request: a `control` that carries a value.

Version 2 adds one field, `value` (an integer, always present, between `action`
and `sig`), and five actions that only version 2 carries: `level`, `up`,
`down`, `temp`, `color`. The seven version 1 actions are always sent as
version 1, so a version 2 request naming one of them is not a legal message.
An answer carries the `v` of the request it answers. Canonical form and
signing are unchanged.

Version 1 is untouched: its own tests (test_gate_wire.py) and its vectors are
not edited by this file.
"""

from __future__ import annotations

import base64
import json

import pytest
from conftest import load
from cryptography.hazmat.primitives.asymmetric import rsa

gate = load("gate")

DEVICE = "aqm-A1B2C3D4E5F6"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
T = 1763658000000
ID = "000102030405060708090a0b0c0d0e0f"


def v2(action="level", value=40, entity="light.living_lamp") -> bytes:
    body = gate.control_body(
        device=DEVICE, t=T, id=ID, entity=entity, action=action, v=2, value=value
    )
    return gate.with_sig(body, base64.b64encode(gate.sign(KEY, gate.LABEL + body)))


def _raw(action: str, value_text: str, entity: str = "light.living_lamp", v: str = "2") -> bytes:
    """A version 2 request written by hand, with a real signature over it, so
    the only thing wrong with it is what the test puts there."""
    body = (
        '{"v":' + v + ',"kind":"control","from":"' + DEVICE + '","t":' + str(T)
        + ',"id":"' + ID + '","entity":"' + entity + '","action":"' + action
        + '","value":' + value_text + "}"
    ).encode("utf-8")
    return gate.with_sig(body, base64.b64encode(gate.sign(KEY, gate.LABEL + body)))


# ── the shape ───────────────────────────────────────────────────────────────


def test_the_value_sits_between_action_and_sig():
    body = gate.control_body(
        device=DEVICE, t=T, id=ID, entity="light.living_lamp", action="level", v=2, value=40
    )
    assert body == (
        b'{"v":2,"kind":"control","from":"aqm-A1B2C3D4E5F6","t":1763658000000,'
        b'"id":"000102030405060708090a0b0c0d0e0f","entity":"light.living_lamp",'
        b'"action":"level","value":40}'
    )


def test_a_version_1_body_is_built_exactly_as_before():
    body = gate.control_body(device=DEVICE, t=T, id=ID, entity="light.living_lamp", action="on")
    assert body == (
        b'{"v":1,"kind":"control","from":"aqm-A1B2C3D4E5F6","t":1763658000000,'
        b'"id":"000102030405060708090a0b0c0d0e0f","entity":"light.living_lamp","action":"on"}'
    )


@pytest.mark.parametrize(
    ("action", "value"),
    [
        ("level", 0), ("level", 40), ("level", 100),
        ("up", 0), ("down", 0),
        ("temp", 0), ("temp", 215), ("temp", 1000),
        ("color", 1), ("color", 12),
    ],
)
def test_a_legal_version_2_request_is_read(action, value):
    wire = v2(action, value)
    req = gate.parse_control(wire)
    assert req is not None
    assert (req.v, req.action, req.value) == (2, action, value)
    assert req.raw == wire
    assert gate.verify(KEY.public_key(), req.signed, req.sig)


def test_a_version_1_request_reads_as_version_1_with_no_value():
    body = gate.control_body(device=DEVICE, t=T, id=ID, entity="light.living_lamp", action="on")
    wire = gate.with_sig(body, base64.b64encode(gate.sign(KEY, gate.LABEL + body)))
    req = gate.parse_control(wire)
    assert (req.v, req.value) == (1, None)


# ── not a legal message: dropped ────────────────────────────────────────────


@pytest.mark.parametrize("action", ["on", "off", "open", "close", "lock", "unlock", "run"])
def test_a_version_2_request_with_a_version_1_action_is_dropped(action):
    assert gate.parse_control(_raw(action, "0")) is None


@pytest.mark.parametrize(
    ("action", "value_text"),
    [
        ("level", "101"), ("level", "-1"),
        ("up", "1"), ("down", "20"), ("up", "-1"),
        ("temp", "1001"), ("temp", "-5"),
        ("color", "0"), ("color", "13"),
    ],
)
def test_a_value_over_its_bound_is_dropped_never_clipped(action, value_text):
    assert gate.parse_control(_raw(action, value_text)) is None


@pytest.mark.parametrize(
    "value_text",
    ['"40"', "40.0", "4e1", "true", "null", "040", "-0", "[40]"],
)
def test_a_value_that_is_not_a_plain_integer_is_dropped(value_text):
    assert gate.parse_control(_raw("level", value_text)) is None


def test_an_action_no_version_knows_is_dropped():
    assert gate.parse_control(_raw("toggle", "0")) is None
    assert gate.parse_control(_raw("set", "40")) is None


def test_a_version_2_request_without_its_value_is_dropped():
    wire = v2().decode("utf-8").replace(',"value":40', "")
    assert gate.parse_control(wire.encode("utf-8")) is None


def test_the_value_out_of_its_place_is_dropped():
    wire = v2().decode("utf-8").replace('"action":"level","value":40', '"value":40,"action":"level"')
    assert gate.parse_control(wire.encode("utf-8")) is None


def test_a_version_1_request_carrying_a_value_is_dropped():
    assert gate.parse_control(_raw("on", "0", v="1")) is None
    assert gate.parse_control(_raw("level", "40", v="1")) is None


def test_a_version_1_shape_with_a_version_2_action_is_dropped():
    body = (
        '{"v":1,"kind":"control","from":"' + DEVICE + '","t":' + str(T)
        + ',"id":"' + ID + '","entity":"light.living_lamp","action":"level"}'
    ).encode("utf-8")
    wire = gate.with_sig(body, base64.b64encode(gate.sign(KEY, gate.LABEL + body)))
    assert gate.parse_control(wire) is None


@pytest.mark.parametrize("v", ["3", "0", "2.0", "true", '"2"'])
def test_any_other_version_is_dropped(v):
    assert gate.parse_control(_raw("level", "40", v=v)) is None


def test_whitespace_in_a_version_2_request_is_dropped():
    wire = v2().decode("utf-8").replace('"value":40', '"value": 40')
    assert gate.parse_control(wire.encode("utf-8")) is None


def test_a_value_given_twice_is_dropped():
    wire = v2().decode("utf-8").replace('"value":40', '"value":40,"value":40')
    assert gate.parse_control(wire.encode("utf-8")) is None


def test_bytes_changed_after_signing_still_parse_but_do_not_verify():
    wire = v2("level", 40).replace(b'"value":40', b'"value":90')
    req = gate.parse_control(wire)
    assert req is not None
    assert not gate.verify(KEY.public_key(), req.signed, req.sig)


# ── answers carry the version of the request ────────────────────────────────


def test_an_answer_to_version_2_carries_v_2():
    for kind, extra in (
        ("taken", {"limit_ms": 8000}),
        ("result", {"outcome": "changed"}),
        ("refused", {"why": "action"}),
    ):
        body = gate.answer_body(kind, to=DEVICE, t=T, id=ID, v=2, **extra)
        assert body.startswith(b'{"v":2,"kind":"' + kind.encode() + b'",')


@pytest.mark.parametrize("outcome", ["at_top", "at_bottom"])
def test_the_two_new_outcomes_are_written_on_a_version_2_result(outcome):
    body = gate.answer_body("result", to=DEVICE, t=T, id=ID, v=2, outcome=outcome)
    assert json.loads(body)["outcome"] == outcome


def test_an_answer_built_without_a_version_is_version_1_as_before():
    body = gate.answer_body("result", to=DEVICE, t=T, id=ID, outcome="changed")
    assert body == (
        b'{"v":1,"kind":"result","to":"aqm-A1B2C3D4E5F6","t":1763658000000,'
        b'"id":"000102030405060708090a0b0c0d0e0f","outcome":"changed"}'
    )


def test_the_largest_legal_version_2_request_fits_a_datagram():
    sig = b"A" * 344
    largest = max(
        len(gate.with_sig(gate.control_body(
            device="aqm-" + "F" * 12, t=9_999_999_999_999, id="f" * 32,
            entity="a" * 47 + "." + "b" * 48, action=action, v=2, value=value,
        ), sig))
        for action, value in (("level", 100), ("temp", 1000), ("color", 12), ("down", 0))
    )
    assert largest == gate.LARGEST_CONTROL_V2 <= gate.MAX_DATAGRAM
