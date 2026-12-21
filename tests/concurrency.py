"""Concurrency check: many callers hit one jointly held agent at the same moment.

    python tests/concurrency.py          # about 1 minute

Starts a relay and four nodes, deploys a 2-of-3 counter on three of them, and sends 20 calls at once
from all four. Every call must be answered, every answer must be a different count (two answers with the
same count would mean two conflicting signed states), and all custodians must end on the same step.
Then it stops the agent's leader, sends 4 more calls at once, and checks the backups handle them.
"""
import concurrent.futures
import os
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV = dict(os.environ, PYTHONPATH=ROOT)
CLI = [sys.executable, "-m", "agentnet"]
BASE = 9301


def an(home, *args, timeout=120):
    p = subprocess.run(CLI + ["--home", home, *args], capture_output=True, text=True, env=ENV, timeout=timeout)
    return p.stdout + p.stderr


def call(home):
    out = an(home, "call", "ctr", '{"add": 1}', "--timeout", "90")
    try:
        return int(out.split('"n":', 1)[1].split()[0].strip("},"))
    except (IndexError, ValueError):
        return out.strip()[-120:]


def seq_of(home):
    line = next((ln for ln in an(home, "agents").splitlines() if ln.startswith("ctr")), "")
    return line.rsplit("state seq", 1)[-1].strip(" )") if "state seq" in line else "?"


def main():
    tmp = tempfile.mkdtemp(prefix="an-conc-")
    homes = {n: os.path.join(tmp, n) for n in ("relay", "a", "b", "c", "d")}
    procs = {}
    ok = True

    def check(name, cond, detail=""):
        nonlocal ok
        ok &= bool(cond)
        print(f"{'ok  ' if cond else 'FAIL'} {name}" + (f": {detail}" if detail and not cond else ""), flush=True)

    def serve(n, i):
        args = ["serve", "--port", str(BASE + i), "--quiet"] + ([] if n == "relay" else ["--peer", f"http://127.0.0.1:{BASE}"])
        procs[n] = subprocess.Popen(CLI + ["--home", homes[n], *args], env=ENV)

    try:
        for i, n in enumerate(homes):
            an(homes[n], "init", "--name", n)
            serve(n, i)
        time.sleep(7)
        an(homes["a"], "deploy", os.path.join(ROOT, "examples", "counter.wasm"), "--name", "ctr", "--on", "a,b,c",
           "--custody", "2/3")
        time.sleep(3)

        callers = [homes[n] for n in ("a", "b", "c", "d") for _ in range(5)]
        t0 = time.time()
        with concurrent.futures.ThreadPoolExecutor(len(callers)) as ex:
            got = list(ex.map(call, callers))
        counts = [g for g in got if isinstance(g, int)]
        check(f"20 simultaneous calls all answered ({time.time() - t0:.0f} s)", len(counts) == 20,
              f"{20 - len(counts)} failed, e.g. {next((g for g in got if not isinstance(g, int)), '')}")
        check("every answer is a different count (no conflicting signed states)", sorted(counts) == list(range(1, 21)),
              str(sorted(counts)))
        time.sleep(2)
        seqs = {n: seq_of(homes[n]) for n in ("a", "b", "c")}
        check("all custodians end on the same step", len(set(seqs.values())) == 1 and seqs["a"] == "20", str(seqs))

        procs.pop("a").terminate()
        time.sleep(1)
        with concurrent.futures.ThreadPoolExecutor(4) as ex:
            got = list(ex.map(call, [homes["d"]] * 4))
        check("with the leader offline, backups answer 4 simultaneous calls",
              sorted(g for g in got if isinstance(g, int)) == [21, 22, 23, 24], str(got))
    finally:
        for p in procs.values():
            p.terminate()
        shutil.rmtree(tmp, ignore_errors=True)
    print("\nALL CONCURRENCY CHECKS PASSED" if ok else "\nFAILED")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
