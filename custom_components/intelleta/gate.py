"""The gate: a device on the home network asks this integration to switch a
thing, and this integration alone decides.

A person says "Hi Andy, turn on Living lamp" to an Intelleta device. The
device sends one signed UDP datagram to this integration (`control`). The
integration checks who is asking and whether that device may switch that
thing, answers `taken` (or `refused`), asks Home Assistant to do it, watches
the thing's state really change, and answers `result`. Nothing about the
action passes through our cloud.

⛔ THIS IS THE ONLY GATE. The device's own list is a convenience for the voice
model; it decides nothing. A thing the customer did not share on the "Share
with Intelleta" screen cannot be touched, and a shared thing that is not on
the asking device's own list cannot be touched by that device. Both are tests.

The protection is two keys, never the secrecy of this format (this code is
public):

  * a device signs its request with its own identity key; this integration
    verifies it with the public half the account hands over on
    `GET /integration/devices`, and keeps the last copy it read, so a request
    is still judged correctly while the account cannot be reached;
  * this integration signs its answers with its own key pair (gate_key.py),
    whose public half the account hands to the devices.

Both are RSASSA-PSS, SHA-256, MGF1 SHA-256, 32-byte salt, over the label
`aqm-home-control/1` and a line feed, then the message's bytes up to its
signature field, closed with `}`.

Version 2 of the request carries a value (a light's level or colour, a fan's
speed, a blind's position, a thermostat's target, a player's volume, or a step
up or down). It is judged by the same checks in the same order; at step 9 and
10 the gate asks its values door (values.py) instead of the table below.
Version 1 is unchanged, byte for byte.

⚠ THIS MODULE IMPORTS NOTHING OF HOME ASSISTANT, so every rule here is tested
on any machine. `receiver.py` binds the UDP port and is the adapter between
this and Home Assistant's states and services.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import functools
import json
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Protocol

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

_LOGGER = logging.getLogger(__name__)

# ── The numbers. Each one is a named setting. ──────────────────────────────

# ⚠ HOW LONG THE GATE WATCHES FOR THE CHANGE before it answers not_changed.
# A placeholder until the bench proof measures a real number; the protocol
# allows 1000 to 30000.
CONTROL_LIMIT_MS = 8000

# The two clocks must agree to within this, and a device's requests must move
# forward in time.
CLOCK_WINDOW_MS = 30_000

# For this long after the gate starts it answers every request `starting`. It
# outlasts the clock window, so a request recorded just before a restart
# cannot be played back after it (the answer memory and the last time taken
# are lost on a restart).
STARTING_S = 30

# The answer memory: the last 32 requests, each kept 60 seconds. A repeat of a
# request in it is answered with its latest answer, byte for byte, and never
# acted on twice. It is kept per device (a request is known by its device and
# its id), a request still being acted on is never pushed out, and a request
# refused for its clock is not kept (a recording played back is refused by
# the clock every time, so it can never push a real request out).
MEMORY_SIZE = 32
MEMORY_S = 60

# After a signature fails, requests naming that device are not looked at for
# this long, so a neighbour cannot make the gate do unbounded key work under a
# real device's (public) id. An engineering default; the protocol names no
# number.
SIGNATURE_BACKOFF_S = 10

# A thing picked in the app a moment ago is on the device's list at once, but
# this gate reads the lists from the account only once a minute. So before a
# request is refused as "not on this device's list", the account is asked for
# the list once more. Bounded twice: by time, and the account is asked at most
# once in LIST_RECHECK_EVERY_S for one device, so a device that keeps asking
# for something it may not have costs nothing.
#
# ⛔ THE LOOK MUST END WELL INSIDE THE DEVICE'S WAIT, which is 1,000 ms from its
# first send for `taken` or `refused`, with NO re-ask before one of them
# arrives (the re-ask comes only after `taken`). 0.3.2 allowed 1.5 s on a wrong
# reading of that wait; on the owner's bench (2026-11-22) the account took
# about 1.7 s, the device gave up at 1.0 s and said Home Assistant had not
# answered, and the gate then took the request and switched the thing. A late
# `taken` is worse than a refusal, so:
#   * the device is answered within LIST_RECHECK_LIMIT_S, whatever the account
#     does: refused, if the look has not come back;
#   * a look that is too slow is NOT thrown away. It finishes on its own, and
#     the next request from that device (asking again a few seconds later) is
#     judged against the fresh list without asking the account again.
LIST_RECHECK_LIMIT_S = 0.6
LIST_RECHECK_EVERY_S = 5

# `result` is sent three times, at 0, 60 and 180 ms, so a lost datagram costs
# nothing.
RESULT_SENDS_MS = (0, 60, 180)

# The datagram limit, and the port a device listens on for the answer (the
# same port the gate listens on; a test holds the two equal).
MAX_DATAGRAM = 1280
DEVICE_PORT = 41846

LABEL = b"aqm-home-control/1\n"

# The kinds are the keys of `_SERVICES` below; a test holds them equal to the
# kinds a customer can share.
ACTIONS = ("on", "off", "open", "close", "lock", "unlock", "run")
OUTCOMES = ("changed", "not_changed")

# ── Version 2: a request that carries a value ──────────────────────────────
#
# One more field, `value` (an integer, always present, between `action` and
# `sig`), and five actions only version 2 carries. ⛔ The seven version 1
# actions are ALWAYS sent as version 1, so every gate ever shipped still
# switches: a version 2 request naming one of them is not a legal message and
# is dropped like any datagram out of shape. Each action's value has its own
# bound, read and refused, never clipped:
#   level  0..100   a percent: brightness, fan speed, cover position, volume
#   up     0        one step up, judged from the thing's present value
#   down   0        one step down
#   temp   0..1000  a thermostat's target, in tenths of a degree
#   color  1..12    a colour, by its number in the contract's table
# An answer carries the `v` of the request it answers. A version 2 result may
# also say `at_top` or `at_bottom`. Canonical form and signing are unchanged.
VALUE_BOUNDS: dict[str, tuple[int, int]] = {
    "level": (0, 100),
    "up": (0, 0),
    "down": (0, 0),
    "temp": (0, 1000),
    "color": (1, 12),
}
ACTIONS_V2 = tuple(VALUE_BOUNDS)
OUTCOMES_V2 = ("changed", "not_changed", "at_top", "at_bottom")
VERSIONS = (1, 2)

_FIELDS = {
    "control": ("v", "kind", "from", "t", "id", "entity", "action", "sig"),
    "control2": ("v", "kind", "from", "t", "id", "entity", "action", "value", "sig"),
    "taken": ("v", "kind", "to", "t", "id", "limit_ms", "sig"),
    "result": ("v", "kind", "to", "t", "id", "outcome", "sig"),
    "refused": ("v", "kind", "to", "t", "id", "why", "sig"),
}

_DEVICE_RE = re.compile(r"^aqm-[0-9A-F]{12}\Z")
_ID_RE = re.compile(r"^[0-9a-f]{32}\Z")
_ENTITY_RE = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+\Z")
_SIG_RE = re.compile(r"^[A-Za-z0-9+/]{342}==\Z")
_SIG_MARK = b',"sig":"'

_PSS = padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=32)

# Facts the account's client (api.py) and the key module (gate_key.py) also
# hold. Each module loads on its own, so they are written here too, and a test
# holds them equal.
KEY_BITS = 2048
MAX_PUBKEY_CHARS = 392
MAX_ENTITY_BYTES = 96

# The largest legal version 2 request: a 96-byte entity, a 5-letter action and
# a 4-digit value (temp 1000), or a 3-digit one with level and color. Version
# 1's largest is 587 bytes; one more field costs 11 bytes.
LARGEST_CONTROL_V2 = 598


# ── The wire: canonical form and signatures ────────────────────────────────


def _value(v: object) -> bytes:
    if isinstance(v, bool):
        raise ValueError("no booleans on this wire")
    if isinstance(v, int):
        return str(v).encode("ascii")
    if isinstance(v, str):
        if any(c in v for c in '"\\') or any(ord(c) < 0x20 or ord(c) == 0x7F for c in v):
            raise ValueError("strings on this wire carry no escapes")
        return b'"' + v.encode("utf-8") + b'"'
    raise ValueError(f"no {type(v).__name__} on this wire")


def _body(kind: str, values: dict) -> bytes:
    """The canonical bytes of a message without its signature, closed with `}`.

    These are exactly the bytes that are signed (after the label).
    """
    names = _FIELDS[kind][:-1]
    return (
        b"{"
        + b",".join(b'"' + n.encode("ascii") + b'":' + _value(values[n]) for n in names)
        + b"}"
    )


def control_body(
    *, device: str, t: int, id: str, entity: str, action: str,  # noqa: A002
    v: int = 1, value: int | None = None,
) -> bytes:
    """A request's canonical bytes. Version 1 carries no value; version 2
    always carries one."""
    fields = {"v": v, "kind": "control", "from": device, "t": t, "id": id,
              "entity": entity, "action": action}
    if v == 1 and value is None:
        return _body("control", fields)
    if v == 2 and value is not None:
        return _body("control2", {**fields, "value": value})
    raise ValueError("version 1 carries no value; version 2 always carries one")


def answer_body(kind: str, *, to: str, t: int, id: str, v: int = 1, **extra: object) -> bytes:  # noqa: A002
    """An answer's canonical bytes. It carries the `v` of the request it
    answers; the fields are the same in both versions."""
    if kind not in ("taken", "result", "refused"):
        raise ValueError(kind)
    if v not in VERSIONS:
        raise ValueError(f"no version {v}")
    return _body(kind, {"v": v, "kind": kind, "to": to, "t": t, "id": id, **extra})


def with_sig(body: bytes, sig_b64: bytes) -> bytes:
    """The wire bytes: the body with the signature as its last field."""
    return body[:-1] + _SIG_MARK + sig_b64 + b'"}'


def split_signed(wire: bytes) -> tuple[bytes, bytes]:
    """(what was signed, the raw signature) of any message on this wire.

    Raises ValueError for bytes that do not end in a signature field.
    """
    at = wire.rfind(_SIG_MARK)
    if at < 0 or not wire.endswith(b'"}'):
        raise ValueError("no signature field")
    sig_b64 = wire[at + len(_SIG_MARK):-2]
    try:
        sig = base64.b64decode(sig_b64, validate=True)
    except (binascii.Error, ValueError) as err:
        raise ValueError("signature is not base64") from err
    return LABEL + wire[:at] + b"}", sig


def sign(private_key: rsa.RSAPrivateKey, message: bytes) -> bytes:
    return private_key.sign(message, _PSS, hashes.SHA256())


def verify(public_key: rsa.RSAPublicKey, message: bytes, sig: bytes) -> bool:
    try:
        public_key.verify(sig, message, _PSS, hashes.SHA256())
    except (InvalidSignature, ValueError, TypeError):
        return False
    return True


def sign_answer(private_key: rsa.RSAPrivateKey, kind: str, **fields: object) -> bytes:
    body = answer_body(kind, **fields)
    return with_sig(body, base64.b64encode(sign(private_key, LABEL + body)))


@functools.lru_cache(maxsize=64)
def load_public_key(b64: str | None) -> rsa.RSAPublicKey | None:
    """An RSA-2048 public key from base64 DER SubjectPublicKeyInfo, else None."""
    if not isinstance(b64, str) or not 0 < len(b64) <= MAX_PUBKEY_CHARS:
        return None
    try:
        der = base64.b64decode(b64, validate=True)
        key = serialization.load_der_public_key(der)
    except (binascii.Error, ValueError, TypeError):
        return None
    if not isinstance(key, rsa.RSAPublicKey) or key.key_size != KEY_BITS:
        return None
    return key


@dataclass(frozen=True)
class Control:
    """A device's request, read whole and in canonical form."""

    device: str
    t: int
    id: str
    entity: str
    action: str
    sig: bytes
    signed: bytes
    raw: bytes
    # Version 2 only: the request's version and its value. A version 1
    # request reads v=1 and no value.
    v: int = 1
    value: int | None = None


