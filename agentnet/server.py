"""HTTP transport, gossip loops, and the token-protected control API.

/net/pull and /net/push are public: everything they carry is either signed (records), content-addressed
(code) or encrypted with no destination (envelopes). /net/drop/<slot> is a short-lived mailbox for one
encrypted chunk (see chunks.py). /api/* controls this node and needs its token.
"""
from __future__ import annotations

import base64
import json
import os
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import workbench as W
from .apps import MINT_SRC
from .node import Node
from .wire import dumps, loads, save

MAX_BODY = 16 * 1024 * 1024
UI_PATH = os.path.join(os.path.dirname(__file__), "ui.html")
WORKBENCH_PATH = os.path.join(os.path.dirname(__file__), "workbench.html")


def _http(url, body=None, timeout=6):
    data = dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return loads(r.read())


class Gossip:
    def __init__(self, node: Node):
        self.node, self.cursors, self.alive = node, {p: 0 for p in node.peers}, {p: False for p in node.peers}
        self.stop = threading.Event()

    def start(self):
        for fn in (self._pull_loop, self._push_loop, self._prune_loop):
            threading.Thread(target=fn, daemon=True).start()

    def _pull_loop(self):
        while not self.stop.is_set():
            got = 0
            for p in list(self.node.peers):
                try:
                    r = _http(f"{p}/net/pull?since={self.cursors.get(p, 0)}")
                    for it in r["items"]:
                        self.node.ingest(it, from_peer=p)
                    got += len(r["items"])
                    self.cursors[p] = r["next"]
                    if not self.alive.get(p):
                        self.node.event("peer", f"connected to {p}")
                        self._announce(p)
                    self.alive[p] = True
                except (urllib.error.URLError, OSError, ValueError, KeyError):
                    if self.alive.get(p):
                        self.node.event("peer", f"lost {p}")
                    self.alive[p] = False
            self.stop.wait(0.05 if got else 0.4)

    def _announce(self, p):
        """On (re)connecting, hand the peer every record and code blob we hold: it may never have seen them."""
        with self.node.lock:
            items = [it for _, it in self.node.items.values() if it["k"] in ("rec", "code")]
        for i in range(0, len(items), 100):
            try:
                _http(f"{p}/net/push", {"items": items[i:i + 100]}, timeout=15)
            except (urllib.error.URLError, OSError, ValueError):
                return

    def _push_loop(self):
        while not self.stop.is_set():
            batch = []
            try:
                batch.append(self.node.push_q.get(timeout=0.5))
                while len(batch) < 200:
                    batch.append(self.node.push_q.get_nowait())
            except Exception:
                pass
            if not batch:
                continue
            for p in list(self.node.peers):
                items = [it for it, src in batch if src != p]
                if items:
                    try:
                        _http(f"{p}/net/push", {"items": items})
                    except (urllib.error.URLError, OSError, ValueError):
                        pass

    def _prune_loop(self):
        while not self.stop.wait(20):
            self.node.prune()


def make_handler(node: Node):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, code, obj=None, raw=None, ctype="application/json"):
            body = raw if raw is not None else dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                raise ValueError("body too large")
            return loads(self.rfile.read(n)) if n else {}

        def do_GET(self):
            self._route("GET")

        def do_POST(self):
            self._route("POST")

        def _route(self, method):
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            try:
                if u.path == "/" and method == "GET":
                    with open(UI_PATH, "rb") as f:
                        return self._send(200, raw=f.read(), ctype="text/html; charset=utf-8")
                if u.path == "/workbench" and method == "GET":
                    with open(WORKBENCH_PATH, "rb") as f:
                        return self._send(200, raw=f.read(), ctype="text/html; charset=utf-8")
                if u.path == "/net/pull":
                    items, nxt = node.since(int(q.get("since", 0)), min(int(q.get("limit", 300)), 1000))
                    return self._send(200, {"items": items, "next": nxt})
                if u.path == "/net/push" and method == "POST":
                    n = sum(node.ingest(it, from_peer=None) for it in self._body().get("items", [])[:1000])
                    return self._send(200, {"new": n})
                if u.path.startswith("/net/drop/"):   # chunk mailbox: one encrypted write, one read
                    slot = u.path[len("/net/drop/"):]
                    if method == "POST":
                        n = int(self.headers.get("Content-Length") or 0)
                        if n > MAX_BODY:
                            raise ValueError("body too large")
                        node.dropbox.put(slot, self.rfile.read(n))
                        return self._send(200, {"ok": True})
                    data = node.dropbox.take(slot)
                    if data is None:
                        return self._send(404, {"error": "no such drop"})
                    return self._send(200, raw=data, ctype="application/octet-stream")
                if u.path.startswith("/api/"):
                    if self.headers.get("X-Token") != node.token:
                        return self._send(401, {"error": "missing or wrong X-Token"})
                    return self._send(200, api(node, method, u.path[5:], q, self._body() if method == "POST" else {}))
                return self._send(404, {"error": "not found"})
            except Exception as e:
                return self._send(400, {"error": f"{e}" if str(e) else type(e).__name__})

    return H


def _pay(node: Node, b: dict):
    """{"pay": {"mint": name or agt:, "max_price": cents}} -> the mint's address and the limit, or None."""
    p = b.get("pay")
    if not p:
        return None
    return {"mint": node.index.resolve(str(p.get("mint", "mint")))["addr"], "max_price": int(p.get("max_price", 0))}


