"""notes.py - a small key-value notebook agent.

Python agents are NOT sandboxed, so custodians only accept them when started with --allow-python.
Use them on machines you own; use WebAssembly for anything that runs on someone else's node.
"""


def handle(state, request, ctx):
    notes = dict(state or {})
    op = request.get("op", "get")
    if op == "put":
        notes[str(request["key"])] = request["value"]
        reply = {"ok": True, "count": len(notes)}
    elif op == "get":
        reply = {"value": notes.get(str(request.get("key")))}
    elif op == "list":
        reply = {"keys": sorted(notes)}
    else:
        raise ValueError(f"unknown op {op!r}")
    return {"state": notes, "reply": reply}
