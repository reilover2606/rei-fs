"""A small sampling profiler for finding out what an idle server is doing.

``reifs serve --profile 30`` logs, every 30 seconds, how much processor time each thread used
and the places in rei-fs code where the busy threads were seen most (sampled 50 times a
second; threads waiting for something are not counted). The per-thread time needs /proc, so
it is only shown on Linux; the places are shown everywhere.
"""
from __future__ import annotations

import collections
import logging
import os
import sys
import threading
import time
import traceback
from pathlib import Path

log = logging.getLogger("reifs.profile")

IDLE = {"wait", "get", "sleep", "_worker", "select", "accept", "serve_forever", "poll", "recv",
        "readinto", "recv_into", "_wait_for_tstate_lock", "join", "acquire", "read", "_main_wait"}
TICKS = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100


def _thread_cpu() -> dict[str, float]:
    out: dict[str, float] = {}
    task = Path("/proc/self/task")
    if not task.is_dir():
        return out
    names = {t.native_id: t.name for t in threading.enumerate()}
    for d in task.iterdir():
        try:
            fields = (d / "stat").read_text().rsplit(")", 1)[1].split()
            tid = int(d.name)
            out[names.get(tid, str(tid))] = out.get(names.get(tid, str(tid)), 0.0) + (
                int(fields[11]) + int(fields[12])) / TICKS
        except (OSError, IndexError, ValueError):
            continue
    return out


def _where(frame) -> str:
    stack = traceback.extract_stack(frame)
    mine = [f"{Path(f.filename).name}:{f.name}:{f.lineno}" for f in stack if "reifs" in f.filename
            and Path(f.filename).name != "profiler.py"]
    return " < ".join(reversed(mine[-4:])) or (f"{stack[-1].name}" if stack else "?")


def start(period: float) -> threading.Thread:
    def run() -> None:
        me = threading.get_ident()
        before, began, used = _thread_cpu(), time.monotonic(), time.process_time()
        samples: collections.Counter = collections.Counter()
        taken = 0
        while True:
            time.sleep(0.02)
            taken += 1
            names = {t.ident: t.name for t in threading.enumerate()}
            for tid, frame in sys._current_frames().items():
                if tid == me or frame.f_code.co_name in IDLE:
                    continue
                samples[(names.get(tid, str(tid)), _where(frame))] += 1
            if time.monotonic() - began >= period:
                now = _thread_cpu()
                spent = {n: now[n] - before.get(n, 0.0) for n in now}
                total = time.process_time() - used     # includes threads that have ended
                wall = time.monotonic() - began
                lines = [f"{total / wall * 100:.0f}% of a core over {wall:.0f} s"]
                lines += [f"  {n}: {s:.2f} s" for n, s in sorted(spent.items(), key=lambda x: -x[1])
                          if s >= 0.05][:6]
                lines += [f"  seen {k:4d}x {name}: {where}"
                          for (name, where), k in samples.most_common(8)]
                log.info("\n".join(lines))
                before, began, used = now, time.monotonic(), time.process_time()
                samples, taken = collections.Counter(), 0

    t = threading.Thread(target=run, name="reifs-profile", daemon=True)
    t.start()
    return t