def api(node: Node, method: str, path: str, q: dict, b: dict):
    if path == "status":
        return node.status()
    if path == "agents":
        return node.agents_view()
    if path == "events":
        since = float(q.get("since", 0))
        return [e for e in node.events if e["ts"] > since]
    if path == "calls":
        return list(node.calls)
    if path == "payments":
        return node.payments
    if path == "invoices":
        return [{"phash": k, **{f: v[f] for f in ("amount", "memo", "status", "created")}} for k, v in node.invoices.items()]
    if path == "deploy":
        code = base64.b64decode(b["code_b64"]) if b.get("code_b64") else b["code"].encode()
        return node.deploy(b["name"], b["runtime"], code, b["on"], int(b["t"]), state=b.get("state"))
    if path == "mint":
        return node.deploy(b.get("name", "mint"), "builtin", MINT_SRC, b["on"], int(b["t"]))
    if path == "call":
        return node.call(b["agent"], b.get("request"), anonymous=bool(b.get("anonymous")),
                         timeout=float(b.get("timeout", 30)), fuel=int(b.get("fuel", 50_000_000)))
    if path == "faucet":
        return node.call(b["mint"], {"op": "faucet", "amount": int(b.get("amount", 10_000))})
    if path == "balance":
        return node.call(b["mint"], {"op": "balance"})
    if path == "invoice":
        return {"code": node.invoice(int(b["amount"]), b["mint"], b.get("memo", ""), int(b.get("ttl", 900)))}
    if path == "preview":
        return node.preview(b["code"])
    if path == "pay":
        return node.pay(b["code"])
    if path == "refund":
        return node.refund(b["phash"])
    if path == "rotate":
        return node.rotate(b["agent"], b["remove"], b["add"])
    if path == "wb_templates":
        return {"templates": W.templates(), "clang": bool(W.clang_path()), "allow_python": node.runtime.allow_python}
    if path == "wb_build":
        return W.build(b["lang"], b.get("source", ""), b.get("wasm_b64", ""))
    if path == "wb_try":
        code = W.code_bytes(b["runtime"], b.get("source", ""), b.get("wasm_b64", ""))
        return W.try_run(node, b["runtime"], code, b.get("state"), b.get("request") or {}, bool(b.get("anonymous")))
    if path == "code_peers":
        return {"hash": b["hash"], "agents": W.code_peers(node, b["hash"])}
    if path == "chan_send":
        return node.chan_send(b["topic"], b.get("data"), b.get("to"))
    if path == "chan_recv":
        return node.chan_recv(b["topic"], int(b.get("since", 0)), float(b.get("wait", 20)))
    if path == "chunk_put":
        return {"hash": node.chunks.put(b["data"])}
    if path == "chunk_get":
        data = node.chunks.get(b["hash"])
        if data is None:
            raise ValueError("chunk not stored here")
        return {"hash": b["hash"], "data": data}
    if path == "chunk_has":
        return {h: node.chunks.has(h) for h in b["hashes"]}
    if path == "chunk_fetch":
        return node.fetch_chunk(b["hash"], list(b["holders"]), b.get("prefer") or [], _pay(node, b))
    if path == "chunk_fetch_many":
        return node.fetch_chunks(list(b["hashes"]), list(b["holders"]), int(b.get("parallel", 4)), _pay(node, b))
    if path == "chunk_market":
        if method == "POST" and "base" in b:
            return node.market.set_price(int(b["base"]), b.get("surge_every"))
        return node.market.view()
    if path == "chunk_drop":
        return {"dropped": node.chunks.drop(b["hash"])}
    if path == "wb_earnings":  # what this node earns serving chunks and spends fetching them
        with node.lock:
            bought = [p for p in node.payments if p.get("kind") == "chunk"]
        paid = [p for p in bought if p.get("status") == "paid"]
        return {**node.market.view(), **node.chunks.stats(),
                "bought": len(paid), "spent": sum(p["amount"] for p in paid),
                "unsettled": sum(1 for p in bought if p.get("status") != "paid")}
    if path == "chunk_stats":
        return node.chunks.stats()
    if path == "sync":
        node.sync_agent(node.index.resolve(b["agent"])["addr"])
        return {"ok": True}
    raise ValueError(f"unknown endpoint {path}")


def serve(home: str, host: str, port: int, peers, trust, allow_python, quiet=False):
    node = Node(home, peers=peers, trust=trust, allow_python=allow_python,
                log=None if quiet else (lambda m: print(m, flush=True)))
    srv = ThreadingHTTPServer((host, port), make_handler(node))
    srv.daemon_threads = True
    url = f"http://{'127.0.0.1' if host in ('0.0.0.0', '') else host}:{port}"
    save(os.path.join(home, "serve.json"), {"url": url, "pid": os.getpid(), "started": time.time()})
    Gossip(node).start()
    node.event("node", f"listening on {host}:{port}; peers: {', '.join(peers) or 'none (relay only)'}")

    def catch_up():  # a node that was offline asks its co-custodians for the newest signed state
        time.sleep(3)
        for addr in list(node.custody):
            rec = node.index.head(addr)
            if rec and len(rec["custodians"]) > 1:
                node._guard(node.sync_agent, addr)
    threading.Thread(target=catch_up, daemon=True).start()
    if not quiet:
        print(f"UI: {url}/#token={node.token}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
