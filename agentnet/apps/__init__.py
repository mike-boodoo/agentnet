"""Built-in apps. They run on every node regardless of --allow-python because their code hash is pinned here."""
import hashlib
import os

_DIR = os.path.dirname(__file__)


def _load(name):
    with open(os.path.join(_DIR, name + ".py"), "rb") as f:
        src = f.read()
    return "sha256:" + hashlib.sha256(src).hexdigest(), src


MINT_HASH, MINT_SRC = _load("mint")
WALLET_SRC = b"# node wallet: handled by the node itself (payment notices, receipts)\n"
WALLET_HASH = "sha256:" + hashlib.sha256(WALLET_SRC).hexdigest()

BUILTINS = {MINT_HASH: ("mint", MINT_SRC), WALLET_HASH: ("wallet", WALLET_SRC)}
