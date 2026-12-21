"""Cryptographic primitives. All group math is in a 2048-bit prime-order group with 256-bit exponents.

Everything here is deterministic given its randomness, and has no network or storage side effects.
"""
from __future__ import annotations

import hashlib
import json
import secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .params import G, P, Q


class ProofError(Exception):
    """A signature, proof or share failed to verify."""


def gpow(base: int, e: int) -> int:
    return pow(base, e % Q, P)


# --------------------------------------------------------------------------- canonical hashing
def _enc(x):
    if isinstance(x, bool):
        return "t" if x else "f"
    if isinstance(x, int):
        return "i" + format(x, "x") if x >= 0 else "-" + format(-x, "x")
    if isinstance(x, bytes):
        return "b" + x.hex()
    if isinstance(x, str):
        return "s" + x
    if x is None:
        return "n"
    if isinstance(x, float):
        return "f" + repr(x)
    if isinstance(x, (list, tuple)):
        return [_enc(v) for v in x]
    if isinstance(x, dict):
        return {str(k): _enc(v) for k, v in x.items()}
    raise TypeError(f"cannot hash {type(x).__name__}")


def hbytes(*parts) -> bytes:
    """SHA-256 of a canonical encoding: int/str/bytes never collide, dict order never matters."""
    return hashlib.sha256(json.dumps(_enc(list(parts)), sort_keys=True, separators=(",", ":")).encode()).digest()


def hhex(*parts) -> str:
    return hbytes(*parts).hex()


def hq(*parts) -> int:
    return int.from_bytes(hbytes(*parts), "big") % Q


def rand_scalar() -> int:
    return secrets.randbelow(Q - 1) + 1


def keygen() -> tuple[int, int]:
    x = rand_scalar()
    return x, gpow(G, x)


def address_of(X: int) -> str:
    """An agent's address is a hash of its public key. Location never enters it."""
    return "agt:" + hbytes("agent-address", X)[:12].hex()


# --------------------------------------------------------------------------- secret sharing
def poly_deal(secret: int, t: int, ids: list[int]) -> tuple[dict[int, int], list[int]]:
    """Shamir shares of `secret` for `ids`, plus Feldman commitments g^a_k to the polynomial."""
    coeffs = [secret % Q] + [secrets.randbelow(Q) for _ in range(t - 1)]
    shares = {i: sum(c * pow(i, k, Q) for k, c in enumerate(coeffs)) % Q for i in ids}
    return shares, [gpow(G, c) for c in coeffs]


def feldman_eval(commits: list[int], i: int) -> int:
    """g^{f(i)} from the commitments to f, without knowing f."""
    out = 1
    for k, C in enumerate(commits):
        out = out * gpow(C, pow(i, k, Q)) % P
    return out


def lagrange(i: int, ids: list[int]) -> int:
    num = den = 1
    for j in ids:
        if j != i:
            num = num * j % Q
            den = den * (j - i) % Q
    return num * pow(den, -1, Q) % Q


def combine_in_exponent(parts: dict[int, int]) -> int:
    """Given {id: Y^{share_id}} for a quorum, return Y^{secret}."""
    ids = sorted(parts)
    out = 1
    for i in ids:
        out = out * gpow(parts[i], lagrange(i, ids)) % P
    return out


# --------------------------------------------------------------------------- proofs
def dleq_prove(x: int, B: int, ctx) -> tuple[int, int, int]:
    """Prove log_G(G^x) == log_B(B^x) without revealing x. Returns (B^x, c, s)."""
    A, C, k = gpow(G, x), gpow(B, x), rand_scalar()
    c = hq("dleq", ctx, B, A, C, gpow(G, k), gpow(B, k))
    return C, c, (k - c * x) % Q


def dleq_verify(A: int, B: int, C: int, c: int, s: int, ctx) -> bool:
    t1 = gpow(G, s) * gpow(A, c) % P
    t2 = gpow(B, s) * gpow(C, c) % P
    return c == hq("dleq", ctx, B, A, C, t1, t2)


