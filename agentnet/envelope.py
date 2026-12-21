"""Envelopes: the only thing that moves through the network. They carry no destination.

An envelope is sealed to an agent's encryption key X and detection key D. Anyone holding the detection
secret d can test the 2-byte view tag cheaply; only holders of X's secret (alone, or as a quorum) can open it.
"""
from __future__ import annotations

import time

from .crypto import G, ProofError, aead_open, aead_seal, gpow, hbytes, hhex, rand_scalar
from .wire import dumps, loads

MAX_TTL = 3600


def _aad(env: dict) -> bytes:
    return hbytes("env", env["v"], env["R"], env["tag"], env["exp"])


def env_id(env: dict) -> str:
    return hhex("envelope", env["R"], env["tag"], env["exp"], env["nonce"], env["ct"])


def seal(X: int, D: int, payload: dict, ttl: int = 600) -> dict:
    r = rand_scalar()
    env = {"v": 1, "R": gpow(G, r), "tag": hbytes("tag", gpow(D, r))[:2].hex(), "exp": int(time.time()) + min(ttl, MAX_TTL)}
    env["nonce"], env["ct"] = aead_seal(hbytes("key", gpow(X, r)), dumps(payload).encode(), _aad(env))
    env["id"] = env_id(env)
    return env


def well_formed(env: dict) -> bool:
    try:
        return (env["v"] == 1 and isinstance(env["R"], int) and isinstance(env["tag"], str) and len(env["tag"]) == 4
                and isinstance(env["nonce"], bytes) and isinstance(env["ct"], bytes) and len(env["ct"]) < 4_000_000
                and env["id"] == env_id(env))
    except (KeyError, TypeError):
        return False


def tag_matches(env: dict, d: int) -> bool:
    return hbytes("tag", gpow(env["R"], d))[:2].hex() == env["tag"]


def open_with_secret(env: dict, S: int) -> dict:
    """S = R^x, computed alone or combined from a quorum's decryption shares."""
    if env["exp"] < time.time():
        raise ProofError("envelope expired")
    return loads(aead_open(hbytes("key", S), env["nonce"], env["ct"], _aad(env)))


def aad_of(env: dict) -> bytes:
    return _aad(env)
