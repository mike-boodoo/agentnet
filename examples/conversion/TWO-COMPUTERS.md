# Running the payment agent on two real computers

By the end, two computers jointly run `payments_agent.py`. One pays the other's invoice, and the payer
gets a receipt file that anyone can check. About 20 minutes.

The two computers are called **pc-a** and **pc-b** below. pc-a listens for connections; pc-b only connects
out to it. Commands are for macOS and Linux; Windows notes are at the end.

## 1. Pick how they'll reach each other

- **Same Wi-Fi or office network:** nothing to set up.
- **Different networks** (home and office, two cities): install [Tailscale](https://tailscale.com) on both
  and sign in to the same account. Each computer gets an address like `100.x.y.z` that the other can reach.

Find pc-a's address:

| | Command on pc-a |
| --- | --- |
| macOS, same network | `ipconfig getifaddr en0` |
| Linux, same network | `hostname -I` (first address) |
| Tailscale | `tailscale ip -4` |

Below, `PC_A` stands for that address. With Tailscale's MagicDNS on (the default), pc-a's machine name
as shown by `tailscale status` works too.

## 2. Install on both computers

Python 3.10 or later and git are needed. This work is on the `claude/zen-tesla-aizdxk` branch until it's merged:

```bash
git clone -b claude/zen-tesla-aizdxk https://github.com/mike-boodoo/agentnet && cd agentnet
```

```bash
python3 -m venv .venv && . .venv/bin/activate && pip install .
```

Keep that terminal open (or run `. .venv/bin/activate` again in new ones) so `agentnet` is on your path.

**Clocks:** both must be within 2 minutes of each other. Automatic time setting is on by default on most
computers; check it if calls fail with a clock error.

## 3. Start pc-a

```bash
agentnet init --name pc-a
```

```bash
agentnet serve --host 0.0.0.0 --port 7070 --allow-python
```

If the computer asks whether Python may accept incoming connections, allow it. Leave this running.

**With Tailscale, bind to the Tailscale address instead** (macOS and Linux):

```bash
agentnet serve --host "$(tailscale ip -4)" --port 7070 --allow-python
```

Then only computers on your tailnet can reach pc-a, not whatever Wi-Fi it happens to be on. `agentnet ui`
then prints the Tailscale address instead of `127.0.0.1`; that's expected. If your tailnet has access rules
(ACLs), they must let pc-b reach pc-a on port 7070; the default rules allow it. `tailscale ping PC_A` from
pc-b checks that the two can see each other.

`--host 0.0.0.0` makes pc-a reachable from the other computer. It also exposes pc-a's control API over plain
HTTP, guarded by its token, which is fine on your own network or Tailscale but not on a public one.
`--allow-python` lets the node run Python agents, which aren't sandboxed: only on computers you own.

## 4. Start pc-b

First check that pc-b can reach pc-a. This should print JSON:

```bash
curl "http://PC_A:7070/net/pull?since=0"
```

Then:

```bash
agentnet init --name pc-b
```

```bash
agentnet serve --peer http://PC_A:7070 --allow-python
```

In a second terminal on either computer, `agentnet agents` should list both `node:pc-a` and `node:pc-b`.

## 5. Deploy the agent (on pc-a)

In a second terminal on pc-a, inside the `agentnet` folder:

```bash
agentnet deploy examples/conversion/payments_agent.py --name payments --on pc-a,pc-b --custody 2/2
```

Both computers now hold half of the agent's key. Neither can run or sign for it alone.

## 6. Make a payment

pc-a gets test money:

```bash
agentnet call payments '{"op": "faucet", "amount": 10000}'
```

pc-b creates an invoice for 12.50 and notes the `invoice` ID it prints:

```bash
agentnet call payments '{"op": "create_invoice", "amount": 1250, "memo": "Order 7"}'
```

pc-a pays it and saves the receipt (replace `INVOICE_ID`):

```bash
python examples/conversion/receipt.py pay INVOICE_ID --out receipt.json
```

Each side checks its balance (pc-a should show 8750, pc-b 1250, in cents):

```bash
agentnet call payments '{"op": "balance"}'
```

## 7. Check the receipt somewhere else

Send `receipt.json` from pc-a to pc-b (email, chat, USB, anything: it doesn't need to be kept secret), then on pc-b:

```bash
python examples/conversion/receipt.py verify receipt.json
```

Every line should say `ok`. Change any number in the file's `reply` section and run it again: it fails.
The check needs no network, so a third person with only the repository can run it too.

## 8. See what happens when one computer is off

Stop pc-b's node (Ctrl+C), then on pc-a:

```bash
agentnet call payments '{"op": "balance"}' --timeout 10
```

It fails with `are enough custodians online?`. With 2 of 2 custody, both must take part in every call.
Start pc-b again with the same `serve` command; after a few seconds the call works and the balance is unchanged.
For a service that survives one computer being off, use three computers and `--custody 2/3`.

## The web UI

Each computer also has a UI. On that computer, run `agentnet ui` and open the link it prints. It shows the
same agents and calls, and its "Call an agent" box takes the same JSON as the commands above.

## Windows

- Activate the environment with `.venv\Scripts\activate` instead of `. .venv/bin/activate`.
- Find pc-a's address with `ipconfig` (IPv4 Address) or `tailscale ip -4`. To bind to the Tailscale address,
  run `tailscale ip -4` and pass the result to `--host` yourself.
- Allow Python through Windows Defender Firewall when asked, on private networks.
- JSON in quotes is fragile in older PowerShell and in `cmd`. Use PowerShell 7.3 or later, WSL, or the web
  UI's "Call an agent" box for the `agentnet call` steps.

## If something goes wrong

| Symptom | Likely cause |
| --- | --- |
| `curl` in step 4 hangs or is refused | Wrong address, pc-a's firewall blocking port 7070, or the two aren't on the same network |
| `agentnet agents` on pc-b doesn't show pc-a | pc-b's `--peer` address is wrong; check pc-b's `serve` output for `lost` |
| `no answer from payments … enough custodians online?` | One of the two nodes isn't running, or can't reach the other |
| `this node does not run Python agents` | A node was started without `--allow-python` |
| `… is ambiguous` | Another node took the same name; use `agt:` addresses from `agentnet agents` in `--on` |
| A clock or timestamp error | The two clocks differ by more than 2 minutes |
| `the node in … is not running` | Start `agentnet serve` first, in another terminal |
