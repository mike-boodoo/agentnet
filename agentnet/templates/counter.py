"""A shared counter. Request {"add": k} (default 1). State and reply: {"n": total}."""


def handle(state, request, ctx):
    n = (state or {}).get("n", 0) + int(request.get("add", 1))
    return {"state": {"n": n}, "reply": {"n": n}}
