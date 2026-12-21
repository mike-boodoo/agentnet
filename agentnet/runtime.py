"""Runtimes: where an agent's code actually executes, just in time, on whichever node holds it.

Every runtime is a pure function  handle(state, request, ctx) -> {"state": ..., "reply": ...}.
Purity matters: each co-signing custodian re-runs the same call and must reach the same state.

  wasm     Sandboxed. The module may import nothing, so it cannot touch files, network or clock.
           Fuel is metered (the caller's compute bill) and memory is capped.
           ABI: export memory, an_alloc(len) -> ptr, an_handle(ptr, len) -> (out_ptr << 32 | out_len).
           Input is JSON {"ctx", "request", "state"}; output is JSON {"state", "reply"}.
  python   NOT sandboxed. Custodians only accept it with --allow-python (your own machines).
  builtin  Python shipped with agentnet and pinned by hash (the mint).
"""
from __future__ import annotations

import copy
import hashlib
import json
import threading

from .apps import BUILTINS

DEFAULT_FUEL = 50_000_000
MAX_MEMORY = 64 * 1024 * 1024
MAX_STATE = 1_000_000


class AgentError(Exception):
    """The agent's own code rejected the request (a normal, deterministic outcome)."""

    def __init__(self, msg, fuel=0):
        super().__init__(msg)
        self.fuel = fuel


def code_hash(code: bytes) -> str:
    return "sha256:" + hashlib.sha256(code).hexdigest()


def _jsonable(x, what):
    try:
        out = json.loads(json.dumps(x))
    except (TypeError, ValueError) as e:
        raise AgentError(f"{what} is not plain JSON: {e}") from e
    if what == "state" and len(json.dumps(out)) > MAX_STATE:
        raise AgentError("state exceeds 1 MB")
    return out


class Runtime:
    def __init__(self, allow_python: bool = False):
        self.allow_python = allow_python
        self._wasm_engine = None
        self._modules: dict[str, object] = {}
        self._py: dict[str, dict] = {}
        self._lock = threading.Lock()

    def accepts(self, runtime: str, chash: str) -> tuple[bool, str]:
        if runtime == "builtin":
            return (chash in BUILTINS, "unknown builtin")
        if runtime == "python":
            return (self.allow_python, "this node does not run Python agents (start it with --allow-python)")
        if runtime == "wasm":
            return (True, "")
        return (False, f"unknown runtime {runtime}")

    def check_code(self, runtime: str, code: bytes) -> None:
        """Validate code at deploy time, before anyone takes custody of it."""
        if runtime == "wasm":
            mod = self._wasm_module(code_hash(code), code)
            if list(mod.imports):
                raise AgentError("wasm agents may not import anything")
            names = {e.name for e in mod.exports}
            missing = {"memory", "an_alloc", "an_handle"} - names
            if missing:
                raise AgentError(f"wasm agent must export {', '.join(sorted(missing))}")
        elif runtime == "python":
            compile(code, "<agent>", "exec")

    def run(self, runtime: str, code: bytes, state, request, ctx, max_fuel: int = DEFAULT_FUEL):
        """Returns (new_state, reply, fuel_used). Agent errors become {"error": ...} with state unchanged."""
        chash = code_hash(code)
        ok, why = self.accepts(runtime, chash)
        if not ok:
            raise AgentError(why)
        try:
            if runtime == "wasm":
                out, fuel = self._run_wasm(chash, code, state, request, ctx, max_fuel)
            else:
                src = BUILTINS[chash][1] if runtime == "builtin" else code
                out, fuel = self._run_python(chash, src, state, request, ctx), 0
            if not isinstance(out, dict) or "state" not in out:
                raise AgentError("handle() must return {'state': ..., 'reply': ...}")
            return _jsonable(out["state"], "state"), _jsonable(out.get("reply"), "reply"), fuel
        except AgentError as e:
            return state, {"error": str(e)}, e.fuel
        except Exception as e:  # agent code raised: deterministic for a deterministic agent
            return state, {"error": f"{type(e).__name__}: {e}"}, 0

    # ---- python
    def _run_python(self, chash, src, state, request, ctx):
        with self._lock:
            ns = self._py.get(chash)
            if ns is None:
                ns = {"__name__": "agentnet_agent"}
                exec(compile(src, "<agent>", "exec"), ns)
                self._py[chash] = ns
        return ns["handle"](copy.deepcopy(state), copy.deepcopy(request), dict(ctx))

    # ---- wasm
    def _wasm_module(self, chash, code):
        import wasmtime
        with self._lock:
            if self._wasm_engine is None:
                cfg = wasmtime.Config()
                cfg.consume_fuel = True
                self._wasm_engine = wasmtime.Engine(cfg)
            mod = self._modules.get(chash)
            if mod is None:
                try:
                    mod = wasmtime.Module(self._wasm_engine, code)
                except wasmtime.WasmtimeError as e:
                    raise AgentError(f"not a valid wasm module: {e}") from e
                self._modules[chash] = mod
            return mod

    def _run_wasm(self, chash, code, state, request, ctx, max_fuel):
        import wasmtime
        mod = self._wasm_module(chash, code)
        if list(mod.imports):
            raise AgentError("wasm agents may not import anything")
        store = wasmtime.Store(self._wasm_engine)
        store.set_limits(memory_size=MAX_MEMORY)
        store.set_fuel(max_fuel)
        try:
            inst = wasmtime.Instance(store, mod, [])
            ex = inst.exports(store)
            mem = ex["memory"]
            data = json.dumps({"ctx": ctx, "request": request, "state": state}, sort_keys=True,
                              separators=(",", ":")).encode()
            ptr = ex["an_alloc"](store, len(data))
            mem.write(store, data, ptr)
            packed = ex["an_handle"](store, ptr, len(data)) & 0xFFFFFFFFFFFFFFFF
            optr, olen = packed >> 32, packed & 0xFFFFFFFF
            raw = bytes(mem.read(store, optr, optr + olen))
        except wasmtime.Trap as e:
            msg = "out of fuel" if "fuel" in str(e) else f"trap: {str(e).splitlines()[0]}"
            raise AgentError(msg, max_fuel - store.get_fuel()) from e
        except wasmtime.WasmtimeError as e:
            raise AgentError(str(e).splitlines()[0], max_fuel - store.get_fuel()) from e
        fuel = max_fuel - store.get_fuel()
        try:
            out = json.loads(raw)
        except ValueError as e:
            raise AgentError(f"agent output is not JSON: {raw[:80]!r}") from e
        return out, fuel
