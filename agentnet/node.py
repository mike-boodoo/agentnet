"""An agentnet node: holds custody of agents, relays envelopes, and runs agent code just in time.

Network model
  Nodes exchange three kinds of items: agent records, code blobs and envelopes. Any reachable node relays:
  nodes push new items to their peers and pull from them, so a node behind NAT only needs one reachable peer.
  No item carries a destination. A node learns an envelope is for it by testing view tags.

Joint execution (an agent held t-of-n)
  1. Whichever custodian sees a call envelope first (ties broken by a per-envelope order) coordinates.
  2. Share round: co-custodians return decryption shares with Chaum-Pedersen proofs, plus signing nonces.
  3. The coordinator opens the call, runs the agent's code, and proposes a state transition.
  4. Sign round: each co-custodian re-runs the same call on its own replica and only signs if it gets the
     same state and reply. The signatures combine into one Schnorr signature under the agent's key.
  5. The signed transition is committed by every custodian and returned to the caller, who checks it
     against the agent's key in the index. Each transition commits to the previous one.
"""
from __future__ import annotations

import collections
import os
import queue
import random
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import chunks as C
from . import envelope as E
from .apps import MINT_HASH, MINT_SRC, WALLET_HASH
from .crypto import (G, P, Q, ProofError, address_of, combine_in_exponent, dleq_prove, dleq_verify, feldman_eval,
                     gpow, hbytes, hhex, keygen, lagrange, partial_sign, partial_verify, poly_deal, rand_scalar,
                     ring_sign, ring_verify, schnorr_challenge, schnorr_sign, schnorr_verify)
from .index import Index, body, record_id, record_msg
from .runtime import DEFAULT_FUEL, AgentError, Runtime, code_hash
from .wire import dumps, load, save

LIVE_ONLY = {"share", "nonce", "sign", "reshare", "sync_req", "custody", "chunk_get", "chan", "chunk_paid", "abort"}
BACKOFF = 2.5          # seconds each lower-priority custodian waits before coordinating
SHARE_WAIT = 8.0
SIGN_WAIT = 15.0
CLOCK_SKEW = 120
MAX_FUEL = 500_000_000


class Retry(Exception):
    """A co-signer was behind and has been sent the newest state: try the session again."""


class Behind(Exception):
    def __init__(self, node):
        super().__init__("a co-custodian is ahead of this node")
        self.node = node


def now() -> int:
    return int(time.time())


def new_home(home: str, name: str) -> dict:
    """Create a node identity: a single-key agent named node:<name>."""
    if os.path.exists(os.path.join(home, "node.json")):
        raise FileExistsError(f"{home} already holds a node")
    x, X = keygen()
    d, D = keygen()
    addr = address_of(X)
    rec = {"addr": addr, "X": X, "D": D, "name": f"node:{name}", "kind": "node", "t": 1, "verif": {"1": X},
           "custodians": {"1": addr}, "runtime": "builtin", "code": WALLET_HASH, "seq": 1, "prev": None}
    rec["sig"] = schnorr_sign(x, record_msg(rec))
    cfg = {"name": name, "x": x, "d": d, "token": secrets.token_urlsafe(24), "created": now()}
    save(os.path.join(home, "node.json"), cfg)
    save(os.path.join(home, "records.json"), [rec])
    return {"name": name, "addr": addr}


