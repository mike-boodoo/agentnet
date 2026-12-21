"""Built-in mint: test credits (CR, counted in cents), held by a jointly custodied agent.

Deterministic: everything it needs arrives in (state, request, ctx). ctx["caller"] is the address that
signed the call (or None), ctx["now"] is the coordinator's clock, checked by every co-signing custodian.
"""
import hashlib

DAY = 86400
FAUCET_PER_DAY = 10_000          # 100.00 CR per caller per day
MAX_LOCK = DAY


def handle(state, request, ctx):
    s = state or {"bal": {}, "locks": {}, "faucet": {}}
    bal, locks = s["bal"], s["locks"]
    op, me, now = request.get("op"), ctx.get("caller"), int(ctx["now"])

    def caller():
        if not me:
            raise ValueError("this operation needs a signed caller")
        return me

    def amount(v):
        if not isinstance(v, int) or isinstance(v, bool) or v <= 0:
            raise ValueError("amount must be a positive number of cents")
        return v

    def debit(who, a):
        if bal.get(who, 0) < a:
            raise ValueError(f"insufficient credits: have {bal.get(who, 0)}, need {a}")
        bal[who] -= a

    if op == "faucet":
        who, a = caller(), amount(request.get("amount", FAUCET_PER_DAY))
        day = now // DAY
        s["faucet"] = {k: v for k, v in s["faucet"].items() if k.endswith(f":{day}")}
        used = s["faucet"].get(f"{who}:{day}", 0)
        if used + a > FAUCET_PER_DAY:
            raise ValueError(f"faucet limit: {FAUCET_PER_DAY - used} cents left today")
        s["faucet"][f"{who}:{day}"] = used + a
        bal[who] = bal.get(who, 0) + a
        return {"state": s, "reply": {"balance": bal[who]}}

    if op == "balance":
        who = request.get("who") or caller()
        return {"state": s, "reply": {"who": who, "balance": bal.get(who, 0)}}

    if op == "transfer":
        who, to, a = caller(), str(request["to"]), amount(request["amount"])
        debit(who, a)
        bal[to] = bal.get(to, 0) + a
        return {"state": s, "reply": {"balance": bal[who]}}

    if op == "lock":
        who, to, a = caller(), str(request["to"]), amount(request["amount"])
        ph, exp = str(request["phash"]), int(request["expiry"])
        if len(ph) != 64 or ph in locks:
            raise ValueError("bad or reused payment hash")
        if not now < exp <= now + MAX_LOCK:
            raise ValueError("expiry must be in the next 24 hours")
        debit(who, a)
        locks[ph] = {"from": who, "to": to, "amount": a, "expiry": exp, "state": "locked"}
        return {"state": s, "reply": {"lock": locks[ph]}}

    if op == "lock_status":
        return {"state": s, "reply": {"lock": locks.get(str(request["phash"]))}}

    if op == "settle":
        ph, pre = str(request["phash"]), str(request["preimage"])
        lk = locks.get(ph)
        if not lk or lk["state"] != "locked":
            raise ValueError("no open lock for that hash")
        if hashlib.sha256(bytes.fromhex(pre)).hexdigest() != ph:
            raise ValueError("preimage does not open the lock")
        if now > lk["expiry"]:
            raise ValueError("lock expired")
        lk["state"], lk["preimage"] = "settled", pre
        bal[lk["to"]] = bal.get(lk["to"], 0) + lk["amount"]
        return {"state": s, "reply": {"lock": lk}}

    if op == "refund":
        ph = str(request["phash"])
        lk = locks.get(ph)
        if not lk or lk["state"] != "locked" or now <= lk["expiry"]:
            raise ValueError("only expired open locks can be refunded")
        lk["state"] = "refunded"
        bal[lk["from"]] = bal.get(lk["from"], 0) + lk["amount"]
        return {"state": s, "reply": {"lock": lk}}

    raise ValueError(f"unknown op {op!r}")
