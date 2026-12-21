# Converting a traditional service into an agent

This folder holds one payment service written twice:

| File | What it is |
| --- | --- |
| `traditional_payments.py` | The usual way: one HTTP server, a SQLite database, API keys, receipts signed with a server secret |
| `payments_agent.py` | The same service as an agentnet agent, held jointly by two computers |
| `run_demo.py` | Runs the same steps against both, compares the replies, and checks a receipt offline |

```bash
python examples/conversion/run_demo.py
```

The demo signs up alice and bob (or starts nodes `pc-a` and `pc-b`), funds alice, has bob invoice her for
12.50, has alice pay it, rejects a second payment of the same invoice, and reads back balances and the
receipt. Every reply matches between the two versions except IDs and names: the agent names people by key
address (`agt:…`) instead of usernames. It then checks the agent's receipt with nothing but the agent's public key.

Both versions use test money. Real settlement is a separate step (see the end).

## What changes, one concern at a time

Each of these is marked `CONVERT` in the traditional file and `CONVERTED` in the agent.

| Concern | Traditional | Agent | Why |
| --- | --- | --- | --- |
| **Addressing** | Clients reach `host:port` | Clients call `payments` or `agt:…` from any node | The address is a hash of the agent's key; where it runs isn't part of its name |
| **Storage** | SQLite tables | One JSON-able `state` dict, returned from every call | Each custodian keeps a copy; each new state is quorum-signed and chained to the last |
| **Consistency** | A lock and a transaction | Nothing: a call returns one new state or an error | An error leaves state unchanged, and a majority threshold means state can't fork |
| **Identity** | `signup` hands out API keys | `ctx["caller"]` | The caller signs each call with their node key; there are no passwords to store or leak |
| **Randomness** | `uuid4()` | IDs from `sha256(agent address, kind, ctx["seq"])` | Every custodian re-runs the code and must get the same result |
| **Time** | `time.time()` | `ctx["now"]` | The coordinator's clock, which every co-signer checks is within 120 s of its own |
| **Receipts** | HMAC with `SERVER_SECRET` | The signed reply itself | Only the server can check an HMAC; anyone can check the agent's signature |

## The rules an agent must follow

1. **One function.** `handle(state, request, ctx) -> {"state": …, "reply": …}`. Put helpers at module level.
2. **Deterministic.** Same inputs, same output, on every machine. No `random`, `uuid`, `time`, or iteration over
   anything whose order isn't fixed. Use `ctx["seq"]`, `ctx["now"]` and `ctx["agent"]` instead.
3. **No outside world.** No files, network, database or environment variables. Everything the agent knows is in
   `state`, `request` and `ctx`. (This is why real payment rails can't be called from inside an agent.)
4. **Raise to refuse.** `raise ValueError("…")` returns `{"error": "ValueError: …"}` and leaves state unchanged.
5. **JSON in, JSON out.** State and replies must survive `json.dumps`. State is capped at 1 MB.
6. **Check the caller yourself.** `ctx["caller"]` is `None` for anonymous calls; refuse operations that need one.

## Steps to convert your own service

1. **List the operations.** Each endpoint becomes an `op` value in the request.
2. **Pull the logic out of the handlers.** Separate "decide what happens" from "talk to the database / HTTP".
   The decision part becomes `handle`.
3. **Turn tables into one dict.** Rows keyed by ID become `state["things"][id]`.
4. **Replace each `CONVERT` item** using the table above.
5. **Delete what agentnet now does:** the HTTP server, signup and API keys, locks, the receipt secret.
6. **Run the same scenario against both** and compare, like `run_demo.py` does.
7. **Deploy across machines:**

```bash
agentnet deploy payments_agent.py --name payments --on pc-a,pc-b --custody 2/2
```

## Two computers

For a full walkthrough on two real machines, including a receipt checked on the other computer, see
`TWO-COMPUTERS.md`.

Two custodians means `--custody 2/2`: a threshold must be a majority, so 1 of 2 isn't allowed. Both
computers must then be online for every call, and both re-run every call and must agree before the reply
is signed. With three computers, `2/3` keeps working when one is off.

On the same network, start the first computer listening and point the second at it:

```bash
agentnet --home ~/.agentnet init --name pc-a
```

```bash
agentnet --home ~/.agentnet serve --host 0.0.0.0 --port 7070 --allow-python
```

and on the second computer:

```bash
agentnet --home ~/.agentnet init --name pc-b
```

```bash
agentnet --home ~/.agentnet serve --peer http://<pc-a's LAN address>:7070 --allow-python
```

`--host 0.0.0.0` also exposes pc-a's control API, guarded only by its token, over plain HTTP. That's acceptable
on a home or office network you trust; across the internet, use a relay instead (`docs/multi-machine.md`).

Python agents are not sandboxed: `--allow-python` lets the agent's code do anything the node process can.
Use it only on your own machines. For code that runs on other people's machines, write the agent in a
language that compiles to WebAssembly (see `examples/counter.c`).

## What a receipt proves

A call through the node's API (`POST /api/call`, what the UI and `run_demo.py` use) returns the reply, the
signed transition and the signature (`sig`); the `agentnet call` command checks them and prints the reply. The transition names the
agent, commits to a hash of the reply, and chains to the previous state. To check a receipt you need only:

- the agent's public key, which hashes to its `agt:` address, so you know it's the right key;
- the transition and signature.

`run_demo.py`'s `verify_receipt` does exactly this. A valid signature means a quorum of the agent's custodians
ran the payment and agreed on that result. Changing any field of the reply breaks the check.

## Next: real money

The agent can't reach a payment network itself (rule 3). The built-in mint (`agentnet/apps/mint.py`) shows
the pattern that connects to one: funds lock under a hash, and the payee reveals the preimage to collect. The
preimage is the payer's receipt. That is the same design Lightning Network payments use, which makes Lightning
testnet the natural first real rail.
