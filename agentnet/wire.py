"""JSON wire and storage format. Big integers and bytes survive a round trip; dict keys are strings."""
from __future__ import annotations

import json
import os
import tempfile

_BIG = 2 ** 53


def pack(x):
    if isinstance(x, bool) or x is None or isinstance(x, (str, float)):
        return x
    if isinstance(x, int):
        return {"$n": format(x, "x")} if abs(x) >= _BIG else x
    if isinstance(x, (bytes, bytearray)):
        return {"$b": bytes(x).hex()}
    if isinstance(x, (list, tuple)):
        return [pack(v) for v in x]
    if isinstance(x, dict):
        return {str(k): pack(v) for k, v in x.items()}
    raise TypeError(f"cannot pack {type(x).__name__}")


def unpack(x):
    if isinstance(x, list):
        return [unpack(v) for v in x]
    if isinstance(x, dict):
        if len(x) == 1 and "$n" in x:
            return int(x["$n"], 16)
        if len(x) == 1 and "$b" in x:
            return bytes.fromhex(x["$b"])
        return {k: unpack(v) for k, v in x.items()}
    return x


def dumps(x) -> str:
    return json.dumps(pack(x), separators=(",", ":"))


def loads(s: str | bytes):
    return unpack(json.loads(s))


def save(path: str, obj) -> None:
    """Atomic write, owner-only permissions (custody shares live in these files)."""
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp")
    with os.fdopen(fd, "w") as f:
        f.write(dumps(obj))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def load(path: str, default=None):
    try:
        with open(path) as f:
            return loads(f.read())
    except FileNotFoundError:
        return default
