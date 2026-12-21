"""channel_agent.py - one person's video channel. Everyone who wants a channel deploys this same file.

Because every copy has the same code, every copy has the same code hash in the index. That hash is how
people find each other: "every agent whose code is sha256:<this file>" is the list of all channels on the
network. Nobody needs anyone's IP address. See README.md.

The channel holds only metadata: titles, video and chunk hashes, likes, and which nodes hold each video
(its "holders", like a torrent tracker's peer list). The bytes themselves stay on those nodes and are
fetched from them on demand; see videos.py and agentnet/chunks.py.
"""


MAX_HOLDERS = 50   # most recent holders kept per video


def handle(state, request, ctx):
    s = state or {}
    if "owner" not in s:
        raise ValueError("channel has no owner: deploy it with videos.py, which sets one")
    posts = s.setdefault("posts", [])
    op = request.get("op")
    me = ctx.get("caller")

    if op == "info":
        reply = {"owner": s["owner"], "title": s.get("title", ""), "posts": len(posts)}

    elif op == "post":
        if me != s["owner"]:                       # only the channel's owner can post
            raise ValueError("only the channel owner can post")
        video, chunks = str(request["video"]), [str(c) for c in request["chunks"]]
        if not video.startswith("sha256:") or not chunks or len(chunks) > 1000:
            raise ValueError("a post needs a sha256 video hash and 1 to 1000 chunk hashes")
        if any(p["video"] == video for p in posts):
            raise ValueError("this video is already posted")
        posts.append({"id": len(posts) + 1, "video": video, "chunks": chunks, "size": int(request["size"]),
                      "title": str(request.get("title", ""))[:200], "at": ctx["now"], "likes": [],
                      "holders": [me]})
        reply = {"id": len(posts)}

    elif op == "list":
        reply = {"owner": s["owner"], "title": s.get("title", ""),
                 "posts": [{k: p[k] for k in ("id", "video", "chunks", "size", "title", "at", "holders")}
                           | {"likes": len(p["likes"])} for p in posts]}

    elif op in ("hold", "release"):
        # A node announces that it now keeps a full copy of a video (or no longer does). The caller is
        # proven by its signature, so nobody can add or remove someone else.
        if not me:
            raise ValueError("holding needs a signed caller")
        p = next((p for p in posts if p["id"] == request.get("id")), None)
        if not p:
            raise ValueError("no such post")
        if op == "hold" and me not in p["holders"]:
            p["holders"] = (p["holders"] + [me])[-MAX_HOLDERS:]
        elif op == "release" and me in p["holders"]:
            p["holders"].remove(me)
        reply = {"id": p["id"], "holders": len(p["holders"])}

    elif op == "like":
        if not me:
            raise ValueError("likes need a signed caller")
        p = next((p for p in posts if p["id"] == request.get("id")), None)
        if not p:
            raise ValueError("no such post")
        if me not in p["likes"]:                   # one like per caller, proven by their signature
            p["likes"].append(me)
        reply = {"id": p["id"], "likes": len(p["likes"])}

    else:
        raise ValueError(f"unknown op {op!r}")

    return {"state": s, "reply": reply}
