# agentnet

Run code as **agents addressed by keys, not IP addresses.**

You paste code. It becomes an agent with an address like `agt:551a7bdbfc089fefe8380da7`, the hash of its
public key. Its key is split among custodian nodes you choose (say 2 of 3), and its code runs just in time
on whichever custodians are online. Anyone on the network can call it by address. Every reply is
signed by the agent's key, which for a jointly held agent means a quorum of its custodians agreed on the result.

Payments ship as one built-in app: a test-credit mint held jointly by several nodes, payment codes you
paste to pay, and hash-locked settlement.

```
$ agentnet deploy counter.wasm --name counter --on bob,carol,dave --custody 2/3
deployed counter as agt:469bd38c177c27b557cd1819
  2 of 3 custodians: node:bob, node:carol, node:dave

$ agentnet call counter '{"add": 5}'
{ "n": 5 }
-- signed by counter (agt:469bd…); seq 1, quorum 2, fuel 7,487, answered by carol in 2502 ms
```

## Install

```
pip install .            # Python 3.10+, pulls in cryptography and wasmtime
```

## Run a network on one machine

```
agentnet --home ~/an/relay init --name relay
agentnet --home ~/an/relay serve --port 7101                         # relays for the others, holds nothing secret

for n in alice bob carol; do agentnet --home ~/an/$n init --name $n; done
agentnet --home ~/an/alice serve --port 7102 --peer http://127.0.0.1:7101 --allow-python &
agentnet --home ~/an/bob   serve --port 7103 --peer http://127.0.0.1:7101 &
agentnet --home ~/an/carol serve --port 7104 --peer http://127.0.0.1:7101 &

agentnet --home ~/an/alice ui        # prints http://127.0.0.1:7102/#token=…  (the local web UI)
```

Across machines, start one node with `--host 0.0.0.0` somewhere reachable and point everyone's `--peer` at it.
Nodes behind NAT only ever connect out. Any node can relay; the relay is not special and never sees
plaintext, keys or shares.

## What you can do

| Command | What it does |
| --- | --- |
| `agentnet deploy FILE --name N --on a,b,c [--custody 2/3]` | Turn a `.wasm` or `.py` file into an agent held by those nodes |
| `agentnet call AGENT '{"…": …}' [--anonymous] [--fuel N]` | Call by name or address; the reply's signature is checked against the index |
| `agentnet rotate AGENT --remove dave --add erin` | Replace a custodian. Same key, same address, state carried over |
| `agentnet mint --on a,b,c` | Create a jointly held test-credit mint |
| `agentnet faucet` / `agentnet balance` | 100 test CR per day; check your balance |
| `agentnet invoice --amount 12.50 --memo "…"` | Print a payment code to send someone |
| `agentnet pay CODE_FILE` (or `-` for stdin) | Preview, confirm, pay; the payee's preimage is your receipt |
| `agentnet refund PHASH` | Reclaim a lock the payee never claimed, after it expires |
| `agentnet agents`, `status`, `events`, `ui`, `workbench` | Look around; open the UI or the workbench |

**The workbench** (`agentnet workbench` prints its address) is a page for writing a service in Python or C,
checking and trying it, deploying it, seeing everyone else who runs the same code, and talking to them on a
live channel. See `docs/workbench.md`.

Everything is also in the local web UI: paste code to deploy, call agents, paste a payment code to pay,
request payments, and watch a live map of nodes and the agents they hold.

## How it works

**Addresses are keys.** An agent's address is a hash of its public key. Where it runs is never part of its name.

**The index is a set of self-signed logs.** Each agent has an append-only log of records: its key, its
custodians and threshold, its code hash. Each record commits to the previous one and is signed by the
agent's own key, so for a joint agent only a quorum of its custodians can change it. Nodes merge logs with
no coordinator. The index root is a Merkle root over every live agent's latest record, and a payee is
checked against it before you pay.

**Envelopes carry no destination.** A call is encrypted to the agent's key and published to the network.
Every node checks a 2-byte view tag against the detection keys it holds; only the agent's custodians
recognize it, and only a quorum of them can open it.

**Joint execution.** Each agent has a fixed leader, its custodian with the lowest id, which coordinates
every call. The others are backups: if the leader goes quiet, the next one steps in. A custodian co-signs
at most one transition per state step, so two coordinators racing on the same step can't both win; the
loser aborts and retries on the new state (`tests/concurrency.py` sends 20 calls at once and checks every
answer is distinct and every replica ends on the same step).

1. Co-custodians send decryption shares, each with a Chaum-Pedersen proof that it is honest, plus signing nonces.
2. The coordinator opens the call and runs the code.
3. Each co-custodian re-runs the same call on its own copy of the state and co-signs only if it gets the
   same result. The partial signatures combine into one Schnorr signature under the agent's key.
4. Every quorum member confirms the new state before the caller hears back. Each state transition
   commits to the previous one. Calls that change nothing are co-signed but skip the commit round.

Thresholds must be a majority (2 of 3, 3 of 5), so any two quorums share a custodian and state can't fork.
A custodian that was offline catches up from signed state when it returns.

