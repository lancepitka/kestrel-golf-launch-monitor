"""Pairing: both ends prove that they hold the same key before the link is used.

The PC connects to the capture unit, which listens (project notes 10.8). A unit that
accepted anyone on the network would take an update, which is code it then runs, from
anyone. So before the first frame each side proves that it knows the unit's pairing key,
without sending it:

    unit -> PC   MAGIC (8 bytes) + the unit's nonce (32)
    PC -> unit   the PC's nonce (32) + HMAC-SHA256(key, "pc" + unit nonce + PC nonce)
    unit -> PC   HMAC-SHA256(key, "unit" + unit nonce + PC nonce)

Every part has a fixed size, so nothing a stranger sends is buffered beyond 64 bytes.
Fresh nonces on both sides mean that a recorded exchange cannot be played back. A unit
that is not convinced closes the connection without answering.

The key is made by `packaging/pi/provision.sh` and typed into the PC app, so it is
forgiving about case, spaces and dashes (`normalise`).
"""

import asyncio
import hashlib
import hmac
import secrets

MAGIC = b"kestrel\x01"  # the last byte is this exchange's version
NONCE = 32
MAC = 32
# Letters and digits that cannot be mistaken for one another when read off a screen.
ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


class PairingError(ConnectionError):
    """The other end does not hold the same key, or does not speak this exchange."""


def normalise(key: str) -> bytes:
    """The key as both ends use it: upper case, without spaces or dashes."""
    return "".join(key.split()).replace("-", "").upper().encode()


def new_key(groups: int = 4) -> str:
    """A fresh key such as `K7QM-2XRD-9HPA-W4TE` (4 groups: about 79 bits)."""
    return "-".join("".join(secrets.choice(ALPHABET) for _ in range(4)) for _ in range(groups))


def _mac(key: bytes, side: bytes, unit_nonce: bytes, pc_nonce: bytes) -> bytes:
    return hmac.new(key, side + unit_nonce + pc_nonce, hashlib.sha256).digest()


async def challenge(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, key: str) -> None:
    """The unit's half. Returns once the PC has proved itself; raises PairingError if not.

    The caller bounds the time this may take.
    """
    secret = normalise(key)
    unit_nonce = secrets.token_bytes(NONCE)
    writer.write(MAGIC + unit_nonce)
    await writer.drain()
    answer = await reader.readexactly(NONCE + MAC)
    pc_nonce, proof = answer[:NONCE], answer[NONCE:]
    if not hmac.compare_digest(proof, _mac(secret, b"pc", unit_nonce, pc_nonce)):
        raise PairingError("it does not have this unit's pairing key")
    writer.write(_mac(secret, b"unit", unit_nonce, pc_nonce))
    await writer.drain()


async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, key: str) -> None:
    """The PC's half. Returns once the unit has proved itself; raises PairingError if not.

    The caller bounds the time this may take.
    """
    secret = normalise(key)
    opening = await reader.readexactly(len(MAGIC) + NONCE)
    if opening[: len(MAGIC)] != MAGIC:
        if opening[: len(MAGIC) - 1] == MAGIC[:-1]:
            raise PairingError("it is a kestrel capture unit with software of another age")
        raise PairingError("it is not a kestrel capture unit")
    unit_nonce = opening[len(MAGIC) :]
    pc_nonce = secrets.token_bytes(NONCE)
    writer.write(pc_nonce + _mac(secret, b"pc", unit_nonce, pc_nonce))
    await writer.drain()
    try:
        proof = await reader.readexactly(MAC)
    except asyncio.IncompleteReadError as exc:
        raise PairingError("it did not accept this PC's pairing key") from exc
    if not hmac.compare_digest(proof, _mac(secret, b"unit", unit_nonce, pc_nonce)):
        raise PairingError("it does not have the same pairing key")
