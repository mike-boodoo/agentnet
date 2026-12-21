"""videos.py - a tiny decentralized video app on agentnet. No IP addresses, no central server.

    python examples/videos/videos.py start --title "Alice's videos"   # create my channel (an agent)
    python examples/videos/videos.py upload clip.mp4 --title "First"   # publish a video
    python examples/videos/videos.py feed                              # every channel on the network
    python examples/videos/videos.py watch CHANNEL POST_ID --out x.mp4 # fetch, verify and save a video
    python examples/videos/videos.py like CHANNEL POST_ID

Uses the node in --home, $AGENTNET_HOME or ~/.agentnet, which must be running (`agentnet serve`).
Nodes that hold channels must be started with --allow-python.

How the pieces fit:
- Discovery: a channel is an agent running channel_agent.py. Every agent's index record carries its code
  hash, and every node has the whole index, so `feed` lists every agent with that hash. That's how two
  people who run the same service find each other: by what they run, not where.
- Video bytes: split into chunks named by their sha256 hash and published to the network. Nodes pass
  them along and check each hash, so a chunk can't be altered on the way; the post's video hash then
  checks the whole file.
- Metadata (titles, chunk lists, likes) lives in the channel agent's state and every answer is signed by
  the channel's key.
"""
import argparse
import hashlib
import os
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from agentnet.runtime import code_hash  # noqa: E402
from agentnet.wire import dumps, load, loads  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(HERE, "channel_agent.py"), "rb") as f:
    CHANNEL_CODE = f.read()
CHANNEL_HASH = code_hash(CHANNEL_CODE)
CHUNK = 1_000_000           # bytes per chunk; the network accepts items up to 8 MB


class Node:
    def __init__(self, home):
        self.home = home
        self.cfg, self.srv = load(os.path.join(home, "node.json")), load(os.path.join(home, "serve.json"))
        if not self.cfg or not self.srv:
            sys.exit(f"no running node in {home}; start it with `agentnet serve`")

    def _post(self, path, body, timeout=60, token=True):
        req = urllib.request.Request(f"{self.srv['url']}{path}", data=dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json",
                                              **({"X-Token": self.cfg["token"]} if token else {})})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return loads(r.read())
        except urllib.error.HTTPError as e:
            raise RuntimeError(loads(e.read()).get("error", str(e))) from None

    def api(self, path, body=None, timeout=60):
        r = self._post(f"/api/{path}", body or {}, timeout)
        if isinstance(r, dict) and "error" in r and len(r) <= 2:
            raise RuntimeError(r["error"])
        return r

    def call(self, agent, request, timeout=20):
        reply = self.api("call", {"agent": agent, "request": request, "timeout": timeout}, timeout + 10)["reply"]
        if "error" in reply:
            raise RuntimeError(reply["error"].split(": ", 1)[-1])
        return reply

    def publish(self, items):
        self._post("/net/push", {"items": items}, timeout=120, token=False)

    def chunk(self, h):
        p = os.path.join(self.home, "code", h.split(":", 1)[1])
        if os.path.exists(p):
            with open(p, "rb") as f:
                return f.read()
        return None

    @property
    def addr(self):
        return self.api("status")["addr"]

    def channels(self):
        return [a for a in self.api("agents") if a["code"] == CHANNEL_HASH]

    def my_channel(self):
        me = self.addr
        for ch in self.channels():
            try:
                if self.call(ch["addr"], {"op": "info"}, timeout=10)["owner"] == me:
                    return ch
            except RuntimeError:
                pass
        sys.exit("you have no channel yet: run `videos.py start` first")


