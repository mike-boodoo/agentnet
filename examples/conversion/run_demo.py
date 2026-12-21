"""run_demo.py - run the same payment scenario against both versions, then check an agent receipt offline.

    python examples/conversion/run_demo.py

1. Starts traditional_payments.py (one server, one database) and runs the scenario over HTTP.
2. Starts two agentnet nodes, pc-a and pc-b, deploys payments_agent.py held 2 of 2 by both, and runs the
   same scenario through agentnet calls. In this demo both nodes are on this machine; on two real
   computers, give pc-b `--peer http://<pc-a's address>:7401` instead.
3. Compares the replies and verifies the payment receipt using only the agent's public key.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))

from agentnet.crypto import address_of, hhex, schnorr_verify  # noqa: E402
from agentnet.wire import dumps, load, loads  # noqa: E402

TRAD_PORT, PORT_A, PORT_B = 8081, 7401, 7402
ENV = dict(os.environ, PYTHONPATH=os.path.dirname(os.path.dirname(HERE)))  # nodes run this checkout's agentnet


def post(url, body, headers=None, wire=False):
    req = urllib.request.Request(url, data=(dumps(body) if wire else json.dumps(body)).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raw = e.read()
    return loads(raw) if wire else json.loads(raw)


def wait_for(fn, what, secs=30):
    end = time.time() + secs
    while time.time() < end:
        try:
            if fn():
                return
        except Exception:
            pass
        time.sleep(0.5)
    sys.exit(f"timed out waiting for {what}")


def scenario(call, alice, bob):
    """The same steps against either version. call(who, op, **args) returns the reply dict."""
    out = {}
    out["faucet"] = call(alice, "faucet", amount=10_000)
    out["invoice"] = call(bob, "create_invoice", amount=1_250, memo="Order 7")
    inv = out["invoice"]["invoice"]
    out["get_invoice"] = call(alice, "get_invoice", invoice=inv)
    out["pay"] = call(alice, "pay_invoice", invoice=inv)
    out["pay_again"] = call(alice, "pay_invoice", invoice=inv)
    out["alice_balance"] = call(alice, "balance")
    out["bob_balance"] = call(bob, "balance")
    out["receipt"] = call(bob, "get_receipt", receipt=out["pay"]["receipt"])
    return out


def run_traditional():
    proc = subprocess.Popen([sys.executable, os.path.join(HERE, "traditional_payments.py"), "--port", str(TRAD_PORT)],
                            stdout=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{TRAD_PORT}"
    try:
        wait_for(lambda: post(f"{base}/signup", {"name": "probe"}), "the traditional server")
        keys = {n: post(f"{base}/signup", {"name": n})["api_key"] for n in ("alice", "bob")}
        return scenario(lambda who, op, **a: post(f"{base}/{op}", a, {"X-Api-Key": keys[who]}), "alice", "bob")
    finally:
        proc.terminate()


def run_agent(tmp):
    cli = [sys.executable, "-m", "agentnet"]
    homes = {n: os.path.join(tmp, n) for n in ("pc-a", "pc-b")}
    procs = []
    for n, h in homes.items():
        subprocess.run(cli + ["--home", h, "init", "--name", n], check=True, stdout=subprocess.DEVNULL, env=ENV)
    # pc-a listens for the other computer; pc-b only connects out to it. Both run Python agents.
    procs.append(subprocess.Popen(cli + ["--home", homes["pc-a"], "serve", "--host", "0.0.0.0", "--port", str(PORT_A),
                                         "--allow-python", "--quiet"], env=ENV))
    procs.append(subprocess.Popen(cli + ["--home", homes["pc-b"], "serve", "--port", str(PORT_B),
                                         "--peer", f"http://127.0.0.1:{PORT_A}", "--allow-python", "--quiet"], env=ENV))
    ports = {"pc-a": PORT_A, "pc-b": PORT_B}
    tokens = {}

    def api(who, path, body):
        if who not in tokens:
            tokens[who] = load(os.path.join(homes[who], "node.json"))["token"]
        return post(f"http://127.0.0.1:{ports[who]}/api/{path}", body, {"X-Token": tokens[who]}, wire=True)

    try:
        for who in homes:
            wait_for(lambda: len(api(who, "agents", {})) >= 2, f"{who} to see both nodes")
        with open(os.path.join(HERE, "payments_agent.py")) as f:
            dep = api("pc-a", "deploy", {"name": "payments", "runtime": "python", "code": f.read(),
                                         "on": ["pc-a", "pc-b"], "t": 2})
        if "error" in dep:
            sys.exit(f"deploy failed: {dep['error']}")
        print(f"   deployed payments as {dep['addr']}, held 2 of 2 by pc-a and pc-b")
        wait_for(lambda: any(a["name"] == "payments" for a in api("pc-b", "agents", {})), "pc-b to see the agent")

        full = {}

        def call(who, op, **args):
            r = api(who, "call", {"agent": "payments", "request": {"op": op, **args}})
            if "reply" not in r:
                sys.exit(f"call {op} failed: {r}")
            full.setdefault(op, r)   # keep the first: the payment that succeeded
            return r["reply"]

        out = scenario(call, "pc-a", "pc-b")
        records = load(os.path.join(homes["pc-b"], "records.json"))
        return out, full["pay_invoice"], dep["addr"], records
    finally:
        for p in procs:
            p.terminate()


def verify_receipt(result, addr, records):
    """What a third party does with a receipt: needs the reply, the signed transition and the agent's public key."""
    rec = max((r for r in records if r["addr"] == addr), key=lambda r: r["seq"])
    T, sig, reply = result["transition"], result["sig"], result["reply"]
    checks = {
        "the public key hashes to the agent's address": address_of(rec["X"]) == addr,
        "the transition names this agent": T["agent"] == addr,
        "the transition commits to this exact reply": T["reply"] == hhex(reply),
        "the signature is valid under the agent's key": schnorr_verify(rec["X"], ("transition", T), sig),
    }
    tampered = dict(reply, amount=reply["amount"] * 100)
    checks["a tampered reply (amount x100) is rejected"] = T["reply"] != hhex(tampered)
    return checks


def main():
    print("1. Traditional service (one server, SQLite, API keys)")
    trad = run_traditional()
    tmp = tempfile.mkdtemp(prefix="an-conv-")
    try:
        print("2. Agent on two nodes (2 of 2 custody)")
        agent, pay_result, addr, records = run_agent(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n3. Same steps, both versions")
    ids = ("invoice", "receipt", "merchant", "payer", "payee", "to", "who")   # differ by design: names vs keys
    same = True
    for step in trad:
        a = {k: v for k, v in trad[step].items() if k not in ids and k != "mac"}
        b = {k: v for k, v in agent[step].items() if k not in ids}
        if "error" in b:   # Python agent errors arrive as "ValueError: message"
            b["error"] = b["error"].split(": ", 1)[-1]
        ok = a == b
        same &= ok
        print(f"   {'same' if ok else 'DIFFERENT':9s} {step:14s} traditional {json.dumps(trad[step])[:70]}")
        print(f"   {'':9s} {'':14s} agent       {json.dumps(agent[step])[:70]}")

    print("\n4. Checking the agent's payment receipt with only its public key")
    checks = verify_receipt(pay_result, addr, records)
    for what, ok in checks.items():
        print(f"   {'ok  ' if ok else 'FAIL'} {what}")
    print("   (the traditional receipt's mac can only be checked by the server that holds SERVER_SECRET)")

    if not (same and all(checks.values())):
        sys.exit("\nFAILED")
    print("\nAll steps match, and the receipt verifies offline.")


if __name__ == "__main__":
    main()
