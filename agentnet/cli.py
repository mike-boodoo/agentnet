"""agentnet command line. Every command except init and serve talks to a running node's control API."""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import urllib.error
import urllib.request

from .wire import dumps, load, loads


def home_of(a) -> str:
    return os.path.abspath(os.path.expanduser(a.home or os.environ.get("AGENTNET_HOME", "~/.agentnet")))


def api(a, path, body=None, timeout=60):
    home = home_of(a)
    cfg, srv = load(os.path.join(home, "node.json")), load(os.path.join(home, "serve.json"))
    if not cfg:
        sys.exit(f"no node in {home}; run `agentnet init --name NAME` first")
    if not srv:
        sys.exit(f"the node in {home} is not running; start it with `agentnet serve`")
    req = urllib.request.Request(f"{srv['url']}/api/{path}", data=dumps(body).encode() if body is not None else None,
                                 method="POST" if body is not None else "GET",
                                 headers={"X-Token": cfg["token"], "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return loads(r.read())
    except urllib.error.HTTPError as e:
        sys.exit(f"error: {loads(e.read()).get('error')}")
    except urllib.error.URLError as e:
        sys.exit(f"cannot reach the node at {srv['url']}: {e.reason}")


def money(c):
    return f"{c / 100:,.2f} CR"


def show(x):
    print(json.dumps(x, indent=2, default=str))


def cmd_init(a):
    from .node import new_home
    r = new_home(home_of(a), a.name)
    print(f"created node {a.name} ({r['addr']}) in {home_of(a)}\nnext: agentnet serve --home {home_of(a)}")


def cmd_serve(a):
    from .server import serve
    trust = "all" if a.trust == "all" else {t.strip() for t in a.trust.split(",") if t.strip()}
    if trust != "all" and any(not t.startswith("agt:") for t in trust):
        print("warning: --trust by name is weak: any node can take the same name. Use agt: addresses.",
              file=sys.stderr)
    serve(home_of(a), a.host, a.port, a.peer or [], trust, a.allow_python, quiet=a.quiet)


def cmd_status(a):
    s = api(a, "status")
    print(f"{s['name']}  {s['addr']}\nagents in index: {s['agents']}   held here: {s['custody']}   "
          f"root: {s['root'][:16]}…\npeers: {', '.join(s['peers']) or 'none'}")


def cmd_agents(a):
    for r in api(a, "agents"):
        held = f"  (held here, state seq {r['state_seq']})" if r["held"] else ""
        print(f"{r['name']:24s} {r['addr']}  {r['t']}-of-{r['n']}  {r['runtime']:7s}  on {', '.join(r['custodians'])}{held}")


def _split_custody(a):
    on = [x.strip() for x in a.on.split(",") if x.strip()]
    t = int(a.custody.split("/")[0]) if a.custody else (len(on) // 2 + 1 if len(on) > 1 else 1)
    return on, t


def cmd_deploy(a):
    with open(a.file, "rb") as f:
        code = f.read()
    runtime = a.runtime or ("wasm" if a.file.endswith(".wasm") else "python")
    on, t = _split_custody(a)
    r = api(a, "deploy", {"name": a.name, "runtime": runtime, "code_b64": base64.b64encode(code).decode(),
                          "on": on, "t": t, "state": json.loads(a.state) if a.state else None}, timeout=120)
    print(f"deployed {r['name']} as {r['addr']}\n  {r['t']} of {r['n']} custodians: {', '.join(r['custodians'])}\n  code {r['code']}")


def cmd_call(a):
    r = api(a, "call", {"agent": a.agent, "request": json.loads(a.request), "anonymous": a.anonymous,
                        "fuel": a.fuel, "timeout": a.timeout}, timeout=a.timeout + 10)
    show(r["reply"])
    T = r.get("transition") or {}
    print(f"-- signed by {r['agent']} ({r['addr']}); "
          + (f"seq {T.get('seq')}, quorum {r.get('quorum')}, fuel {r.get('fuel'):,}, " if T else "")
          + f"answered by {r.get('host')} in {r['ms']} ms", file=sys.stderr)


def cmd_mint(a):
    on, t = _split_custody(a)
    r = api(a, "mint", {"name": a.name, "on": on, "t": t}, timeout=120)
    print(f"mint {r['name']} is {r['addr']}, held {r['t']} of {r['n']} by {', '.join(r['custodians'])}")


def cmd_faucet(a):
    r = api(a, "faucet", {"mint": a.mint, "amount": round(a.amount * 100)})["reply"]
    print(r.get("error") or f"balance: {money(r['balance'])}")


def cmd_balance(a):
    r = api(a, "balance", {"mint": a.mint})["reply"]
    print(r.get("error") or money(r["balance"]))


def cmd_invoice(a):
    code = api(a, "invoice", {"amount": round(a.amount * 100), "mint": a.mint, "memo": a.memo or "",
                              "ttl": a.minutes * 60})["code"]
    if a.out:
        with open(a.out, "w") as f:
            f.write(code)
        print(f"payment code written to {a.out}")
    else:
        print(code, end="")


def cmd_pay(a):
    text = sys.stdin.read() if a.code in ("-", None) else open(a.code).read()
    pv = api(a, "preview", {"code": text})
    print(f"Pay {money(pv['amount'])} to {pv['payee_name']} ({pv['to']})\n"
          f"  through mint {pv['mint_name']} ({pv['mint_custody']} custodians), memo \"{pv['memo']}\"\n"
          f"  both are members of index root {pv['root'][:16]}…; funds lock for {pv['ttl'] // 60} min")
    if not a.yes:
        if not sys.stdin.isatty() or a.code in ("-", None):
            sys.exit("add --yes to confirm (stdin is not interactive)")
        if input("Send? [y/N] ").strip().lower() != "y":
            sys.exit("cancelled")
    r = api(a, "pay", {"code": text}, timeout=120)
    print(f"paid. preimage {r['preimage'][:16]}… opens the lock: the payee has been paid and the receipt is final.")


def cmd_refund(a):
    show(api(a, "refund", {"phash": a.phash}))


def cmd_rotate(a):
    r = api(a, "rotate", {"agent": a.agent, "remove": a.remove, "add": a.add}, timeout=120)
    print(f"{a.agent} ({r['addr']}) is now held by {', '.join(r['custodians'])} (record seq {r['seq']}); "
          f"address unchanged")


def cmd_ui(a):
    cfg, srv = load(os.path.join(home_of(a), "node.json")), load(os.path.join(home_of(a), "serve.json"))
    print(f"{srv['url']}/#token={cfg['token']}")


def cmd_events(a):
    for e in api(a, "events"):
        print(f"{e['kind']:8s} {e['text']}")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="agentnet", description="Run code as agents addressed by keys, not IP addresses.")
    ap.add_argument("--home", help="node directory (default $AGENTNET_HOME or ~/.agentnet)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def p(name, fn, help):
        s = sub.add_parser(name, help=help)
        s.set_defaults(fn=fn)
        s.add_argument("--home", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
        return s

    s = p("init", cmd_init, "create a node identity")
    s.add_argument("--name", required=True)
    s = p("serve", cmd_serve, "run the node")
    s.add_argument("--port", type=int, default=7070)
    s.add_argument("--host", default="127.0.0.1", help="0.0.0.0 to relay for others")
    s.add_argument("--peer", action="append", help="URL of a reachable node (repeatable)")
    s.add_argument("--trust", default="all", help="'all', or comma-separated agt: addresses of the nodes you take custody from "
                   "(bare node names also work but are weak: anyone can claim a name)")
    s.add_argument("--allow-python", action="store_true", help="run Python agents (not sandboxed)")
    s.add_argument("--quiet", action="store_true")
    p("status", cmd_status, "show this node")
    p("agents", cmd_agents, "list agents in the index")
    p("ui", cmd_ui, "print the local web UI address")
    p("events", cmd_events, "show recent events")
    s = p("deploy", cmd_deploy, "turn code into an agent")
    s.add_argument("file")
    s.add_argument("--name", required=True)
    s.add_argument("--on", required=True, help="custodian node names, comma-separated")
    s.add_argument("--custody", help="t/n, e.g. 2/3 (default: majority)")
    s.add_argument("--runtime", choices=["wasm", "python"])
    s.add_argument("--state", help="initial state as JSON")
    s = p("call", cmd_call, "call an agent by name or address")
    s.add_argument("agent")
    s.add_argument("request", nargs="?", default="{}")
    s.add_argument("--anonymous", action="store_true", help="prove membership with a ring signature instead of signing")
    s.add_argument("--fuel", type=int, default=50_000_000)
    s.add_argument("--timeout", type=float, default=30)
    s = p("mint", cmd_mint, "create a jointly held test-credit mint")
    s.add_argument("--name", default="mint")
    s.add_argument("--on", required=True)
    s.add_argument("--custody")
    s = p("faucet", cmd_faucet, "get test credits")
    s.add_argument("--mint", default="mint")
    s.add_argument("--amount", type=float, default=100.0)
    s = p("balance", cmd_balance, "your credit balance")
    s.add_argument("--mint", default="mint")
    s = p("invoice", cmd_invoice, "create a payment code")
    s.add_argument("--amount", type=float, required=True)
    s.add_argument("--mint", default="mint")
    s.add_argument("--memo")
    s.add_argument("--minutes", type=int, default=15)
    s.add_argument("--out")
    s = p("pay", cmd_pay, "pay a payment code (file, or - for stdin)")
    s.add_argument("code", nargs="?")
    s.add_argument("--yes", action="store_true")
    s = p("refund", cmd_refund, "reclaim an expired, unpaid lock")
    s.add_argument("phash")
    s = p("rotate", cmd_rotate, "replace a custodian; the agent keeps its key and address")
    s.add_argument("agent")
    s.add_argument("--remove", required=True)
    s.add_argument("--add", required=True)
    a = ap.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