def cmd_start(n, a):
    name = a.name or f"{n.cfg['name']}-videos"
    on = a.on.split(",") if a.on else [n.cfg["name"]]
    t = a.t or (len(on) // 2 + 1)
    r = n.api("deploy", {"name": name, "runtime": "python", "code": CHANNEL_CODE.decode(), "on": on, "t": t,
                         "state": {"owner": n.addr, "title": a.title, "posts": []}}, timeout=120)
    print(f"channel {r['name']} is {r['addr']}, held {r['t']} of {r['n']} by {', '.join(r['custodians'])}")
    print(f"anyone on the network finds it by its code hash {CHANNEL_HASH[:23]}…")


def cmd_upload(n, a):
    ch = n.my_channel()
    with open(a.file, "rb") as f:
        data = f.read()
    pieces = [data[i:i + CHUNK] for i in range(0, len(data), CHUNK)] or [b""]
    hashes = [code_hash(p) for p in pieces]
    for i in range(0, len(pieces), 4):
        n.publish([{"k": "code", "hash": h, "code": p} for h, p in zip(hashes[i:i + 4], pieces[i:i + 4])])
    video = "sha256:" + hashlib.sha256(data).hexdigest()
    r = n.call(ch["addr"], {"op": "post", "video": video, "chunks": hashes, "size": len(data),
                            "title": a.title or os.path.basename(a.file)})
    print(f"posted #{r['id']} on {ch['name']}: {len(data):,} bytes in {len(pieces)} chunks, {video[:23]}…")


def cmd_feed(n, a):
    rows = []
    for ch in n.channels():
        try:
            lst = n.call(ch["addr"], {"op": "list"}, timeout=a.timeout)
        except (RuntimeError, OSError) as e:
            print(f"  {ch['name']}: not reachable right now ({str(e)[:60]})")
            continue
        for p in lst["posts"]:
            rows.append((p["at"], ch["name"], p))
    print(f"{len(n.channels())} channels found by code hash {CHANNEL_HASH[:23]}…\n")
    for at, chname, p in sorted(rows, key=lambda r: -r[0]):
        have = sum(1 for h in p["chunks"] if n.chunk(h) is not None)
        print(f"  {chname} #{p['id']}  \"{p['title']}\"  {p['size']:,} bytes  {p['likes']} likes  "
              f"[{have}/{len(p['chunks'])} chunks here]  {time.strftime('%H:%M:%S', time.localtime(at))}")


def cmd_watch(n, a):
    lst = n.call(a.channel, {"op": "list"})
    p = next((p for p in lst["posts"] if p["id"] == a.id), None)
    if not p:
        sys.exit("no such post")
    end, parts = time.time() + a.wait, {}
    while len(parts) < len(p["chunks"]) and time.time() < end:
        for h in p["chunks"]:
            if h not in parts and (c := n.chunk(h)) is not None:
                if code_hash(c) != h:
                    sys.exit(f"chunk {h[:20]}… is corrupt")
                parts[h] = c
        if len(parts) < len(p["chunks"]):
            time.sleep(0.5)
    if len(parts) < len(p["chunks"]):
        sys.exit(f"only {len(parts)} of {len(p['chunks'])} chunks have reached this node; try again shortly")
    data = b"".join(parts[h] for h in p["chunks"])
    if "sha256:" + hashlib.sha256(data).hexdigest() != p["video"]:
        sys.exit("the reassembled video does not match the posted hash")
    with open(a.out, "wb") as f:
        f.write(data)
    print(f"saved \"{p['title']}\" ({len(data):,} bytes) to {a.out}; every chunk and the whole file match the "
          f"hashes the channel signed")


def cmd_like(n, a):
    r = n.call(a.channel, {"op": "like", "id": a.id})
    print(f"post #{r['id']} now has {r['likes']} likes")


def main():
    try:
        _main()
    except RuntimeError as e:
        sys.exit(f"error: {e}")


def _main():
    ap = argparse.ArgumentParser(description="a tiny decentralized video app on agentnet")
    ap.add_argument("--home", help="node directory (default $AGENTNET_HOME or ~/.agentnet)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("start", help="create my channel")
    s.add_argument("--title", default="")
    s.add_argument("--name", help="channel name (default <node>-videos)")
    s.add_argument("--on", help="custodian nodes, comma-separated (default: just this node)")
    s.add_argument("--t", type=int, help="threshold (default: a majority)")
    s.set_defaults(fn=cmd_start)
    s = sub.add_parser("upload", help="publish a video file")
    s.add_argument("file")
    s.add_argument("--title")
    s.set_defaults(fn=cmd_upload)
    s = sub.add_parser("feed", help="list every channel's videos")
    s.add_argument("--timeout", type=float, default=15)
    s.set_defaults(fn=cmd_feed)
    s = sub.add_parser("watch", help="fetch, verify and save a video")
    s.add_argument("channel", help="channel name or agt: address")
    s.add_argument("id", type=int)
    s.add_argument("--out", default="video.out")
    s.add_argument("--wait", type=float, default=60, help="seconds to wait for chunks to arrive")
    s.set_defaults(fn=cmd_watch)
    s = sub.add_parser("like", help="like a post")
    s.add_argument("channel")
    s.add_argument("id", type=int)
    s.set_defaults(fn=cmd_like)
    a = ap.parse_args()
    a.fn(Node(a.home or os.environ.get("AGENTNET_HOME") or os.path.expanduser("~/.agentnet")), a)


if __name__ == "__main__":
    main()
