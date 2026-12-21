"""Chunks: content-addressed data that nodes keep only by choice, fetched from the nodes that have it.

Unlike records and code, chunks are never gossiped. A node stores a chunk because it put it there (upload)
or fetched it (watched it), and it can drop it again. Finding who has a chunk is the application's job:
the video example keeps a signed list of holder node addresses in the channel agent, like a tracker.

Fetching, without anyone's IP address:
  1. The fetcher sends a signed control request, encrypted to one holder node's key and carried by the
     normal envelope network: "send me chunk H, encrypted under key K, into mailbox slot S on one of these
     relays" (the relays the fetcher itself connects to).
  2. The holder encrypts the chunk under K and POSTs it to /net/drop/S on the first relay it can reach.
     If it can reach none, it sends the chunk back inside its (encrypted) reply instead.
  3. The fetcher downloads /net/drop/S from its relay, decrypts it, and checks the hash.

The relay holds a drop for at most DROP_TTL seconds, sees only ciphertext, and deletes it once fetched.
Slots are 128-bit random, so only the fetcher can find its drop.
"""
from __future__ import annotations

import collections
import hashlib
import os
import random
import secrets
import threading
import time
import urllib.error
import urllib.request

from .crypto import ProofError, aead_open, aead_seal

MAX_CHUNK = 1_500_000               # bytes; small enough to fit, hex-encoded, in one envelope reply
DROP_TTL = 120                       # seconds a relay keeps an uncollected drop
DROP_MAX_TOTAL = 64 * 1024 * 1024    # bytes of drops one relay holds at once
ASK_WAIT = 10.0                      # seconds to wait for one holder before trying the next


def chunk_hash(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _hex_of(h: str) -> str:
    if not isinstance(h, str) or not h.startswith("sha256:") or len(h) != 71:
        raise ValueError("chunk hashes look like sha256:<64 hex digits>")
    int(h[7:], 16)
    return h[7:]


class ChunkStore:
    """A directory of chunks named by their hash."""

    def __init__(self, path: str):
        self.path = path
        os.makedirs(path, exist_ok=True)

    def _f(self, h: str) -> str:
        return os.path.join(self.path, _hex_of(h))

    def put(self, data: bytes) -> str:
        if len(data) > MAX_CHUNK:
            raise ValueError(f"chunks are at most {MAX_CHUNK} bytes")
        h = chunk_hash(data)
        if not os.path.exists(self._f(h)):
            tmp = self._f(h) + ".tmp"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, self._f(h))
        return h

    def get(self, h: str) -> bytes | None:
        try:
            with open(self._f(h), "rb") as f:
                data = f.read()
        except FileNotFoundError:
            return None
        return data if chunk_hash(data) == h else None

    def has(self, h: str) -> bool:
        return os.path.exists(self._f(h))

    def drop(self, h: str) -> bool:
        try:
            os.remove(self._f(h))
            return True
        except FileNotFoundError:
            return False

    def stats(self) -> dict:
        files = [f for f in os.listdir(self.path) if not f.endswith(".tmp")]
        return {"chunks": len(files), "bytes": sum(os.path.getsize(os.path.join(self.path, f)) for f in files)}


class DropBox:
    """The relay side: short-lived mailbox slots that one holder writes and one fetcher reads."""

    def __init__(self):
        self.slots: collections.OrderedDict[str, tuple[float, bytes]] = collections.OrderedDict()
        self.lock = threading.Lock()

    def _expire(self):
        t = time.time()
        for s in [s for s, (exp, _) in self.slots.items() if exp < t]:
            del self.slots[s]

    def put(self, slot: str, data: bytes) -> None:
        if not (isinstance(slot, str) and len(slot) == 32 and all(c in "0123456789abcdef" for c in slot)):
            raise ValueError("bad slot")
        if len(data) > MAX_CHUNK + 64:
            raise ValueError("drop too large")
        with self.lock:
            self._expire()
            if slot in self.slots:
                raise ValueError("slot already filled")
            if sum(len(d) for _, d in self.slots.values()) + len(data) > DROP_MAX_TOTAL:
                raise ValueError("relay drop box is full; try again shortly")
            self.slots[slot] = (time.time() + DROP_TTL, data)

    def take(self, slot: str) -> bytes | None:
        with self.lock:
            self._expire()
            ent = self.slots.pop(slot, None)
        return ent[1] if ent else None