class Node:
    def __init__(self, home: str, peers=(), trust="all", allow_python=False, log=print):
        self.home = home
        cfg = load(os.path.join(home, "node.json"))
        if cfg is None:
            raise FileNotFoundError(f"no node in {home}; run `agentnet init` first")
        self.name, self.x, self.d, self.token = cfg["name"], cfg["x"], cfg["d"], cfg["token"]
        self.X, self.addr = gpow(G, self.x), address_of(gpow(G, self.x))
        self.trust = trust
        self.runtime = Runtime(allow_python)
        self._log = log
        self.lock = threading.RLock()
        self.sign_lock = threading.Lock()   # makes "claim this step, then sign" atomic per node
        self.agent_activity: dict[str, tuple] = {}   # agent -> (coordinator seen, when)
        self.index = Index()
        self.items: dict[str, tuple[int, dict]] = {}
        self.order: list[str] = []
        self.seq = 0
        self.code: dict[str, bytes] = {}
        self.custody: dict[str, dict] = {}
        self.pending_custody: dict[str, dict] = {}
        self.reply_waiters: dict[int, tuple[int, queue.Queue]] = {}
        self.ctl_waiters: dict[str, queue.Queue] = {}
        self.staged: dict[str, dict] = {}
        self.staged_commits: dict[tuple, dict] = {}
        self.busy: dict[str, tuple[str, float]] = {}
        self.subshares: dict[tuple, dict] = {}
        self.joins: dict[str, dict] = {}
        self.pending_rotation: dict[str, dict] = {}
        self.node_calls_seen: collections.deque = collections.deque(maxlen=2000)
        self.ctl_seen: collections.OrderedDict = collections.OrderedDict()
        self.started = time.time()
        self.agent_locks = collections.defaultdict(threading.Lock)
        self.events: collections.deque = collections.deque(maxlen=500)
        self.stats = collections.Counter()
        self.pool = ThreadPoolExecutor(max_workers=24, thread_name_prefix="agentnet")
        self.peers = list(peers)
        self.chunks = C.ChunkStore(self._p("chunks"))   # kept by choice, never gossiped
        self.dropbox = C.DropBox()                        # mailbox slots this node relays for others
        self.market = C.Market(self)                      # this node's chunk prices and sales
        self.rooms: dict[str, collections.deque] = {}     # live channels: topic -> recent messages
        self.room_cv = threading.Condition()
        self.room_seq = 0
        self.push_q: queue.Queue = queue.Queue()
        self.invoices = load(self._p("invoices.json"), {})
        self.payments = load(self._p("payments.json"), [])
        self.calls = collections.deque(load(self._p("calls.json"), []), maxlen=200)
        for rec in load(self._p("records.json"), []):
            try:
                self.index.add(rec)
            except ProofError:
                pass
        for fn in os.listdir(self._p("code")) if os.path.isdir(self._p("code")) else []:
            with open(self._p("code", fn), "rb") as f:
                self.code["sha256:" + fn] = f.read()
        for fn in os.listdir(self._p("custody")) if os.path.isdir(self._p("custody")) else []:
            ent = load(self._p("custody", fn))
            if ent:
                self.custody[ent["addr"]] = ent
        for rec in self.index.all_records():
            self._store("rec:" + record_id(rec), {"k": "rec", "rec": rec})
        for h, c in self.code.items():
            self._store("code:" + h, {"k": "code", "hash": h, "code": c})
        self.event("node", f"node {self.name} ({self.addr}) started; {len(self.custody)} agents in custody")

    # ------------------------------------------------------------------ utilities
    def _p(self, *parts):
        return os.path.join(self.home, *parts)

    def event(self, kind, text, **extra):
        ev = {"ts": time.time(), "kind": kind, "text": text, **extra}
        self.events.append(ev)
        if self._log:
            self._log(f"[{self.name}] {text}")

    def _save_records(self):
        save(self._p("records.json"), self.index.all_records())

    def _save_custody(self, addr):
        ent = self.custody.get(addr)
        path = self._p("custody", addr.replace(":", "_") + ".json")
        if ent is None:
            if os.path.exists(path):
                os.remove(path)
        else:
            save(path, ent)

    def node_rec(self, ref) -> dict:
        if not ref.startswith("agt:") and not ref.startswith("node:"):
            ref = "node:" + ref
        rec = self.index.resolve(ref)
        if rec["kind"] != "node":
            raise ProofError(f"{ref} is not a node")
        return rec

    # ------------------------------------------------------------------ item store and gossip
    def _store(self, iid, item) -> bool:
        with self.lock:
            if iid in self.items:
                return False
            self.seq += 1
            self.items[iid] = (self.seq, item)
            self.order.append(iid)
            return True

    def since(self, cursor: int, limit: int = 300) -> tuple[list[dict], int]:
        with self.lock:
            out, last = [], cursor
            # order is append-only; scan from the end backwards is not needed at this scale
            for iid in self.order:
                seq, item = self.items.get(iid, (0, None))
                if seq > cursor and item is not None:
                    out.append(item)
                    last = seq
                    if len(out) >= limit:
                        break
            return out, last

    def prune(self):
        t = now()
        with self.lock:
            dead = [iid for iid, (_, it) in self.items.items() if it["k"] == "env" and it["env"]["exp"] < t]
            for iid in dead:
                del self.items[iid]
            if dead:
                self.order = [i for i in self.order if i in self.items]
            for sid in [s for s, v in self.staged.items() if v["ts"] < t - 120]:
                del self.staged[sid]
            for e in [e for e, (_, ts) in self.busy.items() if ts < t - 60]:
                del self.busy[e]

    def ingest(self, item: dict, from_peer=None) -> bool:
        """Accept one item from a peer or from this node. Returns True if it was new."""
        try:
            kind = item.get("k")
            if kind == "rec":
                rec = item["rec"]
                iid = "rec:" + record_id(rec)
                if iid in self.items:
                    return False
                with self.lock:
                    changed = self.index.add(rec)
                if not self._store(iid, item):
                    return False
                if changed:
                    self._save_records()
                    self._on_record(self.index.head(rec["addr"]))
            elif kind == "code":
                h, c = item["hash"], item["code"]
                if code_hash(c) != h or len(c) > 8_000_000:
                    return False
                if not self._store("code:" + h, item):
                    return False
                self.code[h] = c
                os.makedirs(self._p("code"), exist_ok=True)
                with open(self._p("code", h.split(":", 1)[1]), "wb") as f:
                    f.write(c)
            elif kind == "env":
                env = item["env"]
                if not E.well_formed(env) or env["exp"] < now():
                    return False
                if not self._store("env:" + env["id"], item):
                    return False
                self.stats["envelopes"] += 1
                self._scan(env)
            else:
                return False
        except (ProofError, KeyError, TypeError, ValueError) as e:
            self.stats["rejected"] += 1
            if kind == "rec":
                self.event("reject", f"rejected a record: {e}")
            return False
        self.push_q.put((item, from_peer))
        return True

    def publish_env(self, env: dict):
        self.ingest({"k": "env", "env": env})

    # ------------------------------------------------------------------ scanning
    def _scan(self, env):
        for dr, (xr, q) in list(self.reply_waiters.items()):
            if E.tag_matches(env, dr):
                try:
                    q.put(E.open_with_secret(env, gpow(env["R"], xr)))
                except ProofError:
                    pass
                return
        if E.tag_matches(env, self.d):
            try:
                msg = E.open_with_secret(env, gpow(env["R"], self.x))
            except ProofError:
                return
            self.stats["node_msgs"] += 1
            if msg.get("type") == "ctl_resp":
                if self._ctl_ok(msg) and msg.get("rid") in self.ctl_waiters:
                    self.ctl_waiters[msg["rid"]].put(msg)
                return
            self.pool.submit(self._guard, self._on_node_msg, msg)
            return
        for addr, ent in list(self.custody.items()):
            if E.tag_matches(env, ent["d"]):
                self.stats["agent_hits"] += 1
                self.pool.submit(self._guard, self._coordinate, addr, env)
                return

    def _guard(self, fn, *a):
        try:
            fn(*a)
        except Exception as e:  # keep worker threads alive; report
            self.event("error", f"{fn.__name__}: {type(e).__name__}: {e}")

    # ------------------------------------------------------------------ node-to-node control messages
    def _signed(self, payload: dict) -> dict:
        p = dict(payload, sender=self.addr, ts=now())
        p["_csig"] = schnorr_sign(self.x, ("ctl", {k: v for k, v in p.items() if k != "_csig"}))
        return p

    def _ctl_ok(self, p: dict) -> bool:
        rec = self.index.head(p.get("sender", ""))
        if not rec or rec["kind"] != "node" or abs(p.get("ts", 0) - now()) > CLOCK_SKEW:
            return False
        return schnorr_verify(rec["X"], ("ctl", {k: v for k, v in p.items() if k != "_csig"}), p.get("_csig"))

    def send_node(self, node_addr: str, payload: dict, ttl=180):
        rec = self.index.head(node_addr)
        if rec is None:
            raise ProofError(f"unknown node {node_addr}")
        self.publish_env(E.seal(rec["X"], rec["D"], self._signed(payload), ttl))

    def request(self, nodes: list[str], payload: dict, timeout: float, need: int, ok=lambda r: r.get("ok")):
        """Send one control request to several nodes; return {node_addr: response} once `need` are ok."""
        rid = secrets.token_hex(8)
        q: queue.Queue = queue.Queue()
        self.ctl_waiters[rid] = q
        try:
            for n in nodes:
                self.send_node(n, dict(payload, type="ctl", rid=rid))
            out, good, deadline = {}, 0, time.time() + timeout
            while good < need and time.time() < deadline:
                try:
                    r = q.get(timeout=max(0.05, deadline - time.time()))
                except queue.Empty:
                    break
                if r["sender"] in nodes and r["sender"] not in out:
                    out[r["sender"]] = r
                    good += 1 if ok(r) else 0
            return out
        finally:
            self.ctl_waiters.pop(rid, None)

    def respond(self, req: dict, **fields):
        self.send_node(req["sender"], {"type": "ctl_resp", "rid": req["rid"], **fields})

    def _on_node_msg(self, msg: dict):
        t = msg.get("type")
        if t == "call":
            return self._wallet_call(msg)
        if t != "ctl" or not self._ctl_ok(msg):
            return
        digest = hhex("ctl-seen", msg.get("_csig"))
        if digest in self.ctl_seen:
            return  # the same signed control message twice: a replay
        self.ctl_seen[digest] = True
        while len(self.ctl_seen) > 5000:
            self.ctl_seen.popitem(last=False)
        if msg.get("op") in LIVE_ONLY and msg.get("ts", 0) < self.started - 2:
            return  # a request that predates this process: its sender has long stopped waiting
        handler = getattr(self, "_ctl_" + str(msg.get("op")), None)
        if handler:
            handler(msg)

    # ------------------------------------------------------------------ chunks (see chunks.py)
    def _ctl_chunk_get(self, msg: dict):
        C.serve_request(self, msg)

    def _ctl_chunk_paid(self, msg: dict):
        # Settling makes agent calls that wait on other custodians: keep it off the pool those custodians'
        # own messages run on, so a busy holder that is also a mint custodian can't starve the mint.
        self.market.pool.submit(self._guard, C.serve_paid, self, msg)

    def fetch_chunk(self, h: str, holders: list[str], prefer=(), pay=None) -> dict:
        return C.fetch(self, h, holders, list(prefer), pay=pay)

    def fetch_chunks(self, hashes: list[str], holders: list[str], parallel=C.PARALLEL, pay=None) -> dict:
        return C.fetch_many(self, hashes, holders, parallel, pay=pay)

    # ------------------------------------------------------------------ live channels ("sockets")
    # Signed messages between nodes, carried like every other control message: encrypted to each
    # recipient's key, no destination on the wire, no IP addresses. A topic "code:<hash>" is the room of
    # everyone holding an agent that runs that code.
    def room_members(self, topic: str) -> list[str]:
        if topic.startswith("code:"):
            chash = topic[5:]
            return sorted({a for r in self.index.live() if r["code"] == chash and r["kind"] != "node"
                           for a in r["custodians"].values()})
        return []

    def _room_add(self, topic: str, sender: str, data, ts) -> dict:
        with self.room_cv:
            self.room_seq += 1
            m = {"seq": self.room_seq, "from": sender, "from_name": self._name(sender), "data": data, "ts": ts}
            self.rooms.setdefault(topic, collections.deque(maxlen=500)).append(m)
            while len(self.rooms) > 200:
                self.rooms.pop(next(iter(self.rooms)))
            self.room_cv.notify_all()
        return m

    def chan_send(self, topic: str, data, to: list[str] | None = None) -> dict:
        if not isinstance(topic, str) or not 0 < len(topic) <= 120:
            raise ValueError("topic must be 1 to 120 characters")
        if len(dumps(data)) > 16_000:
            raise ValueError("a channel message is at most 16 KB; send bigger things as chunks")
        targets = [self.node_rec(n)["addr"] for n in to] if to else self.room_members(topic)
        sent = [a for a in dict.fromkeys(targets) if a != self.addr]
        for a in sent:
            self.send_node(a, {"type": "ctl", "op": "chan", "topic": topic, "data": data}, ttl=60)
        m = self._room_add(topic, self.addr, data, now())
        return {"seq": m["seq"], "sent_to": [self._name(a) for a in sent]}

    def _ctl_chan(self, msg: dict):
        topic, data = msg.get("topic"), msg.get("data")
        if isinstance(topic, str) and 0 < len(topic) <= 120 and len(dumps(data)) <= 16_000:
            self.stats["chan_msgs"] += 1
            self._room_add(topic, msg["sender"], data, msg.get("ts"))

    def chan_recv(self, topic: str, since: int = 0, wait: float = 20.0) -> dict:
        deadline = time.time() + max(0.0, min(float(wait), 25.0))
        with self.room_cv:
            while True:
                msgs = [m for m in self.rooms.get(topic, ()) if m["seq"] > since]
                left = deadline - time.time()
                if msgs or left <= 0:
                    return {"messages": msgs, "next": max([since] + [m["seq"] for m in msgs])}
                self.room_cv.wait(left)

    def _is_custodian_node(self, rec: dict, node_addr: str, cid=None) -> bool:
        cust = rec["custodians"]
        return node_addr in cust.values() if cid is None else cust.get(str(cid)) == node_addr

    # ------------------------------------------------------------------ deploy: code becomes an agent
    def deploy(self, name: str, runtime: str, code: bytes, on: list[str], t: int, state=None, timeout=30) -> dict:
        if runtime == "builtin" and code_hash(code) != MINT_HASH:
            raise AgentError("unknown builtin")
        if runtime != "builtin":
            self.runtime.check_code(runtime, code)
        nodes = [self.node_rec(n) for n in on]
        if len({n["addr"] for n in nodes}) != len(nodes):
            raise ValueError("custodians must be distinct nodes")
        n = len(nodes)
        if not 1 <= t <= n:
            raise ValueError("threshold must be between 1 and the number of custodians")
        if n > 1 and 2 * t <= n:
            raise ValueError(f"threshold must be a majority ({n // 2 + 1} or more of {n}) so two quorums always overlap")
        x, X = keygen()
        d, D = keygen()
        ids = list(range(1, n + 1))
        shares, _ = poly_deal(x, t, ids)
        chash = code_hash(code)
        rec = {"addr": address_of(X), "X": X, "D": D, "name": name, "kind": "joint" if n > 1 else "single", "t": t,
               "verif": {str(i): gpow(G, shares[i]) for i in ids},
               "custodians": {str(i): nodes[i - 1]["addr"] for i in ids},
               "runtime": runtime, "code": chash, "seq": 1, "prev": None}
        rec["sig"] = schnorr_sign(x, record_msg(rec))
        del x  # the dealer forgets the key; only the custodians' shares remain
        self.ingest({"k": "code", "hash": chash, "code": code})
        offers = {nodes[i - 1]["addr"]: {"op": "custody", "rec": rec, "cid": i, "share": shares[i], "d": d,
                                          "state": state, "code": code if runtime != "builtin" else None} for i in ids}
        acks = {}
        for node_addr, offer in offers.items():
            if node_addr == self.addr:
                acks[node_addr] = self._accept_custody(dict(offer, sender=self.addr))
        remote = [a for a in offers if a != self.addr]
        for a in remote:
            r = self.request([a], offers[a], timeout=timeout, need=1)
            acks[a] = r.get(a, {"ok": False, "why": "no answer (offline or unreachable)"})
        refused = {a: r.get("why") for a, r in acks.items() if not r.get("ok")}
        if refused:
            names = {nd["addr"]: nd["name"] for nd in nodes}
            for a in acks:
                if a == self.addr:
                    self.pending_custody.pop(rec["addr"], None)
            raise AgentError("custody refused: " + "; ".join(f"{names[a]}: {w}" for a, w in refused.items()))
        self.ingest({"k": "rec", "rec": rec})
        self.event("deploy", f"deployed {name} as {rec['addr']} ({t} of {n} on {', '.join(nd['name'] for nd in nodes)})")
        return {"addr": rec["addr"], "name": name, "t": t, "n": n, "code": chash, "custodians": [nd["name"] for nd in nodes]}

    def _trusts(self, node_addr: str) -> bool:
        if node_addr == self.addr or self.trust == "all":
            return True
        rec = self.index.head(node_addr)
        return bool(rec) and rec["name"].removeprefix("node:") in self.trust

    def _accept_custody(self, offer: dict) -> dict:
        rec, cid = offer["rec"], str(offer["cid"])
        if offer.get("code") and code_hash(offer["code"]) == rec["code"]:
            self.ingest({"k": "code", "hash": rec["code"], "code": offer["code"]})
        if not self._trusts(offer["sender"]):
            return {"ok": False, "why": "this node does not take custody from that deployer"}
        ok, why = self.runtime.accepts(rec["runtime"], rec["code"])
        if not ok:
            return {"ok": False, "why": why}
        if rec["code"] not in self.code and rec["runtime"] != "builtin":
            return {"ok": False, "why": "code not received yet"}
        try:
            from .index import check_record
            check_record(rec, None)
        except ProofError as e:
            return {"ok": False, "why": str(e)}
        if rec["custodians"].get(cid) != self.addr or gpow(G, offer["share"]) != rec["verif"][cid]:
            return {"ok": False, "why": "share does not match the record"}
        self.pending_custody[rec["addr"]] = {"addr": rec["addr"], "rid": record_id(rec), "cid": cid,
                                             "share": offer["share"], "d": offer["d"], "state": offer.get("state"),
                                             "head": None, "head_sig": None, "calls": [], "envs": []}
        return {"ok": True}

    def _ctl_custody(self, msg):
        self.respond(msg, **self._accept_custody(msg))

    # ------------------------------------------------------------------ records arriving
    def _on_record(self, rec: dict):
        addr = rec["addr"]
        pend = self.pending_custody.get(addr)
        if pend and pend["rid"] == record_id(rec):
            ent = self.pending_custody.pop(addr)
            ent.pop("rid")
            with self.lock:
                self.custody[addr] = ent
            self._save_custody(addr)
            self.event("custody", f"took custody of {rec['name']} as custodian {ent['cid']} of "
                                  f"{len(rec['custodians'])} (threshold {rec['t']})")
            return
        if rec["seq"] > 1:
            self._finish_rotation(rec)

    # ------------------------------------------------------------------ calling an agent
    def call(self, ref: str, request, auth=True, anonymous=False, timeout=30.0, fuel=DEFAULT_FUEL) -> dict:
        rec = self.index.resolve(ref)
        xr, Xr = keygen()
        dr, Dr = keygen()
        cid, ts = secrets.token_hex(12), now()
        payload = {"type": "call", "call": cid, "agent": rec["addr"], "request": request,
                   "reply": {"X": Xr, "D": Dr}, "fuel": min(int(fuel), MAX_FUEL), "ts": ts}
        if anonymous:
            ring = self._ring_sample()
            payload["member"] = {"ring": ring, "sig": ring_sign(self.x, [self.index.head(a)["X"] for a in ring],
                                                                ("call-member", rec["addr"], cid, request, ts))}
        elif auth:
            payload["auth"] = {"addr": self.addr, "sig": schnorr_sign(self.x, ("call-auth", rec["addr"], cid, request, ts))}
        q: queue.Queue = queue.Queue()
        self.reply_waiters[dr] = (xr, q)
        t0 = time.time()
        try:
            self.publish_env(E.seal(rec["X"], rec["D"], payload, ttl=int(timeout) + 60))
            try:
                rep = q.get(timeout=timeout)
            except queue.Empty:
                raise TimeoutError(f"no answer from {rec['name']} within {timeout:.0f}s (are enough custodians online?)")
        finally:
            self.reply_waiters.pop(dr, None)
        reply = rep.get("reply")
        if rec["kind"] == "node":
            verified = schnorr_verify(rec["X"], ("node-reply", cid, reply), rep.get("sig"))
            T = None
        else:
            T = rep.get("T") or {}
            verified = (T.get("call") == cid and T.get("agent") == rec["addr"] and T.get("reply") == hhex(reply)
                        and schnorr_verify(rec["X"], ("transition", T), rep.get("sig")))
        if not verified:
            raise ProofError(f"reply from {rec['name']} is not signed by the agent's key")
        out = {"agent": rec["name"], "addr": rec["addr"], "reply": reply, "verified": True, "transition": T,
               "sig": rep.get("sig"), "fuel": rep.get("fuel", 0), "host": rep.get("host"), "quorum": rep.get("quorum"),
               "ms": int((time.time() - t0) * 1000)}
        self.calls.appendleft({k: out[k] for k in ("agent", "addr", "reply", "fuel", "host", "ms")} | {"ts": now(), "request": request})
        save(self._p("calls.json"), list(self.calls))
        return out

    def _ring_sample(self, k=8) -> list[str]:
        nodes = [r["addr"] for r in self.index.live() if r["kind"] == "node" and r["addr"] != self.addr]
        secrets.SystemRandom().shuffle(nodes)
        ring = nodes[:k - 1] + [self.addr]
        return sorted(ring)

    def _caller(self, call: dict) -> tuple[str | None, bool]:
        """Who signed the call (or None), and whether an anonymous membership proof checked out."""
        args = (call["agent"], call["call"], call["request"], call["ts"])
        if call.get("auth"):
            a = call["auth"]
            rec = self.index.head(a.get("addr", ""))
            if not rec or not schnorr_verify(rec["X"], ("call-auth", *args), a.get("sig")):
                raise ProofError("caller signature invalid")
            return a["addr"], True
        if call.get("member"):
            m = call["member"]
            recs = [self.index.head(a) for a in m.get("ring", [])]
            if all(recs) and ring_verify([r["X"] for r in recs], ("call-member", *args), m.get("sig")):
                return None, True
            raise ProofError("membership proof invalid")
        return None, False

    # ------------------------------------------------------------------ coordinating a call to a held agent
    def _priority(self, rec, env_id) -> list[str]:
        """Who coordinates: the same leader for every call to an agent (its lowest custodian id), so calls are
        handled one after another instead of racing. The others are backups, in order."""
        return sorted(rec["custodians"], key=int)

    def _coordinate(self, addr: str, env: dict):
        rec, ent = self.index.head(addr), self.custody.get(addr)
        if not rec or not ent:
            return
        pos = self._priority(rec, env["id"]).index(ent["cid"])
        if pos:
            # A backup waits while the call is unhandled and some other coordinator is visibly working on
            # this agent (it asked us for shares or nonces recently); it steps in only when that goes quiet.
            time.sleep(pos * BACKOFF)
            limit = time.time() + 60
            while time.time() < limit and env["id"] not in (self.custody.get(addr) or {}).get("envs", ()):
                who, seen = self.agent_activity.get(addr, (None, 0))
                if who == self.addr or time.time() - seen > BACKOFF * pos + 2:
                    break
                time.sleep(0.4)
        attempt, deadline = 0, time.time() + 75
        while attempt < 6 and time.time() < deadline:
            with self.agent_locks[addr]:
                ent = self.custody.get(addr)
                if not ent or env["id"] in ent["envs"]:
                    return
                holder = self.busy.get(env["id"])
                if not (holder and holder[0] != self.addr and time.time() - holder[1] < 30):
                    attempt += 1
                    try:
                        return self._session(addr, env)
                    except Behind as b:
                        self._release_step(addr, env["id"])
                        self._sync_from(addr, b.node)
                    except Retry as e:
                        self._release_step(addr, env["id"])
                        self.event("call", f"{rec['name']}: attempt {attempt}: {e}")
                    except (ProofError, AgentError, TimeoutError) as e:
                        self._release_step(addr, env["id"])
                        self.event("call", f"{rec['name']}: attempt {attempt} failed: {e}")
                        if "quorum" not in str(e):
                            return
                # else: a co-custodian is coordinating this envelope; wait, and take over if it gives up
            time.sleep(random.uniform(0.3, 1.5) * (attempt + 1))   # random, so racing coordinators spread out

    def _session(self, addr: str, env: dict):
        rec, ent = self.index.head(addr), self.custody[addr]
        me, t = ent["cid"], rec["t"]
        sid = secrets.token_hex(8)
        my_seq = ent["head"]["seq"] if ent["head"] else 0
        k = rand_scalar()
        nonces = {me: gpow(G, k)}
        dshares = {me: gpow(env["R"], ent["share"])}
        quorum = [me]
        self.busy[env["id"]] = (self.addr, time.time())
        if t > 1:
            others = [n for c, n in rec["custodians"].items() if c != me]
            resp = self.request(others, {"op": "share", "sid": sid, "agent": addr, "env": env["id"], "R": env["R"],
                                         "coord": me}, SHARE_WAIT, need=t - 1,
                                ok=lambda r: r.get("ok") and r.get("seq", -1) >= my_seq)
            lagging = []
            for node_addr, r in resp.items():
                if not r.get("ok"):
                    continue
                c = str(r["cid"])
                if not self._is_custodian_node(rec, node_addr, c):
                    continue
                if r["seq"] > my_seq:
                    raise Behind(node_addr)
                if r["seq"] < my_seq:
                    lagging.append(node_addr)
                    continue
                if not dleq_verify(rec["verif"][c], env["R"], r["D"], r["dc"], r["ds"], env["id"]):
                    self.event("security", f"{rec['name']}: custodian {c} sent a bad decryption share")
                    continue
                if len(quorum) < t:
                    quorum.append(c)
                    nonces[c], dshares[c] = r["Rn"], r["D"]
            for node_addr in lagging:
                self._push_snapshot(addr, node_addr)
            if len(quorum) < t:
                raise ProofError(f"quorum unavailable: {len(quorum)} of {t} custodians answered")
        call = E.open_with_secret(env, combine_in_exponent({int(c): v for c, v in dshares.items()}))
        if call.get("type") != "call" or call.get("agent") != addr:
            return
        if call["call"] in ent["calls"]:
            return
        caller, member = self._caller(call)
        code = self._code_for(rec)
        ctx = {"agent": addr, "caller": caller, "member": member, "now": now(), "seq": my_seq + 1, "call": call["call"]}
        state, reply, fuel = self.runtime.run(rec["runtime"], code, ent["state"], call["request"], ctx,
                                              min(int(call.get("fuel", DEFAULT_FUEL)), MAX_FUEL))
        read_only = hhex(state) == hhex(ent["state"])
        T = {"agent": addr, "seq": my_seq if read_only else my_seq + 1,
             "prev": (hhex(ent["head"]) if ent["head"] else None) if not read_only else (ent["head"] or {}).get("prev"),
             "call": call["call"], "req": hhex(call["request"]), "state": hhex(state), "reply": hhex(reply),
             "now": ctx["now"], "fuel": fuel, "member": member, "caller": caller, "read": read_only}
        msg = ("transition", T)
        Ragg = 1
        for v in nonces.values():
            Ragg = Ragg * v % P
        c = schnorr_challenge(rec["X"], Ragg, msg)
        qids = sorted(int(q) for q in quorum)
        if not read_only and not self._claim_step(ent, T["seq"], self.addr):
            raise Retry("this node already co-signed another transition at this step")
        s = partial_sign(k, ent["share"], c, lagrange(int(me), qids))
        if t > 1:
            members = [rec["custodians"][q] for q in quorum if q != me]
            resp = self.request(members, {"op": "sign", "sid": sid, "agent": addr, "purpose": "call", "call": call,
                                          "T": T, "nonces": nonces, "quorum": qids}, SIGN_WAIT, need=len(members))
            for q in quorum:
                if q == me:
                    continue
                r = resp.get(rec["custodians"][q])
                if not r or not r.get("ok"):
                    # Another session may have committed in between. Whoever is behind catches up, then retry.
                    their = (r or {}).get("seq")
                    if isinstance(their, int) and their > my_seq:
                        raise Behind(rec["custodians"][q])
                    if isinstance(their, int) and their < my_seq:
                        self._push_snapshot(addr, rec["custodians"][q])
                        raise Retry(f"custodian {q} was behind (seq {their} < {my_seq}) and was sent the newest state")
                    if "already co-signed" in str((r or {}).get("why", "")):
                        raise Retry(f"custodian {q} already co-signed another transition at this step")
                    raise ProofError(f"custodian {q} did not co-sign: {(r or {}).get('why', 'no answer')}")
                if not partial_verify(r["s"], nonces[q], rec["verif"][q], c, lagrange(int(q), qids)):
                    raise ProofError(f"custodian {q} sent an invalid partial signature")
                s = (s + r["s"]) % Q
        sig = (c, s)
        if not schnorr_verify(rec["X"], msg, sig):
            raise ProofError("combined signature does not verify")
        commit = {"op": "commit", "agent": addr, "T": T, "sig": sig, "call": call, "env": env["id"]}
        qnodes = [rec["custodians"][q] for q in quorum if q != me]
        if read_only:  # nothing changed: no commit round, the signed reply is the whole result
            with self.lock:
                ent["calls"] = (ent["calls"] + [call["call"]])[-500:]
                ent["envs"] = (ent["envs"] + [env["id"]])[-500:]
            qnodes = []
        else:
            self._apply(addr, T, sig, state, call["call"], env["id"])
        if qnodes:  # every quorum member holds the new state before the caller hears back
            acks = self.request(qnodes, commit, SIGN_WAIT, need=len(qnodes))
            missing = [n for n in qnodes if not acks.get(n, {}).get("ok")]
            if missing:
                self.event("call", f"{rec['name']}: {len(missing)} quorum member(s) did not confirm the commit yet")
        for c2, node_addr in rec["custodians"].items():
            if c2 != me and node_addr not in qnodes and not read_only:
                self.send_node(node_addr, dict(commit, type="ctl"))
        self.publish_env(E.seal(call["reply"]["X"], call["reply"]["D"],
                                {"type": "reply", "call": call["call"], "reply": reply, "T": T, "sig": sig,
                                 "fuel": fuel, "host": self.name, "quorum": len(quorum)}, ttl=300))
        who = "anonymous member" if member and not caller else (self._name(caller) if caller else "anonymous")
        self.event("call", f"{rec['name']}: ran {'read-only ' if read_only else ''}call from {who} with "
                           f"{len(quorum)} of {len(rec['custodians'])} custodians, seq {T['seq']}, fuel {fuel:,}", agent=addr)

    def _name(self, addr):
        r = self.index.head(addr) if addr else None
        return r["name"] if r else addr

    def _code_for(self, rec) -> bytes:
        if rec["runtime"] == "builtin":
            return MINT_SRC if rec["code"] == MINT_HASH else b""
        code = self.code.get(rec["code"])
        if code is None:
            raise AgentError("code not available on this node yet")
        return code

    def _apply(self, addr, T, sig, state, call_id, env_id):
        with self.lock:
            ent = self.custody[addr]
            ent["state"], ent["head"], ent["head_sig"] = state, T, sig
            if (ent.get("pending") or {}).get("seq", 0) <= T["seq"]:
                ent.pop("pending", None)
            ent["calls"] = (ent["calls"] + [call_id])[-500:]
            if env_id:
                ent["envs"] = (ent["envs"] + [env_id])[-500:]
        self._save_custody(addr)

    # ---- one signature per step
    # A custodian signs at most one state-changing transition for each step (seq) of an agent, whether it
    # coordinates or co-signs, until that transition is committed or 30 seconds pass. Two coordinators
    # racing for the same step can then never both collect a quorum: any two quorums share a custodian.
    def _claim_step(self, ent, seq: int, coord: str) -> bool:
        with self.sign_lock:
            p = ent.get("pending")
            if p and p["seq"] >= seq and p["coord"] != coord and time.time() - p["ts"] < 30:
                return False
            ent["pending"] = {"seq": seq, "ts": time.time(), "coord": coord}
            return True

    def _release_step(self, addr, env_id=None):
        """Give up coordinating: drop this node's own claim, and tell the co-custodians to drop the claims
        and the 'busy with this envelope' marks they hold for this node, so another coordinator can go on.
        The aborted transition was never fully signed, so releasing its claims can't fork the state."""
        ent, rec = self.custody.get(addr), self.index.head(addr)
        if ent:
            with self.sign_lock:
                if (ent.get("pending") or {}).get("coord") == self.addr:
                    ent.pop("pending", None)
        if env_id and self.busy.get(env_id, (None,))[0] == self.addr:
            self.busy.pop(env_id, None)
        for a in (rec["custodians"].values() if rec else []):
            if a != self.addr:
                try:
                    self.send_node(a, {"type": "ctl", "op": "abort", "agent": addr, "env": env_id}, ttl=30)
                except ProofError:
                    pass

    def _ctl_abort(self, msg):
        ent = self.custody.get(msg.get("agent"))
        if ent:
            with self.sign_lock:
                if (ent.get("pending") or {}).get("coord") == msg["sender"]:
                    ent.pop("pending", None)
        env_id = msg.get("env")
        if env_id and self.busy.get(env_id, (None,))[0] == msg["sender"]:
            self.busy.pop(env_id, None)

    # ---- co-custodian side
    def _pending_block(self, addr, ent) -> str | None:
        p = ent.get("pending")
        if not p:
            return None
        if time.time() - p["ts"] < 30:
            return "waiting for the commit of a transition this custodian co-signed"
        ent.pop("pending", None)  # the commit never came: fetch the newest signed state instead
        self.pool.submit(self._guard, self.sync_agent, addr)
        return "catching up"

    def _ctl_share(self, msg):
        addr = msg["agent"]
        rec, ent = self.index.head(addr), self.custody.get(addr)
        if not rec or not ent or not self._is_custodian_node(rec, msg["sender"], msg["coord"]):
            return self.respond(msg, ok=False, why="not a custodian pair")
        self.agent_activity[addr] = (msg["sender"], time.time())
        blocked = self._pending_block(addr, ent)
        if blocked:
            return self.respond(msg, ok=False, why=blocked)
        holder = self.busy.get(msg["env"])
        if holder and holder[0] != msg["sender"] and time.time() - holder[1] < 30:
            return self.respond(msg, ok=False, why="already working with another coordinator")
        if msg["env"] in ent["envs"]:
            return self.respond(msg, ok=False, why="already handled")
        self.busy[msg["env"]] = (msg["sender"], time.time())
        k = rand_scalar()
        D, dc, ds = dleq_prove(ent["share"], msg["R"], msg["env"])
        self.staged[msg["sid"]] = {"k": k, "coord": msg["sender"], "agent": addr, "ts": now()}
        self.respond(msg, ok=True, cid=ent["cid"], D=D, dc=dc, ds=ds, Rn=gpow(G, k),
                     seq=ent["head"]["seq"] if ent["head"] else 0)

    def _ctl_nonce(self, msg):
        addr = msg["agent"]
        rec, ent = self.index.head(addr), self.custody.get(addr)
        if not rec or not ent or not self._is_custodian_node(rec, msg["sender"]):
            return self.respond(msg, ok=False, why="not a custodian pair")
        self.agent_activity[addr] = (msg["sender"], time.time())
        blocked = self._pending_block(addr, ent)
        if blocked:
            return self.respond(msg, ok=False, why=blocked)
        k = rand_scalar()
        self.staged[msg["sid"]] = {"k": k, "coord": msg["sender"], "agent": addr, "ts": now()}
        self.respond(msg, ok=True, cid=ent["cid"], Rn=gpow(G, k), seq=ent["head"]["seq"] if ent["head"] else 0)

    def _ctl_sign(self, msg):
        st = self.staged.pop(msg["sid"], None)
        addr = msg["agent"]
        rec, ent = self.index.head(addr), self.custody.get(addr)
        if not st or st["coord"] != msg["sender"] or st["agent"] != addr or not ent:
            return self.respond(msg, ok=False, why="no matching session")
        try:
            if msg["purpose"] == "call":
                m = self._check_call_proposal(rec, ent, msg)
            elif msg["purpose"] == "record":
                m = self._check_record_proposal(rec, msg)
            else:
                raise ProofError("unknown purpose")
            Ragg = 1
            for v in msg["nonces"].values():
                Ragg = Ragg * v % P
            c = schnorr_challenge(rec["X"], Ragg, m)
            if int(ent["cid"]) not in msg["quorum"] or msg["nonces"].get(ent["cid"]) != gpow(G, st["k"]):
                raise ProofError("this custodian's nonce is not in the proposal")
            if msg["purpose"] == "call" and not msg["T"].get("read"):
                if not self._claim_step(ent, msg["T"]["seq"], msg["sender"]):
                    raise ProofError("already co-signed another transition at this step")
            s = partial_sign(st["k"], ent["share"], c, lagrange(int(ent["cid"]), msg["quorum"]))
        except (ProofError, AgentError, KeyError, ValueError) as e:
            self.event("security", f"{rec['name'] if rec else addr}: refused to co-sign: {e}")
            return self.respond(msg, ok=False, why=str(e), seq=ent["head"]["seq"] if ent["head"] else 0)
        self.respond(msg, ok=True, s=s)

    def _check_call_proposal(self, rec, ent, msg):
        T, call = msg["T"], msg["call"]
        my_seq = ent["head"]["seq"] if ent["head"] else 0
        if T.get("read"):
            if T["seq"] != my_seq or T["state"] != hhex(ent["state"]):
                raise ProofError("read-only proposal does not match this replica's state")
        elif T["agent"] != rec["addr"] or T["seq"] != my_seq + 1 or T["prev"] != (hhex(ent["head"]) if ent["head"] else None):
            raise ProofError("proposal does not extend this replica's state")
        if abs(T["now"] - now()) > CLOCK_SKEW:
            raise ProofError("proposal clock is off")
        if call["call"] in ent["calls"] or call["call"] != T["call"] or call["agent"] != rec["addr"]:
            raise ProofError("call replayed or mismatched")
        caller, member = self._caller(call)
        ctx = {"agent": rec["addr"], "caller": caller, "member": member, "now": T["now"], "seq": T["seq"], "call": T["call"]}
        state, reply, fuel = self.runtime.run(rec["runtime"], self._code_for(rec), ent["state"], call["request"], ctx,
                                              min(int(call.get("fuel", DEFAULT_FUEL)), MAX_FUEL))
        if (hhex(state), hhex(reply), hhex(call["request"]), fuel, caller, member) != \
                (T["state"], T["reply"], T["req"], T["fuel"], T["caller"], T["member"]):
            raise ProofError("re-running the call gives a different result")
        if T.get("read") != (hhex(state) == hhex(ent["state"])):
            raise ProofError("read-only flag is wrong")
        if not T.get("read"):
            self.staged_commits[(rec["addr"], T["seq"])] = {"T": T, "state": state}
        return ("transition", T)

    def _ctl_commit(self, msg):
        ok = self._commit(msg)
        if msg.get("rid"):
            self.respond(msg, ok=ok)

    def _commit(self, msg) -> bool:
        addr, T, sig = msg["agent"], msg["T"], msg["sig"]
        rec, ent = self.index.head(addr), self.custody.get(addr)
        if not rec or not ent or not self._is_custodian_node(rec, msg["sender"]):
            return False
        if not schnorr_verify(rec["X"], ("transition", T), sig):
            self.event("security", f"{rec['name']}: commit with a bad signature ignored")
            return False
        with self.agent_locks[addr]:
            ent = self.custody.get(addr)
            my_seq = ent["head"]["seq"] if ent["head"] else 0
            if T["seq"] <= my_seq:
                return True
            if T["seq"] > my_seq + 1 or T["prev"] != (hhex(ent["head"]) if ent["head"] else None):
                self._sync_from(addr, msg["sender"])
                return (self.custody[addr]["head"] or {}).get("seq", 0) >= T["seq"]
            staged = self.staged_commits.pop((addr, T["seq"]), None)
            if staged and staged["T"] == T:
                state = staged["state"]
            else:
                call = msg["call"]
                caller, member = self._caller(call)
                ctx = {"agent": addr, "caller": caller, "member": member, "now": T["now"], "seq": T["seq"], "call": T["call"]}
                state, reply, _ = self.runtime.run(rec["runtime"], self._code_for(rec), ent["state"], call["request"],
                                                   ctx, min(int(call.get("fuel", DEFAULT_FUEL)), MAX_FUEL))
                if hhex(state) != T["state"]:
                    self._sync_from(addr, msg["sender"])
                    return (self.custody[addr]["head"] or {}).get("seq", 0) >= T["seq"]
            self._apply(addr, T, sig, state, T["call"], msg.get("env"))
            return True

    # ---- catching up
    def _snapshot(self, addr):
        ent = self.custody[addr]
        return {"state": ent["state"], "T": ent["head"], "sig": ent["head_sig"], "calls": ent["calls"][-200:],
                "envs": ent["envs"][-200:]}

    def _push_snapshot(self, addr, node_addr):
        self.send_node(node_addr, {"type": "ctl", "op": "snapshot", "agent": addr, **self._snapshot(addr)})

    def _ctl_sync_req(self, msg):
        rec = self.index.head(msg["agent"])
        if rec and msg["agent"] in self.custody and self._is_custodian_node(rec, msg["sender"]):
            self.respond(msg, ok=True, **self._snapshot(msg["agent"]))

    def _adopt_snapshot(self, addr, snap) -> bool:
        rec, ent = self.index.head(addr), self.custody.get(addr)
        T = snap.get("T")
        if not rec or not ent or not T:
            return False
        my_seq = ent["head"]["seq"] if ent["head"] else 0
        if T["seq"] <= my_seq or hhex(snap["state"]) != T["state"] or not schnorr_verify(rec["X"], ("transition", T), snap["sig"]):
            return False
        with self.lock:
            ent["state"], ent["head"], ent["head_sig"] = snap["state"], T, snap["sig"]
            if (ent.get("pending") or {}).get("seq", 0) <= T["seq"]:
                ent.pop("pending", None)
            ent["calls"] = list(dict.fromkeys(ent["calls"] + snap["calls"]))[-500:]
            ent["envs"] = list(dict.fromkeys(ent["envs"] + snap["envs"]))[-500:]
        self._save_custody(addr)
        self.event("sync", f"{rec['name']}: caught up to seq {T['seq']} from a signed snapshot")
        return True

    def _ctl_snapshot(self, msg):
        rec = self.index.head(msg["agent"])
        if rec and self._is_custodian_node(rec, msg["sender"]):
            with self.agent_locks[msg["agent"]]:
                self._adopt_snapshot(msg["agent"], msg)

    def _sync_from(self, addr, node_addr):
        r = self.request([node_addr], {"op": "sync_req", "agent": addr}, 10, need=1).get(node_addr)
        if r and r.get("ok"):
            self._adopt_snapshot(addr, r)

    def sync_agent(self, addr):
        """Ask every co-custodian for its latest signed state and adopt the newest."""
        rec = self.index.head(addr)
        others = [n for c, n in rec["custodians"].items() if n != self.addr]
        resp = self.request(others, {"op": "sync_req", "agent": addr}, 8, need=len(others))
        for r in sorted(resp.values(), key=lambda r: -(r.get("T") or {}).get("seq", 0)):
            if r.get("ok") and self._adopt_snapshot(addr, r):
                break

    # ------------------------------------------------------------------ rotating custody (same key, same address)
    def rotate(self, ref: str, remove: str, add: str) -> dict:
        rec = self.index.resolve(ref)
        ent = self.custody.get(rec["addr"])
        if not ent:
            raise ProofError("rotate from a node that currently holds this agent")
        rm, ad = self.node_rec(remove)["addr"], self.node_rec(add)["addr"]
        cust = dict(rec["custodians"])
        rm_cid = next((c for c, a in cust.items() if a == rm), None)
        if rm_cid is None:
            raise ValueError(f"{remove} is not a custodian")
        if ad in cust.values():
            raise ValueError(f"{add} is already a custodian")
        if rm == self.addr:
            raise ValueError("run the rotation from a custodian that stays")
        addr, t = rec["addr"], rec["t"]
        new_id = max(int(c) for c in cust) + 1
        new_cust = {c: a for c, a in cust.items() if c != rm_cid}
        new_cust[str(new_id)] = ad
        new_ids = sorted(int(c) for c in new_cust)
        sid = secrets.token_hex(8)
        with self.agent_locks[addr]:
            ent = self.custody[addr]
            me = ent["cid"]
            k = rand_scalar()
            nonces, quorum = {me: gpow(G, k)}, [me]
            others = [a for c, a in cust.items() if c not in (me, rm_cid)] + [rm]
            if t > 1:
                resp = self.request(others, {"op": "nonce", "sid": sid, "agent": addr}, SHARE_WAIT, need=len(others))
                for a in others:  # prefer custodians that stay
                    r = resp.get(a)
                    if r and r.get("ok") and len(quorum) < t and self._is_custodian_node(rec, a, r["cid"]):
                        quorum.append(str(r["cid"]))
                        nonces[str(r["cid"])] = r["Rn"]
                if len(quorum) < t:
                    raise ProofError(f"quorum unavailable: {len(quorum)} of {t}")
            qids = sorted(int(q) for q in quorum)
            target = rec["seq"] + 1
            commits = {}
            commits[me] = self._deal_subshares(addr, ent, qids, new_ids, new_cust, target, sid)
            members = [cust[q] for q in quorum if q != me]
            if members:
                resp = self.request(members, {"op": "reshare", "sid": sid, "agent": addr, "quorum": qids,
                                              "new_ids": new_ids, "new_cust": new_cust, "target": target},
                                    SIGN_WAIT, need=len(members))
                for q in quorum:
                    if q != me:
                        r = resp.get(cust[q])
                        if not r or not r.get("ok"):
                            raise ProofError(f"custodian {q} did not reshare")
                        commits[q] = r["commits"]
            new_verif = self._verif_from_commits(commits, new_ids)
            if combine_in_exponent({j: new_verif[str(j)] for j in new_ids[:t]}) != rec["X"]:
                raise ProofError("reshared key does not match the agent's key")
            new_rec = dict(body(rec), verif=new_verif, custodians=new_cust, seq=target, prev=record_id(rec))
            m = record_msg(new_rec)
            Ragg = 1
            for v in nonces.values():
                Ragg = Ragg * v % P
            c = schnorr_challenge(rec["X"], Ragg, m)
            s = partial_sign(k, ent["share"], c, lagrange(int(me), qids))
            if members:
                resp = self.request(members, {"op": "sign", "sid": sid, "agent": addr, "purpose": "record",
                                              "rec": new_rec, "commits": commits, "nonces": nonces, "quorum": qids},
                                    SIGN_WAIT, need=len(members))
                for q in quorum:
                    if q != me:
                        r = resp.get(cust[q])
                        if not r or not r.get("ok"):
                            raise ProofError(f"custodian {q} refused the new record: {(r or {}).get('why')}")
                        s = (s + r["s"]) % Q
            new_rec["sig"] = (c, s)
            if not schnorr_verify(rec["X"], m, new_rec["sig"]):
                raise ProofError("new record signature does not verify")
            self.send_node(ad, {"type": "ctl", "op": "join", "agent": addr, "cid": new_id, "d": ent["d"],
                                "code": self._code_for(rec) if rec["runtime"] != "builtin" else None,
                                **self._snapshot(addr)})
        self.ingest({"k": "rec", "rec": new_rec})
        self.event("rotate", f"{rec['name']}: custody moved from {self._name(rm)} to {self._name(ad)}; "
                             f"same key, same address, seq {target}")
        return {"addr": addr, "seq": target, "custodians": [self._name(a) for a in new_cust.values()]}

    def _deal_subshares(self, addr, ent, qids, new_ids, new_cust, target, sid):
        lam = lagrange(int(ent["cid"]), qids)
        subs, commits = poly_deal(lam * ent["share"], len(qids), new_ids)
        for j in new_ids:
            node_addr = new_cust[str(j)]
            if node_addr == self.addr:
                self._take_subshare(addr, target, ent["cid"], j, subs[j], commits)
            else:
                self.send_node(node_addr, {"type": "ctl", "op": "subshare", "agent": addr, "target": target,
                                           "from": ent["cid"], "to": j, "sub": subs[j], "commits": commits})
        return commits

    @staticmethod
    def _verif_from_commits(commits: dict, new_ids) -> dict:
        out = {}
        for j in new_ids:
            v = 1
            for cm in commits.values():
                v = v * feldman_eval(cm, j) % P
            out[str(j)] = v
        return out

    def _ctl_reshare(self, msg):
        addr = msg["agent"]
        rec, ent = self.index.head(addr), self.custody.get(addr)
        st = self.staged.get(msg["sid"])
        if not rec or not ent or not st or st["coord"] != msg["sender"]:
            return self.respond(msg, ok=False, why="no matching session")
        if msg["target"] != rec["seq"] + 1:
            return self.respond(msg, ok=False, why="stale rotation")
        commits = self._deal_subshares(addr, ent, msg["quorum"], msg["new_ids"], msg["new_cust"], msg["target"], msg["sid"])
        st["reshare"] = {"new_ids": msg["new_ids"], "new_cust": msg["new_cust"]}
        self.respond(msg, ok=True, commits=commits)

    def _check_record_proposal(self, rec, msg):
        new, st = msg["rec"], self.staged.get(msg["sid"]) or {}
        if new["seq"] != rec["seq"] + 1 or new["prev"] != record_id(rec):
            raise ProofError("record does not extend the current one")
        for k in ("addr", "X", "D", "name", "kind", "t", "runtime", "code"):
            if new[k] != rec[k]:
                raise ProofError(f"rotation may not change {k}")
        if self._verif_from_commits(msg["commits"], sorted(int(c) for c in new["custodians"])) != new["verif"]:
            raise ProofError("verification shares do not match the dealt commitments")
        return record_msg(new)

    def _ctl_subshare(self, msg):
        rec = self.index.head(msg["agent"])
        if rec and self._is_custodian_node(rec, msg["sender"], msg["from"]):
            self._take_subshare(msg["agent"], msg["target"], str(msg["from"]), msg["to"], msg["sub"], msg["commits"])

    def _take_subshare(self, addr, target, frm, j, sub, commits):
        if gpow(G, sub) != feldman_eval(commits, j):
            return self.event("security", f"sub-share from custodian {frm} failed its commitment check")
        self.subshares.setdefault((addr, target), {})[frm] = (j, sub)
        pend = self.pending_rotation.get(addr)
        if pend:
            self._finish_rotation(pend)

    def _ctl_join(self, msg):
        rec = self.index.head(msg["agent"])
        if rec and self._is_custodian_node(rec, msg["sender"]):
            if msg.get("code") and code_hash(msg["code"]) == rec["code"]:
                self.ingest({"k": "code", "hash": rec["code"], "code": msg["code"]})
            self.joins[msg["agent"]] = msg
            pend = self.pending_rotation.get(msg["agent"])
            if pend:
                self._finish_rotation(pend)

    def _finish_rotation(self, rec):
        addr = rec["addr"]
        mine = [c for c, a in rec["custodians"].items() if a == self.addr]
        ent = self.custody.get(addr)
        if not mine:
            if ent:
                with self.lock:
                    self.custody.pop(addr, None)
                self._save_custody(addr)
                self.event("custody", f"{rec['name']}: this node was rotated out; its share is deleted")
            return
        j = mine[0]
        if ent and ent.get("rotated_to") == rec["seq"]:
            return
        dealers = self.subshares.get((addr, rec["seq"]), {})
        needed = rec["t"]
        if len(dealers) < needed or (not ent and addr not in self.joins):
            self.pending_rotation[addr] = rec
            return
        share = sum(sub for (_, sub) in dealers.values()) % Q
        if gpow(G, share) != rec["verif"][j]:
            self.pending_rotation[addr] = rec
            return
        self.pending_rotation.pop(addr, None)
        with self.lock:
            if ent is None:
                jm = self.joins.pop(addr)
                ent = {"addr": addr, "cid": j, "share": share, "d": jm["d"], "state": None, "head": None,
                       "head_sig": None, "calls": [], "envs": []}
                self.custody[addr] = ent
                self._adopt_snapshot(addr, jm)
            ent.update(cid=j, share=share, rotated_to=rec["seq"])
        self._save_custody(addr)
        self.subshares.pop((addr, rec["seq"]), None)
        self.event("custody", f"{rec['name']}: now custodian {j} under record seq {rec['seq']} "
                              f"(new share verified against the published commitments)")

    # ------------------------------------------------------------------ wallet and payments (node agent)
    def _wallet_call(self, call: dict):
        if call.get("agent") != self.addr or call["call"] in self.node_calls_seen:
            return
        self.node_calls_seen.append(call["call"])
        try:
            caller, _ = self._caller(call)
            req = call["request"] or {}
            op = req.get("op")
            if op == "ping":
                reply = {"pong": self.name}
            elif op == "paid":
                reply = self._invoice_paid(req, caller)
            else:
                reply = {"error": f"unknown op {op!r}"}
        except Exception as e:
            reply = {"error": str(e)}
        self.publish_env(E.seal(call["reply"]["X"], call["reply"]["D"],
                                {"type": "reply", "call": call["call"], "reply": reply, "host": self.name,
                                 "sig": schnorr_sign(self.x, ("node-reply", call["call"], reply))}, ttl=300))

    def invoice(self, amount_cents: int, mint: str, memo: str = "", ttl: int = 900) -> str:
        m = self.index.resolve(mint)
        if m["code"] != MINT_HASH:
            raise ValueError(f"{mint} is not a mint")
        pre = secrets.token_bytes(32)
        ph = hbytes_hex(pre)
        self.invoices[ph] = {"preimage": pre.hex(), "amount": amount_cents, "mint": m["addr"], "memo": memo,
                             "status": "open", "created": now()}
        save(self._p("invoices.json"), self.invoices)
        return (f"devpal v1\npay      {amount_cents / 100:.2f} CR\nto       {self.addr}\nmint     {m['addr']}\n"
                f"lock     sha256:{ph}\nmemo     \"{memo}\"\nexpires  {ttl // 60}m\n")

    def _invoice_paid(self, req, caller):
        ph = str(req.get("phash"))
        inv = self.invoices.get(ph)
        if not inv:
            raise ValueError("unknown invoice")
        if inv["status"] == "paid":
            return {"preimage": inv["preimage"], "memo": inv["memo"]}
        lock = self.call(inv["mint"], {"op": "lock_status", "phash": ph})["reply"].get("lock")
        if not lock or lock["to"] != self.addr or lock["amount"] != inv["amount"] or lock["state"] != "locked":
            raise ValueError("no matching lock at the mint")
        res = self.call(inv["mint"], {"op": "settle", "phash": ph, "preimage": inv["preimage"]})["reply"]
        if "error" in res:
            raise ValueError(res["error"])
        inv.update(status="paid", paid_by=caller, paid_at=now())
        save(self._p("invoices.json"), self.invoices)
        self.event("pay", f"invoice {ph[:10]}… paid: {inv['amount'] / 100:.2f} CR from {self._name(caller)}")
        return {"preimage": inv["preimage"], "memo": inv["memo"]}

    def preview(self, code_text: str) -> dict:
        it = parse_payment_code(code_text)
        payee, mint = self.index.resolve(it["to"]), self.index.resolve(it["mint"])
        if payee["kind"] != "node":
            raise ValueError("payee must be a node wallet")
        if mint["code"] != MINT_HASH:
            raise ValueError("that mint is not running the built-in mint code")
        if not (self.index.prove_member(payee["addr"]) and self.index.prove_member(mint["addr"])):
            raise ProofError("membership proof failed")
        return {**it, "payee_name": payee["name"], "mint_name": mint["name"], "mint_custody": f"{mint['t']} of {len(mint['custodians'])}",
                "root": self.index.root().hex()}

    def pay(self, code_text: str) -> dict:
        pv = self.preview(code_text)
        exp = now() + pv["ttl"]
        lock = self.call(pv["mint"], {"op": "lock", "to": pv["to"], "amount": pv["amount"], "phash": pv["phash"],
                                      "expiry": exp})
        if "error" in lock["reply"]:
            raise ValueError("mint refused the lock: " + lock["reply"]["error"])
        rec = {"phash": pv["phash"], "amount": pv["amount"], "to": pv["payee_name"], "mint": pv["mint"],
               "memo": pv["memo"], "status": "locked", "expiry": exp, "ts": now(), "fuel": lock["fuel"]}
        self.payments.insert(0, rec)
        save(self._p("payments.json"), self.payments)
        try:
            ans = self.call(pv["to"], {"op": "paid", "phash": pv["phash"], "mint": pv["mint"]})
        except TimeoutError:
            rec["status"] = "waiting: payee did not answer; refund after expiry with `agentnet refund`"
            save(self._p("payments.json"), self.payments)
            raise
        r = ans["reply"]
        if "error" in r or hbytes_hex(bytes.fromhex(r.get("preimage", ""))) != pv["phash"]:
            rec["status"] = "failed: " + r.get("error", "bad preimage")
            save(self._p("payments.json"), self.payments)
            raise ValueError(rec["status"])
        rec.update(status="paid", preimage=r["preimage"])
        save(self._p("payments.json"), self.payments)
        self.event("pay", f"paid {pv['amount'] / 100:.2f} CR to {pv['payee_name']}; receipt preimage verified")
        return rec

    def refund(self, phash: str) -> dict:
        p = next((p for p in self.payments if p["phash"] == phash), None)
        if not p:
            raise ValueError("no such payment")
        r = self.call(p["mint"], {"op": "refund", "phash": phash})["reply"]
        if "error" in r:
            raise ValueError(r["error"])
        p["status"] = "refunded"
        save(self._p("payments.json"), self.payments)
        return p

    # ------------------------------------------------------------------ views
    def agents_view(self) -> list[dict]:
        out = []
        for r in self.index.live():
            ent = self.custody.get(r["addr"])
            out.append({"addr": r["addr"], "name": r["name"], "kind": r["kind"], "t": r["t"], "n": len(r["custodians"]),
                        "custodians": [self._name(a) for a in r["custodians"].values()], "runtime": r["runtime"],
                        "code": r["code"], "seq": r["seq"], "mint": r["code"] == MINT_HASH,
                        "held": bool(ent), "state_seq": (ent["head"] or {}).get("seq", 0) if ent else None})
        return out

    def status(self) -> dict:
        return {"name": self.name, "addr": self.addr, "peers": self.peers, "agents": len(self.index.live()),
                "custody": len(self.custody), "root": self.index.root().hex(), "items": len(self.items),
                "stats": dict(self.stats), "allow_python": self.runtime.allow_python, "trust": self.trust}


def hbytes_hex(b: bytes) -> str:
    import hashlib
    return hashlib.sha256(b).hexdigest()


def parse_payment_code(text: str) -> dict:
    lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip() and not ln.strip().startswith("#")]
    if not lines or lines[0].split() != ["devpal", "v1"]:
        raise ValueError('the first line must be "devpal v1"')
    f = {}
    for ln in lines[1:]:
        key, _, val = ln.partition(" ")
        f[key] = val.split("#")[0].strip() if key != "memo" else val.strip()
    for k in ("pay", "to", "mint", "lock"):
        if k not in f:
            raise ValueError(f'missing the "{k}" line')
    amt, _, unit = f["pay"].partition(" ")
    if unit.strip() != "CR":
        raise ValueError("this network settles test credits (CR)")
    cents = round(float(amt) * 100)
    if cents <= 0:
        raise ValueError("amount must be positive")
    ttl = f.get("expires", "15m")
    secs = int(ttl[:-1]) * {"s": 1, "m": 60, "h": 3600}.get(ttl[-1], 60)
    return {"amount": cents, "to": f["to"], "mint": f["mint"], "phash": f["lock"].removeprefix("sha256:"),
            "memo": f.get("memo", "").strip('"'), "ttl": min(secs, 86400)}
