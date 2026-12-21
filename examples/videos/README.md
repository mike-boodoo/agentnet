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

**Video bytes stay with whoever chooses to keep them, like torrent seeders.** A video is split into 1 MB
chunks, each named by its sha256 hash, and stored only on the uploader's node. Nothing is broadcast. The
channel's signed post lists the chunk hashes, the whole file's hash, and the *holders*: the node keys that
keep a full copy. It plays the role of a torrent tracker, except it's an agent, and nodes can only add
or remove themselves, proven by their signature.

**Fetching a chunk, still without IP addresses** (`agentnet/chunks.py`):

1. The viewer's node sends a signed request, encrypted to one holder's key, through the normal network:
   "send chunk H, encrypted under this one-time key, into mailbox slot S on my relay".
2. The holder encrypts the chunk and drops it in that slot on the viewer's relay. If it can't reach that
   relay, it sends the chunk back inside its encrypted reply instead.
3. The viewer collects the drop, decrypts it and checks the hash. The relay held only ciphertext, for at
   most two minutes, and deletes it once collected.

`watch` fetches 4 chunks at once by default (`--parallel N`), each first asked of a different holder in turn,
so a video with several holders downloads from all of them. In a test with an 8 MB video and three holders,
one at a time took 3.3 s and 4 at a time 0.9 s. A holder that doesn't answer costs one 10-second wait,
shared by the chunks in flight, and is then skipped.

After watching, the viewer keeps the copy and is listed as a holder, so the next viewer can fetch from them
even when the uploader is offline. `watch --no-keep` deletes the copy instead, and `release` stops holding one.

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

Tested on one machine with a relay and separate nodes:

- After Alice uploaded a 3.5 MB video, only her node stored it. The relay, Bob and Carol stored nothing.
- Bob fetched all 4 chunks from Alice through the relay's mailbox and became a holder.
- With Alice offline, Carol fetched every chunk from Bob. Both copies matched the original hash.
- With two computers and no relay (pc-a listening, pc-b connecting to it), pc-b fetched through pc-a's
  mailbox and pc-a fetched through the inline fallback.
- Liking twice counted once, and Bob's attempt to post on Alice's channel was refused.

## Paying holders per chunk

Any holder can charge for the chunks it serves. On Alice's computer:

```bash
python examples/videos/videos.py price 2 --surge-every 3
```

That charges 2 cents per chunk, plus 2 cents for every 3 chunks served in the last minute. `price` with no
arguments shows the current price, load, chunks sold and earnings. Viewers say what they'll pay:

```bash
python examples/videos/videos.py watch alice-videos 1 --out sunset.mp4 --max-price 5
```

The default `--max-price 0` only uses free holders. How one chunk is paid:

1. The viewer asks a holder for the chunk and says which mint it pays with and its maximum price.
2. The holder quotes its price. If that's over the maximum, it refuses and the viewer tries the next holder.
3. Otherwise the holder sends the chunk encrypted under a fresh key K, with sha256(K) and the price.
4. The viewer locks the price at the mint, payable to the holder against sha256(K).
5. The holder checks the lock at the mint and collects it by revealing K. The viewer gets K from the
   holder, or reads it from the mint's settled lock, and decrypts the chunk.

Nobody has to trust the other: the holder isn't paid without revealing K, and K is only revealed to
collect. If the holder never collects, the viewer's lock refunds after 10 minutes.

Tested on one machine with a relay, a 2-of-3 mint, two viewers and three holders of a 6-chunk video:
alice charging 3 cents, bob 2, and carol 1 cent rising by 1 for every 2 fetches in a minute.

- dave with `--max-price 5` fetched 2 chunks from each holder for 12 cents (alice 6, bob 4, carol 2) in
  27 seconds. The copy matched.
- erin with `--max-price 2` skipped alice, whose 3 cents was over her maximum, and paid bob 8 cents for 4
  chunks and carol 4 cents for 2: carol's price had risen to 2 while she was busy.
- Afterwards alice had earned 6 cents, bob 12 and carol 6; dave and erin were each 12 cents down.


| Case | What happens | What would fix it |
| --- | --- | --- |
| A channel's owner is offline | With the channel on only the owner's node, `feed` shows it as unreachable | Hold the channel on friends' computers too: `start --on alice,bob,carol` (2 of 3) |
| The uploader is offline | Viewers fetch from any other holder | Popular videos have more holders, like torrents |
| A holder is offline | That holder is skipped after one 10-second wait, and the fetch sticks with one that works | |
| No holder is online | `watch` fails with the holders it tried | Ask friends to keep copies, or run an always-on node that holds your videos |
| Someone posts on another's channel | Refused: only the owner, proven by their signature, can post | |
| Liking twice | Counted once per signed caller | |
| A chunk is altered or corrupt | Its hash fails, and the fetch moves on to the next holder | |
| Someone lists themselves as a holder and sends junk | Their data fails the hash check, and the next holder is tried | Drop holders that repeatedly fail |
| A relay's mailbox fills up | Drops are capped at 64 MB per relay and expire after 2 minutes | |
| Anyone deploys `channel_agent.py` | It shows up in every feed: discovery is open, so there's no spam filter | Follow lists, or only show channels you or your friends follow |
| A holder's price is over your maximum | It refuses, and the next holder is tried; with none in range, `watch` fails | Raise `--max-price` |
| A paying holder never collects | Your lock refunds after 10 minutes | |
| A paid holder sends junk | You've paid for that one chunk; the hash fails and that holder is skipped | Drop holders that fail |
| A changed copy of `channel_agent.py` | Different code hash, so it isn't found as a channel | Version the code hash on purpose when the app changes |

**What this is not yet:**

- **Videos are public.** Chunks are encrypted in transit, but anyone can fetch them by hash. Private videos
  would be encrypted before chunking, with the key given only to allowed viewers.
- **No playing before the download finishes.** `watch` saves the whole file first.
- **The holder list is capped at the 50 most recent holders per video.**
- **Every request and reply still passes through every node.** Requests and inline replies travel in
  envelopes, which reach every node until they expire, though only the intended node can read them.
  Mailbox drops avoid this for the chunk itself.
- **One feed for everyone.** There's no ranking or recommendation; `feed` sorts by time.
- **Paid fetches are slow.** Each paid chunk takes three mint calls (lock, check, settle), each jointly
  signed, so 6 chunks take about 30 to 55 seconds. Payment channels or one lock per batch would fix this.
- **Payments are test credits** from the built-in mint, not real money.
- **The mint's leader does most of the work.** Its lowest-id custodian coordinates every payment.
- **Python agents aren't sandboxed**, so channels only run on nodes started with `--allow-python`.
- **Scale:** every node checks every message, which suits hundreds of channels, not millions.