**Chunks are kept by choice.** Large data such as videos is split into hash-named chunks that are never
broadcast. A node keeps a chunk because it uploaded or fetched it. Others fetch it from the node keys that
hold it: an encrypted request goes through the network, and the chunk comes back through a short-lived
mailbox on the fetcher's relay (`agentnet/chunks.py`, used by `examples/videos`).

**Holders can charge per chunk.** A holder that sets a price sends the chunk encrypted under a fresh key
and the key's hash. The viewer locks payment at the mint against that hash; the holder collects it by
revealing the key, which is what the viewer needs. Price rises with the holder's recent load, and viewers
set a maximum, so busy holders shed viewers to cheaper ones and get paid more while they're busy.

**Custody rotation** uses proactive resharing with Feldman commitments. The old quorum deals new shares of
the same key to the new set, every new share is checked against public commitments, and the removed node's
share stops matching anything.

**Calls can be anonymous.** `--anonymous` replaces the caller's signature with a ring signature: it proves
the caller is one of the network's nodes without saying which.

**The caller pays for compute.** WebAssembly agents are metered in fuel. Every reply reports the fuel used,
and a call that runs out of fuel stops and is billed for what it burned.

## Writing agents

An agent is a pure function `handle(state, request, ctx) -> {"state": …, "reply": …}`. It must be
deterministic: every co-signing custodian re-runs it and has to reach the same result. `ctx` carries `caller`
(the signed caller's address, or null), `member` (true if an anonymous ring proof checked out), `now`,
`seq` and `agent`.

**WebAssembly (sandboxed, runs anywhere).** Export `memory`, `an_alloc(len) -> ptr` and
`an_handle(ptr, len) -> (out_ptr << 32 | out_len)`, and import nothing. Input is JSON
`{"ctx", "request", "state"}`; output is JSON `{"state", "reply"}`. Any language that can produce such a
module works. For C, `examples/agentnet.h` is the whole ABI:

```
clang --target=wasm32 -O2 -nostdlib -Wl,--no-entry -o counter.wasm examples/counter.c
```

**Converting an existing service.** `examples/conversion/GUIDE.md` walks through a conventional payment API and the
same service as an agent held by two computers, with a demo that runs both and checks a receipt offline.

**Python (not sandboxed).** See `examples/notes.py`. Custodians accept Python only when started with
`--allow-python`, so use it on machines you own.

## Payments

```
bob$   agentnet invoice --amount 12.50 --memo "Invoice 1042" > code.txt
alice$ agentnet pay code.txt
Pay 12.50 CR to node:bob (agt:…) through mint mint (2 of 3 custodians), memo "Invoice 1042"
Send? [y/N] y
paid. preimage 917430c9… opens the lock: the payee has been paid and the receipt is final.
```

Alice's node locks the credits at the mint under the invoice's hash, then tells Bob's node. Bob's node
checks the lock with the mint and claims it by revealing the preimage, which Alice keeps as her receipt.
If Bob never claims it, the lock expires and Alice refunds it.

## Security model and limits

This is v0.1 on a test network with test credits. Know what it does and doesn't promise:

- **Custodians are trusted as a quorum, not individually.** A quorum of an agent's custodians *is* that
  agent: together they can decrypt its calls and sign anything for it. A minority can't.
- **Rotation protects against a lost device, not collusion.** A removed custodian's old share is useless
  with the new shares, but if it colludes with a remaining custodian who also kept an old share, together
  they still hold the old key. To get rid of that risk, deploy a fresh agent.
- **Shares sit on disk unencrypted** (owner-only file permissions) in `custody/`. Protect the node directory.
- **Threshold signing is plain two-round Schnorr.** It is correct, but production should use FROST, which
  stays safe under concurrent signing sessions. Initial keys come from the deployer, who deletes the whole
  key after dealing shares; a distributed key generation would remove even that moment of trust.
- **Python agents can do anything the node process can.** Only run them on your own machines.
- **The mint sees who pays whom.** Envelopes hide destinations and contents from the network, but the
  mint's own state records balances and locks.
- **The control API is local.** It binds to 127.0.0.1 by default and needs the node's token. `/net/*` is
  public by design; everything on it is signed, content-addressed or encrypted.
- **Scale.** Every node keeps the whole index and scans every envelope, which suits hundreds of agents,
  not millions.

## Tests

```
python tests/test_core.py      # primitives, 16 checks, seconds
python tests/e2e.py            # 5 node processes through one relay, 15 steps, about 2 minutes
```

The end-to-end test covers: deploy a 2-of-3 WebAssembly agent; call it; take a custodian offline and keep
working; bring it back and catch up; make an anonymous call; create a mint; use the faucet; invoice, paste
and pay; rotate custody with the address unchanged; enforce fuel; and accept Python only where it's allowed.

## Roadmap

- A browser web app that joins the same network (keys stay in the browser).
- FROST signing and distributed key generation.
- Shares encrypted at rest under a passphrase or the OS keychain.
- Trust by mutual extension: only take custody from, or reveal endpoints to, nodes you've connected with.
- Real settlement rails behind the mint interface (testnet stablecoins first).
- Compressing each agent's chain of transitions into one recursive proof (zkVM or folding scheme).
