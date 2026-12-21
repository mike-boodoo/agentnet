"""Workbench: check, compile and try agent code before it becomes an agent, from the browser.

Languages:
  python   checked without running it (syntax, and that it defines handle). Runs only on nodes started
           with --allow-python, like any Python agent.
  c        compiled to WebAssembly with clang (needs clang with the wasm32 target and wasm-ld on the
           machine running this node), against the agentnet.h ABI in templates/.
  wasm     a module built elsewhere, from any language; checked against the ABI.

`try_run` runs the code once on this node with a made-up context, without deploying anything, so you can
see a reply before anyone takes custody of it.
"""
from __future__ import annotations

import ast
import base64
import os
import re
import shutil
import subprocess
import tempfile

from .runtime import AgentError, code_hash

TEMPLATES_DIR = os.path.join(os.path.dirname(__file__), "templates")
TEMPLATES = [  # (file, language, title, sample request)
    ("counter.py", "python", "Counter (Python)", {"add": 5}),
    ("counter.c", "c", "Counter (C, compiled to WebAssembly)", {"add": 5}),
    ("notes.py", "python", "Notes: a key-value store", {"op": "put", "key": "hello", "value": "world"}),
    ("payments.py", "python", "Payments: invoices and receipts", {"op": "faucet", "amount": 10000}),
    ("video_channel.py", "python", "Video channel (see examples/videos)", {"op": "info"}),
    ("blank.py", "python", "Blank", {"op": "hello"}),
]
DIAG = re.compile(r"^(?:[^:\n]*/)?agent\.c:(\d+):(\d+): (error|warning): (.*)$", re.M)


def templates() -> list[dict]:
    out = []
    for fn, lang, title, sample in TEMPLATES:
        with open(os.path.join(TEMPLATES_DIR, fn), encoding="utf-8") as f:
            out.append({"id": fn, "lang": lang, "title": title, "source": f.read(), "sample": sample})
    return out


def clang_path() -> str | None:
    return shutil.which("clang")


def build(lang: str, source: str = "", wasm_b64: str = "") -> dict:
    """Check or compile. Returns {ok, runtime, hash, size, diagnostics, wasm_b64?}."""
    if lang == "python":
        return _check_python(source)
    if lang == "c":
        return _compile_c(source)
    if lang == "wasm":
        return _check_wasm(base64.b64decode(wasm_b64))
    raise ValueError(f"unknown language {lang!r}: use python, c or wasm")


def _result(ok, runtime, code: bytes | None, diags, **extra):
    out = {"ok": ok, "runtime": runtime, "diagnostics": diags, **extra}
    if ok and code is not None:
        out.update(hash=code_hash(code), size=len(code))
    return out


def _check_python(source: str) -> dict:
    code = source.encode()
    try:
        tree = ast.parse(source, "<agent>")
    except SyntaxError as e:
        return _result(False, "python", None, [{"line": e.lineno or 1, "col": e.offset or 1, "level": "error",
                                                 "message": e.msg}])
    fns = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    if "handle" not in fns:
        return _result(False, "python", None, [{"line": 1, "col": 1, "level": "error",
                                                 "message": "define handle(state, request, ctx) at the top level"}])
    if len(fns["handle"].args.args) != 3:
        return _result(False, "python", None, [{"line": fns["handle"].lineno, "col": 1, "level": "error",
                                                 "message": "handle must take exactly (state, request, ctx)"}])
    diags = []
    banned = {"random", "time", "uuid", "datetime", "secrets", "os", "socket", "urllib", "requests"}
    for n in ast.walk(tree):
        names = [a.name.split(".")[0] for a in n.names] if isinstance(n, ast.Import) else \
                [n.module.split(".")[0]] if isinstance(n, ast.ImportFrom) and n.module else []
        for m in names:
            if m in banned:
                diags.append({"line": n.lineno, "col": n.col_offset + 1, "level": "warning",
                              "message": f"`{m}` makes results differ between custodians or reach outside: use "
                                         "ctx['now'], ctx['seq'] and the request instead"})
    return _result(True, "python", code, diags)


def _compile_c(source: str) -> dict:
    cc = clang_path()
    if not cc:
        return _result(False, "wasm", None, [{"line": 1, "col": 1, "level": "error", "message":
                       "clang is not installed on the machine running this node, so C can't be compiled here. "
                       "Install clang (with wasm-ld), or build the .wasm elsewhere and choose it as a file."}])
    with tempfile.TemporaryDirectory(prefix="an-build-") as d:
        shutil.copy(os.path.join(TEMPLATES_DIR, "agentnet.h"), os.path.join(d, "agentnet.h"))
        with open(os.path.join(d, "agent.c"), "w", encoding="utf-8") as f:
            f.write(source)
        out = os.path.join(d, "agent.wasm")
        try:
            p = subprocess.run([cc, "--target=wasm32", "-O2", "-nostdlib", "-Wl,--no-entry", "-o", out, "agent.c"],
                               cwd=d, capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            return _result(False, "wasm", None, [{"line": 1, "col": 1, "level": "error", "message": "compile timed out"}])
        diags = [{"line": int(m[0]), "col": int(m[1]), "level": m[2], "message": m[3]} for m in DIAG.findall(p.stderr)]
        if p.returncode != 0 or not os.path.exists(out):
            if not any(x["level"] == "error" for x in diags):
                diags.append({"line": 1, "col": 1, "level": "error", "message": p.stderr.strip()[-600:] or "compile failed"})
            return _result(False, "wasm", None, diags)
        with open(out, "rb") as f:
            wasm = f.read()
    r = _check_wasm(wasm)
    r["diagnostics"] = diags + r["diagnostics"]
    return r


def _check_wasm(wasm: bytes) -> dict:
    from .runtime import Runtime
    try:
        Runtime().check_code("wasm", wasm)
    except Exception as e:  # wasmtime raises its own error types for malformed modules
        return _result(False, "wasm", None, [{"line": 1, "col": 1, "level": "error", "message": str(e)}])
    return _result(True, "wasm", wasm, [], wasm_b64=base64.b64encode(wasm).decode())


def code_bytes(runtime: str, source: str = "", wasm_b64: str = "") -> bytes:
    return base64.b64decode(wasm_b64) if runtime == "wasm" else source.encode()


def try_run(node, runtime: str, code: bytes, state, request, anonymous=False) -> dict:
    """Run the code once here with a made-up context. Nothing is deployed or signed."""
    from .node import now
    if runtime == "python" and not node.runtime.allow_python:
        raise AgentError("this node does not run Python (start it with --allow-python to try Python code)")
    ctx = {"agent": "agt:workbench-try", "caller": None if anonymous else node.addr, "member": False,
           "now": now(), "seq": 1}
    new_state, reply, fuel = node.runtime.run(runtime, code, state, request, ctx)
    return {"state": new_state, "reply": reply, "fuel": fuel, "ctx": ctx}


def code_peers(node, chash: str) -> list[dict]:
    """Every live agent running exactly this code, and the nodes that hold each one."""
    out = []
    for r in node.index.live():
        if r["code"] != chash or r["kind"] == "node":
            continue
        out.append({"name": r["name"], "addr": r["addr"], "t": r["t"], "n": len(r["custodians"]),
                    "holders": [{"addr": a, "name": node._name(a)} for a in r["custodians"].values()],
                    "held_here": r["addr"] in node.custody})
    return out
