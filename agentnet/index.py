"""The proof index: every agent keeps its own append-only, self-signed log of records.

A record says who the agent is (key), who holds it (custodians, threshold), and what it runs (code hash).
Each record commits to the previous one and is signed by the agent's own key, which for a jointly held
agent means a quorum of its custodians. Nodes merge logs with no coordinator: the highest valid sequence
number per agent wins, and out-of-order records wait until their predecessor arrives. The index root is a
Merkle root over every live agent's head record, so anyone can prove an agent is in a given root.
"""
from __future__ import annotations

from .crypto import ProofError, address_of, hbytes, hhex, merkle_check, merkle_path, merkle_root, schnorr_verify

KINDS = {"node", "single", "joint"}
RUNTIMES = {"wasm", "python", "builtin"}


def body(rec: dict) -> dict:
    return {k: v for k, v in rec.items() if k != "sig"}


def record_id(rec: dict) -> str:
    return hhex("record", body(rec), rec["sig"])


def record_msg(rec: dict):
    return ("record", body(rec))


def check_record(rec: dict, prev: dict | None) -> None:
    """Raise ProofError unless `rec` is a valid next entry after `prev` in its agent's log."""
    try:
        X, seq = int(rec["X"]), int(rec["seq"])
        if address_of(X) != rec["addr"]:
            raise ProofError("address is not the hash of the key")
        if rec["kind"] not in KINDS or rec["runtime"] not in RUNTIMES:
            raise ProofError("unknown kind or runtime")
        verif, cust = rec["verif"], rec["custodians"]
        if set(verif) != set(cust) or not 1 <= int(rec["t"]) <= len(verif):
            raise ProofError("custody table is inconsistent")
        if rec["kind"] != "joint" and (int(rec["t"]) != 1 or len(verif) != 1):
            raise ProofError("only joint agents may have several custodians")
    except (KeyError, TypeError, ValueError) as e:
        raise ProofError(f"malformed record: {e}") from e
    if prev is None:
        if seq != 1 or rec.get("prev") is not None:
            raise ProofError("first record must have seq 1 and no predecessor")
    else:
        if seq != int(prev["seq"]) + 1 or rec.get("prev") != record_id(prev) or int(prev["X"]) != X:
            raise ProofError("record does not extend its agent's log")
        if prev.get("retired"):
            raise ProofError("agent is retired")
    if not schnorr_verify(X, record_msg(rec), rec["sig"]):
        raise ProofError("record not signed by the agent's own key")


class Index:
    def __init__(self):
        self.logs: dict[str, list[dict]] = {}
        self.pending: dict[str, dict] = {}

    # ---- writes
    def add(self, rec: dict) -> bool:
        """Merge one record. Returns True if any agent's head changed."""
        changed = self._try(rec)
        if not changed:
            return False
        progress = True
        while progress:
            progress = False
            for rid, r in list(self.pending.items()):
                if self._try(r):
                    self.pending.pop(rid, None)
                    progress = True
        return True

    def _try(self, rec: dict) -> bool:
        addr, seq = rec.get("addr"), int(rec.get("seq", 0))
        log = self.logs.get(addr, [])
        if seq <= len(log):
            return False  # already have it (or a conflicting fork: first valid one wins)
        if seq > len(log) + 1:
            self.pending[record_id(rec)] = rec
            return False
        check_record(rec, log[-1] if log else None)
        self.logs.setdefault(addr, []).append(rec)
        return True

    # ---- reads
    def head(self, addr: str) -> dict | None:
        log = self.logs.get(addr)
        return log[-1] if log else None

    def live(self) -> list[dict]:
        return [log[-1] for _, log in sorted(self.logs.items()) if not log[-1].get("retired")]

    def by_name(self, name: str) -> list[dict]:
        return [r for r in self.live() if r["name"] == name]

    def resolve(self, ref: str) -> dict:
        """An address or a name (names are labels, not identities: ambiguity is an error)."""
        if ref.startswith("agt:"):
            r = self.head(ref)
            if r is None or r.get("retired"):
                raise ProofError(f"{ref} is not in the index")
            return r
        found = self.by_name(ref)
        if not found:
            raise ProofError(f"no agent named {ref!r} in the index")
        if len(found) > 1:
            raise ProofError(f"{ref!r} is ambiguous: " + ", ".join(r["addr"] for r in found))
        return found[0]

    def all_records(self) -> list[dict]:
        return [r for log in self.logs.values() for r in log]

    def leaves(self) -> tuple[list[str], list[bytes]]:
        heads = self.live()
        return [r["addr"] for r in heads], [hbytes("leaf", record_id(r)) for r in heads]

    def root(self) -> bytes:
        return merkle_root(self.leaves()[1])

    def membership(self, addr: str) -> tuple[bytes, list, bytes]:
        addrs, leaves = self.leaves()
        i = addrs.index(addr)
        return leaves[i], merkle_path(leaves, i), merkle_root(leaves)

    def prove_member(self, addr: str) -> bool:
        leaf, path, root = self.membership(addr)
        return merkle_check(leaf, path, root)
