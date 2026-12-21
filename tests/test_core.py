"""Fast checks of the primitives (no network). Run: python tests/test_core.py"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agentnet.crypto import (G, P, Q, ProofError, address_of, combine_in_exponent, dleq_prove, dleq_verify,
                             feldman_eval, gpow, keygen, lagrange, partial_sign, partial_verify, poly_deal,
                             rand_scalar, ring_sign, ring_verify, schnorr_challenge, schnorr_sign, schnorr_verify)
from agentnet.envelope import open_with_secret, seal, tag_matches, well_formed
from agentnet.index import Index, record_id, record_msg
from agentnet.runtime import Runtime
from agentnet.wire import dumps, loads

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        sys.exit(1)


x, X = keygen()
shares, commits = poly_deal(x, 2, [1, 2, 3])
check("feldman commitments match shares", all(feldman_eval(commits, i) == gpow(G, s) for i, s in shares.items()))
d, D = keygen()
env = loads(dumps(seal(X, D, {"hello": "world"})))
check("envelope survives the wire", well_formed(env) and tag_matches(env, d))
check("wrong detection key misses", not tag_matches(env, keygen()[0]))
S = combine_in_exponent({1: gpow(env["R"], shares[1]), 3: gpow(env["R"], shares[3])})
check("any 2 of 3 shares open it", open_with_secret(env, S) == {"hello": "world"})
try:
    open_with_secret(env, gpow(env["R"], shares[1]))
    check("one share alone fails", False)
except ProofError:
    check("one share alone fails", True)
C, c, s = dleq_prove(shares[2], env["R"], "ctx")
check("decryption share proof verifies", dleq_verify(gpow(G, shares[2]), env["R"], C, c, s, "ctx"))
check("forged decryption share is caught", not dleq_verify(gpow(G, shares[2]), env["R"], C * G % P, c, s, "ctx"))

ks = {1: rand_scalar(), 3: rand_scalar()}
R = gpow(G, ks[1]) * gpow(G, ks[3]) % P
ch = schnorr_challenge(X, R, "m")
parts = {i: partial_sign(ks[i], shares[i], ch, lagrange(i, [1, 3])) for i in ks}
check("partial signatures verify", all(partial_verify(parts[i], gpow(G, ks[i]), gpow(G, shares[i]), ch, lagrange(i, [1, 3])) for i in ks))
check("threshold signature verifies under the agent key", schnorr_verify(X, "m", (ch, sum(parts.values()) % Q)))

keys = [keygen() for _ in range(5)]
ring = [k[1] for k in keys]
sig = ring_sign(keys[3][0], ring, "msg")
check("ring signature verifies", ring_verify(ring, "msg", sig))
check("ring signature binds the message", not ring_verify(ring, "other", sig))

rec = {"addr": address_of(X), "X": X, "D": D, "name": "a", "kind": "joint", "t": 2,
       "verif": {str(i): gpow(G, s) for i, s in shares.items()}, "custodians": {"1": "n1", "2": "n2", "3": "n3"},
       "runtime": "wasm", "code": "sha256:00", "seq": 1, "prev": None}
rec["sig"] = schnorr_sign(x, record_msg(rec))
nxt = dict(rec, seq=2, prev=record_id(rec), custodians={"1": "n1", "2": "n2", "4": "n4"},
           verif={"1": rec["verif"]["1"], "2": rec["verif"]["2"], "4": rec["verif"]["3"]})
nxt.pop("sig")
nxt["sig"] = schnorr_sign(x, record_msg(nxt))
ix = Index()
ix.add(loads(dumps(nxt)))
check("out-of-order record waits", ix.head(rec["addr"]) is None)
ix.add(loads(dumps(rec)))
check("predecessor arrives, log completes", ix.head(rec["addr"])["seq"] == 2 and ix.prove_member(rec["addr"]))
bad = dict(rec, name="evil", seq=3, prev=record_id(nxt))
bad["sig"] = schnorr_sign(keygen()[0], record_msg(bad))
try:
    ix.add(bad)
    check("record signed by another key is rejected", False)
except ProofError:
    check("record signed by another key is rejected", True)

rt = Runtime()
counter = open(os.path.join(ROOT, "examples", "counter.wasm"), "rb").read()
st, rep, fuel = rt.run("wasm", counter, {"n": 1}, {"add": 2}, {"now": 0})
check("wasm counter runs and meters fuel", rep == {"n": 3} and fuel > 0)
spin = open(os.path.join(ROOT, "examples", "spin.wasm"), "rb").read()
_, rep, fuel = rt.run("wasm", spin, None, {"loops": 10 ** 9}, {}, max_fuel=200_000)
check("runaway code stops at its fuel limit and is billed for it", rep == {"error": "out of fuel"} and fuel == 200_000)
from agentnet.chunks import ChunkStore, DropBox, chunk_hash  # noqa: E402
import tempfile  # noqa: E402

cs = ChunkStore(tempfile.mkdtemp())
h = cs.put(b"video bytes")
check("a stored chunk comes back under its hash", cs.get(h) == b"video bytes" and h == chunk_hash(b"video bytes"))
with open(cs._f(h), "wb") as f:
    f.write(b"tampered")
check("a chunk altered on disk is not served", cs.get(h) is None)
db = DropBox()
db.put("a" * 32, b"sealed")
try:
    db.put("a" * 32, b"other")
    check("a filled mailbox slot cannot be overwritten", False)
except ValueError:
    check("a filled mailbox slot cannot be overwritten", True)
check("a drop is read once, then gone", db.take("a" * 32) == b"sealed" and db.take("a" * 32) is None)
from agentnet import workbench as W  # noqa: E402

pairs = {"counter.c": "examples/counter.c", "notes.py": "examples/notes.py", "agentnet.h": "examples/agentnet.h",
         "payments.py": "examples/conversion/payments_agent.py", "video_channel.py": "examples/videos/channel_agent.py"}
check("workbench templates match the examples they were copied from",
      all(open(os.path.join(W.TEMPLATES_DIR, t)).read() == open(os.path.join(ROOT, e)).read() for t, e in pairs.items()))
check("every Python template passes the workbench check",
      all(W.build("python", t["source"])["ok"] for t in W.templates() if t["lang"] == "python"))
bad = W.build("python", "def handle(state, request, ctx)\n    pass\n")
check("a syntax error is reported with its line", not bad["ok"] and bad["diagnostics"][0]["line"] == 1)
check("using the clock is flagged as nondeterministic",
      any("time" in d["message"] for d in W.build("python", "import time\ndef handle(s, r, c):\n    pass\n")["diagnostics"]))
from agentnet.chunks import Market  # noqa: E402


class _FakeNode:
    def __init__(self):
        self.home = tempfile.mkdtemp()

    def _p(self, *parts):
        return os.path.join(self.home, *parts)

    def _name(self, a):
        return a


mk = Market(_FakeNode())
check("a holder serves free until it sets a price", mk.quote() == 0)
mk.set_price(2, surge_every=3)
for i in range(3):
    mk.offer(f"p{i}", b"k" * 32, "sha256:" + "0" * 64, mk.quote(), "viewer", "mint")
check("the price rises with chunks sold in the last minute", mk.quote() == 4)
check("only the viewer it was offered to can redeem an offer", mk.take("p0", "someone else") is None
      and mk.take("p0", "viewer")["price"] == 2)

from types import SimpleNamespace  # noqa: E402
import threading as _th  # noqa: E402
from agentnet import server as S  # noqa: E402

mk.record_sale("p0", {"hash": "sha256:" + "0" * 64, "price": 2, "viewer": "viewer"})
fake = SimpleNamespace(lock=_th.Lock(), market=mk, chunks=ChunkStore(tempfile.mkdtemp()), payments=[
    {"kind": "chunk", "status": "paid", "amount": 3}, {"kind": "chunk", "status": "paid", "amount": 2},
    {"kind": "chunk", "status": "waiting: holder did not settle", "amount": 5}, {"status": "paid", "amount": 99}])
e = S.api(fake, "GET", "wb_earnings", {}, {})
check("the workbench's earnings add up sales, and spending on chunks alone",
      (e["sold"], e["earned"], e["bought"], e["spent"], e["unsettled"], e["chunks"]) == (1, 2, 2, 5, 1, 0))

from agentnet.node import Node  # noqa: E402

nd = Node.__new__(Node)
import threading as _th  # noqa: E402
nd.sign_lock, nd.addr = _th.Lock(), "me"
ent = {}
check("a custodian claims a step for one coordinator", nd._claim_step(ent, 5, "coord-a"))
check("and refuses a second coordinator at the same step", not nd._claim_step(ent, 5, "coord-b"))
check("but moves on to the next step", nd._claim_step(ent, 6, "coord-b"))
print("all core checks passed")
