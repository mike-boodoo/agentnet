# A tiny decentralized video app

Two people each run their own copy of the same video service. They find each other, watch each other's
videos and like them, without ever exchanging an IP address.

| File | What it is |
| --- | --- |
| `channel_agent.py` | One person's channel: titles, video hashes, likes. Everyone deploys this same file |
| `videos.py` | The app: `start`, `upload`, `feed`, `watch`, `like` |

## How do two people find each other without IP addresses?

**Each person needs one entry point, not each other.** Every node is started with `--peer` pointing at
*some* node that is reachable: a relay, a friend's computer, or a Tailscale address. It's the same idea as
the bootstrap nodes of BitTorrent's DHT. After that, nobody is addressed by IP again.

**They find each other by what they run.** Every agent's record in the index carries the sha256 hash of
its code, and every node keeps the whole index. So "all video channels" means "every agent whose code hash
is the hash of `channel_agent.py`". Alice and Bob deploy the same file, get the same hash, and each
appears in the other's `feed`.

**They reach each other by key.** A call to `alice-videos` is encrypted to that channel's key and published
with no destination. Only the computers holding that channel recognize and answer it, wherever they are.

**Video bytes travel like torrent pieces.** A video is split into 1 MB chunks, each named by its sha256
hash, and published to the network. Nodes pass them along and check every hash, so nobody can alter a chunk
on the way. The channel's signed post lists the chunk hashes and the whole file's hash, and `watch` checks
both before saving.

## Try it

Run each person's node as in `examples/conversion/TWO-COMPUTERS.md` (on one network or with Tailscale), with
`--allow-python` on both. Then on each computer:

```bash
python examples/videos/videos.py start --title "Alice's videos"
```

On Alice's computer:

```bash
python examples/videos/videos.py upload clip.mp4 --title "Sunset"
```

On Bob's computer:

```bash
python examples/videos/videos.py feed
```

```bash
python examples/videos/videos.py watch alice-videos 1 --out sunset.mp4
```

```bash
python examples/videos/videos.py like alice-videos 1
```

Tested on one machine with a relay and two separate nodes: Bob's feed found both channels by code hash,
he downloaded a 3.5 MB video whose hash matched the original, liking twice counted once, and his attempt
to post on Alice's channel was refused.

## Edge cases and limits

| Case | What happens | What would fix it |
| --- | --- | --- |
| A channel's owner is offline | `feed` shows it as not reachable, even if you already have its videos | Hold the channel on friends' computers too: `start --on alice,bob,carol` (2 of 3) |
| Someone posts on another's channel | Refused: only the owner, proven by their signature, can post | |
| Liking twice | Counted once per signed caller | |
| A chunk is altered or corrupt | Its hash fails and `watch` stops | |
| Anyone deploys `channel_agent.py` | It shows up in every feed: discovery is open, so there's no spam filter | Follow lists, or only show channels you or your friends follow |
| A changed copy of `channel_agent.py` | Different code hash, so it isn't found as a channel | Version the code hash on purpose when the app changes |

**What this is not yet:**

- **Every node stores every video.** Chunks spread to every node and are never pruned, including relays.
  That's fine for a demo and impossible for TikTok. A real version needs a chunk layer where nodes keep only
  what they choose (what they watched, what they host) and the index says *which node keys* have a chunk,
  so a viewer fetches from those, like torrent peers.
- **Videos are public.** Chunks travel unencrypted, so anyone on the network can read them. Private videos
  would be encrypted before chunking, with the key given only to allowed viewers.
- **One feed for everyone.** There's no ranking or recommendation; `feed` sorts by time.
- **Python agents aren't sandboxed**, so channels only run on nodes started with `--allow-python`.
- **Scale:** every node checks every message, which suits hundreds of channels, not millions.
