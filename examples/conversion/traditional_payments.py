"""traditional_payments.py - a payment service built the usual way. This is the "before" picture.

One server, one database, API keys for login, and receipts that only the server can vouch for.
Run it:   python examples/conversion/traditional_payments.py --port 8080
Then:     curl -X POST localhost:8080/signup -d '{"name": "alice"}'      -> {"api_key": ...}
          curl -X POST localhost:8080/faucet -H "X-Api-Key: KEY" -d '{"amount": 10000}'

Every place marked CONVERT is something the agent version (payments_agent.py) has to do differently.
GUIDE.md walks through each one.
"""
import argparse
import hashlib
import hmac
import json
import secrets
import sqlite3
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FAUCET_MAX = 10_000                      # 100.00 in cents, test money only
SERVER_SECRET = secrets.token_bytes(32)  # CONVERT (receipts): only this server can sign or check receipts

SCHEMA = """
CREATE TABLE IF NOT EXISTS users    (name TEXT PRIMARY KEY, api_key TEXT UNIQUE, balance INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS invoices (id TEXT PRIMARY KEY, merchant TEXT, amount INTEGER, memo TEXT,
                                     status TEXT, created REAL);
CREATE TABLE IF NOT EXISTS receipts (id TEXT PRIMARY KEY, invoice TEXT, payer TEXT, payee TEXT,
                                     amount INTEGER, paid_at REAL, mac TEXT);
"""


class Service:
    def __init__(self, path=":memory:"):
        self.db = sqlite3.connect(path, check_same_thread=False)   # CONVERT (storage): one database, one machine
        self.db.executescript(SCHEMA)
        self.lock = threading.Lock()

    # CONVERT (identity): who you are is whatever API key the server handed you
    def signup(self, name):
        key = secrets.token_hex(16)
        with self.lock, self.db:
            self.db.execute("INSERT INTO users VALUES (?, ?, 0)", (name, key))
        return {"api_key": key}

    def user_for(self, api_key):
        row = self.db.execute("SELECT name FROM users WHERE api_key = ?", (api_key,)).fetchone()
        if not row:
            raise PermissionError("bad API key")
        return row[0]

    def handle(self, user, op, req):
        with self.lock, self.db:          # CONVERT (consistency): a lock and a transaction on one machine
            if op == "faucet":
                amount = positive(req.get("amount", FAUCET_MAX))
                if amount > FAUCET_MAX:
                    raise ValueError(f"faucet gives at most {FAUCET_MAX} cents per call")
                self.db.execute("UPDATE users SET balance = balance + ? WHERE name = ?", (amount, user))
                return {"balance": self.balance(user)}

            if op == "balance":
                return {"who": user, "balance": self.balance(user)}

            if op == "create_invoice":
                inv = uuid.uuid4().hex[:16]      # CONVERT (randomness): a random ID
                self.db.execute("INSERT INTO invoices VALUES (?, ?, ?, ?, 'open', ?)",
                                (inv, user, positive(req["amount"]), str(req.get("memo", "")),
                                 time.time()))   # CONVERT (time): the server's own clock
                return {"invoice": inv}

            if op == "get_invoice":
                row = self.db.execute("SELECT id, merchant, amount, memo, status FROM invoices WHERE id = ?",
                                      (str(req["invoice"]),)).fetchone()
                if not row:
                    raise ValueError("no such invoice")
                return dict(zip(("invoice", "merchant", "amount", "memo", "status"), row))

            if op == "pay_invoice":
                row = self.db.execute("SELECT merchant, amount, status FROM invoices WHERE id = ?",
                                      (str(req["invoice"]),)).fetchone()
                if not row:
                    raise ValueError("no such invoice")
                merchant, amount, status = row
                if status != "open":
                    raise ValueError("invoice already paid")
                if merchant == user:
                    raise ValueError("you cannot pay your own invoice")
                if self.balance(user) < amount:
                    raise ValueError(f"insufficient funds: have {self.balance(user)}, need {amount}")
                self.db.execute("UPDATE users SET balance = balance - ? WHERE name = ?", (amount, user))
                self.db.execute("UPDATE users SET balance = balance + ? WHERE name = ?", (amount, merchant))
                self.db.execute("UPDATE invoices SET status = 'paid' WHERE id = ?", (req["invoice"],))
                rid, paid_at = uuid.uuid4().hex[:16], time.time()
                body = f"{rid}|{req['invoice']}|{user}|{merchant}|{amount}|{paid_at}"
                mac = hmac.new(SERVER_SECRET, body.encode(), hashlib.sha256).hexdigest()  # CONVERT (receipts)
                self.db.execute("INSERT INTO receipts VALUES (?, ?, ?, ?, ?, ?, ?)",
                                (rid, req["invoice"], user, merchant, amount, paid_at, mac))
                return {"receipt": rid, "amount": amount, "to": merchant, "mac": mac}

            if op == "get_receipt":
                row = self.db.execute("SELECT id, invoice, payer, payee, amount, mac FROM receipts WHERE id = ?",
                                      (str(req["receipt"]),)).fetchone()
                if not row:
                    raise ValueError("no such receipt")
                return dict(zip(("receipt", "invoice", "payer", "payee", "amount", "mac"), row))

            raise ValueError(f"unknown op {op!r}")

    def balance(self, user):
        return self.db.execute("SELECT balance FROM users WHERE name = ?", (user,)).fetchone()[0]


def positive(v):
    if not isinstance(v, int) or isinstance(v, bool) or v <= 0:
        raise ValueError("amount must be a positive number of cents")
    return v


def make_handler(svc):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):          # CONVERT (addressing): clients find us at this host and port
            try:
                req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                op = self.path.strip("/")
                if op == "signup":
                    out = svc.signup(str(req["name"]))
                else:
                    out = svc.handle(svc.user_for(self.headers.get("X-Api-Key", "")), op, req)
                code = 200
            except PermissionError as e:
                out, code = {"error": str(e)}, 401
            except (ValueError, KeyError, sqlite3.IntegrityError) as e:
                out, code = {"error": str(e)}, 400
            body = json.dumps(out).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    return H


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--db", default=":memory:")
    a = ap.parse_args()
    print(f"traditional payment service on http://127.0.0.1:{a.port}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", a.port), make_handler(Service(a.db))).serve_forever()