def schnorr_challenge(X: int, R: int, msg) -> int:
    return hq("schnorr", X, R, msg)


def schnorr_sign(x: int, msg) -> tuple[int, int]:
    k = rand_scalar()
    c = schnorr_challenge(gpow(G, x), gpow(G, k), msg)
    return c, (k - c * x) % Q


def schnorr_verify(X: int, msg, sig) -> bool:
    try:
        c, s = int(sig[0]), int(sig[1])
    except (TypeError, ValueError, IndexError):
        return False
    return c == schnorr_challenge(X, gpow(G, s) * gpow(X, c) % P, msg)


def partial_sign(k: int, x_share: int, c: int, lam: int) -> int:
    return (k - c * lam * x_share) % Q


def partial_verify(s_i: int, R_i: int, X_i: int, c: int, lam: int) -> bool:
    return gpow(G, s_i) * gpow(X_i, c * lam) % P == R_i % P


def ring_sign(x: int, ring: list[int], msg) -> tuple[int, list[int]]:
    """AOS ring signature: proves the signer holds the key of one ring member, not which one."""
    X = gpow(G, x)
    n, j = len(ring), ring.index(X)
    cs, ss = [0] * n, [0] * n
    k = rand_scalar()
    cs[(j + 1) % n] = hq("ring", ring, msg, gpow(G, k))
    i = (j + 1) % n
    while i != j:
        ss[i] = secrets.randbelow(Q)
        cs[(i + 1) % n] = hq("ring", ring, msg, gpow(G, ss[i]) * gpow(ring[i], cs[i]) % P)
        i = (i + 1) % n
    ss[j] = (k - cs[j] * x) % Q
    return cs[0], ss


def ring_verify(ring: list[int], msg, sig) -> bool:
    try:
        c0, ss = int(sig[0]), [int(s) for s in sig[1]]
    except (TypeError, ValueError, IndexError):
        return False
    if len(ss) != len(ring) or not ring:
        return False
    c = c0
    for X, s in zip(ring, ss):
        c = hq("ring", ring, msg, gpow(G, s) * gpow(X, c) % P)
    return c == c0


# --------------------------------------------------------------------------- symmetric
def aead_seal(key: bytes, plaintext: bytes, aad: bytes) -> tuple[bytes, bytes]:
    nonce = secrets.token_bytes(12)
    return nonce, AESGCM(key).encrypt(nonce, plaintext, aad)


def aead_open(key: bytes, nonce: bytes, ct: bytes, aad: bytes) -> bytes:
    try:
        return AESGCM(key).decrypt(nonce, ct, aad)
    except InvalidTag as e:
        raise ProofError("ciphertext failed authentication") from e


# --------------------------------------------------------------------------- merkle
def _h2(a: bytes, b: bytes) -> bytes:
    return hashlib.sha256(a + b).digest()


def merkle_root(leaves: list[bytes]) -> bytes:
    level = list(leaves) or [hashlib.sha256(b"").digest()]
    while len(level) > 1:
        if len(level) % 2:
            level.append(level[-1])
        level = [_h2(level[i], level[i + 1]) for i in range(0, len(level), 2)]
    return level[0]


def merkle_path(leaves: list[bytes], idx: int) -> list[tuple[bytes, bool]]:
    path, level = [], list(leaves)
    while len(level) > 1:
        if len(level) % 2:
            level.append(level[-1])
        sib = idx ^ 1
        path.append((level[sib], sib > idx))
        level = [_h2(level[i], level[i + 1]) for i in range(0, len(level), 2)]
        idx //= 2
    return path


def merkle_check(leaf: bytes, path, root: bytes) -> bool:
    h = leaf
    for sib, right in path:
        h = _h2(h, sib) if right else _h2(sib, h)
    return h == root