def _http_bytes(url: str, data: bytes | None = None, timeout: float = 30) -> bytes:
    req = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET",
                                 headers={"Content-Type": "application/octet-stream"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _aad(h: str, slot: str) -> bytes:
    return f"agentnet-chunk|{h}|{slot}".encode()


# ---------------------------------------------------------------------------------------------- paying
# A holder can charge for chunks. The exchange uses the mint's hash locks, so neither side has to trust
# the other with more than one chunk's price:
#   1. The viewer asks for chunk H, naming a mint and the most it will pay.
#   2. The holder quotes its price, encrypts the chunk under a fresh key K, delivers the ciphertext as
#      usual, and answers with sha256(K) and the price. It keeps K.
#   3. The viewer locks the price at the mint, payable to the holder, under sha256(K), and says so.
#   4. The holder checks the lock is to itself for at least its price, then settles it by revealing K at
#      the mint: getting paid and handing over the key are one step. It also sends K back directly.
#   5. The viewer decrypts with K and checks the chunk hash. If the holder never answers, K is in the
#      mint's lock once settled; if it's never settled, the viewer refunds after the lock expires.
# A holder that sends junk still gets paid for that one chunk; the viewer sees the wrong hash and stops
# using it. Prices rise with load (below), so busy holders earn more and viewers drift to quieter ones.

LOCK_SECS = 600                      # how long a viewer's payment lock stays open before it can be refunded
LOAD_WINDOW = 60.0                   # seconds of recent sales that count as load


class Market:
    """A holder's prices and sales. Price = base * (1 + chunks sold in the last minute // surge_every)."""

    def __init__(self, node):
        self.node, self.lock = node, threading.Lock()
        cfg = _load_json(node._p("chunk_price.json")) or {}
        self.base, self.surge_every = int(cfg.get("base", 0)), max(1, int(cfg.get("surge_every", 20)))
        self.recent: collections.deque[float] = collections.deque()
        self.pending: dict[str, dict] = {}
        self.sales: list[dict] = _load_json(node._p("chunk_sales.json")) or []
        from concurrent.futures import ThreadPoolExecutor
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="chunk-settle")

    def set_price(self, base: int, surge_every: int | None = None) -> dict:
        if not isinstance(base, int) or base < 0:
            raise ValueError("price is a whole number of cents, 0 or more")
        with self.lock:
            self.base = base
            if surge_every:
                self.surge_every = max(1, int(surge_every))
            _save_json(self.node._p("chunk_price.json"), {"base": self.base, "surge_every": self.surge_every})
        return self.view()

    def _load(self) -> int:
        t = time.time()
        while self.recent and self.recent[0] < t - LOAD_WINDOW:
            self.recent.popleft()
        return len(self.recent)

    def quote(self) -> int:
        with self.lock:
            return self.base * (1 + self._load() // self.surge_every) if self.base else 0

    def offer(self, phash, key, h, price, viewer, mint):
        with self.lock:
            t = time.time()
            for k in [k for k, v in self.pending.items() if v["at"] < t - LOCK_SECS]:
                del self.pending[k]
            self.pending[phash] = {"key": key, "hash": h, "price": price, "viewer": viewer, "mint": mint, "at": t}
            self.recent.append(t)

    def take(self, phash, viewer):
        with self.lock:
            p = self.pending.get(phash)
            if p and p["viewer"] == viewer:
                return self.pending.pop(phash)
        return None

    def record_sale(self, phash, p):
        with self.lock:
            self.sales.append({"phash": phash, "hash": p["hash"], "price": p["price"],
                               "viewer": self.node._name(p["viewer"]), "at": int(time.time())})
            self.sales = self.sales[-1000:]
            _save_json(self.node._p("chunk_sales.json"), self.sales)

    def view(self) -> dict:
        with self.lock:
            load = self._load()
            price = self.base * (1 + load // self.surge_every) if self.base else 0
            return {"base": self.base, "surge_every": self.surge_every, "load_last_minute": load, "price_now": price,
                    "sold": len(self.sales), "earned": sum(x["price"] for x in self.sales),
                    "recent_sales": self.sales[-10:][::-1]}


def _load_json(path):
    from .wire import load
    return load(path)


def _save_json(path, obj):
    from .wire import save
    save(path, obj)


def _deliver(node, msg, sealed, slot, **fields):
    for url in list(msg.get("drops") or [])[:4]:
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            continue
        try:
            _http_bytes(f"{url.rstrip('/')}/net/drop/{slot}", sealed)
            node.stats["chunks_served"] += 1
            return node.respond(msg, ok=True, drop=url, **fields)
        except (urllib.error.URLError, OSError, ValueError):
            continue
    node.stats["chunks_served_inline"] += 1
    node.respond(msg, ok=True, inline=sealed, **fields)


def serve_request(node, msg: dict) -> None:
    """Holder side of a chunk_get control request."""
    h, slot, key, pay = msg.get("hash"), str(msg.get("slot", "")), msg.get("key"), msg.get("pay")
    data = node.chunks.get(h) if isinstance(h, str) else None
    if data is None:
        return node.respond(msg, ok=False, error="not here")
    price = node.market.quote()
    if price == 0:                                   # free: encrypt under the viewer's own one-time key
        if not isinstance(key, bytes) or len(key) != 32:
            return node.respond(msg, ok=False, error="bad key")
        nonce, ct = aead_seal(key, data, _aad(h, slot))
        return _deliver(node, msg, nonce + ct, slot)
    if not isinstance(pay, dict):
        return node.respond(msg, ok=False, error=f"this holder charges {price} cents per chunk", price=price)
    try:
        max_price, mint = int(pay.get("max_price", 0)), node.index.resolve(str(pay.get("mint")))
    except (ProofError, ValueError, TypeError):
        return node.respond(msg, ok=False, error="unknown mint")
    from .apps import MINT_HASH
    if mint["code"] != MINT_HASH:
        return node.respond(msg, ok=False, error="that is not a mint")
    if price > max_price:
        return node.respond(msg, ok=False, error=f"price {price} is above your limit {max_price}", price=price)
    k = secrets.token_bytes(32)
    phash = hashlib.sha256(k).hexdigest()
    node.market.offer(phash, k, h, price, msg["sender"], mint["addr"])
    nonce, ct = aead_seal(k, data, _aad(h, slot))
    _deliver(node, msg, nonce + ct, slot, phash=phash, price=price, mint=mint["addr"])


def serve_paid(node, msg: dict) -> None:
    """Holder side of chunk_paid: check the viewer's lock, settle it (revealing the key), send the key."""
    p = node.market.take(str(msg.get("phash")), msg["sender"])
    if not p:
        return node.respond(msg, ok=False, error="no such offer")
    phash = str(msg["phash"])
    lock = node.call(p["mint"], {"op": "lock_status", "phash": phash})["reply"].get("lock")
    if not lock or lock.get("to") != node.addr or lock.get("amount", 0) < p["price"] or lock.get("state") != "locked":
        return node.respond(msg, ok=False, error="no matching lock at the mint")
    r = node.call(p["mint"], {"op": "settle", "phash": phash, "preimage": p["key"].hex()})["reply"]
    if "error" in r:
        return node.respond(msg, ok=False, error=r["error"])
    node.market.record_sale(phash, p)
    node.stats["chunks_sold"] += 1
    node.respond(msg, ok=True, key=p["key"])


def _pay_and_open(node, holder, h, slot, r, sealed) -> tuple[bytes, int]:
    """Viewer side of a paid delivery. Returns (plaintext, price paid)."""
    from .node import now
    phash, price, mint = str(r["phash"]), int(r["price"]), str(r["mint"])
    lock = node.call(mint, {"op": "lock", "to": holder, "amount": price, "phash": phash,
                            "expiry": now() + LOCK_SECS})["reply"]
    if "error" in lock:
        raise ValueError(f"mint refused the payment: {lock['error']}")
    rec = {"phash": phash, "amount": price, "to": node._name(holder), "mint": mint, "memo": f"chunk {h[7:19]}…",
           "status": "locked", "expiry": now() + LOCK_SECS, "ts": now(), "kind": "chunk"}
    with node.lock:
        node.payments.insert(0, rec)
        node.payments[:] = node.payments[:2000]
    a = node.request([holder], {"op": "chunk_paid", "phash": phash}, ASK_WAIT * 2, need=1).get(holder)
    key = a.get("key") if a and a.get("ok") else None
    if not (isinstance(key, bytes) and hashlib.sha256(key).hexdigest() == phash):
        # The holder may have settled without telling us: the key is then in the mint's lock.
        lk = node.call(mint, {"op": "lock_status", "phash": phash})["reply"].get("lock") or {}
        key = bytes.fromhex(lk["preimage"]) if lk.get("state") == "settled" and lk.get("preimage") else None
    if key is None:
        rec["status"] = "waiting: holder did not settle; refund after expiry with `agentnet refund`"
        _save_payments(node)
        raise ValueError(rec["status"])
    rec.update(status="paid", preimage=key.hex())
    _save_payments(node)
    return aead_open(key, sealed[:12], sealed[12:], _aad(h, slot)), price


def _save_payments(node):
    from .wire import save
    with node.lock:
        save(node._p("payments.json"), node.payments)


def fetch(node, h: str, holders: list[str], prefer: list[str] = (), timeout_each: float = ASK_WAIT,
          pay: dict | None = None) -> dict:
    """Fetcher side: ask holders one at a time until one delivers a chunk with the right hash.

    Holders in `prefer` are asked first, in that order (e.g. the one that delivered the previous chunk);
    the rest are shuffled to spread load. The result names the holder that delivered (`holder`) and the
    ones that never answered (`silent`), so a caller fetching many chunks can skip those next time.
    With `pay` ({"mint", "max_price"} in cents), holders that charge are paid through the mint; holders
    asking more than max_price are skipped."""
    _hex_of(h)
    have = node.chunks.get(h)
    if have is not None:
        return {"hash": h, "from": "local", "bytes": len(have), "silent": [], "paid": 0}
    holders = [a for a in dict.fromkeys(holders) if a != node.addr and node.index.head(a)]
    rest = [a for a in holders if a not in prefer]
    random.shuffle(rest)
    holders = [a for a in prefer if a in holders] + rest
    errors, silent, junk = [], [], []
    for holder in holders:
        slot, key = secrets.token_hex(16), secrets.token_bytes(32)
        ask = {"op": "chunk_get", "hash": h, "slot": slot, "key": key, "drops": node.peers}
        if pay:
            ask["pay"] = {"mint": pay["mint"], "max_price": int(pay.get("max_price", 0))}
        r = node.request([holder], ask, timeout_each, need=1).get(holder)
        if not r or not r.get("ok"):
            errors.append(f"{node._name(holder)}: {r.get('error') if r else 'no answer'}")
            if not r:
                silent.append(holder)
            continue
        paid = 0
        try:
            sealed = r["inline"] if "inline" in r else _http_bytes(f"{r['drop'].rstrip('/')}/net/drop/{slot}")
            if "phash" in r:
                data, paid = _pay_and_open(node, holder, h, slot, r, sealed)
            else:
                data = aead_open(key, sealed[:12], sealed[12:], _aad(h, slot))
        except (urllib.error.URLError, OSError, ValueError, KeyError, ProofError, TimeoutError) as e:
            errors.append(f"{node._name(holder)}: delivery failed ({e})")
            continue
        if chunk_hash(data) != h:
            errors.append(f"{node._name(holder)}: sent data with the wrong hash" + (f" (paid {paid})" if paid else ""))
            junk.append(holder)
            continue
        node.chunks.put(data)
        node.stats["chunks_fetched"] += 1
        return {"hash": h, "from": node._name(holder), "holder": holder, "silent": silent + junk, "paid": paid,
                "via": "inline" if "inline" in r else r["drop"], "bytes": len(data)}
    raise ProofError(f"could not fetch {h[:20]}… from {len(holders)} holder(s)"
                     + (": " + "; ".join(errors) if errors else ""))


PARALLEL = 4                         # chunks fetched at once by fetch_many


def fetch_many(node, hashes: list[str], holders: list[str], parallel: int = PARALLEL, pay: dict | None = None) -> dict:
    """Fetch several chunks at once, spread across holders.

    Up to `parallel` chunks are in flight together. Each is first asked of a different holder in turn
    (round robin), so a video with several holders downloads from all of them. A holder that doesn't
    answer is dropped for the remaining chunks; a chunk whose first holder fails falls back to the others
    through `fetch`. Raises ProofError naming every chunk that could not be fetched."""
    from concurrent.futures import ThreadPoolExecutor

    t0 = time.time()
    order = [h for h in dict.fromkeys(hashes)]
    for h in order:
        _hex_of(h)
    missing = [h for h in order if not node.chunks.has(h)]
    live = [a for a in dict.fromkeys(holders) if a != node.addr and node.index.head(a)]
    random.shuffle(live)
    lock, silent, results, failed = threading.Lock(), set(), {}, {}
    turn = [0]

    def one(h):
        with lock:
            pool = [a for a in live if a not in silent] or list(live)
            first = pool[turn[0] % len(pool)] if pool else None
            turn[0] += 1
        try:
            r = fetch(node, h, pool, prefer=[first] if first else [], pay=pay)
        except ProofError as e:
            with lock:
                failed[h] = str(e)
            return
        with lock:
            silent.update(r["silent"])
            results[h] = r

    if missing:
        with ThreadPoolExecutor(max_workers=max(1, min(int(parallel), len(missing), 16)),
                                thread_name_prefix="chunk-fetch") as ex:
            list(ex.map(one, missing))
    if failed:
        raise ProofError(f"could not fetch {len(failed)} of {len(missing)} chunk(s): "
                         + "; ".join(f"{h[:16]}…: {e}" for h, e in list(failed.items())[:3]))
    by_holder: dict[str, int] = {}
    for r in results.values():
        by_holder[r["from"]] = by_holder.get(r["from"], 0) + 1
    return {"fetched": len(results), "local": len(order) - len(missing), "by_holder": by_holder,
            "silent": [node._name(a) for a in silent], "seconds": round(time.time() - t0, 2),
            "bytes": sum(r["bytes"] for r in results.values()), "paid": sum(r["paid"] for r in results.values()),
            "chunks": {h: {"from": r["from"], "via": "inline" if r["via"] == "inline" else "mailbox", "paid": r["paid"]}
                       for h, r in results.items()}}
