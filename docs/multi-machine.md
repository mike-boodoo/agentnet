# Running agentnet across machines

This is a plan for a small team network: one or two public relays, a few always-on custodian machines, and
everyone's own laptop. Everything here works with agentnet v0.1 as it is; nothing needs code changes.

## 1. The shape of the network

| Role | How many | Where | Needs a public address? |
| --- | --- | --- | --- |
| **Relay** | 1 (2 for redundancy) | A small cloud VM | Yes, one HTTPS port |
| **Custodian** | 3 or 5 | Always-on machines, in different places or with different owners | No, it only connects out |
| **User node** | One per person | Laptops, desktops | No |

- **Relays** move traffic and hold nothing secret: no keys, no shares, no plaintext. Any node can be a relay;
  you pick one with a stable public address. If a relay is down, nodes can't reach each other, but no agent
  can be altered or impersonated.
- **Custodians** hold the key shares and run the agents. An agent with custody `2/3` answers only while 2 of
  its 3 custodians are online, so put custody on machines that stay on, not on laptops.
- **User nodes** deploy, call and pay. Each person has their own node identity and their own UI.

Every node connects *out* to its relays (`--peer`) and polls them, so nodes behind NAT or home routers need no
port forwarding. Only relays listen on the internet.

## 2. Every machine: install and create an identity

Python 3.10 or later on each machine:

```bash
git clone https://github.com/mike-boodoo/agentnet && cd agentnet && python3 -m venv .venv && .venv/bin/pip install .
```

```bash
.venv/bin/agentnet --home ~/.agentnet init --name <unique-name>
```

Pick names nobody else will use. Names are labels, not identities: anyone can create a node called `bob`.
Write down the `agt:…` address that `init` prints and share it with the team; addresses are what you trust.

**Keep clocks in sync.** Nodes reject messages more than 120 seconds off their own clock. Make sure NTP is on
(`timedatectl status` should say `System clock synchronized: yes`).

## 3. The relay

On a small Debian 12 or Ubuntu 22.04+ VM with a DNS name, here `relay.example.com`:

1. Point the name's DNS record at the VM and open ports 80 and 443 (Caddy needs 80 to get its certificate).
2. Copy this repository onto the VM (`git clone`, or `scp -r` if the repository is private).
3. From inside the checkout, run:

```bash
sudo ./deploy/relay/setup.sh relay.example.com
```

The script (`deploy/relay/setup.sh`) installs Python and Caddy, creates an `agentnet` system user, installs
agentnet into `/opt/agentnet`, creates the relay's identity in `/var/lib/agentnet/node` (owner-only), and
starts two services: `agentnet-relay`, which listens on localhost only, and Caddy, which serves it over HTTPS.
Re-running the script keeps the existing identity.

Caddy exposes only `/net/*`. Node-to-node traffic is already signed and encrypted, but TLS also hides who is
talking to the relay. Keeping `/api/*` and the UI off the internet means the relay's control token never
leaves the machine: both return 404 from outside.

Check it from any machine; you should get JSON back:

```bash
curl "https://relay.example.com/net/pull?since=0"
```

**A second relay (optional).** On another VM, peered with the first:

```bash
sudo ./deploy/relay/setup.sh relay2.example.com --name relay2 --peer https://relay.example.com
```

Every node then gets `--peer https://relay.example.com --peer https://relay2.example.com`. We checked
that a node peered only with the second relay can call agents held by nodes on the first.

## 4. Custodian machines

```bash
agentnet --home ~/.agentnet serve --port 7070 --peer https://relay.example.com
```

Add `--allow-python` only on machines you own and fully control. Python agents are not sandboxed;
WebAssembly agents run anywhere.

Run it as a service so it survives reboots, e.g. `/etc/systemd/system/agentnet.service`:

```
[Unit]
Description=agentnet node
After=network-online.target
Wants=network-online.target

[Service]
User=agentnet
ExecStart=/home/agentnet/agentnet/.venv/bin/agentnet --home /home/agentnet/.agentnet serve --port 7070 --peer https://relay.example.com --quiet
Restart=always

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl enable --now agentnet
```

**About `--trust`.** It limits which nodes may hand this node custody, but in v0.1 it matches node *names*,
which anyone can claim. On a relay only your team uses it helps; on an open network it is not protection.

## 5. User nodes and the UI

On each person's machine:

```bash
agentnet serve --peer https://relay.example.com
```

```bash
agentnet ui
```

Open the printed `http://127.0.0.1:7070/#token=…` link. The token is the password to that node: don't share it.

To use the UI of a remote custodian, tunnel to it instead of exposing it:

```bash
ssh -L 7070:127.0.0.1:7070 user@custodian-host
```

Then, on the custodian over that SSH session, run `agentnet ui` and open the link it prints in your local browser.

## 6. Deploy and test

From any user node, deploy onto the custodians. Use their `agt:` addresses rather than names in `--on`, so a
node that copies a name can't make the command ambiguous or take custody:

```bash
agentnet deploy examples/counter.wasm --name counter --on agt:AAAA,agt:BBBB,agt:CCCC --custody 2/3
```

```bash
agentnet call counter '{"add": 5}'
```

Checklist before anyone relies on it:

1. A call from every user node returns a signed reply.
2. Stop one custodian (`sudo systemctl stop agentnet`): calls still work with 2 of 3.
3. Start it again: within a few seconds its `agentnet events` show it caught up.
4. Stop two custodians: calls fail cleanly instead of answering wrong.
5. Stop the relay: calls fail; start it again and they resume with no other action.
6. Replace a custodian: `agentnet rotate counter --remove agt:CCCC --add agt:DDDD`. The address stays the same.
7. Payments: `agentnet mint --on …` on the custodians, then `faucet`, `invoice` and `pay` between two people.

## 7. Backups and keys

Each node's directory holds everything that matters:

- `node.json` holds the node's identity key and UI token.
- `custody/` holds key shares for the agents it guards, **unencrypted**.

Back these up encrypted, keep directory permissions owner-only, and never copy a node directory to a second
running machine: two nodes with the same identity will confuse the network. If a custodian machine is lost,
rotate it out (step 6). If it may have been stolen *and* someone could collude with another custodian,
deploy a fresh agent: rotation doesn't protect against collusion with an old share.

## 8. Limits to keep in mind

- Test credits only; the mint is not real money.
- Every node keeps the whole index and scans every message: fine for hundreds of agents, not millions.
- Threshold signing is plain two-round Schnorr, not FROST, and the deployer briefly holds each agent's full key.
- `--trust` matches names (section 4).
