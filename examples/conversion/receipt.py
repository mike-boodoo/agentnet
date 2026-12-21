"""receipt.py - pay an invoice and keep a receipt file that anyone can check later, on any computer.

    python examples/conversion/receipt.py pay INVOICE_ID --out receipt.json   # on the payer's computer
    python examples/conversion/receipt.py verify receipt.json                  # anywhere, even offline

`pay` asks your running node to call the payments agent and saves the reply with its signed transition, its
signature and the agent's public key. `verify` needs no node and no network: it checks that the key hashes
to the agent's address and that the signature covers exactly this reply. If a node directory is available
(`--home`, $AGENTNET_HOME or ~/.agentnet), it also checks the key against that node's index.
"""
import argparse
import os
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from agentnet.crypto import address_of, hhex, schnorr_verify  # noqa: E402
from agentnet.wire import dumps, load, loads, save  # noqa: E402


def home_of(a):
    return a.home or os.environ.get("AGENTNET_HOME") or os.path.expanduser("~/.agentnet")


def api(home, path, body):
    cfg, srv = load(os.path.join(home, "node.json")), load(os.path.join(home, "serve.json"))
    if not cfg or not srv:
        sys.exit(f"no running node in {home}; start it with `agentnet serve`")
    req = urllib.request.Request(f"{srv['url']}/api/{path}", data=dumps(body).encode(), method="POST",
                                 headers={"X-Token": cfg["token"], "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=90) as r:
        return loads(r.read())


def cmd_pay(a):
    home = home_of(a)
    r = api(home, "call", {"agent": a.agent, "request": {"op": "pay_invoice", "invoice": a.invoice}})
    if "reply" not in r:
        sys.exit(f"call failed: {r.get('error', r)}")
    if "error" in r["reply"]:
        sys.exit(f"payment refused: {r['reply']['error']}")
    key = next(x["X"] for x in sorted(load(os.path.join(home, "records.json")), key=lambda x: -x["seq"])
               if x["addr"] == r["addr"])
    save(a.out, {"agentnet_receipt": 1, "agent": r["agent"], "addr": r["addr"], "public_key": key,
                 "reply": r["reply"], "transition": r["transition"], "sig": r["sig"]})
    print(f"paid {r['reply']['amount'] / 100:.2f} to {r['reply']['to']}\n"
          f"receipt {r['reply']['receipt']} saved to {a.out}, signed by {r['agent']} ({r['addr']}), "
          f"quorum {r['quorum']}")


def cmd_verify(a):
    rc = load(a.file)
    if not rc or rc.get("agentnet_receipt") != 1:
        sys.exit(f"{a.file} is not an agentnet receipt")
    X, T, reply, addr = rc["public_key"], rc["transition"], rc["reply"], rc["addr"]
    checks = [
        ("the public key hashes to the agent's address", address_of(X) == addr),
        ("the signed transition names this agent", T.get("agent") == addr),
        ("the signed transition commits to exactly this reply", T.get("reply") == hhex(reply)),
        ("the signature is valid under the agent's key", schnorr_verify(X, ("transition", T), rc["sig"])),
    ]
    records = load(os.path.join(home_of(a), "records.json"))
    known = {x["X"] for x in records or [] if x["addr"] == addr}
    if known:
        checks.append(("this node's index lists the same key for that address", X in known))
    else:
        print("note this computer's node doesn't know the agent; checking the receipt on its own")
    for what, ok in checks:
        print(f"{'ok  ' if ok else 'FAIL'} {what}")
    if not all(ok for _, ok in checks):
        sys.exit("receipt is NOT valid")
    r = reply
    print(f"\nvalid: {rc['agent']} ({addr}) recorded receipt {r['receipt']}: {r['amount'] / 100:.2f} paid to {r['to']}"
          f"\n       state seq {T.get('seq')}, agreed by a quorum of its custodians")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--home", help="node directory (default $AGENTNET_HOME or ~/.agentnet)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("pay", help="pay an invoice and save the receipt")
    s.add_argument("invoice")
    s.add_argument("--agent", default="payments")
    s.add_argument("--out", default="receipt.json")
    s.set_defaults(fn=cmd_pay)
    s = sub.add_parser("verify", help="check a receipt file")
    s.add_argument("file")
    s.set_defaults(fn=cmd_verify)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
