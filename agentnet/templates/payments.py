"""payments_agent.py - the same payment service as traditional_payments.py, converted into an agentnet agent.

Same operations, same rules, same replies. What changed is marked CONVERTED; GUIDE.md explains each one.

Deploy it onto two computers that each hold half the key (both must agree on every result):
    agentnet deploy examples/conversion/payments_agent.py --name payments --on pc-a,pc-b --custody 2/2
Custodians run Python agents only when started with --allow-python. Use your own machines.

Call it from any node, addressed by name or agt: address, never by IP:
    agentnet call payments '{"op": "faucet", "amount": 10000}'
    agentnet call payments '{"op": "create_invoice", "amount": 1250, "memo": "Order 7"}'
"""
import hashlib

FAUCET_MAX = 10_000


def handle(state, request, ctx):
    # CONVERTED (storage): no database. The whole service state is this dict. Every custodian keeps a copy,
    # and each new version is signed by a quorum and chained to the previous one.
    s = state or {"balances": {}, "invoices": {}, "receipts": {}}
    bal, invoices, receipts = s["balances"], s["invoices"], s["receipts"]
    op = request.get("op")

    # CONVERTED (identity): no signup, no API keys. The caller signed the call with their node key, and
    # ctx["caller"] is the address that signature proves. Unsigned (anonymous) calls get None.
    def caller():
        if not ctx.get("caller"):
            raise ValueError("this operation needs a signed caller")
        return ctx["caller"]

    # CONVERTED (randomness): no uuid4(). Every custodian re-runs this code and must get the same answer,
    # so IDs are derived from things they all agree on: the agent's address and the call's sequence number.
    def new_id(kind):
        return hashlib.sha256(f"{ctx['agent']}:{kind}:{ctx['seq']}".encode()).hexdigest()[:16]

    def balance(who):
        return bal.get(who, 0)

    # CONVERTED (consistency): no lock or transaction. A call either produces one new state that a quorum
    # signs, or an error that leaves the state unchanged.
    if op == "faucet":
        who, amount = caller(), positive(request.get("amount", FAUCET_MAX))
        if amount > FAUCET_MAX:
            raise ValueError(f"faucet gives at most {FAUCET_MAX} cents per call")
        bal[who] = balance(who) + amount
        reply = {"balance": bal[who]}

    elif op == "balance":
        who = caller()
        reply = {"who": who, "balance": balance(who)}

    elif op == "create_invoice":
        inv = new_id("invoice")
        invoices[inv] = {"merchant": caller(), "amount": positive(request["amount"]),
                         "memo": str(request.get("memo", "")), "status": "open",
                         "created": ctx["now"]}   # CONVERTED (time): the coordinator's clock, checked by every co-signer
        reply = {"invoice": inv}

    elif op == "get_invoice":
        inv = invoices.get(str(request["invoice"]))
        if not inv:
            raise ValueError("no such invoice")
        reply = {"invoice": request["invoice"], **{k: inv[k] for k in ("merchant", "amount", "memo", "status")}}

    elif op == "pay_invoice":
        who, inv_id = caller(), str(request["invoice"])
        inv = invoices.get(inv_id)
        if not inv:
            raise ValueError("no such invoice")
        if inv["status"] != "open":
            raise ValueError("invoice already paid")
        if inv["merchant"] == who:
            raise ValueError("you cannot pay your own invoice")
        if balance(who) < inv["amount"]:
            raise ValueError(f"insufficient funds: have {balance(who)}, need {inv['amount']}")
        bal[who] = balance(who) - inv["amount"]
        bal[inv["merchant"]] = balance(inv["merchant"]) + inv["amount"]
        inv["status"] = "paid"
        rid = new_id("receipt")
        receipts[rid] = {"invoice": inv_id, "payer": who, "payee": inv["merchant"], "amount": inv["amount"],
                         "paid_at": ctx["now"]}
        # CONVERTED (receipts): no server secret. The reply itself is signed by the agent's key, which takes a
        # quorum of its custodians, so the caller's copy of this reply is a receipt anyone can check.
        reply = {"receipt": rid, "amount": inv["amount"], "to": inv["merchant"]}

    elif op == "get_receipt":
        r = receipts.get(str(request["receipt"]))
        if not r:
            raise ValueError("no such receipt")
        reply = {"receipt": request["receipt"], **{k: r[k] for k in ("invoice", "payer", "payee", "amount")}}

    else:
        raise ValueError(f"unknown op {op!r}")

    return {"state": s, "reply": reply}


def positive(v):
    if not isinstance(v, int) or isinstance(v, bool) or v <= 0:
        raise ValueError("amount must be a positive number of cents")
    return v
