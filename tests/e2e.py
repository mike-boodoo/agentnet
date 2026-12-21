"""End-to-end: five node processes that only talk through one relay node.

relay   - a node with no peers, reachable by everyone (the only "server", and it holds nothing secret)
alice   - pays, calls agents
bob     - deploys a counter agent, sells something
carol, dave - custodians
erin    - joins at the end, trusting only bob's address; "fakebob" copies bob's name and is refused
"""
import json, os, shutil, signal, subprocess, sys, time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE = sys.argv[1] if len(sys.argv) > 1 else "/tmp/agentnet-e2e"
NODES = {"relay": 7101, "alice": 7102, "bob": 7103, "carol": 7104, "dave": 7105}
procs = {}
ok_count = 0


def an(name, *args, check=True, inp=None):
    r = subprocess.run([sys.executable, "-m", "agentnet", "--home", f"{BASE}/{name}", *args], cwd=ROOT,
                       capture_output=True, text=True, input=inp, timeout=180)
    if check and r.returncode:
        raise SystemExit(f"FAILED: agentnet {' '.join(args)} on {name}\n{r.stdout}{r.stderr}")
    return (r.stdout + r.stderr).strip()


def start(name, *more):
    peers = [] if name == "relay" else ["--peer", f"http://127.0.0.1:{NODES['relay']}"]
    extra = (["--allow-python"] if name == "alice" else []) + list(more)
    log = open(f"{BASE}/{name}.log", "a")
    procs[name] = subprocess.Popen([sys.executable, "-m", "agentnet", "--home", f"{BASE}/{name}", "serve",
                                    "--port", str(NODES[name]), *peers, *extra], cwd=ROOT, stdout=log, stderr=log)


def wait_for(cond, what, timeout=40):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            if cond():
                return
        except SystemExit:
            pass
        time.sleep(0.5)
    raise SystemExit(f"timed out waiting for {what}")


def step(title, out=None):
    global ok_count
    ok_count += 1
    print(f"\n[{ok_count}] {title}")
    if out:
        print("    " + out.replace("\n", "\n    "))


shutil.rmtree(BASE, ignore_errors=True)
os.makedirs(BASE)
try:
    for n in NODES:
        an(n, "init", "--name", n)
        start(n)
    wait_for(lambda: all(sum(l.startswith("node:") for l in an(n, "agents").splitlines()) == 5 for n in NODES), "node records to spread")
    step("5 nodes up; each knows the other 4 only by key, via the relay", an("alice", "agents"))

    out = an("bob", "deploy", f"{ROOT}/examples/counter.wasm", "--name", "counter", "--on", "bob,carol,dave", "--custody", "2/3")
    step("bob deploys counter.wasm, held 2-of-3 by bob, carol, dave", out)
    wait_for(lambda: "counter" in an("alice", "agents"), "counter record at alice")

    out = an("alice", "call", "counter", '{"add": 5}')
    assert '"n": 5' in out, out
    out2 = an("alice", "call", "counter", '{"add": 7}')
    assert '"n": 12' in out2, out2
    step("alice calls counter twice; replies are signed by the agent's joint key", out + "\n" + out2)

    procs["dave"].send_signal(signal.SIGTERM); procs["dave"].wait()
    out = an("alice", "call", "counter", '{"add": 1}')
    assert '"n": 13' in out, out
    step("dave goes offline; bob + carol still form a quorum", out)

    start("dave")
    wait_for(lambda: "state seq 3" in an("dave", "agents"), "dave to catch up to seq 3")
    out = an("alice", "call", "counter", '{"add": 100}', "--anonymous")
    assert '"n": 113' in out, out
    step("dave returns one call behind, catches up to seq 3 from signed state, then an anonymous call (ring proof)", out)

    out = an("carol", "mint", "--name", "mint", "--on", "bob,carol,dave", "--custody", "2/3")
    step("carol creates a test-credit mint, held 2-of-3", out)
    wait_for(lambda: "mint" in an("alice", "agents") and "mint" in an("bob", "agents"), "mint record")

    out = an("alice", "faucet", "--amount", "100")
    assert "100.00" in out, out
    step("alice takes 100 CR from the faucet", out)

    code = an("bob", "invoice", "--amount", "12.50", "--memo", "Invoice 1042")
    step("bob creates a payment code", code)
    out = an("alice", "pay", "-", "--yes", inp=code)
    assert "paid" in out, out
    step("alice pastes and pays it", out)
    a_bal, b_bal = an("alice", "balance"), an("bob", "balance")
    assert a_bal.startswith("87.50") and b_bal.startswith("12.50"), (a_bal, b_bal)
    step("balances settled", f"alice {a_bal}\nbob   {b_bal}")

    out = an("bob", "rotate", "counter", "--remove", "dave", "--add", "relay")
    step("bob rotates counter's custody: dave out, relay in", out)
    wait_for(lambda: "held here" in an("relay", "agents") and "held here" not in an("dave", "agents").split("counter")[1].split("\n")[0],
             "rotation to land")
    time.sleep(1.5)
    out = an("alice", "call", "counter", '{"add": 1}')
    assert '"n": 114' in out, out
    step("same address, new custodians, state intact", out)

    out = an("alice", "call", "counter", '{"add": 1}', "--fuel", "100")
    assert "out of fuel" in out, out
    step("a call with too little fuel fails cleanly and is billed what it burned", out)

    py = an("alice", "deploy", f"{ROOT}/examples/notes.py", "--name", "notes", "--on", "alice")
    an("alice", "call", "notes", '{"op":"put","key":"hello","value":"world"}')
    out = an("alice", "call", "notes", '{"op":"get","key":"hello"}')
    assert "world" in out, out
    step("alice deploys a Python agent on her own node (allowed only there)", py + "\n" + out)
    refused = an("bob", "deploy", f"{ROOT}/examples/notes.py", "--name", "notes2", "--on", "carol", check=False)
    assert "Python" in refused, refused
    step("carol refuses Python custody: it is not sandboxed", refused)

    bob_addr = an("bob", "status").split()[1]
    assert bob_addr.startswith("agt:"), bob_addr
    NODES.update(erin=7106, fakebob=7107)
    an("erin", "init", "--name", "erin")
    an("fakebob", "init", "--name", "bob")
    start("erin", "--trust", bob_addr)
    start("fakebob")
    wait_for(lambda: sum(l.startswith("node:bob ") for l in an("erin", "agents").splitlines()) == 2 and "node:erin" in an("bob", "agents")
             and "node:erin" in an("fakebob", "agents"), "erin and fakebob records to spread")
    out = an("bob", "deploy", f"{ROOT}/examples/counter.wasm", "--name", "counter2", "--on", "erin")
    step("erin trusts only bob's agt: address; bob deploys onto erin", out)
    refused = an("fakebob", "deploy", f"{ROOT}/examples/counter.wasm", "--name", "counter3", "--on", "erin", check=False)
    assert "custody refused" in refused and "does not take custody" in refused, refused
    step("a second node named bob is refused: erin matches the address, not the name", refused)

    print(f"\nALL {ok_count} STEPS PASSED")
finally:
    for p in procs.values():
        if p.poll() is None:
            p.terminate()
    for p in procs.values():
        try:
            p.wait(5)
        except Exception:
            p.kill()
