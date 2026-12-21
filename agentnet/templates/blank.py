"""Your service. Every custodian runs handle() on every call and must get the same result, so use
ctx["now"], ctx["seq"] and the request instead of the clock, randomness, files or the network.

ctx holds: caller (the signed caller's agt: address, or None), member, now, seq, agent.
Raise ValueError("...") to refuse a request; the state stays unchanged.
"""


def handle(state, request, ctx):
    s = state or {"calls": 0}
    s["calls"] += 1
    if request.get("op") == "hello":
        reply = {"hello": ctx["caller"], "calls": s["calls"]}
    else:
        raise ValueError(f"unknown op {request.get('op')!r}")
    return {"state": s, "reply": reply}