class _Fields(list):
    """A JSON object's fields, in the order they came. Only an object reads
    as one: a top-level array of anything is not a message."""


def _no_duplicates(pairs: list) -> _Fields:
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError("a field given twice")
    return _Fields(pairs)


def _is_int(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def parse_control(data: bytes) -> Control | None:
    """The request in `data`, or None for anything out of shape.

    ⛔ READ, THEN REFUSE; NEVER CLIP. A field over its bound, a wrong type, a
    missing field, an extra field, fields out of order, whitespace or an
    escape: the whole datagram is dropped. The bytes are rebuilt from what was
    read and must equal what arrived.
    """
    if not isinstance(data, bytes | bytearray) or not 0 < len(data) <= MAX_DATAGRAM:
        return None
    data = bytes(data)
    try:
        pairs = json.loads(data.decode("utf-8"), object_pairs_hook=_no_duplicates)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(pairs, _Fields):
        return None
    names = [k for k, _ in pairs]
    f = dict(pairs)
    # The field list decides the version, and the version must say so: a
    # version 1 shape is v 1 and one of the seven actions; a version 2 shape
    # is v 2, one of the five value actions, and a value inside its bound.
    if names == list(_FIELDS["control"]):
        version, value = 1, None
        if not (_is_int(f["v"]) and f["v"] == 1 and f["action"] in ACTIONS):
            return None
    elif names == list(_FIELDS["control2"]):
        version, value = 2, f["value"]
        if not (
            _is_int(f["v"]) and f["v"] == 2
            and isinstance(f["action"], str) and f["action"] in VALUE_BOUNDS
            and _is_int(value)
            and VALUE_BOUNDS[f["action"]][0] <= value <= VALUE_BOUNDS[f["action"]][1]
        ):
            return None
    else:
        return None

    entity, sig = f["entity"], f["sig"]
    if not (
        f["kind"] == "control"
        and isinstance(f["from"], str) and _DEVICE_RE.match(f["from"])
        and _is_int(f["t"]) and 10**12 <= f["t"] < 10**13
        and isinstance(f["id"], str) and _ID_RE.match(f["id"])
        and isinstance(entity, str) and _ENTITY_RE.match(entity)
        and 3 <= len(entity.encode("utf-8")) <= MAX_ENTITY_BYTES
        and isinstance(sig, str) and _SIG_RE.match(sig)
    ):
        return None
    try:
        raw_sig = base64.b64decode(sig, validate=True)
    except (binascii.Error, ValueError):
        return None
    if len(raw_sig) != 256 or base64.b64encode(raw_sig).decode("ascii") != sig:
        return None

    body = control_body(
        device=f["from"], t=f["t"], id=f["id"], entity=entity, action=f["action"],
        v=version, value=value,
    )
    if with_sig(body, sig.encode("ascii")) != data:
        return None
    return Control(
        device=f["from"], t=f["t"], id=f["id"], entity=entity, action=f["action"],
        sig=raw_sig, signed=LABEL + body, raw=data, v=version, value=value,
    )


# ── The actions, by kind ───────────────────────────────────────────────────
#
# ⛔ A LOCK AND A COVER ARE NEVER SENT turn_on OR turn_off. In Home Assistant's
# generic road "off" on a lock means unlock and "on" opens a cover. Each kind
# is asked in its own words, for the action the person asked for.

_SERVICES: dict[str, dict[str, tuple[str, str]]] = {
    "light": {"on": ("light", "turn_on"), "off": ("light", "turn_off")},
    "switch": {"on": ("switch", "turn_on"), "off": ("switch", "turn_off")},
    "fan": {"on": ("fan", "turn_on"), "off": ("fan", "turn_off")},
    "cover": {"open": ("cover", "open_cover"), "close": ("cover", "close_cover")},
    "lock": {"lock": ("lock", "lock"), "unlock": ("lock", "unlock")},
    "climate": {"on": ("climate", "turn_on"), "off": ("climate", "turn_off")},
    "media_player": {"on": ("media_player", "turn_on"), "off": ("media_player", "turn_off")},
    "scene": {"run": ("scene", "turn_on"), "on": ("scene", "turn_on")},
}

_NO_STATE = ("unavailable", "unknown")


def service_for(kind: str, action: str) -> tuple[str, str] | None:
    """The Home Assistant service for this action on this kind, or None when
    the action does not fit the kind."""
    return _SERVICES.get(kind, {}).get(action)


def reached(kind: str, action: str, state: str | None) -> bool:
    """Whether the thing's state is what the action asked for.

    A cover or a lock that has started to move counts: for a slow curtain,
    "it is doing it" is the honest moment to say it is done.
    """
    if state is None or state in _NO_STATE:
        return False
    if kind in ("light", "switch", "fan"):
        return state == action
    if kind == "cover":
        return state in {"open": ("open", "opening"), "close": ("closed", "closing")}.get(action, ())
    if kind == "lock":
        return state in {"lock": ("locked", "locking"), "unlock": ("unlocked", "unlocking")}.get(action, ())
    if kind == "climate":
        return state != "off" if action == "on" else state == "off"
    if kind == "media_player":
        off = ("off", "standby")
        return state not in off if action == "on" else state in off
    return False


class Home(Protocol):
    """The three things the gate needs of Home Assistant (receiver.py)."""

    def state(self, entity: str) -> str | None: ...
    async def call(self, domain: str, service: str, entity: str) -> None: ...
    def watch(self, entity: str, callback: Callable[[str], None]) -> Callable[[], None]: ...


async def act_on(home: Home, entity: str, kind: str, action: str, limit_s: float) -> tuple[str, str]:
    """Do it, watch it, and say what happened: (outcome, the reason for the log).

    `changed` only when the state really reached what was asked (or, for a
    scene, Home Assistant ran it). `not_changed` when it did not in time, the
    thing is unavailable, or Home Assistant refused the call; the reason says
    which.
    """
    service = service_for(kind, action)
    if service is None:
        return "not_changed", "the action does not fit the kind"

    if kind == "scene":
        try:
            async with asyncio.timeout(limit_s):
                await home.call(*service, entity)
        except TimeoutError:
            return "not_changed", "not run in time"
        except Exception as err:  # noqa: BLE001
            return "not_changed", f"refused by Home Assistant: {err}"
        return "changed", "run"

    now = home.state(entity)
    if now is None or now == "unavailable":
        return "not_changed", "unavailable"
    if reached(kind, action, now):
        return "changed", f"already {now}"

    arrived = asyncio.Event()

    def on_change(new_state: str) -> None:
        if reached(kind, action, new_state):
            arrived.set()

    # Watched before the call, so a change during the call is not missed.
    unwatch = home.watch(entity, on_change)
    try:
        async with asyncio.timeout(limit_s):
            try:
                await home.call(*service, entity)
            except TimeoutError:
                raise
            except Exception as err:  # noqa: BLE001
                return "not_changed", f"refused by Home Assistant: {err}"
            if not reached(kind, action, home.state(entity)):
                await arrived.wait()
    except TimeoutError:
        return "not_changed", f"not in time (state {home.state(entity)})"
    finally:
        unwatch()
    return "changed", f"reached {home.state(entity)}"


# ── The rules ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class DeviceRecord:
    """What the gate holds for one device of the account."""

    key: rsa.RSAPublicKey
    control: frozenset[str]
    shared: frozenset[str]


def device_record(
    pubkey_b64: str | None, control: Iterable[str], shared: Iterable[str]
) -> DeviceRecord | None:
    """The gate's record of a device, or None when it holds no usable key for
    it (such a device is a stranger: dropped before any key work)."""
    key = load_public_key(pubkey_b64)
    if key is None:
        return None
    return DeviceRecord(key=key, control=frozenset(control), shared=frozenset(shared))


@dataclass(frozen=True)
class _Remembered:
    request: bytes
    answer: bytes
    at: float


Act = Callable[[str, str, str, float], Awaitable[tuple[str, str]]]
Recheck = Callable[[str], Awaitable["DeviceRecord | None"]]


class ValueDoor(Protocol):
    """The gate's door to values (values.Values on a real Home Assistant).

    `fits` is step 9 for a version 2 request: whether the thing, as it is in
    Home Assistant now, can take the action. `act` is step 10: do it, watch
    it, and say `changed`, `not_changed`, `at_top` or `at_bottom`."""

    def fits(self, entity: str, kind: str, action: str, value: int) -> bool: ...
    async def act(self, entity: str, kind: str, action: str, value: int,
                  limit_s: float) -> tuple[str, str]: ...


class Gate:
    """Judges each datagram in a fixed order and stops at the first failure.

    1. shape; 2. a device the gate holds a key for; 3. a repeat (answered from
    memory, never acted on twice); 4. the signature; 5. starting; 6. the clock,
    never backwards; 7. shared; 8. on this device's list (read once more from
    the account before it is refused, see LIST_RECHECK_EVERY_S); 9. the action
    fits the kind (version 2: the thing, as it is now, can take the value);
    10. take it, act, watch, answer, with the request's own `v`.

    Nothing before step 4 does any public-key work, and nothing is ever
    answered for a request whose signature did not verify.
    """

    def __init__(
        self,
        private_key: rsa.RSAPrivateKey,
        *,
        lookup: Callable[[str], DeviceRecord | None],
        act: Act,
        send: Callable[[bytes, tuple], None],
        wall_ms: Callable[[], int] = lambda: int(time.time() * 1000),
        mono: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        limit_ms: int = CONTROL_LIMIT_MS,
        log: logging.Logger = _LOGGER,
        recheck: Recheck | None = None,
        values: ValueDoor | None = None,
        kind_of: Callable[[str], str] | None = None,
    ) -> None:
        if not 1000 <= limit_ms <= 30000:
            raise ValueError("limit_ms must be 1000 to 30000")
        self._key = private_key
        self._lookup = lookup
        self._act = act
        self._send = send
        self._wall_ms = wall_ms
        self._mono = mono
        self._sleep = sleep
        self._limit_ms = limit_ms
        self._log = log
        # Version 2's door. Without one, every value request is refused
        # `action`: this gate cannot do it.
        self._values = values
        # What kind a thing is. The part of its id before the dot, unless the
        # home says otherwise: a whole device's id says `switch` whatever it
        # holds, and one that holds a light is judged as a light (0.4.1).
        self._kind_of = kind_of
        self._started = mono()
        # Known by (device, id): one device's id never shadows another's.
        self._memory: OrderedDict[tuple[str, str], _Remembered] = OrderedDict()
        self._acting: set[tuple[str, str]] = set()
        self._last_t: dict[str, int] = {}
        self._backoff_until: dict[str, float] = {}
        # Step 8's second look: the device's record read again from the
        # account, when the gate was given a way to ask.
        self._recheck = recheck
        self._rechecked_at: dict[str, float] = {}
        self._rechecking: set[tuple[str, str]] = set()
        # Looks still running after their request was answered, kept so they
        # are not dropped half done.
        self._late_looks: set[asyncio.Future] = set()

    # The memory ------------------------------------------------------------

    def _forget_old(self, now: float) -> None:
        for key, kept in list(self._memory.items()):
            if now - kept.at >= MEMORY_S and key not in self._acting:
                del self._memory[key]

    def _remember(self, req: Control, answer: bytes, at: float) -> None:
        key = (req.device, req.id)
        if key in self._memory:
            # A later answer to the same request: replaced where it stands.
            self._memory[key] = _Remembered(req.raw, answer, at)
            return
        while len(self._memory) >= MEMORY_SIZE:
            # The oldest one not still being acted on. With every slot busy
            # (32 actions at once) the memory grows rather than forget one.
            oldest = next((k for k in self._memory if k not in self._acting), None)
            if oldest is None:
                break
            del self._memory[oldest]
        self._memory[key] = _Remembered(req.raw, answer, at)

    # Answers ---------------------------------------------------------------

    def _answer(self, kind: str, req: Control, **extra: object) -> bytes:
        # An answer carries the `v` of the request it answers.
        return sign_answer(
            self._key, kind, to=req.device, t=self._wall_ms(), id=req.id, v=req.v, **extra
        )

    @staticmethod
    def _asked(req: Control) -> str:
        """What was asked, for the log: the action, and for version 2 its
        value. Never a name or an address."""
        return req.action if req.v == 1 else f"{req.action} {req.value}"

    def _refuse(self, req: Control, why: str, addr: tuple, now: float) -> None:
        answer = self._answer("refused", req, why=why)
        if why != "clock":
            self._remember(req, answer, now)
        self._send(answer, addr)
        self._log.info(
            "home control: %s asked %s %s: refused (%s)", req.device, self._asked(req), req.entity, why
        )

    def _kind(self, entity: str) -> str:
        own = entity.split(".", 1)[0]
        if self._kind_of is None:
            return own
        try:
            said = self._kind_of(entity)
        except Exception as err:  # noqa: BLE001 - a home that cannot say leaves the id's own
            self._log.debug("home control: the kind of %s could not be read (%r)", entity, err)
            return own
        return said if isinstance(said, str) and said in _SERVICES else own

    def _value_fits(self, req: Control, kind: str) -> bool:
        """Step 9 for version 2: judged from what the thing is now."""
        if self._values is None:
            return False
        try:
            return bool(self._values.fits(req.entity, kind, req.action, req.value))
        except Exception as err:  # noqa: BLE001 - a thing that cannot be read cannot take it
            self._log.debug("home control: %s could not be judged for %s (%r)", req.entity, req.action, err)
            return False

    async def _read_again(self, req: Control, now: float) -> DeviceRecord | None:
        """The device's record as the account has it NOW, or None when it was
        not asked (no way to ask, or asked for this device a moment ago) or
        did not answer in time. A look that did not answer in time is left to
        finish: what it brings is there for the device's next request."""
        if self._recheck is None:
            return None
        last = self._rechecked_at.get(req.device)
        if last is not None and now - last < LIST_RECHECK_EVERY_S:
            return None
        self._rechecked_at[req.device] = now
        key = (req.device, req.id)
        self._rechecking.add(key)
        try:
            look = asyncio.ensure_future(self._recheck(req.device))
            done, _pending = await asyncio.wait({look}, timeout=LIST_RECHECK_LIMIT_S)
            if not done:
                self._late_looks.add(look)
                look.add_done_callback(self._late_look_done)
                self._log.info(
                    "home control: the account did not answer about %s's list within %d ms; "
                    "refused now, and the answer is kept for its next request",
                    req.device, int(LIST_RECHECK_LIMIT_S * 1000),
                )
                return None
            return look.result()
        except Exception as err:  # noqa: BLE001 - a second look that fails is no look
            self._log.debug("home control: %s's list could not be read again (%r)", req.device, err)
            return None
        finally:
            self._rechecking.discard(key)

    def _late_look_done(self, look: asyncio.Future) -> None:
        self._late_looks.discard(look)
        if not look.cancelled() and look.exception() is not None:
            self._log.debug("home control: a late look at a list failed (%r)", look.exception())

    # The order of checks ---------------------------------------------------

    def screen(self, data: bytes, source: tuple) -> tuple[Control, DeviceRecord] | None:
        """Steps 1 and 2, at once and without any key work: the request and
        the gate's record of its device, or None (dropped)."""
        req = parse_control(data)                                      # 1. shape
        if req is None:
            self._log.debug("home control: dropped a datagram out of shape from %s", source[0])
            return None
        record = self._lookup(req.device)                              # 2. not a stranger
        if record is None:
            self._log.debug("home control: dropped a request naming %s, a device with no key here", req.device)
            return None
        return req, record

    async def handle(self, data: bytes, source: tuple) -> None:
        """One datagram from `source` (address, port)."""
        screened = self.screen(data, source)
        if screened is not None:
            await self.handle_request(*screened, source)

    async def handle_request(self, req: Control, record: DeviceRecord, source: tuple) -> None:
        """Steps 3 to 10, for a request `screen` let through."""
        # Answers go to the request's source address, on the device's port.
        addr = (source[0], DEVICE_PORT)

        now = self._mono()
        self._forget_old(now)
        kept = self._memory.get((req.device, req.id))                  # 3. a repeat
        if kept is not None:
            if kept.request == req.raw:
                self._send(kept.answer, addr)
                self._log.debug("home control: %s repeated %s; answered again", req.device, req.id)
            else:
                self._log.debug("home control: %s reused %s with other bytes; dropped", req.device, req.id)
            return
        if (req.device, req.id) in self._rechecking:
            # The device asked again while its list is being read once more:
            # the one answer is on its way.
            self._log.debug("home control: %s repeated %s during the second look; dropped", req.device, req.id)
            return

        if self._backoff_until.get(req.device, 0.0) > now:             # 4. the signature
            self._log.debug("home control: %s is in its back-off; dropped", req.device)
            return
        if not verify(record.key, req.signed, req.sig):
            self._backoff_until[req.device] = now + SIGNATURE_BACKOFF_S
            self._log.warning(
                "home control: a request naming %s from %s failed its signature; "
                "nothing done, and that device is ignored for %d s",
                req.device, source[0], SIGNATURE_BACKOFF_S,
            )
            return

        if now - self._started < STARTING_S:                           # 5. starting
            self._refuse(req, "starting", addr, now)
            return

        wall = self._wall_ms()                                         # 6. the clock
        last = self._last_t.get(req.device)
        if abs(wall - req.t) > CLOCK_WINDOW_MS or (last is not None and req.t <= last):
            self._refuse(req, "clock", addr, now)
            return

        if req.entity not in record.shared:                            # 7. shared
            self._refuse(req, "not_shared", addr, now)
            return

        if req.entity not in record.control:                           # 8. on this device's list
            again = await self._read_again(req, now)
            if again is None or req.entity not in again.control or req.entity not in again.shared:
                self._refuse(req, "not_on_list", addr, now)
                return
            self._log.info(
                "home control: %s's list was read again from the account; %s is on it now",
                req.device, req.entity,
            )

        kind = self._kind(req.entity)                                  # 9. the action fits
        if req.v == 1:
            fitting = service_for(kind, req.action) is not None
        else:
            fitting = self._value_fits(req, kind)
        if not fitting:
            self._refuse(req, "action", addr, now)
            return

        self._last_t[req.device] = req.t                               # 10. take it
        taken = self._answer("taken", req, limit_ms=self._limit_ms)
        key = (req.device, req.id)
        self._acting.add(key)
        self._remember(req, taken, now)
        self._send(taken, addr)

        limit_s = self._limit_ms / 1000
        try:
            if req.v == 1:
                outcome, detail = await self._act(req.entity, kind, req.action, limit_s)
            else:
                outcome, detail = await self._values.act(
                    req.entity, kind, req.action, req.value, limit_s
                )
        except Exception as err:  # noqa: BLE001
            outcome, detail = "not_changed", f"error: {err}"
        finally:
            self._acting.discard(key)
        if outcome not in (OUTCOMES if req.v == 1 else OUTCOMES_V2):
            outcome, detail = "not_changed", f"no outcome ({outcome})"

        result = self._answer("result", req, outcome=outcome)
        # The result replaces `taken` as this request's latest answer, kept
        # from when the request first came.
        self._remember(req, result, now)
        self._log.info(
            "home control: %s asked %s %s: %s (%s)", req.device, self._asked(req), req.entity, outcome, detail
        )

        sent_at = 0
        for at_ms in RESULT_SENDS_MS:
            if at_ms > sent_at:
                await self._sleep((at_ms - sent_at) / 1000)
                sent_at = at_ms
            self._send(result, addr)
