# The workbench

The workbench is a page every node serves, for writing a service, finding everyone else who runs the same
code, and talking to them, without anyone's IP address.

```bash
agentnet workbench
```

It prints `http://…/workbench#token=…`. Open it in a browser on the same computer (or follow the
"Workbench" link on the node page).

![The workbench](workbench.png)

## What's on it

**Editor.** Start from a template (counter, notes, payments, video channel, blank) or paste your own code.
Choose the language:

| Language | What happens | Where it runs |
| --- | --- | --- |
| Python | Checked without running it: syntax, a `handle(state, request, ctx)` function, and warnings for modules that make custodians disagree (`time`, `random`, `uuid`…) | Only on nodes started with `--allow-python`: not sandboxed |
| C | Compiled to WebAssembly by clang against `agentnet.h`. Errors show by line | Anywhere: sandboxed and metered by fuel |
| WebAssembly file | A `.wasm` built from any language (Rust, Go, Zig…), checked against the ABI | Anywhere |

**Check** (or Ctrl+Enter) shows problems by line; click one to jump to it. **Try** runs the code once on
this node with a made-up context, so you see the reply and new state before anything is deployed.
**Deploy** turns it into an agent held by the nodes you tick, with a majority quorum.

**Who runs this code.** Every agent's record in the index carries the hash of its code. The workbench
lists every agent whose code hash matches what's in the editor, and which nodes hold each one. Two people
who deploy the same code find each other here, wherever they are.

**Call an agent.** Any agent, by name or address. The reply is checked against the agent's key.

**Live channel.** Everyone holding an agent that runs this code shares a channel. A message is signed by
the sender's node key and sent encrypted to each member's key, through the same network as everything
else: no addresses, no central server. In testing, messages arrived in about a third of a second.

**Earnings.** What this node makes holding chunks (such as video chunks) and what it spends fetching them.
Set a price per chunk and how fast it rises with demand; the price now, fetches in the last minute,
chunks sold, credits earned and spent, and recent sales update every 4 seconds. A price of 0 serves for
free. How the payment works is in `examples/videos/README.md`.

![The earnings card](workbench-earnings.png)

## Tested

With a relay and two nodes (ann and ben) on one machine, through a real browser:

1. A Python counter checked and tried (`{"add": 5}` gave `{"n": 5}`).
2. ann's page listed both ann's and ben's counters, found by code hash, and called ben's.
3. A missing colon was reported on line 4, with the line marked in the gutter.
4. ann and ben exchanged messages on the counter's channel.
5. The C counter compiled to WebAssembly (2,205 bytes), was deployed 2 of 2 on ann and ben, and answered
   with a quorum-2 signature.
6. No horizontal overflow at phone width, and no browser console errors.

## Edge cases

| Case | What happens |
| --- | --- |
| The same C source compiled by a different clang version | Different code hash, so the two copies don't find each other. Share the `.wasm` file instead of the source |
| Any edit to the code, even a comment | A new hash: a different service as far as discovery is concerned |
| Python on a node without `--allow-python` | It can be checked but not tried or held there |
| clang not installed on the node's machine | C can't be compiled there; build the `.wasm` elsewhere and choose it as a file |
| Nobody runs the code yet | The list and channel are empty until someone deploys it |
| You haven't deployed the code yourself | You can send to the channel but don't receive, because members are the nodes that hold such an agent |
| A node restarts | Channel history is kept in memory only (the last 500 messages per channel) and is lost |
| Channel messages | At most 16 KB each; send bigger things as chunks |
| Who can open the workbench | Anyone with the node's token. Like the node page, it controls the node |

## Next

- **Discovery by source, not just by binary,** so C or Rust services match across compiler versions.
- **Channels that survive restarts**, and per-channel membership beyond "holds an agent with this code".
