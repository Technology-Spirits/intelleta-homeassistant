"""The version 2 vectors: the same bytes the device's own tests use.

`home-control-vectors-v2.json` is a byte-for-byte copy of the contract's
`examples/home-control-vectors-v2.json` (the house rule: the two ends are
tested against the same bytes). Its keys are throw-away test keys whose
private halves no longer exist, so this file proves reading, verifying and
building answers; signing is tested with keys made here.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from conftest import load
from cryptography.hazmat.primitives.asymmetric import rsa

gate = load("gate")

VECTORS = json.loads(
    (Path(__file__).resolve().parent / "home-control-vectors-v2.json").read_text(encoding="utf-8")
)
WIRES = {m["name"]: m["wire"].encode("utf-8") for m in VECTORS["messages"]}
DEVICE_KEY = gate.load_public_key(VECTORS["device_pubkey"])
GATE_PUBLIC = gate.load_public_key(VECTORS["gate_pubkey"])
CONTROLS = [n for n in WIRES if n.startswith("control_")]
ANSWERS = [n for n in WIRES if not n.startswith("control_")]


def test_the_label_is_version_1s():
    assert VECTORS["label"] == gate.LABEL.decode("ascii")


def test_there_is_a_control_for_each_of_the_five_actions():
    actions = sorted(json.loads(WIRES[n])["action"] for n in CONTROLS)
    assert actions == sorted(gate.ACTIONS_V2)


@pytest.mark.parametrize("name", CONTROLS)
def test_every_version_2_control_is_read_and_verifies(name):
    req = gate.parse_control(WIRES[name])
    assert req is not None, name
    fields = json.loads(WIRES[name])
    assert (req.v, req.device, req.entity, req.action, req.value) == (
        2, VECTORS["device_id"], fields["entity"], fields["action"], fields["value"]
    )
    assert req.raw == WIRES[name]
    assert gate.verify(DEVICE_KEY, req.signed, req.sig)


@pytest.mark.parametrize("name", ANSWERS)
def test_the_gate_builds_each_answer_exactly_as_the_vector_reads(name):
    fields = json.loads(WIRES[name])
    extra = {k: fields[k] for k in ("limit_ms", "outcome", "why") if k in fields}
    body = gate.answer_body(fields["kind"], to=fields["to"], t=fields["t"], id=fields["id"],
                            v=fields["v"], **extra)
    signed, sig = gate.split_signed(WIRES[name])
    assert gate.LABEL + body == signed
    assert gate.verify(GATE_PUBLIC, signed, sig)
    assert gate.parse_control(WIRES[name]) is None, "a gate never takes an answer as a request"


def test_every_version_2_outcome_is_one_the_gate_can_answer():
    outcomes = {json.loads(WIRES[n])["outcome"] for n in ANSWERS if n.startswith("result")}
    assert outcomes == set(gate.OUTCOMES_V2)


def test_the_value_changed_after_signing_does_not_verify():
    req = gate.parse_control(VECTORS["refuse"]["refuse_signature"].encode("utf-8"))
    assert req is not None, "well formed; only its signature is wrong"
    assert not gate.verify(DEVICE_KEY, req.signed, req.sig)


def test_an_answer_signed_by_the_device_does_not_verify_as_the_gates():
    signed, sig = gate.split_signed(VECTORS["refuse"]["refuse_wrong_signer"].encode("utf-8"))
    assert not gate.verify(GATE_PUBLIC, signed, sig)


@pytest.mark.parametrize(
    "name",
    [n for n in VECTORS["refuse"] if n not in ("refuse_signature", "refuse_wrong_signer")],
)
def test_every_message_refused_by_its_shape_is_dropped(name):
    assert gate.parse_control(VECTORS["refuse"][name].encode("utf-8")) is None


def test_at_top_is_never_a_version_1_outcome():
    """`refuse_at_top_in_v1` is the device's to refuse; the gate never writes it."""
    assert "at_top" not in gate.OUTCOMES and "at_bottom" not in gate.OUTCOMES


def test_the_largest_legal_messages_are_the_contracts_sizes():
    sizes = VECTORS["largest_legal_sizes"]
    assert sizes["control"] == gate.LARGEST_CONTROL_V2
    for name, wire in VECTORS["largest_legal"].items():
        kind = json.loads(wire)["kind"]
        assert len(wire.encode("utf-8")) == sizes[kind], name
    for name in ("control", "control_temp"):
        req = gate.parse_control(VECTORS["largest_legal"][name].encode("utf-8"))
        assert req is not None and gate.verify(DEVICE_KEY, req.signed, req.sig), name


def test_the_vector_request_is_taken_and_answered_with_v_2():
    """The device's own bytes, through the whole gate."""
    sent: list[bytes] = []
    acted: list[tuple] = []

    class Values:
        def fits(self, *_a):
            return True

        async def act(self, *args):
            acted.append(args)
            return ("changed", "brightness 40")

    async def act_v1(*_a):
        raise AssertionError("a value request never goes down the version 1 road")

    async def no_sleep(_s):
        return None

    mono = [0.0]
    g = gate.Gate(
        rsa.generate_private_key(public_exponent=65537, key_size=2048),
        lookup={VECTORS["device_id"]: gate.device_record(
            VECTORS["device_pubkey"], ("light.living_lamp",), ("light.living_lamp",))}.get,
        act=act_v1, send=lambda d, _a: sent.append(d),
        wall_ms=lambda: 1764400000040, mono=lambda: mono[0], sleep=no_sleep, values=Values(),
    )
    mono[0] = gate.STARTING_S + 1
    asyncio.run(g.handle(WIRES["control_level"], ("192.168.1.50", 50123)))
    answers = [json.loads(d) for d in sent]
    assert [(a["kind"], a["v"]) for a in answers] == [("taken", 2)] + [("result", 2)] * 3
    assert answers[1]["outcome"] == "changed"
    assert acted == [("light.living_lamp", "light", "level", 40, gate.CONTROL_LIMIT_MS / 1000)]
