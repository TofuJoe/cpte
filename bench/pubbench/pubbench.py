#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""PUBBENCH driver (pubbench-DESIGN.md + Amendment 1), runs on controller, python3 standard library only.

  pubbench.py plan [--seed N] [--json]       the run plan: 15 case-blocks in a seeded order, each with its arm order;
                                             the 5 stock-control slots (arm 1, main) listed apart, full-set-only
  pubbench.py run ARM CASE BLOCK [--smoke] [--timeout S] [--arm-cmdline-extra STR] [--max-wait MIN] [--csv PATH]
                                             one run: host gate, one guest through the bench-host script run, a 30 s sampler of
                                             the remote bench host, the discard rules D1-D7, the manifest and the CSV row.
                                             CASE smoke (or --smoke) is the short machinery check (never compared).
  pubbench.py clockdry MIN                   host-only clock check (the gate first): probes the remote bench host every 30 s for MIN minutes, prints K0, K1 (K3' as information)
  pubbench.py extract [--p99 FILE] LOG...    one CSV row per guest log (all measure columns) on stdout
  pubbench.py compare CSV                    the rule (win/loss/none) per case, measure and arm of a runs CSV: PUBBENCH-CMP lines
  pubbench.py replay RUNID...                feed a recorded run to the early-stop monitor, one -REPLAY line per run
  pubbench.py selftest-data                  the host-only counter-cases (plan, discard rules, UNMEASURED, never-discard)
  pubbench.py killroom GUESTLOG              (trial): per OOM kill of an arm 4 guest log, whether the disk had room left

Rules are those of DESIGN section 6, fixed there; the constants below are the design's numbers.
Nothing here reads a clock for a timing conclusion: timings are copied through as recorded.
"""
import argparse
import calendar
import contextlib
import csv
import fcntl
import hashlib
import io
import json
import math
import os
import random
import re
import select
import signal
import statistics
import subprocess
import sys
import threading
import time
import urllib.parse
from fractions import Fraction

HERE = os.path.dirname(os.path.abspath(__file__))
HARNESS = os.path.dirname(HERE)
LOGS = os.path.expanduser("~/bench-root/logs")
# the run host.  PUBBENCH_HOST unset or the remote bench host: the remote bench host through the bench-host script, as before.  PUBBENCH_HOST=local: this host
# (the bench host) through pubbench/local-host.sh (no ssh; the logs stay in LOGS; the pin file is BENCH.pins; the gate is the host rules; V1-V5
# judge the run and D1/D7 are information).  Any other value is refused by main.
PUBBENCH_HOST = os.environ.get("PUBBENCH_HOST") or "benchhost"
LOCAL = PUBBENCH_HOST == "local"
# the one path of the bench-host script, used by every call to it (the PRODHOOKS row points it at
# fixtures/stub-benchhost.sh in-process; the only environment knob is PUBBENCH_HOST=local, which names local-host.sh)
SH_BENCHHOST = os.path.join(HERE, "local-host.sh") if LOCAL else os.path.join(HARNESS, "benchhost.sh")
HOST_TAGS = ("HOST=local",) if LOCAL else ("HOST=benchhost",)      # the probe line's tag of this run host
# the driver's slack past args.timeout before it stops its own child (the remote side stops its job on the timeout)
DRIVER_SLACK_S = 600
M64 = (1 << 64) - 1
SEED_DEFAULT = 20261223
CASES = ["main", "A", "B"]
CASE_ID = {"smoke": 0, "main": 1, "A": 2, "B": 3}
ARMS = [1, 2, 3, 4]
BLOCKS = 5
MAX_REPEATS = 3            # a slot is attempted at most 1 + 3 times
GIB = 1 << 30

# ---- the generator's integer streams, ported from pubgen-gen.h (same constants) ----


def splitmix_next(x):
    x = (x + 0x9e3779b97f4a7c15) & M64
    z = x
    z = ((z ^ (z >> 30)) * 0xbf58476d1ce4e5b9) & M64
    z = ((z ^ (z >> 27)) * 0x94d049bb133111eb) & M64
    return x, z ^ (z >> 31)


def mix64(v):
    return splitmix_next(v & M64)[1]


def workload_seed(master, case_id, block):
    return mix64(master ^ ((case_id << 32) & M64) ^ block)


def rotl(x, k):
    return ((x << k) | (x >> (64 - k))) & M64


class Xo:
    """xoshiro256** seeded by four splitmix64 outputs, as pg_rng."""

    def __init__(self, key):
        x = key & M64
        s = []
        for _ in range(4):
            x, z = splitmix_next(x)
            s.append(z)
        self.s = s

    def next(self):
        s = self.s
        res = (rotl((s[1] * 5) & M64, 7) * 9) & M64
        t = (s[1] << 17) & M64
        s[2] ^= s[0]
        s[3] ^= s[1]
        s[1] ^= s[2]
        s[0] ^= s[3]
        s[2] ^= t
        s[3] = rotl(s[3], 45)
        return res

    def below(self, n):
        return self.next() % n

    def shuffle(self, a):
        a = list(a)
        for i in range(len(a) - 1, 0, -1):   # Fisher-Yates
            j = self.below(i + 1)
            a[i], a[j] = a[j], a[i]
        return a


# ---- the plan ----


def make_plan(seed):
    """Returns {'seed', 'order': [ {n, case, block, s_b, arms} x15 ], 'stock': [ {...} x5 ]}."""
    blocks = [(c, b) for c in CASES for b in range(BLOCKS)]
    order = Xo(mix64(seed ^ 0x434153454f524452)).shuffle(blocks)     # "CASEORDR"
    out = []
    for n, (c, b) in enumerate(order):
        arms = Xo(mix64(seed ^ ((CASE_ID[c] << 32) & M64) ^ b ^ 0x41524d4f52444552)).shuffle(ARMS)   # "ARMORDER"
        out.append({"n": n, "case": c, "block": b, "s_b": workload_seed(seed, CASE_ID[c], b), "arms": arms})
    stock = [{"case": "main", "block": b, "arm": 1, "s_b": workload_seed(seed, CASE_ID["main"], b),
              "full-set-only": True, "note": "arm 1 on a CONFIG_CPTE=n build (A1.4), not in the pilot"}
             for b in range(BLOCKS)]
    return {"seed": seed, "order": out, "stock": stock}


def plan_text(p):
    lines = ["PUBBENCH-PLAN seed=%d case_blocks=%d slots=%d" % (p["seed"], len(p["order"]), 4 * len(p["order"]))]
    for e in p["order"]:
        lines.append("BLOCK n=%d case=%s block=%d s_b=%d arms=%s" % (e["n"], e["case"], e["block"], e["s_b"],
                                                                     ",".join(map(str, e["arms"]))))
    for s in p["stock"]:
        lines.append("STOCK case=%s block=%d arm=%d s_b=%d full-set-only (%s)" % (s["case"], s["block"], s["arm"],
                                                                                 s["s_b"], s["note"]))
    return "\n".join(lines)


# ---- slots, repeats, UNMEASURED ----


def slot_state(discards):
    """discards: how many times this (case, block, arm) slot has been discarded so far."""
    if discards >= 1 + MAX_REPEATS:
        return "UNMEASURED"
    return "attempt %d of %d" % (discards + 1, 1 + MAX_REPEATS)


# ---- the clock check (section 6) ----


def sample_rtt(s):
    """The round trip of a slot's probe, in seconds: controller's monotonic clock when the sample has it (a realtime step
    inside the probe cannot distort it), else its realtime pair."""
    if "m_u0" in s:
        return (s["m_u1"] - s["m_u0"]) / 1e9
    return (s["t_u1"] - s["t_u0"]) / 1e9


def kept_samples(samples, rtt_max=0.5):
    return [s for s in samples if sample_rtt(s) <= rtt_max + 1e-9]


def umid(s):
    return (s["t_u0"] + s["t_u1"]) / 2.0


def mmid(s):
    return (s["m_u0"] + s["m_u1"]) / 2.0 if "m_u0" in s else umid(s)


K1_MIN_SPAN_S = 900
CLOCK_RULE = "A2"         # amendment 2 (2026-12-24): the manifest and the CSV row carry it, the rows of the old rule do not
K0_MAX_S = 1.5
CORRECTION_LIST_S = 0.25


def clock_info(samples):
    """Clock rule A2 (amendment 2, 2026-12-24; replaces bridged K0 and K3').  Over the kept samples, with
    U_i the controller realtime midpoint and Y_i the remote bench host CLOCK_MONOTONIC (seconds from the first kept sample), fit
    Y = a + s x U by least squares, always, over any span.  No bridge: controller's monotonic clock is in none of K0, K1, K3'.
      K0 = max |Y_i - (a + s x U_i)|: D4 iff K0 > 1.5 s.
      K1 = s, judged in [0.99, 1.01] only over a U span of at least 900 s ("n/a" before).
      K3' = max over consecutive pairs of |dY - k x dU| (k = K1, or 1 when n/a), with the bound 0.25 s + the mean of the pair's
      two RTTs: printed as information, never judged.
    Logged, never judged: b (u7_mono_rate, the fit of U on controller's monotonic clock M, about 1.035 here) and per pair the
    realtime correction c_i = dU - dref where ref = the fit's line and |c_i| > 0.25 s.  A sample without m_u0 (an old log)
    has M = U.  the remote bench host's own realtime is not read at all."""
    k = kept_samples(samples)
    info = {"kept": len(k), "k1": None, "k0": None, "b": None, "corrections": [], "e": None, "bound": None, "pair": None,
            "span": 0.0}
    if len(k) < 2:
        return info
    us = [(umid(x) - umid(k[0])) / 1e9 for x in k]
    ms = [(mmid(x) - mmid(k[0])) / 1e9 for x in k]
    ys = [(x["mono"] - k[0]["mono"]) / 1e9 for x in k]
    mu, mm, my = sum(us) / len(us), sum(ms) / len(ms), sum(ys) / len(ys)
    var_m = sum((m - mm) ** 2 for m in ms)
    b = sum((m - mm) * (u - mu) for m, u in zip(ms, us)) / var_m if var_m > 0 else 1.0
    ref = [mu + b * (m - mm) for m in ms]       # information only (the corrections list): the fit of U on controller's monotonic clock
    var_u = sum((u - mu) ** 2 for u in us)
    s = sum((u - mu) * (y - my) for u, y in zip(us, ys)) / var_u if var_u > 0 else 1.0
    info["b"] = b
    info["k0"] = max(abs(y - (my + s * (u - mu))) for u, y in zip(us, ys))
    info["span"] = us[-1] - us[0]
    k1 = s if info["span"] >= K1_MIN_SPAN_S else "n/a"
    info["k1"] = k1
    kk = 1.0 if k1 == "n/a" else k1
    margin = None
    for i in range(1, len(k)):
        c = (us[i] - us[i - 1]) - (ref[i] - ref[i - 1])
        if abs(c) > CORRECTION_LIST_S:
            info["corrections"].append((c, i))
        e = abs((ys[i] - ys[i - 1]) - kk * (us[i] - us[i - 1]))
        bound = 0.25 + (sample_rtt(k[i - 1]) + sample_rtt(k[i])) / 2.0
        if margin is None or e - bound > margin:
            margin, info["e"], info["bound"], info["pair"] = e - bound, e, bound, i
    return info


def clock_k1_k3(samples):
    """(K1, K3', kept, K0): K1 a float, "n/a" (U span under 900 s) or None (fewer than 2 kept samples); K3' the (|e|, bound)
    of the pair that is closest to, or furthest over, its bound (information); K0 in seconds."""
    i = clock_info(samples)
    if i["kept"] < 2:
        return None, None, i["kept"], None
    return i["k1"], (i["e"], i["bound"]), i["kept"], i["k0"]


def clock_k2(clk):
    """clk: list of (guest_ns, host_ns) at the PUBBENCH-CLK markers; K2 = guest span / host span, first to last."""
    if len(clk) < 2 or clk[-1][1] == clk[0][1]:
        return None
    return (clk[-1][0] - clk[0][0]) / float(clk[-1][1] - clk[0][1])


def clock_verdict(k1, k2, k0=None):
    """The D4 reasons: K0, K1, K2 only.  K3' is printed (clock_line), never judged (amendment 2)."""
    bad = []
    if k0 is not None and k0 > K0_MAX_S:
        bad.append("K0=%.3fs>%.1fs" % (k0, K0_MAX_S))
    if k1 is None or (k1 != "n/a" and not 0.99 <= k1 <= 1.01):
        bad.append("K1=%s" % ("none" if k1 is None else "%.4f" % k1))
    if k2 is None or not 0.99 <= k2 <= 1.01:
        bad.append("K2=%s" % ("none" if k2 is None else "%.4f" % k2))
    return bad


# ---- guest log parsing ----

KV = re.compile(r"(\w+)=(-?\d+|[^\s]+)")


def parse_line_kv(line):
    d = {}
    for k, v in KV.findall(line):
        try:
            d[k] = int(v)
        except ValueError:
            d[k] = v
    return d


KTS = re.compile(r"\[\s*\d+\.\d{6}\]")


HOST_LINES = ("PUBBENCH-HOSTV ", "PUBBENCH-DSK5 ", "PUBBENCH-HOSTSTALL ")     # written by benchfilt.py (local mode) only


def deinterleave(text):
    """The serial console mixes kernel printk lines into a PUBBENCH line the guest is writing (an OOM report during a
    phase edge splits the SAMPLE line).  A physical line is [guest fragment][kernel text from its [ts] on]; a line with
    no [ts] ends the guest record.  Returns the text with the guest records joined and the kernel text dropped."""
    out, cur = [], ""
    for line in text.replace("\r", "").split("\n"):
        if line.startswith(HOST_LINES):
            out.append(line)        # benchfilt.py's own whole lines never end (or join) a guest record
            continue
        m = KTS.search(line)
        if m:
            cur += line[:m.start()]
        else:
            out.append(cur + line)
            cur = ""
    return "\n".join(out) + "\n"


def parse_guest(text):
    """Returns dict: samples (list of dicts), clk (name->ns), switches [(phase, idx, app, ns, flag)], result, p5, stop, ..."""
    g = {"samples": [], "clk": {}, "switches": [], "result": {}, "p5": None, "stop": None, "fills": [],
         "swap_bytes": None, "datafail": [], "kills": 0, "applost": [], "setup_fail": [], "setup_done": None, "statfs": None, "fs_base": None,
         "config": {}, "tags": set(), "verify": [], "spill_werr": None}
    for line in deinterleave(text).splitlines():
        i = line.find("PUBBENCH-")
        if i < 0:
            if "SETUP-FAIL" in line:
                g["setup_fail"].append(line.strip())
            continue
        line = line[i:]
        w = line.split()
        tag = w[0]
        g["tags"].add(tag)
        if tag == "PUBBENCH-SAMPLE":
            g["samples"].append(parse_line_kv(line))
        elif tag == "PUBBENCH-CLK" and len(w) >= 3 and w[2].isdigit():
            g["clk"][w[1]] = int(w[2])
        elif tag == "PUBBENCH-SWITCH" and len(w) >= 5:
            g["switches"].append((int(w[1]), int(w[2]), int(w[3]), int(w[4]), w[5] if len(w) > 5 else ""))
        elif tag == "PUBBENCH-RESULT":
            g["result"] = parse_line_kv(line)
        elif tag == "PUBBENCH-P5" and len(w) >= 7:
            g["p5"] = {"bytes": int(w[2]), "pages": int(w[4]), "ns": int(w[6])}
        elif tag == "PUBBENCH-VERIFY" and len(w) >= 7 and w[3].isdigit() and w[6].isdigit():
            # <i> <app> <ns> <rc> pages <n>: what a phase 5 cut at the cap read back before the cut (amendment 2, PA-5)
            g["verify"].append({"ns": int(w[3]), "rc": w[4], "pages": int(w[6])})
        elif tag == "PUBBENCH-STOP" and len(w) >= 7 and w[2].isdigit() and w[6].isdigit():
            # a STOP line that does not parse (a kernel continuation line without [ts] inside it) leaves g["stop"] None: stop_record
            # then takes the RESULT line (amendment 2, PA-4); nothing here raises on garbled words
            g["stop"] = {"phase": int(w[2]), "reason": w[4], "held_before_bytes": int(w[6])}
        elif tag == "PUBBENCH-SPILL-WERR":
            # debugfs cpte/spill `write_err N` at the end of the run (pubgen drive, before PUBBENCH-RESULT); a line whose word
            # is not an integer is no reading (None stays: RESPLIT8-EQUIV says UNKNOWN)
            if len(w) >= 2 and w[1].isdigit():
                g["spill_werr"] = int(w[1])
        elif tag == "PUBBENCH-DATA-FAIL":
            g["datafail"].append(line)
        elif tag == "PUBBENCH-KILLED":
            g["kills"] += 1
        elif tag == "PUBBENCH-APP-LOST":
            g["applost"].append(line)
        elif tag == "PUBBENCH-SWAP-BYTES":
            g["swap_bytes"] = int(w[1])
        elif tag == "PUBBENCH-STATFS":
            g["statfs"] = parse_line_kv(line)
        elif tag == "PUBBENCH-FS-BASE":
            g["fs_base"] = parse_line_kv(line)      # the disk before any swapfile or chunk (phase 0)
        elif tag == "PUBBENCH-SETUP-DONE":
            g["setup_done"] = parse_line_kv(line)
        elif tag == "PUBBENCH-CONFIG":
            g["config"] = parse_line_kv(line)      # what a run that timed out in phase 5 still knows of itself
        if "SETUP-FAIL" in line:
            g["setup_fail"].append(line.strip())
    return g


def stop_record(g):
    """Amendment 2 (PA-4): the run's stop as (phase, reason, held_before_bytes or None), or None when the log has neither source.
    PUBBENCH-STOP (after deinterleave) when it parses to (int phase, reason, int bytes); else the RESULT line: phase = stop_phase,
    reason = stop, held_before = m4_bytes when >= 0 (oom, cap; a stall's RESULT has -1), else None."""
    s = g["stop"]
    if s:
        return s["phase"], s["reason"], s["held_before_bytes"]
    r = g["result"]
    if "stop" in r and isinstance(r.get("stop_phase"), int):
        m4 = r.get("m4_bytes", -1)
        return r["stop_phase"], str(r["stop"]), m4 if isinstance(m4, int) and m4 >= 0 else None
    return None


KERNEL_CAUSE = re.compile(r"Oops|kernel BUG|Kernel panic|hung task|blocked for more than|soft lockup|hard LOCKUP|"
                          r"watchdog: BUG|Out of memory|oom-kill|Killed process|WARNING: CPU|KASAN")


def classify(text, g, arm):
    """The never-discard classes (DESIGN section 6): results, not D6."""
    r = []
    if g["datafail"] or "PUBBENCH-DATA-FAIL" in text or "DATA-FAIL" in text.replace("no DATA-FAIL", ""):
        r.append("DATA-FAIL")
    if g["result"].get("apps_lost", 0) or g["applost"] or "PUBBENCH-APP-LOST" in text:
        r.append("APP-LOST")      # an app lost to something other than the OOM killer is data loss
    if g["result"].get("oom_kills", 0) or re.search(r"Out of memory|oom-kill|Killed process", text):
        r.append("oom")
    sr = stop_record(g)
    if sr and sr[1] == "stall":
        r.append("stall")
    for pat, name in ((r"Kernel panic", "panic"), (r"Oops|kernel BUG", "oops"), (r"hung task|blocked for more than", "hung task"),
                      (r"soft lockup|hard LOCKUP", "lockup")):
        if re.search(pat, text):
            r.append(name)
    # SETUP-FAIL of arm 4's own preconditions caused by the kernel is a result
    if arm == 4 and re.search(r"SETUP-FAIL: pubbench arm 4", text):
        r.append("kernel-setup-fail(arm4)")
    return r


# ---- the discard rules D1-D7 ----


D1_TAG = "D1 fired: "


def hostcpu_intervals(text):
    """the CPU the host spent outside QEMU in each interval between two PUBBENCH-HOSTCPU lines that both
    know QEMU's pid, in cores (CPU seconds per second).  busy = user+nice+system+irq+softirq+steal, minus QEMU's own
    utime+stime; QEMU runs at nice 19, so its time is in the nice column and a load1 or a plain busy count would charge
    the benchmark to the host."""
    pts = []
    for line in deinterleave(text).splitlines():
        i = line.find("PUBBENCH-HOSTCPU ")
        if i < 0:
            continue
        kv = dict(re.findall(r"(\w+)=(\S+)", line[i:]))      # parse_line_kv would cut cpu=1,2,... at the first comma
        try:
            c = [int(x) for x in kv["cpu"].split(",")]
            pts.append((int(kv["t_ns"]), c, int(kv["qemu"]) if kv.get("qemu", "none").isdigit() else None, int(kv["hz"])))
        except (KeyError, ValueError):
            continue
    out = []
    for a, b in zip(pts, pts[1:]):
        if a[2] is None or b[2] is None or len(a[1]) < 8 or len(b[1]) < 8 or b[0] <= a[0] or a[3] != b[3] or b[2] < a[2]:
            continue
        busy = lambda c: c[0] + c[1] + c[2] + c[5] + c[6] + c[7]
        dt = (b[0] - a[0]) / 1e9
        out.append({"others": max(0.0, ((busy(b[1]) - busy(a[1])) - (b[2] - a[2])) / (dt * a[3])),
                    "qemu_ticks": b[2] - a[2], "dt": dt})
    return out


def d1_rule(ivs):
    """(fired value or None, D6 reason or None, the values as text).  D1 fires iff the median of the intervals' others exceeds
    10 cores, or the mean over any 6 consecutive intervals exceeds 14; no interval at all is a D6 (source missing)."""
    if not ivs:
        return None, "D1 source missing: no PUBBENCH-HOSTCPU interval with QEMU's pid", "no interval"
    v = [x["others"] for x in ivs]
    med = statistics.median(v)
    win = max((sum(v[i:i + 6]) / 6.0 for i in range(0, len(v) - 5)), default=None)
    bad = []
    if round(med, 6) > 10:
        bad.append("median others %.2f cores > 10" % med)
    if win is not None and round(win, 6) > 14:
        bad.append("6-interval mean %.2f cores > 14" % win)
    info = "median %.2f max6 %s over %d intervals" % (med, "%.2f" % win if win is not None else "n/a", len(v))
    return (info + ": " + "; ".join(bad) if bad else None), None, info


# ---- D7: the remote bench host's own disk ----
# A stall that the host's disk causes (other IO on the remote bench host; the guest and QEMU are idle) is a host event, not the kernel's.
# D7 fires iff the host spent more than D7_IO cores in iowait while QEMU used less than D7_Q cores for D7_K or more consecutive
# 10 s intervals.  hostcpu_intervals and d1_rule above are untouched: D1's values do not move.
D7_IO = 2.5
D7_Q = 0.1
D7_K = 3


def hostcpu_points(text):
    """Every PUBBENCH-HOSTCPU line of the remote log in order; a line that does not parse is None, so no interval spans it."""
    pts = []
    for line in deinterleave(text).splitlines():
        i = line.find("PUBBENCH-HOSTCPU ")
        if i < 0:
            continue
        kv = dict(re.findall(r"(\w+)=(\S+)", line[i:]))
        try:
            c = [int(x) for x in kv["cpu"].split(",")]
            dsk = None
            name, _, vals = kv.get("dsk", "none").partition(":")
            if vals:
                dsk = (name, [int(x) for x in vals.split(",")])
            pts.append({"t": int(kv["t_ns"]), "c": c, "q": int(kv["qemu"]) if kv.get("qemu", "none").isdigit() else None,
                        "hz": int(kv["hz"]), "dsk": dsk})
        except (KeyError, ValueError):
            pts.append(None)
    return pts


def d7_intervals(pts):
    """One entry per adjacent pair of points: None when the pair cannot give an interval, else io (iowait cores, None when the
    counter went back), q (QEMU cores, None when unknown), dt, disk deltas (rd_sec, wr_sec, io_ticks; None without dsk=) and
    qual.  /proc/diskstats fields after the name: 1 reads, 3 sectors read, 7 sectors written, 9 in flight, 10 io_ticks."""
    out = []
    for a, b in zip(pts, pts[1:]):
        if a is None or b is None or len(a["c"]) < 8 or len(b["c"]) < 8 or b["t"] <= a["t"] or a["hz"] != b["hz"]:
            out.append(None)
            continue
        dt = (b["t"] - a["t"]) / 1e9
        io = (b["c"][4] - a["c"][4]) / (dt * a["hz"]) if b["c"][4] >= a["c"][4] else None
        q = (b["q"] - a["q"]) / (dt * a["hz"]) if a["q"] is not None and b["q"] is not None and b["q"] >= a["q"] else None
        dk = None
        if a["dsk"] and b["dsk"] and a["dsk"][0] == b["dsk"][0] and len(a["dsk"][1]) >= 10 and len(b["dsk"][1]) >= 10:
            d = tuple(b["dsk"][1][k] - a["dsk"][1][k] for k in (2, 6, 9))
            if min(d) >= 0:
                dk = d
        out.append({"io": io, "q": q, "dt": dt, "dsk": dk, "disk": a["dsk"][0] if a["dsk"] else None,
                    "qual": io is not None and q is not None and round(io, 6) > D7_IO and round(q, 6) < D7_Q})
    return out


def clk_b0(lines):
    """(guest_ns, host_ns) of the first 4-word `PUBBENCH-CLK B0 <guest> <host>` line of the .clk text (or a guest text that carries one)."""
    for line in lines:
        i = line.find("PUBBENCH-CLK ")
        w = line[i:].split() if i >= 0 else []
        if len(w) >= 4 and w[1] == "B0" and w[2].isdigit() and w[3].isdigit():
            return int(w[2]), int(w[3])
    return None


def stall_bracket(text):
    """(t of the last PUBBENCH-SAMPLE before the PUBBENCH-STOP line, t of the first one after it), guest ns, each None when absent."""
    before = after = None
    seen = False
    for line in deinterleave(text).splitlines():
        i = line.find("PUBBENCH-")
        w = line[i:].split() if i >= 0 else []
        if not w:
            continue
        if w[0] == "PUBBENCH-STOP":
            seen = True
        elif w[0] == "PUBBENCH-SAMPLE":
            m = re.search(r"\bt=(\d+)", line)
            if m and not seen:
                before = int(m.group(1))
            elif m and seen and after is None:
                after = int(m.group(1))
    return before, after


def d7_rule(rem_text, text="", clk_lines=()):
    """D7 of one run.  Returns a dict: fire, windows [(first interval, last interval, host start ns, host end ns)], max_run, max_io,
    stall (host | not-host | unmapped | none), text (the PUBBENCH-D7 line without its tag)."""
    pts = hostcpu_points(rem_text)
    ivs = d7_intervals(pts)
    b0 = clk_b0(list(clk_lines)) or clk_b0(deinterleave(text).splitlines())
    first = next((p for p in pts if p), None)
    origin = b0[1] if b0 else (first["t"] if first else 0)
    wins, max_run, run0 = [], 0, None
    for i, v in enumerate(list(ivs) + [None]):
        if v is not None and v["qual"]:
            run0 = i if run0 is None else run0
            continue
        if run0 is not None:
            n = i - run0
            max_run = max(max_run, n)
            if n >= D7_K:
                wins.append((run0, i - 1, pts[run0]["t"], pts[i]["t"]))
            run0 = None
    max_io = max((v["io"] for v in ivs if v is not None and v["io"] is not None), default=0.0)
    sec = lambda t: (t - origin) / 1e9
    fire_s = "%.2f" % sec(pts[wins[0][0] + D7_K]["t"]) if wins else "none"
    stall = "none"
    sr = stop_record(parse_guest(text))
    if sr and sr[1] == "stall":
        lo, hi = stall_bracket(text)
        if b0 is None or lo is None or hi is None:
            stall = "unmapped"
        else:
            h = lambda t: b0[1] + (t - b0[0])
            stall = "host" if any(h(lo) <= w[3] and h(hi) >= w[2] for w in wins) else "not-host"
    dsk = []
    for w in wins:
        part = ivs[w[0]:w[1] + 1]
        if all(v["dsk"] for v in part):
            dt = sum(v["dt"] for v in part)
            rd, wr, tk = (sum(v["dsk"][k] for v in part) for k in range(3))
            dsk.append("%s:rd_sec+%d,wr_sec+%d,util%.1f%%" % (part[0]["disk"], rd, wr, tk / (dt * 1000.0) * 100.0))
        else:
            dsk.append("n/a")
    wtxt = ",".join("%.2f-%.2f/%d" % (sec(w[2]), sec(w[3]), w[1] - w[0] + 1) for w in wins) or "none"
    txt = "windows=%d max_run=%d max_iowait=%.2f first_fire_s=%s W=%s stall=%s dsk=%s" % (
        len(wins), max_run, max_io, fire_s, wtxt, stall, ";".join(dsk) if any(x != "n/a" for x in dsk) else "n/a")
    return {"fire": bool(wins), "windows": wins, "max_run": max_run, "max_io": max_io, "stall": stall, "text": txt,
            "first_fire_s": fire_s}


RC124 = re.compile(r"PUBBENCH-QEMU-RC 124\b")
NEVER_PRINTED = "the guest never printed PUBBENCH-RESULT"


def timeout_p5(g, rem_text, infra):
    """the run hit TIMEOUT (the remote log has PUBBENCH-QEMU-RC 124, or the driver recorded a `timeout:` reason),
    the guest got past phase 4 (PUBBENCH-CLK p4.end) and printed neither PUBBENCH-P5 nor PUBBENCH-RESULT: phase 5 (verify)
    did not finish.  The guest log holds the timeout's cause then (phase 5 is the slowest phase of the slowest arm), so a
    result is kept; a timeout before p4.end with no guest-side cause stays D6."""
    hit = bool(RC124.search(rem_text)) or any(x.startswith("timeout:") for x in infra)
    return hit and "p4.end" in g["clk"] and "PUBBENCH-P5" not in g["tags"] and "PUBBENCH-RESULT" not in g["tags"]


def discard_rules(samples, guest, arm, k1, k2, infra, text="", k0=None, rem_text="", d7=None):
    """Returns the list of (rule, values) that fired.  samples: the remote bench host probe samples of the run (dicts with load1,
    memavail_kb, pswpout, ...); guest: parse_guest result; infra: list of D6 reasons found by the driver.
    A run with a never-discard class still gets D1-D5 judged; only D6's 'timeout without a guest-side cause'
    is waived by such a class (DESIGN section 6)."""
    fired = []
    for x in infra:                  # D1' (d1_rule) hands its verdict over as a tagged reason; load1 is information only
        if x.startswith(D1_TAG):
            fired.append(("D1", x[len(D1_TAG):]))
    infra = [x for x in infra if not x.startswith(D1_TAG)]
    mem = [s["memavail_kb"] for s in samples]
    if mem and min(mem) < 6 * 1048576:
        fired.append(("D2", "min MemAvailable %.2f GB" % (min(mem) / 1048576.0)))
    if len(samples) >= 2:
        d = samples[-1]["pswpout"] - samples[0]["pswpout"]
        if d > 16384:
            fired.append(("D3", "BENCHHOST pswpout grew by %d pages" % d))
    bad = clock_verdict(k1, k2, k0)
    if bad:
        fired.append(("D4", " ".join(bad)))
    tp5 = timeout_p5(guest, rem_text, infra)
    steal = steal_fraction(guest, tp5)
    if steal is not None and steal > 0.10:
        fired.append(("D5", "guest steal %.1f%% of CPU over phases 1-5" % (100 * steal)))
    classes = classify(text, guest, arm)
    if d7 and d7["stall"] == "host" and "stall" in classes:
        classes.insert(classes.index("stall") + 1, "host-stall")       # the stall's bracket overlaps a D7 window
    if tp5:
        classes.append("timeout-p5")       # not in NEVER_DISCARD: D1-D5 still judge it
        infra = [x for x in infra if x != NEVER_PRINTED]
    infra = list(infra)
    if classes:   # a kernel-caused cause in the log makes the timeout a result
        infra = [x for x in infra if not x.startswith("timeout")]
    if infra:
        fired.append(("D6", "; ".join(infra)))
    if d7 and d7["fire"]:
        fired.append(("D7", "host iowait > %g cores with QEMU < %g cores for %d+ consecutive intervals; first window fired at %s s" % (
            D7_IO, D7_Q, D7_K, d7["first_fire_s"])))
    return fired, classes


NEVER_DISCARD = ("DATA-FAIL", "APP-LOST", "oops", "panic", "hung task", "lockup", "kernel-setup-fail(arm4)")


def run_status(fired, classes):
    """a run with a never-discard class is a RESULT whatever D1-D7 say (the rule values stay listed);
    oom and stall stops under D1-D5 stay discardable.  else DISCARDED-HOST-IO when D7 fired."""
    if any(c in NEVER_DISCARD for c in classes):
        return "RESULT"
    if any(x[0] == "D7" for x in fired):
        return "DISCARDED-HOST-IO"      # the remote bench host's own disk stalled the run; every rule that fired is still listed
    return "DISCARDED" if fired else "MEASURED"


# ---- the host-side validity of a bench host run (V1-V6; V6 is rule S6) and the local-mode status ----
# The run log of a BENCH run (harness/run.sh with PUBBENCH_DISK, pubbench/benchfilt.py) holds PUBBENCH-HOSTV samples, the guest's
# PUBBENCH-lines and the PUBBENCH-HOLD record.  validity(text) judges them; run.sh appends its PUBBENCH-VALID line to the
# log and `pubbench.py validity LOG` computes the same offline.  Exact integer arithmetic (Fraction): a limit is valid when equal.
#   V1: W = sum dwait / sum d(wait + run) over the vCPU threads, over p1.start .. p5.end: <= 2 %, and <= 10 % in every sample.
#   V2: F = d(SSD sectors read + written) x 512 - d(QEMU read_bytes + write_bytes); mean over the interval <= 2 MiB/s and every
#       sample <= 20 MiB/s.
#   V3: the post gate's 8 KiB p99 <= 500 us (one well-formed line whose verdict agrees with its p99; else FAIL; none: invalid).
#   V4: the hold's end record counts 0 of our starts (none: invalid).
#   V5: MemAvailable >= 32 GB (MEM_FREE_MIN_KB of the bench host's host file, 33554432 kB) in every sample from QEMU's start to its end.
#   V6 (amendment 5): the bench node's foreign process time in every 30 s pair of that interval <= 5 %: 100 x (d node
#       user+nice+system ticks - d QEMU utime+stime ticks) / d node ticks, node = the HOLD record's node (/proc/stat, guest time inside
#       user, as QEMU's utime holds it).  The HOSTV node record's busy = total - idle - iowait also holds steal and irq+softirq, so with
#       its fifth field (irq+softirq) the numerator is busy - steal - irq+softirq - QEMU's ticks; irq+softirq is recorded only
#       (PUBBENCH-VALID-INFO node_intr_pct=<mean>/<max>).  A log with an old four-field node record in any sample: the old V6, busy - QEMU's
#       ticks, and node_intr_pct=none.  A pair without node or QEMU counters: invalid.  Printed as V6=<mean>/<max> %.
#       a pair longer than 45 s (a missed 30 s sample) makes the run invalid V6:gap: a 12 % burst in one third of a
#       90 s pair averages 4 % and would pass.  V1-V5 do not look at the spacing.
# A PUBBENCH-HOSTV line that does not parse makes the run invalid (rule HOSTV): no sample is read past.
VALID_V1_TOTAL = Fraction(2, 100)
VALID_V1_SAMPLE = Fraction(10, 100)
VALID_V2_MEAN = 2 * 1048576         # bytes/s
VALID_V2_SAMPLE = 20 * 1048576      # bytes/s
VALID_V3_P99_US = 500
VALID_V5_KB = 33554432
VALID_V6_PCT = 5            # the bench node's foreign process time (user+nice+system minus QEMU's own CPU, over the node's CPU time), per 30 s pair
VALID_V6_GAP_NS = 45 * 10**9        # the longest HOSTV pair V6 judges (the cadence is 30 s); longer: V6:gap
SLICE_MIN_NS = 100000       # the kernel clamps a fair task's sched_runtime to 0.1 ms .. 100 ms (benchfilt.py)
SLICE_MAX_NS = 100000000
HOSTV_RE = re.compile(r"PUBBENCH-HOSTV t_ns=(\d+) tag=(start|tick|probe|p1\.start|p5\.end|end|l1\.(?:idle|read)\.(?:start|end)) pid=(\d+|none) vcpu=(\S+) dsk=(\S+) "
                      r"qio=(\d+:\d+|none) qcpu=(\d+|none) hz=(\d+) memavail_kb=(\d+|none) nodes=(\S+)")
DISKGATE_RE = re.compile(r"PUBBENCH-DISKGATE (pre|post) bs=(8192|65536) n=(\d+) p50_us=(\d+(?:\.\d+)?) p99_us=(\d+(?:\.\d+)?) "
                         r"p999_us=(\d+(?:\.\d+)?) (PASS|FAIL|INFO)")
HOLD_END_RE = re.compile(r"PUBBENCH-HOLD end t=(\d+) starts=(\d+)")
HOLD_START_NODE_RE = re.compile(r"PUBBENCH-HOLD start t=\d+ .*\bnode=(\d+)")


def parse_hostv(line):
    """One PUBBENCH-HOSTV line (from its tag on) -> dict, or None when it does not parse."""
    m = HOSTV_RE.fullmatch(line)
    if not m:
        return None
    try:
        vc = vs = None
        if m.group(4) != "none":
            vc, vs = {}, {}
            for x in m.group(4).split(","):
                f = [int(y) for y in x.split(":")]
                if len(f) not in (3, 4):        # tid:run:wait (old) or tid:run:wait:slices (new)
                    return None
                vc[f[0]] = (f[1], f[2])
                if len(f) == 4:
                    vs[f[0]] = f[3]
        dk = None
        if m.group(5) != "none":
            name, _, f = m.group(5).partition(":")
            dk = [int(y) for y in f.split(",")]
            if len(dk) < 11:
                return None
        qio = tuple(int(y) for y in m.group(6).split(":")) if m.group(6) != "none" else None
        nodes = {}
        if m.group(10) != "none":
            for x in m.group(10).split(";"):
                f = [int(y) for y in x.split(":")]
                if len(f) not in (4, 5):        # node:busy:steal:total (old) or node:busy:steal:total:irq+softirq (new)
                    return None
                nodes[f[0]] = tuple(f[1:]) if len(f) == 5 else tuple(f[1:]) + (None,)
    except ValueError:
        return None
    return {"t": int(m.group(1)), "tag": m.group(2), "pid": m.group(3), "vcpu": vc, "vslices": vs, "dsk": dk, "qio": qio,
            "qcpu": int(m.group(7)) if m.group(7) != "none" else None, "hz": int(m.group(8)),
            "mem": int(m.group(9)) if m.group(9) != "none" else None, "nodes": nodes}


def _pct(fr):
    return "%.3f" % (100 * float(fr)) if fr is not None else "none"


def _mibs(fr):
    return "%.3f" % (float(fr) / 1048576) if fr is not None else "none"


def validity(text):
    """V1-V6 of a BENCH run log -> dict: valid (bool), rules (the invalid ones, in order), line (PUBBENCH-VALID ...), info
    (PUBBENCH-VALID-INFO ..., recorded only) and the values.  V6: in every 30 s pair of the interval the bench node's foreign
    process time, 100 x (d node user+nice+system ticks - d QEMU utime+stime ticks) / d node ticks (busy - steal - irq+softirq
    when the node record has its fifth field; the old busy - QEMU's ticks without it), is at most 5 %; a pair that cannot be computed
    (no HOLD node, node or QEMU CPU missing, no ticks) makes the run invalid, like V5."""
    samples, bad_hostv, gates, ends, node = [], 0, [], [], None
    for raw in text.splitlines():
        line = raw.rstrip("\r\n ")
        i = line.find("PUBBENCH-HOSTV ")
        if i >= 0:
            s = parse_hostv(line[i:])
            if s is None:
                bad_hostv += 1
            else:
                samples.append(s)
            continue
        i = line.find("PUBBENCH-DISKGATE post bs=8192")
        if i >= 0:
            gates.append(line[i:])
            continue
        i = line.find("PUBBENCH-HOLD ")
        if i >= 0:
            m = HOLD_END_RE.fullmatch(line[i:])
            if m:
                ends.append(int(m.group(2)))
            m = HOLD_START_NODE_RE.match(line[i:])
            if m:
                node = int(m.group(1))
    rules = []
    if bad_hostv:
        rules.append("HOSTV")
    # the interval: the first p1.start sample to the first p5.end sample after it
    a = next((k for k, s in enumerate(samples) if s["tag"] == "p1.start"), None)
    b = next((k for k, s in enumerate(samples) if a is not None and k > a and s["tag"] == "p5.end"), None)
    w_tot = w_max = f_mean = f_max = None
    v1_ok = v2_ok = v6_ok = False
    v6_gap = False
    nf_sum = nf_tot = 0
    nf_max = None
    pairs = list(zip(samples[a:b], samples[a + 1:b + 1])) if a is not None and b is not None else []
    # the new V6 needs irq+softirq in the bench node's record of every sample; one old-format sample: the old V6 for the whole log
    v6_intr = node is not None and any(s["nodes"] for s in samples) and all(
        node in s["nodes"] and s["nodes"][node][3] is not None for s in samples if s["nodes"])
    info = {"await": [], "util": [], "inflight": [], "qcores": [], "nbusy": [], "nforeign": [], "steal": [], "nintr": []}
    if pairs:
        v1_ok = v2_ok = v6_ok = True
        sw = sr = sf = sdt = 0
        for x, y in pairs:
            dt = y["t"] - x["t"]
            # V6 first: its data is the node counters and QEMU's CPU, independent of the V1/V2 data below
            if dt > VALID_V6_GAP_NS:
                v6_gap = True           # a long pair averages a burst away
            fdb = fdtot = None
            if node is not None and node in x["nodes"] and node in y["nodes"] and x["qcpu"] is not None and y["qcpu"] is not None:
                fdb = (y["nodes"][node][0] - x["nodes"][node][0]) - (y["qcpu"] - x["qcpu"])
                if v6_intr:         # busy holds steal and irq+softirq; V6 counts user+nice+system beyond QEMU's own
                    fdb -= (y["nodes"][node][1] - x["nodes"][node][1]) + (y["nodes"][node][3] - x["nodes"][node][3])
                fdtot = y["nodes"][node][2] - x["nodes"][node][2]
            if fdtot is None or fdtot <= 0:
                v6_ok = False
            else:
                fr6 = Fraction(100 * fdb, fdtot)
                nf_max = fr6 if nf_max is None else max(nf_max, fr6)
                nf_sum, nf_tot = nf_sum + fdb, nf_tot + fdtot
                if fr6 > VALID_V6_PCT:
                    v6_ok = False
            if dt <= 0 or x["vcpu"] is None or y["vcpu"] is None or x["dsk"] is None or y["dsk"] is None \
                    or x["qio"] is None or y["qio"] is None:
                v1_ok = v2_ok = False
                continue
            tids = sorted(set(x["vcpu"]) & set(y["vcpu"]))
            if not tids:
                v1_ok = False
            dr = sum(y["vcpu"][t][0] - x["vcpu"][t][0] for t in tids)
            dw = sum(y["vcpu"][t][1] - x["vcpu"][t][1] for t in tids)
            w = Fraction(dw, dw + dr) if dw + dr > 0 else Fraction(0)
            w_max = w if w_max is None else max(w_max, w)
            if w > VALID_V1_SAMPLE:
                v1_ok = False
            sw, sr = sw + dw, sr + dr
            f = (y["dsk"][2] + y["dsk"][6] - x["dsk"][2] - x["dsk"][6]) * 512 - (sum(y["qio"]) - sum(x["qio"]))
            fr = Fraction(f * 10**9, dt)          # bytes/s
            f_max = fr if f_max is None else max(f_max, fr)
            if fr > VALID_V2_SAMPLE:
                v2_ok = False
            sf, sdt = sf + f, sdt + dt
            dios = y["dsk"][0] + y["dsk"][4] - x["dsk"][0] - x["dsk"][4]
            info["await"].append((y["dsk"][3] + y["dsk"][7] - x["dsk"][3] - x["dsk"][7]) / dios if dios > 0 else 0.0)
            info["util"].append(100.0 * (y["dsk"][9] - x["dsk"][9]) / (dt / 1e6))
            info["inflight"].append(y["dsk"][8])
            hz = y["hz"] or 100
            if x["qcpu"] is not None and y["qcpu"] is not None:
                info["qcores"].append((y["qcpu"] - x["qcpu"]) / hz / (dt / 1e9))
            if node is not None and node in x["nodes"] and node in y["nodes"]:
                db = y["nodes"][node][0] - x["nodes"][node][0]
                dtot = y["nodes"][node][2] - x["nodes"][node][2]
                if dtot > 0:
                    info["nbusy"].append(100.0 * db / dtot)
                    if fdb is not None:
                        info["nforeign"].append(100.0 * fdb / dtot)        # the same terms as V6 (fdb is the V6 numerator)
                    if v6_intr:
                        info["nintr"].append(100.0 * (y["nodes"][node][3] - x["nodes"][node][3]) / dtot)
            st = sum(y["nodes"][n][1] - x["nodes"][n][1] for n in y["nodes"] if n in x["nodes"])
            tt = sum(y["nodes"][n][2] - x["nodes"][n][2] for n in y["nodes"] if n in x["nodes"])
            if tt > 0:
                info["steal"].append(100.0 * st / tt)
        if sdt > 0:
            w_tot = Fraction(sw, sw + sr) if sw + sr > 0 else Fraction(0)
            f_mean = Fraction(sf * 10**9, sdt)
            if w_tot > VALID_V1_TOTAL:
                v1_ok = False
            if f_mean > VALID_V2_MEAN:
                v2_ok = False
        else:
            v1_ok = v2_ok = False
    if not v1_ok:
        rules.append("V1")
    if not v2_ok:
        rules.append("V2")
    v3, v3_ok = "none", False
    if len(gates) == 1:
        m = DISKGATE_RE.fullmatch(gates[0])
        if m:
            v3 = m.group(5)
            want = "PASS" if Fraction(m.group(5)) <= VALID_V3_P99_US else "FAIL"
            v3_ok = want == "PASS" and m.group(7) == "PASS"
        else:
            v3 = "garbled"
    elif len(gates) > 1:
        v3 = "%d-lines" % len(gates)
    if not v3_ok:
        rules.append("V3")
    v4 = ends[0] if len(ends) == 1 else None
    if v4 != 0:
        rules.append("V4")
    mems = [s["mem"] for s in samples]
    v5 = min(mems) if mems and None not in mems else None
    if v5 is None or v5 < VALID_V5_KB:
        rules.append("V5")
    if not v6_ok:
        rules.append("V6")
    if v6_gap:
        rules.append("V6:gap")
    nf_mean = Fraction(100 * nf_sum, nf_tot) if nf_tot > 0 else None
    ok = not rules
    line = "PUBBENCH-VALID V1=%s/%s V2=%s/%s V3=%s V4=%s V5=%s V6=%s/%s %s" % (
        _pct(w_tot), _pct(w_max), _mibs(f_mean), _mibs(f_max), v3, "none" if v4 is None else v4,
        "none" if v5 is None else v5, "none" if nf_mean is None else "%.3f" % float(nf_mean),
        "none" if nf_max is None else "%.3f" % float(nf_max), "valid" if ok else "invalid:" + ",".join(rules))

    def mm(v, fmt="%.2f"):
        return (fmt + "/" + fmt) % (sum(v) / len(v), max(v)) if v else "none"
    infol = ("PUBBENCH-VALID-INFO samples=%d interval=%s pairs=%d bad_hostv=%d ssd_await_ms=%s ssd_util_pct=%s ssd_inflight_max=%s "
             "qemu_cores=%s node=%s node_busy_pct=%s node_foreign_pct=%s node_intr_pct=%s steal_pct=%s (recorded only)") % (
        len(samples), "%s..%s" % (a, b) if pairs else "none", len(pairs), bad_hostv, mm(info["await"]), mm(info["util"]),
        max(info["inflight"]) if info["inflight"] else "none", mm(info["qcores"]), "none" if node is None else node,
        mm(info["nbusy"]), mm(info["nforeign"]), mm(info["nintr"]), mm(info["steal"], "%.3f"))
    return {"valid": ok, "rules": rules, "line": line, "info": infol, "V1": (w_tot, w_max), "V2": (f_mean, f_max), "V3": v3,
            "V4": v4, "V5": v5, "V6": (nf_mean, nf_max)}


def cmd_validity(args):
    try:
        text = open(args.log, errors="replace").read()
    except OSError as e:
        print("PUBBENCH-VALID unreadable %s: %s" % (args.log, e))
        return 2
    v = validity(text)
    print(v["line"])
    print(v["info"])
    for l in stalldisk(text):        # recorded only
        print(l)
    return 0 if v["valid"] else 1


# ---- the slice probe's judge ----
# A probe boot (`pubbench.py probe`) holds the PUBBENCH-HOSTV samples (every 30 s, and one at each block boundary: tag probe) and,
# written by benchfilt.py, per part (busy, bursts, io) four PUBBENCH-PROBE-BLOCK lines (t_ns = the boundary sample's clock; cond A =
# the default slice, B = PUBBENCH_SLICE_NS; the order A B B A) and a PUBBENCH-PROBE-PART-END line.  A block is [its t_ns, the next
# block's t_ns (the part's end for the last)].  A sample interval (two consecutive HOSTV samples) belongs to a block when both ends
# lie in it; one that straddles a boundary, or lies in a gap between parts, counts for no condition.
#   W of a set of intervals = sum dwait / sum d(wait + run) over the vCPU threads (V1's W); maxW = the worst interval;
#   wait_per_wakeup_us = sum dwait / sum dslices (schedstat's timeslices; "n/a" when the samples carry no slices).
# GO iff B's W <= 1 %, every B interval <= 5 %, and A's W >= 2 x B's.  A (part, cond) with fewer than 3 intervals is a SETUP-FAIL;
# so is a part without four blocks and an end.  A short probe (PUBBENCH-PROBE-CONF part_s < 600, `--probe-part-s`) needs 1 interval
# per block instead.
PROBE_PARTS = ("busy", "bursts", "io")
PROBE_B_W = Fraction(1, 100)
PROBE_B_MAXW = Fraction(5, 100)
PROBE_RATIO = 2
PROBE_MIN_N = 3
PROBE_BLOCK_RE = re.compile(r"PUBBENCH-PROBE-BLOCK t_ns=(\d+) part=(busy|bursts|io) cond=([AB])")
PROBE_END_RE = re.compile(r"PUBBENCH-PROBE-PART-END t_ns=(\d+) part=(busy|bursts|io)")
PROBE_CONF_RE = re.compile(r"PUBBENCH-PROBE-CONF part_s=(\d+) block_s=(\S+) slice_ns=(\d+)")


def _wfmt(fr):
    return "%.3f%%" % (100 * float(fr))


def probe_judge(text, part_s=None):
    """The judge of a probe log -> (lines, verdict "GO"|"NOGO"|"SETUP-FAIL").  part_s overrides the CONF line's."""
    samples, bad_hostv, blocks, ends, conf = [], 0, {}, {}, None
    for raw in text.splitlines():
        line = raw.rstrip("\r\n ")
        i = line.find("PUBBENCH-HOSTV ")
        if i >= 0:
            sm = parse_hostv(line[i:])
            if sm is None:
                bad_hostv += 1
            else:
                samples.append(sm)
            continue
        i = line.find("PUBBENCH-PROBE-")
        if i < 0:
            continue
        m = PROBE_BLOCK_RE.fullmatch(line[i:])
        if m:
            blocks.setdefault(m.group(2), []).append((int(m.group(1)), m.group(3)))
        m = PROBE_END_RE.fullmatch(line[i:])
        if m:
            ends[m.group(2)] = int(m.group(1))
        m = PROBE_CONF_RE.fullmatch(line[i:])
        if m and conf is None:
            conf = int(m.group(1))
    fail = []
    if bad_hostv:
        fail.append("%d PUBBENCH-HOSTV lines do not parse" % bad_hostv)
    ps = part_s if part_s is not None else (conf if conf is not None else 600)
    short = ps < 600
    # block table: (t0, t1, part, cond, idx)
    table, bad_parts = [], set()
    for part in PROBE_PARTS:
        bl = blocks.get(part, [])
        if len(bl) != 4 or [c for _, c in bl] != list("ABBA") or part not in ends:
            bad_parts.add(part)
            fail.append("part %s: %d blocks (%s) and %s (want 4 blocks A B B A and an end)" % (
                part, len(bl), "".join(c for _, c in bl) or "none", "an end" if part in ends else "no end"))
            continue
        for k, (t0, c) in enumerate(bl):
            t1 = bl[k + 1][0] if k < 3 else ends[part]
            table.append((t0, t1, part, c, k))
    samples.sort(key=lambda x: x["t"])
    acc = {}        # (part, cond) -> [dw, dr, dsl, n, maxW, sl_ok]; per block counts in cnt
    cnt = {}
    excl = []
    for x, y in zip(samples, samples[1:]):
        home = next((b for b in table if x["t"] >= b[0] and y["t"] <= b[1]), None)
        if home is None:
            for b in table:         # a boundary inside the interval, between two blocks of one part: straddles
                if x["t"] < b[1] < y["t"] and any(c[2] == b[2] and c[0] == b[1] for c in table):
                    excl.append("PUBBENCH-PROBE-EXCL part=%s t0_ns=%d t1_ns=%d why=straddles the boundary at %d" % (b[2], x["t"], y["t"], b[1]))
                    break
            continue
        if x["vcpu"] is None or y["vcpu"] is None:
            continue
        tids = sorted(set(x["vcpu"]) & set(y["vcpu"]))
        dr = sum(y["vcpu"][t][0] - x["vcpu"][t][0] for t in tids)
        dw = sum(y["vcpu"][t][1] - x["vcpu"][t][1] for t in tids)
        have = bool(tids) and all(t in x["vslices"] and t in y["vslices"] for t in tids)
        dsl = sum(y["vslices"][t] - x["vslices"][t] for t in tids) if have else None
        a = acc.setdefault((home[2], home[3]), [0, 0, 0, 0, None, True])
        w = Fraction(dw, dw + dr) if dw + dr > 0 else Fraction(0)
        a[0], a[1], a[3] = a[0] + dw, a[1] + dr, a[3] + 1
        a[4] = w if a[4] is None else max(a[4], w)
        if dsl is None:
            a[5] = False
        else:
            a[2] += dsl
        cnt[(home[2], home[4])] = cnt.get((home[2], home[4]), 0) + 1
    out, tot = [], {"A": [0, 0, 0, 0, None, True], "B": [0, 0, 0, 0, None, True]}
    for part in PROBE_PARTS:
        for cond in "AB":
            a = acc.get((part, cond), [0, 0, 0, 0, None, True])
            if part in bad_parts:
                pass
            elif short:
                need = [k for k in range(4) if "ABBA"[k] == cond and cnt.get((part, k), 0) < 1]
                if need:
                    fail.append("part %s cond %s: block(s) %s have no sample interval inside" % (part, cond, ",".join(map(str, need))))
            elif a[3] < PROBE_MIN_N:
                fail.append("part %s cond %s: %d sample intervals (want >= %d)" % (part, cond, a[3], PROBE_MIN_N))
            t = tot[cond]
            t[0], t[1], t[2], t[3] = t[0] + a[0], t[1] + a[1], t[2] + a[2], t[3] + a[3]
            t[4] = a[4] if t[4] is None else (t[4] if a[4] is None else max(t[4], a[4]))
            t[5] = t[5] and a[5]
            w = Fraction(a[0], a[0] + a[1]) if a[0] + a[1] > 0 else Fraction(0)
            wpw = "%.1f" % (a[0] / a[2] / 1000) if a[5] and a[2] > 0 and a[3] else "n/a"
            out.append("PUBBENCH-PROBE part=%s cond=%s W=%s maxW=%s wait_per_wakeup_us=%s samples=%d" % (
                part, cond, _wfmt(w), _wfmt(a[4] or 0), wpw, a[3]))
    out.extend(excl)
    wt = {c: (Fraction(t[0], t[0] + t[1]) if t[0] + t[1] > 0 else Fraction(0)) for c, t in tot.items()}
    for c in "AB":
        out.append("PUBBENCH-PROBE-TOTAL %s W=%s maxW=%s" % (c, _wfmt(wt[c]), _wfmt(tot[c][4] or 0)))
    if fail:
        return out + ["PUBBENCH-PROBE-VERDICT SETUP-FAIL " + "; ".join(fail)], "SETUP-FAIL"
    bad, good = [], []
    bw, bm, aw = _wfmt(wt["B"]), _wfmt(tot["B"][4] or 0), _wfmt(wt["A"])
    for ok, yes, no in ((wt["B"] <= PROBE_B_W, "B W %s <= 1%%" % bw, "B W %s > 1%%" % bw),
                        ((tot["B"][4] or 0) <= PROBE_B_MAXW, "B maxW %s <= 5%%" % bm, "B maxW %s > 5%%" % bm),
                        (wt["A"] >= PROBE_RATIO * wt["B"], "A W %s >= 2 x B W %s" % (aw, bw), "A W %s < 2 x B W %s" % (aw, bw))):
        (good if ok else bad).append(yes if ok else no)
    if bad:
        return out + ["PUBBENCH-PROBE-VERDICT NOGO " + "; ".join(bad)], "NOGO"
    return out + ["PUBBENCH-PROBE-VERDICT GO " + "; ".join(good)], "GO"


def cmd_probe_judge(args):
    try:
        text = open(args.log, errors="replace").read()
    except OSError as e:
        print("PUBBENCH-PROBE-VERDICT SETUP-FAIL unreadable %s: %s" % (args.log, e))
        return 2
    lines, v = probe_judge(text, args.probe_part_s)
    for l in lines:
        print(l)
    return {"GO": 0, "NOGO": 1}.get(v, 2)


# per stall: the host SSD over the 60 s from a stall's start.  benchfilt.py writes PUBBENCH-every 5 s and
# PUBBENCH-HOSTSTALL when the guest's "PUBBENCH-STOP phase N reason stall" line comes; the guest prints that line when one app
# step has waited longer than stall_s (its config line's stall_s=, default 60), so the stall started stall_s before the stamp.
# Window [start, start + 60 s]: from the last sample at or before the start to the first at or after the end (the nearest
# inside when the log has none outside).  busy = d(io_ticks ms) / dt; await_ms = d(ms reading + ms writing) / d(reads + writes)
# ("none" with no I/O); ios = d(reads + writes); t = the start in s after QEMU's start (the HOSTV start sample); window_s = the
# samples' own span.  Recorded only: it judges nothing.
STALLDISK_WINDOW_NS = 60 * 10**9
DSK5_RE = re.compile(r"PUBBENCH-DSK5 t_ns=(\d+) dsk=\S+?:([\d,]+)")
HOSTSTALL_RE = re.compile(r"PUBBENCH-HOSTSTALL t_ns=(\d+) phase=(\d+)")


def stalldisk(text):
    """The PUBBENCH-STALLDISK lines of a BENCH run log, one per stall the guest reported (none when it reported none)."""
    dsk, stamps, t0, stall_s, stops = [], [], None, 60, 0
    for raw in text.splitlines():
        m = DSK5_RE.search(raw)
        if m:
            f = [int(x) for x in m.group(2).split(",")]
            if len(f) >= 11:
                dsk.append((int(m.group(1)), f))
            continue
        m = HOSTSTALL_RE.search(raw)
        if m:
            stamps.append(int(m.group(1)))
            continue
        if t0 is None and "PUBBENCH-HOSTV " in raw and " tag=start " in raw:
            m = re.search(r"t_ns=(\d+)", raw)
            t0 = int(m.group(1)) if m else None
        m = re.search(r"\bstall_s=(\d+)", raw)
        if m and "PUBBENCH-CONFIG " in raw:
            stall_s = int(m.group(1))
    for line in deinterleave(text).splitlines():
        w = line.split()
        if len(w) >= 5 and w[0] == "PUBBENCH-STOP" and w[4] == "stall":
            stops += 1
    out = []
    if t0 is None and dsk:
        t0 = dsk[0][0]
    for ts in stamps:
        start = ts - stall_s * 10**9
        end = start + STALLDISK_WINDOW_NS
        rel = "%.1f" % ((start - t0) / 1e9) if t0 is not None else "none"
        a = next((x for x in reversed(dsk) if x[0] <= start), None) or next((x for x in dsk if x[0] >= start), None)
        b = next((x for x in dsk if x[0] >= end), None) or next((x for x in reversed(dsk) if x[0] <= end), None)
        if a is None or b is None or b[0] <= a[0]:
            out.append("PUBBENCH-STALLDISK t=%s unmapped (%d PUBBENCH-DSK5 samples)" % (rel, len(dsk)))
            continue
        d = [y - x for x, y in zip(a[1], b[1])]
        dt_ms = (b[0] - a[0]) / 1e6
        ios = d[0] + d[4]
        out.append("PUBBENCH-STALLDISK t=%s busy=%.1f await_ms=%s ios=%d window_s=%.1f" % (
            rel, 100.0 * d[9] / dt_ms, "%.2f" % ((d[3] + d[7]) / ios) if ios > 0 else "none", ios, dt_ms / 1e3))
    if stops > len(stamps):
        out.append("PUBBENCH-STALLDISK unmapped: %d stall line(s) from the guest, %d PUBBENCH-HOSTSTALL stamp(s)" % (stops, len(stamps)))
    return out


def cmd_stalldisk(args):
    try:
        text = open(args.log, errors="replace").read()
    except OSError as e:
        print("PUBBENCH-STALLDISK unreadable %s: %s" % (args.log, e))
        return 2
    lines = stalldisk(text)
    print("\n".join(lines) if lines else "PUBBENCH-STALLDISK none (the guest reported no stall)")
    return 0


# ---- step 5, live row L1: can F (V2) tell a host write from the guest's own I/O? ----
L1_GIB = 1 << 30
L1_DD_RE = re.compile(r"L1-DD t0_ns=(\d+) t1_ns=(\d+) bytes=(\d+) rc=(\d+)")


def l1_judge(text, ddtext):
    """The L1 boot's log (HOSTV samples l1.idle.start/.end, l1.read.start/.end) and the host dd's record -> (verdict, lines).
    idle window: F = d(SSD sectors) x 512 - d(QEMU bytes) must count >= 0.9 GiB of this round's 1 GiB host write (the dd ran
    inside the window).  read window (the guest reads 1 GiB from vda, no host write of ours): F <= 5 % of QEMU's bytes."""
    marks = {}
    for raw in text.splitlines():
        i = raw.find("PUBBENCH-HOSTV ")
        if i >= 0:
            s = parse_hostv(raw[i:].rstrip("\r\n "))
            if s and s["tag"].startswith("l1."):
                marks.setdefault(s["tag"][3:], []).append(s)
    dd = [L1_DD_RE.fullmatch(x.strip()) for x in ddtext.splitlines() if x.startswith("L1-DD ")]
    need = ("idle.start", "idle.end", "read.start", "read.end")
    why = []
    if any(len(marks.get(k, [])) != 1 for k in need):
        why.append("want one sample per mark, have %s" % {k: len(marks.get(k, [])) for k in need})
    if len(dd) != 1 or dd[0] is None:
        why.append("want one well-formed L1-DD record, have %d" % len(dd))
    if why:
        return "SETUP-FAIL", ["PUBBENCH-L1 SETUP-FAIL " + "; ".join(why)]
    m = {k: marks[k][0] for k in need}
    d = dd[0]
    t0, t1, nb, rc = (int(x) for x in d.groups())
    if any(m[k]["dsk"] is None or m[k]["qio"] is None for k in need):
        why.append("a mark sample has dsk=none or qio=none")
    if not m["idle.start"]["t"] < m["idle.end"]["t"] < m["read.start"]["t"] < m["read.end"]["t"]:
        why.append("the marks are not in order")
    if rc != 0 or nb != L1_GIB:
        why.append("the host dd: rc=%d bytes=%d (want 0 and %d)" % (rc, nb, L1_GIB))
    if not m["idle.start"]["t"] <= t0 < t1 <= m["idle.end"]["t"]:
        why.append("the host dd [%d, %d] is not inside the idle window [%d, %d]" % (t0, t1, m["idle.start"]["t"], m["idle.end"]["t"]))
    if why:
        return "SETUP-FAIL", ["PUBBENCH-L1 SETUP-FAIL " + "; ".join(why)]

    def win(a, b):
        x, y = m[a], m[b]
        sec = (y["dsk"][2] + y["dsk"][6] - x["dsk"][2] - x["dsk"][6]) * 512
        qr, qw = y["qio"][0] - x["qio"][0], y["qio"][1] - x["qio"][1]
        return sec, qr, qw, sec - qr - qw, (y["t"] - x["t"]) / 1e9
    lines, ok = [], True
    sec, qr, qw, f, dt = win("idle.start", "idle.end")
    lim = L1_GIB * 9 // 10
    ok1 = f >= lim
    lines.append("PUBBENCH-L1 idle window=%.1fs host_dd=%d bytes in %.1fs ssd_bytes=%d qemu_read=%d qemu_write=%d F=%d (%.3f GiB; want >= %d) %s" % (
        dt, nb, (t1 - t0) / 1e9, sec, qr, qw, f, f / L1_GIB, lim, "ok" if ok1 else "FAIL"))
    sec, qr, qw, f, dt = win("read.start", "read.end")
    if qr < L1_GIB:
        return "SETUP-FAIL", lines + ["PUBBENCH-L1 SETUP-FAIL the guest read %d bytes through QEMU in the read window (want >= %d)" % (qr, L1_GIB)]
    ok2 = 20 * f <= qr + qw
    lines.append("PUBBENCH-L1 read window=%.1fs ssd_bytes=%d qemu_read=%d qemu_write=%d F=%d (%.3f %% of the guest's bytes; want <= 5 %%) %s" % (
        dt, sec, qr, qw, f, 100.0 * f / (qr + qw), "ok" if ok2 else "FAIL"))
    ok = ok1 and ok2
    lines.append("PUBBENCH-L1 %s" % ("ok" if ok else "FAIL"))
    return ("ok" if ok else "FAIL"), lines


def cmd_l1(args):
    try:
        text = open(args.log, errors="replace").read()
        ddtext = open(args.dd, errors="replace").read()
    except OSError as e:
        print("PUBBENCH-L1 SETUP-FAIL unreadable: %s" % e)
        return 2
    v, lines = l1_judge(text, ddtext)
    for x in lines:
        print(x)
    return {"ok": 0, "FAIL": 1}.get(v, 2)


def judge_status(fired, classes, local, text):
    """-> (status, fired, info, validity or None).  the remote bench host path: run_status(fired, classes), as before.
    Local mode: D1 and D7 are information (info) and never discard; V1-V5 (validity(text)) take their place: an invalid run is
    DISCARDED-INVALID with the rule ("V", "<rules>"); the never-discard classes are a RESULT first, D2-D6 discard as before."""
    if not local:
        return run_status(fired, classes), fired, [], None
    info = [x for x in fired if x[0] in ("D1", "D7")]
    fired = [x for x in fired if x[0] not in ("D1", "D7")]
    v = validity(text)
    if not v["valid"]:
        fired = fired + [("V", ",".join(v["rules"]))]
    if any(c in NEVER_DISCARD for c in classes):
        st = "RESULT"
    elif any(x[0] == "V" for x in fired):
        st = "DISCARDED-INVALID"
    else:
        st = "DISCARDED" if fired else "MEASURED"
    return st, fired, info, v


def rule_text(x):
    """A fired rule as the run's reason text: "V: <rules>" for the validity rules, "<rule> (<values>)" for D1-D7."""
    return "V: %s" % x[1] if x[0] == "V" else "%s (%s)" % x


# ---- (Amendment 5): the host-side early stop ----
# An attempt is stopped early only on a rule that has fired for certain, from host-side input alone: the driver's own probe
# samples (memavail_kb, pswpout, mono) and complete PUBBENCH-HOSTCPU lines of the driver log.  D2, D3 and D7 only; D1', D4,
# D5, D6, every never-discard class and every guest-side value are never stop rules.  The monitor knows no arm, case, block,
# kernel or guest, and reads no file: the same inputs give the same answer for every arm.

D2_LIMIT_KB = 6 * 1048576       # discard_rules' D2 limit
D3_LIMIT_PAGES = 16384          # discard_rules' D3 limit


class EarlyStop:
    """add_sample(s): s has memavail_kb, pswpout, mono (the remote bench host's CLOCK_MONOTONIC, ns).  add_hostcpu(line): one complete text
    line; anything but a PUBBENCH-HOSTCPU line is ignored.  certain is the first (rule, t_s, values) that became certain, else
    None; events lists every rule's certainty point in the order they became certain: dicts rule, t_s, values, n (the 1-based
    index of the sample for D2/D3, of the HOSTCPU line for D7, counted from 0 as the design's h_i).  t_s = (the event's monotonic ns - the first sample's mono) / 1e9."""

    def __init__(self):
        self._t0 = None
        self._ns = 0                # samples seen
        self._nh = 0                # HOSTCPU lines seen (parsable or not)
        self._pts = []              # the last D7_K + 1 points of hostcpu_points
        self._p0 = self._pprev = None
        self._d3_dead = False       # a pswpout counter that went back: D3 is never certain in this attempt
        self._ev = []
        self._seen = set()
        self._early = []            # D7 events before the first sample: (t_ns, values, n)

    def _fire(self, rule, t_ns, values, n):
        if rule in self._seen:
            return
        self._seen.add(rule)
        self._ev.append({"rule": rule, "t_s": (t_ns - self._t0) / 1e9, "values": values, "n": n})

    def add_sample(self, s):
        self._ns += 1
        n = self._ns
        if self._t0 is None:
            self._t0 = s["mono"]
            for t_ns, values, nh in self._early:
                self._seen.discard("D7")
                self._fire("D7", t_ns, values, nh)
            self._early = []
        if s["memavail_kb"] < D2_LIMIT_KB:
            self._fire("D2", s["mono"], "memavail_kb=%d < %d" % (s["memavail_kb"], D2_LIMIT_KB), n)
        p = s["pswpout"]
        if self._p0 is None:
            self._p0 = p
        else:
            if p < self._pprev:
                self._d3_dead = True
            if not self._d3_dead and p - self._p0 > D3_LIMIT_PAGES:
                self._fire("D3", s["mono"], "pswpout +%d pages (%d -> %d)" % (p - self._p0, self._p0, p), n)
        self._pprev = p

    def add_hostcpu(self, line):
        pts = hostcpu_points(line)
        if not pts:
            return
        self._nh += 1
        self._pts.append(pts[0])
        self._pts = self._pts[-(D7_K + 1):]
        if "D7" in self._seen or len(self._pts) < D7_K + 1:
            return
        ivs = d7_intervals(self._pts)
        if all(v is not None and v["qual"] for v in ivs):
            values = "io=%s q=%s over %d intervals" % (",".join("%.3f" % v["io"] for v in ivs), ",".join("%.4f" % v["q"] for v in ivs), D7_K)
            if self._t0 is None:
                self._early.append((self._pts[-1]["t"], values, self._nh - 1))
                self._seen.add("D7")
            else:
                self._fire("D7", self._pts[-1]["t"], values, self._nh - 1)

    def events(self):
        return list(self._ev)

    def certain(self):
        return (self._ev[0]["rule"], self._ev[0]["t_s"], self._ev[0]["values"]) if self._ev else None


def early_text(rule, t_s):
    return "%s@%.2f" % (rule, t_s)


def hostcpu_t(line):
    m = re.search(r"PUBBENCH-HOSTCPU t_ns=(\d+)", line)
    return int(m.group(1)) if m else None


def replay_early(samples, hostcpu_lines):
    """Feed a recorded run to EarlyStop in the remote bench host's monotonic order (a sample before a HOSTCPU line of the same time; a line
    without a parsable t_ns keeps its place after the line before it).  Returns the monitor (every rule's certainty point)."""
    mon = EarlyStop()
    hs, last = [], 0
    for line in hostcpu_lines:
        t = hostcpu_t(line)
        last = t if t is not None else last
        hs.append((last, line))
    i = j = 0
    while i < len(samples) or j < len(hs):
        if j >= len(hs) or (i < len(samples) and samples[i]["mono"] <= hs[j][0]):
            mon.add_sample(samples[i])
            i += 1
        else:
            mon.add_hostcpu(hs[j][1])
            j += 1
    return mon


def drv_hostcpu_lines(text):
    return [l for l in text.splitlines() if "PUBBENCH-HOSTCPU " in l]


def replay_line(runid, mon):
    ev = {e["rule"]: e for e in mon.events()}
    f = lambda r: "%d@%.2f" % (ev[r]["n"], ev[r]["t_s"]) if r in ev else "-"
    first = mon.certain()
    return "QUEUE-REPLAY %s first=%s D2=%s D3=%s D7=%s" % (
        runid, early_text(first[0], first[1]) if first else "none", f("D2"), f("D3"), f("D7"))


def cmd_replay(args):
    for runid in args.runids:
        man = json.load(open(os.path.join(LOGS, "pubbench-run-%s.json" % runid)))
        text = open(os.path.join(LOGS, "pubbench-%s-drv.log" % runid), errors="replace").read()
        print(replay_line(runid, replay_early(man["host_samples"], drv_hostcpu_lines(text))))
    return 0


def cpu_total(s):
    return sum(s.get("cpu_" + k, 0) for k in ("user", "nice", "sys", "idle", "iowait", "irq", "softirq", "steal"))


def steal_fraction(g, timed_out_p5=False):
    """Steal over phases 1-5; a run that timed out in phase 5 has no p5.end, its last sample ends the span."""
    first = last = None
    for s in g["samples"]:
        if s.get("edge") == "p1.start" and first is None:
            first = s
        if s.get("edge") == "p5.end":
            last = s
    if last is None and timed_out_p5 and g["samples"]:
        last = g["samples"][-1]
    if first is None or last is None:
        return None
    tot = cpu_total(last) - cpu_total(first)
    return (last.get("cpu_steal", 0) - first.get("cpu_steal", 0)) / float(tot) if tot > 0 else None


# ---- measures (extract) ----

EDGES = ["B0", "p1.end", "p2.end", "p3.end", "p4.end", "p5.end"]
PH_START = {1: "p1.start", 2: "p2.start", 3: "p3.start", 4: "p4.start", 5: "p5.start"}
PH_END = {1: "p1.end", 2: "p2.end", 3: "p3.end", 4: "p4.end", 5: "p5.end"}


def edge_sample(g, name):
    for s in g["samples"]:
        if s.get("edge") == name:
            return s
    return None


def delta(g, a, b, key, scale=1.0):
    sa, sb = edge_sample(g, a), edge_sample(g, b)
    if sa is None or sb is None or key not in sa or key not in sb:
        return ""
    return (sb[key] - sa[key]) * scale


def pct(vals, p):
    if not vals:
        return ""
    v = sorted(vals)
    return v[max(0, math.ceil(p * len(v)) - 1)]


def switch_ms(g, phase):
    return [s[3] / 1e6 for s in g["switches"] if s[0] == phase and not s[4]]


def p2_partial(res):
    """a run that stopped (oom, stall, applost, datafail, err; not a cap) in phase 1 or 2 has only the
    first switches of phase 2, taken at a lower pressure than a full phase 2 reaches, so they do not stand for it."""
    return res.get("stop") not in (None, "none", "cap") and res.get("stop_phase") in (1, 2)


def p99_pool(items):
    """{(case, arm): switch ms of phase 2} pooled over the (case, arm, g) items of full-phase-2 runs (information only)."""
    out = {}
    for case, arm, g in items:
        out.setdefault((case, arm), []).extend([] if p2_partial(g["result"]) else switch_ms(g, 2))
    return out


def last_edge(g):
    for e in reversed(EDGES):
        if edge_sample(g, e):
            return e
    return None


def timeout_result(g, case, block, s_b):
    """as amended (PA-2): the PUBBENCH-RESULT a run that timed out in phase 5 never printed: what PUBBENCH-CONFIG, the
    guest's stop record and the driver know; every other field stays absent (an empty column, never a 0).  stop and stop_phase are
    the guest's own (phase 3 oom, stall, ...; stop=none, stop_phase=0 when it never stopped): the timeout shows only in
    `timeout_p5` (M9_rankworst) and the class timeout-p5.  held_stop_bytes is the p3.end sample's held_kb x 1024, for M3."""
    c = g["config"]
    sr = stop_record(g)      # g["result"] is empty on this path: the STOP line, or nothing
    res = {"arm": c.get("arm"), "case": c.get("case", case), "block": block, "s_b": s_b,
           "stop": sr[1] if sr else "none", "stop_phase": sr[0] if sr else 0, "timeout_p5": 1}
    for k in ("memtotal_kb", "app_mb"):
        if k in c:
            res[k] = c[k]
    p3e = edge_sample(g, "p3.end")
    if res["stop_phase"] == 3 and p3e and "held_kb" in p3e:
        res["held_stop_bytes"] = p3e["held_kb"] * 1024
    return res


def log_infra(text, g, rem_text):
    """The D6 reasons the two logs give by themselves (cmd_run adds the driver's own)."""
    infra = []
    if RC124.search(rem_text):
        infra.append("timeout: run.sh reported PUBBENCH-QEMU-RC 124 (QEMU hit the run's timeout)")
    if text and g["result"] == {} and not g["setup_fail"]:
        infra.append(NEVER_PRINTED)
    return infra


M4_REASONS = ("oom", "cap", "stall")
M4_GROUPS = (("kill", ("oom", "cap")), ("stall", ("stall",)))      # PA-3: a stall is never ranked against a kill


def row_of(g, runid, smoke):
    res = g["result"]
    arm = res.get("arm")
    memkb = res.get("memtotal_kb", 0)
    missing = set()          # source keys a measure needed and the log did not have: the column stays empty (no silent zero)
    r = {"run_id": runid, "smoke": 1 if smoke else 0, "case": res.get("case"), "block": res.get("block"), "arm": arm,
         "s_b": res.get("s_b"), "stop": res.get("stop"), "stop_phase": res.get("stop_phase"),
         "datafail": res.get("datafail"), "oom_kills": res.get("oom_kills"), "apps_started": res.get("apps_started"),
         "apps_killed": res.get("apps_killed"), "memtotal_kb": memkb, "swap_bytes": g["swap_bytes"]}
    sec = 512.0
    for ph in range(1, 6):
        a = PH_START[ph]
        b = PH_END[ph]
        r["M1_wr_GiB_p%d" % ph] = _g(delta(g, a, b, "vda_wr_sec", sec / GIB))
        r["M2_rd_GiB_p%d" % ph] = _g(delta(g, a, b, "vda_rd_sec", sec / GIB))
    # the rule's phases-1-2 columns (the same first two phases of every arm, whatever stopped it later); the
    # phases-1-5 totals are information.  A run that stopped in phase 1 or 2 (p2_partial) has an incomplete span: rank-worst.
    r["rankworst_p1_2"] = 1 if p2_partial(res) else 0
    rw12 = r["rankworst_p1_2"]
    r["M1_wr_GiB_p1_2"] = "" if rw12 else _g(delta(g, "p1.start", "p2.end", "vda_wr_sec", sec / GIB))
    r["M2_rd_GiB_p1_2"] = "" if rw12 else _g(delta(g, "p1.start", "p2.end", "vda_rd_sec", sec / GIB))
    r["M1_wr_GiB_p1_5_info"] = _g(delta(g, "p1.start", "p5.end", "vda_wr_sec", sec / GIB))
    r["M2_rd_GiB_p1_5_info"] = _g(delta(g, "p1.start", "p5.end", "vda_rd_sec", sec / GIB))
    held = res.get("held_stop_bytes")
    r["M3_held_per_mem"] = "%.4f" % (held / (memkb * 1024.0)) if res.get("stop_phase") == 3 and held and memkb else ""    # RESULT's stop_phase: no STOP line needed
    p1 = edge_sample(g, "p1.end")
    r["M3r_density"] = ""
    r["M3r_hi_info"] = ""
    r["zero_kb_p1_end"] = ""
    b0 = edge_sample(g, "B0")
    if p1 and memkb:
        ondisk = _ondisk(p1, arm, missing, b0)
        if ondisk is not None and _has(p1, ["held_kb"], missing):
            r["M3r_density"] = "%.4f" % ((p1["held_kb"] * 1024.0 - ondisk[0]) / (memkb * 1024.0))
            r["M3r_hi_info"] = "%.4f" % ((p1["held_kb"] * 1024.0 - ondisk[1]) / (memkb * 1024.0))
        if arm in (2, 3):
            z = _zero_kb(p1, b0, set())
            r["zero_kb_p1_end"] = "" if z is None else z
    # M4 = GiB held before the stop, from the stop record (PA-2: a timeout-p5 row keeps it), for oom, cap and (PA-3) stall: the GiB
    # held before the stalled step.  A stop without bytes (a stall known from RESULT only: m4_bytes=-1) leaves it empty and names it.
    sr = stop_record(g)
    r["M4_GiB"] = ""
    if sr and sr[1] in M4_REASONS:
        if sr[2] is None:
            missing.add("stop_record")
        else:
            r["M4_GiB"] = "%.4f" % (sr[2] / float(GIB))
    r["M4_stop_reason"] = res.get("stop", "")
    le = last_edge(g)
    p4 = edge_sample(g, "p4.end")
    m5e = "p4.end" if p4 else le
    m5s = edge_sample(g, m5e) if m5e else None
    r["M5a_edge"] = m5e or ""
    # the base is the FS-BASE line (taken before the swapfile exists), not the B0 sample (taken after it),
    # so the swapfile's own blocks are inside M5a
    r["M5a_GiB"] = ""
    base = g.get("fs_base")
    if m5s:
        if not base or not all(k in base for k in ("f_blocks", "f_bfree", "bsize")):
            missing.add("fs_base")
        elif _has(m5s, ["fs_blocks", "fs_bfree", "fs_bsize"], missing):
            used0 = (base["f_blocks"] - base["f_bfree"]) * base["bsize"]
            used1 = (m5s["fs_blocks"] - m5s["fs_bfree"]) * m5s["fs_bsize"]
            r["M5a_GiB"] = "%.4f" % ((used1 - used0) / float(GIB))
    r["M5b_GiB"] = ""
    r["M5b_hi_info"] = ""
    r["M5b_gclive_info_GiB"] = ""
    r["zero_kb_m5"] = ""
    if m5s:
        b = _live_disk(m5s, arm, missing, b0)
        if b is not None:
            r["M5b_GiB"] = "%.4f" % (b[0] / float(GIB))
            r["M5b_hi_info"] = "%.4f" % (b[1] / float(GIB))
        if arm in (2, 3):
            z = _zero_kb(m5s, b0, set())
            r["zero_kb_m5"] = "" if z is None else z
        if arm == 4:
            if _has(m5s, ["cpte_gc_live_bytes"], missing):
                r["M5b_gclive_info_GiB"] = "%.4f" % (m5s["cpte_gc_live_bytes"] / float(GIB))
    for ph in range(1, 6):
        r["M6_sys_s_p%d" % ph] = _g(_cpusys(g, PH_START[ph], PH_END[ph], arm, missing))
    r["M6_sys_s_p1_2"] = "" if rw12 else _g(_cpusys(g, "p1.start", "p2.end", arm, missing))
    r["M6_sys_s_p1_5_info"] = _g(_cpusys(g, "p1.start", "p5.end", arm, missing))
    for k, nm in (("cpu_user", "user"), ("cpu_steal", "steal"), ("cpu_iowait", "iowait")):
        r["M6_%s_s_p1_5" % nm] = _g(delta(g, "p1.start", "p5.end", k, 0.01))
    r["M6_kswapd_s_p1_5"] = _g(delta(g, "p1.start", "p5.end", "kswapd_ticks", 0.01))
    r["M6_prov_s_p1_5"] = _g(delta(g, "p1.start", "p5.end", "prov_ticks", 0.01))
    r["M7_p2_rankworst"] = 1 if p2_partial(res) else 0
    for ph in (2, 3):
        v = [] if ph == 2 and r["M7_p2_rankworst"] else switch_ms(g, ph)
        r["M7_p%d_n" % ph] = len(v)
        r["M7_p%d_p50_ms" % ph] = _g(pct(v, 0.50))
        r["M7_p%d_p95_ms" % ph] = _g(pct(v, 0.95))
        r["M7_p%d_max_ms" % ph] = _g(max(v) if v else "")
    for k, nm in (("psi_mem_some", "mem_some"), ("psi_mem_full", "mem_full"), ("psi_io_full", "io_full")):
        r["M8_%s_s_p1_2" % nm] = "" if rw12 else _g(delta(g, "p1.start", "p2.end", k, 1e-6))
        r["M8_%s_s_p1_5_info" % nm] = _g(delta(g, "p1.start", "p5.end", k, 1e-6))
    p5 = g["p5"]
    r["M9_rankworst"] = 1 if res.get("timeout_p5") else 0      # phase 5 was cut at the cap, M9 never measured
    r["M9_s_per_GiB"] = "%.4f" % ((p5["ns"] / 1e9) / (p5["bytes"] / float(GIB))) if p5 and p5["bytes"] else ""
    # PA-5: a phase 5 cut at the cap prints what it did read back: seconds, GiB (apps whose read-back returned ok or oom) and s/GiB.
    # Information only, never ranked: M9 stays empty with M9_rankworst 1.  Every other row leaves the three columns empty.
    r["M9_partial_s_info"] = r["M9_partial_GiB_info"] = r["M9_partial_s_per_GiB_info"] = ""
    if res.get("timeout_p5") and g["verify"]:
        ps = sum(v["ns"] for v in g["verify"]) / 1e9
        pg = sum(v["pages"] * 4096 for v in g["verify"] if v["rc"] in ("ok", "oom")) / float(GIB)
        r["M9_partial_s_info"] = "%.1f" % ps
        r["M9_partial_GiB_info"] = "%.4f" % pg
        r["M9_partial_s_per_GiB_info"] = "%.2f" % (ps / pg) if pg > 0 else ""
    # per GiB of work (information only, never a verdict): phase 3 per GiB the run added (apps started x app_mb),
    # phase 5 per GiB verified (PUBBENCH-P5 bytes)
    app_mb = res.get("app_mb", g["config"].get("app_mb"))
    s3a, s3b = edge_sample(g, "p3.start"), edge_sample(g, "p3.end")
    added = ""
    if s3a and s3b:
        if app_mb is None:
            missing.add("app_mb")
        elif _has(s3a, ["apps_started"], missing) and _has(s3b, ["apps_started"], missing):
            added = (s3b["apps_started"] - s3a["apps_started"]) * app_mb / 1024.0
    r["added_GiB_p3"] = _g(added)
    verified = p5["bytes"] / float(GIB) if p5 and p5["bytes"] else ""

    def per(v, d):
        return _g(v / d) if v != "" and d != "" and d > 0 else ""
    for ph, d, sfx in ((3, added, "added_p3"), (5, verified, "verified_p5")):
        a, b = PH_START[ph], PH_END[ph]
        r["M1_wr_per_GiB_%s_info" % sfx] = per(delta(g, a, b, "vda_wr_sec", sec / GIB), d)
        r["M2_rd_per_GiB_%s_info" % sfx] = per(delta(g, a, b, "vda_rd_sec", sec / GIB), d)
        r["M6_sys_per_GiB_%s_info" % sfx] = per(_cpusys(g, a, b, arm, set()), d)
        r["M8_mem_some_per_GiB_%s_info" % sfx] = per(delta(g, a, b, "psi_mem_some", 1e-6), d)
    r["p99_info_p2_ms"] = "" if r["M7_p2_rankworst"] else _g(pct(switch_ms(g, 2), 0.99))
    r["clk_markers"] = len(g["clk"])
    r["missing"] = ",".join(sorted(missing))
    return r


def _g(v):
    if v == "" or v is None:
        return ""
    if isinstance(v, float):
        return "%.4f" % v
    return v


def _cpusys(g, a, b, arm, missing):
    """M6: CPU seconds the kernel spent (guest sys + irq + softirq ticks).  Arm 4 adds the provisioner's user time: it is work done for the tier and the guest counts it as user.  Its system time is already in
    cpu_sys, so prov_ticks (utime + stime) would count it twice."""
    sa, sb = edge_sample(g, a), edge_sample(g, b)
    if sa is None or sb is None:
        return ""
    keys = ["cpu_sys", "cpu_irq", "cpu_softirq"] + (["prov_uticks"] if arm == 4 else [])
    if not (_has(sa, keys, missing) and _has(sb, keys, missing)):
        return ""
    return sum(sb[k] - sa[k] for k in keys) * 0.01


def _has(s, keys, missing):
    """True iff every key is in the sample; else the absent ones go to `missing` (a measure never reads a default)."""
    ok = True
    for k in keys:
        if k not in s:
            missing.add(k)
            ok = False
    return ok


def _zero_kb(s, b0, missing):
    """kB of zero pages that left memory without a store: swapped out as a flag only (no zswap or
    swapfile slot is used), net of those swapped back in, since B0.  None when a source key is absent."""
    if b0 is None:
        missing.add("B0")
        return None
    if not (_has(s, ["vm_swpout_zero", "vm_swpin_zero"], missing) and _has(b0, ["vm_swpout_zero", "vm_swpin_zero"], missing)):
        return None
    return max(0, (s["vm_swpout_zero"] - b0["vm_swpout_zero"]) - (s["vm_swpin_zero"] - b0["vm_swpin_zero"])) * 4


def _swap_disk_kb(s, arm, missing, b0):
    """(low, high) kB the swap tier holds on disk at a sample, or None.  The kernel counts a zero page in
    swapfile_used_kb (it takes a slot) but writes nothing for it.  Arm 3: zswap-held and zero pages
    are not on disk.  Arm 2: a zero page's slot is on disk or not depending on the zram same-page path, so the
    run gets the range and the measure column the low end."""
    if not _has(s, ["swapfile_used_kb"], missing):
        return None
    if arm == 3 and not _has(s, ["zswap_stored_pages"], missing):
        return None
    z = _zero_kb(s, b0, missing)
    if z is None:
        return None
    used = s["swapfile_used_kb"]
    if arm == 2:
        return max(0, used - z), used
    v = max(0, used - s["zswap_stored_pages"] * 4 - z)
    return v, v


def _ondisk(s, arm, missing, b0):
    """Logical bytes on disk at a sample, per arm (M3r), as (low, high); None when a source key of the arm is absent."""
    if arm == 1:
        return 0, 0
    if arm in (2, 3):
        v = _swap_disk_kb(s, arm, missing, b0)
        return None if v is None else (v[0] * 1024, v[1] * 1024)
    if arm == 4:
        return (s["cpte_disk_entries"] * 4096,) * 2 if _has(s, ["cpte_disk_entries"], missing) else None
    return None


def _live_disk(s, arm, missing, b0):
    """Disk bytes holding live data at a sample (M5b), as (low, high).  Arm 4: /proc/meminfo CpteSpill, the live bytes of every
    non-FREE segment (DESIGN A1.1 amended by ; debugfs gc_live_bytes leaves out OPEN/IN_FLIGHT/BAD segments)."""
    if arm == 1:
        return 0, 0
    if arm in (2, 3):
        v = _swap_disk_kb(s, arm, missing, b0)
        return None if v is None else (v[0] * 1024, v[1] * 1024)
    if arm == 4:
        return (s["mi_CpteSpill"] * 1024,) * 2 if _has(s, ["mi_CpteSpill"], missing) else None
    return None


COLUMNS = None


def columns_of(rows):
    cols = []
    for r in rows:
        for k in r:
            if k not in cols:
                cols.append(k)
    return cols


TIMING = ["M6_sys_s_p1_2", "M7_p2_p50_ms", "M7_p2_p95_ms", "M7_p2_max_ms", "M7_p3_p50_ms", "M7_p3_p95_ms", "M7_p3_max_ms",
          "M8_mem_some_s_p1_2", "M8_mem_full_s_p1_2", "M8_io_full_s_p1_2", "M9_s_per_GiB"]


def _ratio_value(r, col):
    """A run's timing as a float, or None when it is empty or rank-worst (RW has no ratio)."""
    flag = RW_FLAG.get(col)
    if flag and str(r.get(flag, "0")) == "1":
        return None
    try:
        return float(r.get(col, ""))
    except ValueError:
        return None


def add_ratios(rows):
    """every non-smoke arm-4 row gets ratio_a4_a<X>_<m> = v4 / vX for X in 1, 2, 3 and m in TIMING, against the arm-X row of
    the same case and block (paired); empty when there is no such row, a value is empty or rank-worst, or vX is 0.  Rows of arms 1-3
    and smoke rows carry no ratio column."""
    by = {(r["case"], r["block"], r["arm"]): r for r in rows if not r["smoke"]}
    for r in rows:
        if r["smoke"] or r["arm"] != 4:
            continue
        for x in (1, 2, 3):
            o = by.get((r["case"], r["block"], x))
            for k in TIMING:
                r["ratio_a4_a%d_%s" % (x, k)] = ""
                if o is None:
                    continue
                v4, vx = _ratio_value(r, k), _ratio_value(o, k)
                if v4 is not None and vx:
                    r["ratio_a4_a%d_%s" % (x, k)] = "%.4f" % (v4 / vx)


def cmd_extract(args):
    rows, p99items = [], []
    for path in args.logs:
        text = open(path, errors="replace").read()
        g = parse_guest(text)
        if not g["result"]:
            print("pubbench.py extract: %s has no PUBBENCH-RESULT line, skipped" % path, file=sys.stderr)
            continue
        smoke = g["result"].get("case") == "smoke"
        runid = re.sub(r"\.log$", "", os.path.basename(path))
        r = row_of(g, runid, smoke)
        r["classes"] = ",".join(classify(text, g, r["arm"]))
        rows.append(r)
        if not smoke:
            p99items.append((r["case"], r["arm"], g))
    p99src = p99_pool(p99items)
    add_ratios(rows)
    w = csv.DictWriter(sys.stdout, fieldnames=columns_of(rows), lineterminator="\n")
    w.writeheader()
    w.writerows(rows)
    if args.p99:
        with open(args.p99, "w") as f:
            f.write("case,arm,n_switches_pooled,p99_ms_info_only\n")
            for (c, a), v in sorted(p99src.items(), key=lambda x: (str(x[0][0]), str(x[0][1]))):
                f.write("%s,%s,%d,%s\n" % (c, a, len(v), _g(pct(v, 0.99))))
    return 0


# ---- compare: the rule of DESIGN section 6 over a runs CSV ----

INF = float("inf")
# (column, kind, higher is better, rank-worst flag column).  A rank-worst run is worse than every number and not better than
# another rank-worst run; M4 with stop=cap is CAP: better than every number and not better than another CAP.
RULE_MEASURES = [
    ("M1_wr_GiB_p1_2", "count", False, "rankworst_p1_2"), ("M2_rd_GiB_p1_2", "count", False, "rankworst_p1_2"),
    ("M3_held_per_mem", "count", True, None), ("M3r_density", "count", True, None), ("M4_GiB", "count", True, None),
    ("M5a_GiB", "count", False, None), ("M5b_GiB", "count", False, None),
    ("M6_sys_s_p1_2", "time", False, "rankworst_p1_2"),
    ("M7_p2_p50_ms", "time", False, "M7_p2_rankworst"), ("M7_p2_p95_ms", "time", False, "M7_p2_rankworst"),
    ("M7_p2_max_ms", "time", False, "M7_p2_rankworst"),
    ("M8_mem_some_s_p1_2", "time", False, "rankworst_p1_2"), ("M8_mem_full_s_p1_2", "time", False, "rankworst_p1_2"),
    ("M8_io_full_s_p1_2", "time", False, "rankworst_p1_2"), ("M9_s_per_GiB", "time", False, "M9_rankworst")]
# information columns: totals over phases 1-5 and the per-GiB values; compare prints their median and range, never a verdict
INFO_MEASURES = (["M1_wr_GiB_p1_5_info", "M2_rd_GiB_p1_5_info", "M6_sys_s_p1_5_info", "M8_mem_some_s_p1_5_info",
                  "M8_mem_full_s_p1_5_info", "M8_io_full_s_p1_5_info"]
                 + ["%s_per_GiB_%s_info" % (m, w) for w in ("added_p3", "verified_p5") for m in ("M1_wr", "M2_rd", "M6_sys", "M8_mem_some")])
RW_FLAG = {m[0]: m[3] for m in RULE_MEASURES if m[3]}
CMP_REL = {"count": 0.05, "time": 0.10}
CMP_M5_FLOOR_GIB = 0.0625
CMP_MIN_TIMING_RUNS = 5
CMP_STATUS = ("MEASURED", "RESULT")


def load_runs(path):
    """Rows of a runs CSV (several header blocks allowed, a block's columns apply to the rows under it) with arm, block and
    smoke as ints; returns (kept rows: smoke 0 and status MEASURED or RESULT, number left out)."""
    rows, hdr = [], None
    with open(path, newline="") as f:
        for rec in csv.reader(f):
            if not rec:
                continue
            if rec[0] == "run_id":
                hdr = rec
            elif hdr:
                rows.append(dict(zip(hdr, rec)))
    kept = []
    for r in rows:
        try:
            r["arm"], r["block"], r["smoke"] = int(r["arm"]), int(r["block"]), int(r["smoke"])
        except (KeyError, ValueError):
            continue
        if r["smoke"] == 0 and r.get("status") in CMP_STATUS:
            kept.append(r)
    return kept, len(rows) - len(kept)


def run_score(r, m):
    """The run's value for a rule measure as a score (lower is better): a number, +inf (rank-worst), -inf (CAP) or None (empty)."""
    col, _, hib, flag = m
    if flag and str(r.get(flag, "0")) == "1":
        return INF
    if col == "M4_GiB" and r.get("stop") == "cap":
        return -INF
    try:
        x = float(r.get(col, ""))
    except ValueError:
        return None
    return -x if hib else x


def med_score(v):
    s = sorted(v)
    n = len(s)
    if n % 2:
        return s[n // 2]
    a, b = s[n // 2 - 1], s[n // 2]
    if a == b or math.isinf(a) or math.isinf(b):
        return a if math.isinf(a) else b      # a median that falls on RW or CAP is RW or CAP
    return (a + b) / 2.0


def show_score(s, m):
    if s == INF:
        return "RW"
    if s == -INF:
        return "CAP"
    return "%.4f" % (-s if m[2] else s)


def range_text(v, m):
    nums = sorted((-x if m[2] else x) for x in v if not math.isinf(x))
    out = "%.4f..%.4f" % (nums[0], nums[-1]) if nums else "-"
    for x, nm in ((INF, "RW"), (-INF, "CAP")):
        if v.count(x):
            out += ",%s*%d" % (nm, v.count(x))
    return out


def cmp_w2(m, s4, sx):
    """W2 on two score lists: medians, with the 10% (timing) or 5% (count) margin of |medX| (M5a/M5b: at least 0.0625 GiB when
    medX is 0); a median on RW or CAP against a numeric one holds, both on the same class fail.  Returns (holds, note)."""
    a, b = med_score(s4), med_score(sx)
    if math.isinf(a) and math.isinf(b) and a == b:
        return False, "both at the cap" if a == -INF else "both rank-worst"
    if math.isinf(a) or math.isinf(b):
        return True, ""
    need = CMP_REL[m[1]] * abs(b)
    if m[0] in ("M5a_GiB", "M5b_GiB") and b == 0:
        need = max(need, CMP_M5_FLOOR_GIB)
    return round(abs(a - b), 9) >= round(need, 9), ""


def cmp_verdict(m, s4, sx):
    """(verdict, note): win iff W1 (every arm-4 value better than every arm-X value) and W2; loss iff the same the other way."""
    holds, note = cmp_w2(m, s4, sx)
    if max(s4) < min(sx) and holds:
        return "win", note
    if max(sx) < min(s4) and holds:
        return "loss", note
    return "none", note


def cmp_lines(rows, ratio_cols=True):
    """The PUBBENCH-CMP lines for the kept rows (compare's output)."""
    out = []
    add_ratios(rows)
    for case in [c for c in CASES if any(r["case"] == c for r in rows)]:
        cr0 = [r for r in rows if r["case"] == case]
        for m, grp, gstops in [(m, g_[0], g_[1]) for m in RULE_MEASURES for g_ in (M4_GROUPS if m[0] == "M4_GiB" else ((None, None),))]:
            # M4 (PA-3) has two groups, kill = {oom, cap} and stall, and the rule applies only inside one; a run of another stop
            # (applost, datafail, err, none) has no M4 and is left out of both with the empty count
            cr = cr0 if grp is None else [r for r in cr0 if r.get("stop") in gstops or r.get("stop") not in M4_REASONS]
            for x in (1, 2, 3):
                vals = {}
                empty = {}
                for arm in (4, x):
                    vals[arm] = [(r, run_score(r, m)) for r in cr if r["arm"] == arm]
                    empty[arm] = sum(1 for _, s in vals[arm] if s is None)
                s4 = [s for _, s in vals[4] if s is not None]
                sx = [s for _, s in vals[x] if s is not None]
                note = []
                verdict = "none"
                bad = [r["run_id"] for r in cr if r["arm"] in (4, x) and "DATA-FAIL" in r.get("classes", "").split(",")]
                if bad:
                    note.append("DATA-FAIL in run %s" % ";".join(bad))
                elif m[1] == "time" and (len(s4) < CMP_MIN_TIMING_RUNS or len(sx) < CMP_MIN_TIMING_RUNS):
                    verdict = "insufficient runs"
                elif grp is not None and not (any(r.get("stop") in gstops for r, _ in vals[4]) and any(r.get("stop") in gstops for r, _ in vals[x])):
                    for arm in (4, x):
                        if not any(r.get("stop") in gstops for r, _ in vals[arm]):
                            note.append("no %s stop in arm %d" % (grp, arm))
                elif not s4 or not sx:
                    note.append("no values")
                else:
                    verdict, n = cmp_verdict(m, s4, sx)
                    if n:
                        note.append(n)
                xr = [r for r, _ in vals[x]]
                if m[3] and xr and all(r.get("stop") == "oom" and str(r.get("stop_phase")) == "1" for r in xr):
                    note.insert(0, "arm %d killed in phase 1: rank-worst %d/%d" % (x, sum(1 for _, v in vals[x] if v == INF), len(xr)))
                if empty[4] + empty[x]:
                    note.append("empty=%d" % (empty[4] + empty[x]))
                b4 = {r["block"]: s for r, s in vals[4] if s is not None}
                bx = {r["block"]: s for r, s in vals[x] if s is not None}
                both = sorted(set(b4) & set(bx))
                extra = ""
                if m[1] == "time":
                    rv = []
                    for r, _ in vals[4]:
                        try:
                            rv.append(float(r.get("ratio_a4_a%d_%s" % (x, m[0]), "")))
                        except ValueError:
                            pass
                    extra += " ratio_med=%s ratio_range=%s" % (("%.4f" % statistics.median(rv), "%.4f..%.4f" % (min(rv), max(rv))) if rv else ("-", "-"))
                decided = verdict in ("win", "loss", "none") and not bad and bool(s4) and bool(sx)      # an expectation needs a verdict
                if case == "A" and x == 2 and m[0] in ("M1_wr_GiB_p1_2", "M7_p2_p50_ms", "M7_p2_p95_ms", "M7_p2_max_ms"):
                    extra += " expect=lose vs arm 2 (sec 4.4 amended) %s" % (("met" if verdict == "loss" else "not met") if decided else "n/a")
                if case == "B" and m[0] in ("M6_sys_s_p1_2", "M8_mem_some_s_p1_2", "M8_mem_full_s_p1_2", "M8_io_full_s_p1_2", "M5b_GiB"):
                    extra += " expect=lose or tie %s" % (("met" if verdict in ("loss", "none") else "not met") if decided else "n/a")
                if verdict == "none" and not bad and not any(n_.startswith("no %s stop" % grp) for n_ in note):
                    note.append("no difference measurable")
                out.append("PUBBENCH-CMP case=%s m=%s%s a4_vs=%d n4=%d nX=%d med4=%s medX=%s range4=%s rangeX=%s verdict=%s sign=%d/%d%s note=%s" % (
                    case, m[0], " group=%s" % grp if grp else "", x, len(s4), len(sx), show_score(med_score(s4), m) if s4 else "-", show_score(med_score(sx), m) if sx else "-",
                    range_text(s4, m) if s4 else "-", range_text(sx, m) if sx else "-", verdict,
                    sum(1 for b in both if b4[b] < bx[b]), len(both), extra, "; ".join(note) or "-"))
    for case in [c for c in CASES if any(r["case"] == c for r in rows)]:
        for col in INFO_MEASURES:
            for arm in (1, 2, 3, 4):
                v = []
                for r in rows:
                    if r["case"] == case and r["arm"] == arm:
                        try:
                            v.append(float(r.get(col, "")))
                        except ValueError:
                            pass
                if v:
                    out.append("PUBBENCH-INFO case=%s m=%s arm=%d n=%d med=%.4f range=%.4f..%.4f" % (case, col, arm, len(v), statistics.median(v), min(v), max(v)))
        # PA-5: a phase 5 cut at the cap reads back part of the data; its seconds, GiB and s/GiB are printed, never ranked
        for arm in (1, 2, 3, 4):
            part = [r for r in rows if r["case"] == case and r["arm"] == arm and str(r.get("M9_partial_s_per_GiB_info", "")) != ""]
            if part:
                out.append("PUBBENCH-INFO case=%s m=M9_partial arm=%d n=%d s=%s GiB=%s s_per_GiB=%s label=\"partial, cut at the cap\" note=not ranked, M9 is rank-worst" % (
                    case, arm, len(part), "/".join(str(r["M9_partial_s_info"]) for r in part), "/".join(str(r["M9_partial_GiB_info"]) for r in part),
                    "/".join(str(r["M9_partial_s_per_GiB_info"]) for r in part)))
    return out


RULES_LINE = ("PUBBENCH-RULES amendment 2 (2026-12-24, after the pilot): clock rule A2 (K0 on ctl realtime, no bridge; K3' information), "
              "M4 for stalls in its own group, stop record kept on a phase-5 timeout, partial phase 5 printed; amendment 5 (QUEUE): the resumable "
              "set driver, the host-side early stop on D2/D3/D7 only, the per-arm table (information only). Pilot runs are not results.")


def cmd_compare(args):
    print(RULES_LINE)
    m = re.fullmatch(r"set-([a-z0-9]{1,16})\.csv", os.path.basename(args.csv))
    if m:       # a set's rows are compared only after the queue is closed (3.8)
        qp = os.path.join(os.path.dirname(os.path.abspath(args.csv)), "set-%s.queue" % m.group(1))
        if not (os.path.exists(qp) and read_queue(qp).closed):
            print("PUBBENCH-COMPARE refused: %s has no CLOSE line in %s (the queue is not complete)" % (args.csv, qp))
            return 2
    rows, left = load_runs(args.csv)
    print("PUBBENCH-COMPARE %s: %d rows kept, %d left out (smoke, DISCARDED or no status)" % (args.csv, len(rows), left))
    for line in cmp_lines(rows):
        print(line)
    for line in equiv_lines([(r.get("run_id", "?"), r["arm"], equiv_werr(r.get("spill_werr", ""))) for r in rows]):      # 
        print(line)
    return 0


# ---- the remote bench host probe and the gate ----


def run_cmd(cmd, timeout=120, env=None):
    e = dict(os.environ)
    if env:
        e.update(env)
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout, env=e,
                       stdin=subprocess.DEVNULL, universal_newlines=True)
    return p.returncode, p.stdout


def request_stop(runid, lane="pubbench"):
    """ask the run's remote-run.sh to stop its own guest job group (`the bench-host script stopreq RUNID`).  Returns the exit code
    (None when the call timed out).  The tests replace this function."""
    try:
        rc, out = run_cmd(["bash", SH_BENCHHOST, "stopreq", runid], timeout=120, env={"BENCH_LANE": lane})
    except subprocess.TimeoutExpired:
        return None
    return rc


class LogTail:
    """The complete lines (ending in a newline) appended to a file since the last call; a torn last line waits for its newline."""

    def __init__(self, path):
        self.path = path
        self.pos = 0

    def new_lines(self):
        try:
            with open(self.path, "rb") as f:
                f.seek(self.pos)
                data = f.read()
        except OSError:
            return []
        end = data.rfind(b"\n")
        if end < 0:
            return []
        self.pos += end + 1
        return data[:end].decode(errors="replace").split("\n")


def probe(disk=False):
    """One multiplexed probe; returns a sample dict or None."""
    t0 = time.time_ns()
    try:
        rc, out = run_cmd(["bash", SH_BENCHHOST, "probe"] + (["disk"] if disk else []), timeout=60,
                          env={"BENCH_LANE": os.environ.get("PUBBENCH_LANE", "pubbench")})      # the lane, like stop_guest
    except subprocess.TimeoutExpired:
        return None
    t1 = time.time_ns()
    for line in out.splitlines():
        w = line.split()
        if w and w[0] in HOST_TAGS and len(w) >= 8:
            s = {"t_u0": t0, "t_u1": t1, "mono": int(w[1]), "real": int(w[2]), "load1": float(w[3]),
                 "memavail_kb": int(w[4]), "swapfree_kb": int(w[5]), "pswpin": int(w[6]), "pswpout": int(w[7])}
            if len(w) >= 10:
                s["root_g"], s["c_g"] = int(w[8]), int(w[9])
            return s
    return None


class ClockD:
    """K rules: one `the bench-host script clockd` child (one ssh over the ControlMaster) for the whole run.  ask_timed sends a
    one-letter request and returns the answer line with controller's realtime and monotonic clocks before and after.  A child
    that has died or stays silent for `timeout` seconds is replaced (counted in `restarts`); that request has no answer."""

    def __init__(self, lane="pubbench"):
        self.p = None
        self.lane = lane          # the remote bench host lane (BENCH_LANE); PUBBENCH_LANE, default pubbench
        self.buf = b""
        self.restarts = -1
        self._start()

    def _start(self):
        self.close()
        self.restarts += 1
        self.buf = b""
        self.p = subprocess.Popen(["bash", SH_BENCHHOST, "clockd"], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=dict(os.environ, BENCH_LANE=self.lane))

    def close(self):
        """End the child we started: `q` and EOF on its stdin end the loop on the remote bench host and with it the ssh."""
        p, self.p = self.p, None
        if p is not None:
            try:
                p.stdin.write(b"q\n")
                p.stdin.flush()
                p.stdin.close()
            except (OSError, ValueError):
                pass
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.terminate()      # our own child
                p.wait(10)

    def ask_timed(self, req, timeout=10):
        t0, m0 = time.time_ns(), time.monotonic_ns()
        line = None
        try:
            self.p.stdin.write(req.encode() + b"\n")
            self.p.stdin.flush()
            end = time.monotonic() + timeout
            fd = self.p.stdout.fileno()
            while b"\n" not in self.buf:
                left = end - time.monotonic()
                if left <= 0 or not select.select([fd], [], [], left)[0]:
                    raise OSError("clockd silent")
                chunk = os.read(fd, 4096)
                if not chunk:
                    raise OSError("clockd closed")
                self.buf += chunk
            line, _, self.buf = self.buf.partition(b"\n")
            line = line.decode(errors="replace")
        except (OSError, ValueError, AttributeError):
            self._start()
            return None, t0, time.time_ns(), m0, time.monotonic_ns()
        return line, t0, time.time_ns(), m0, time.monotonic_ns()


def slot_sample(cd, n_probe=5):
    """One 30 s slot: n_probe clock probes, the one with the lowest round trip is kept (the others' asymmetry is the
    larger); then one `h` probe for the host's load and memory.  None when no clock probe or the host probe failed."""
    best = None
    for _ in range(n_probe):
        line, t0, t1, m0, m1 = cd.ask_timed("c")
        w = (line or "").split()
        if len(w) == 3 and w[0] == "CLK" and w[1].isdigit() and w[2].isdigit():
            if best is None or m1 - m0 < best[3] - best[2]:
                best = (t0, t1, m0, m1, int(w[1]), int(w[2]))
    if best is None:
        return None
    line = cd.ask_timed("h")[0]
    w = (line or "").split()
    if len(w) < 8 or w[0] not in HOST_TAGS:
        return None             # the slot's sample is dropped, not half-filled
    return {"t_u0": best[0], "t_u1": best[1], "m_u0": best[2], "m_u1": best[3], "mono": best[4], "real": best[5],
            "load1": float(w[3]), "memavail_kb": int(w[4]), "swapfree_kb": int(w[5]), "pswpin": int(w[6]), "pswpout": int(w[7])}


BENCH_GUEST_MB = 2048       # R2: the guest's -m, the M of the host rules
BENCH_GUEST_T = 2           # R2: its vCPUs, the T of the host rules


def host_limits(path=None):
    """LOAD_MAX, MEM_FREE_MIN_KB and DISK_FREE_MIN_KB of this host's file harness/hosts/<hostname -s>.conf (the host rules's
    numbers; hostlimits.sh reads the same file).  None when the file or a key is missing."""
    path = path or os.path.join(HARNESS, "hosts", "%s.conf" % os.uname().nodename.split(".")[0])
    v = {}
    try:
        for ln in open(path):
            m = re.fullmatch(r"([A-Z_]+)=([0-9]+)\s*", ln)
            if m:
                v[m.group(1)] = int(m.group(2))
    except OSError:
        return None
    keys = ("LOAD_MAX", "MEM_FREE_MIN_KB", "DISK_FREE_MIN_KB")
    return {k: v[k] for k in keys} if all(k in v for k in keys) else None


def box_gate_ok(s, lim):
    """Box rule 4 for the BENCH guest (R5): load1 + T <= LOAD_MAX, MemAvailable - M >= MEM_FREE_MIN_KB, /home free >= DISK_FREE_MIN_KB
    (the probe's free GiB, floored: >= 100 GiB iff >= 104857600 kB)."""
    return (s is not None and lim is not None and s["load1"] + BENCH_GUEST_T <= lim["LOAD_MAX"]
            and s["memavail_kb"] - BENCH_GUEST_MB * 1024 >= lim["MEM_FREE_MIN_KB"]
            and s.get("root_g", 0) * 1048576 >= lim["DISK_FREE_MIN_KB"])


def gate(max_wait_min):
    """Host gate (DESIGN section 6): MemAvailable > 6 GB, load1 < 12, / >= 50 GB, /mnt/c >= 20 GB, else wait 60 s.  (PUBBENCH_HOST=local): the host rules instead (box_gate_ok), never the remote bench host's numbers; run.sh's hold checks it again (hostlimits)."""
    t_end = time.time() + max_wait_min * 60
    lim = host_limits() if LOCAL else None
    if LOCAL and lim is None:
        print("PUBBENCH-GATE SETUP-FAIL: no LOAD_MAX/MEM_FREE_MIN_KB/DISK_FREE_MIN_KB in this host's harness/hosts file", flush=True)
        return None
    while True:
        s = probe(disk=True)
        if LOCAL:
            if box_gate_ok(s, lim):
                return s
        elif s and s["memavail_kb"] > 6 * 1048576 and s["load1"] < 12 and s.get("root_g", 0) >= 50 and s.get("c_g", 0) >= 20:
            return s
        print("PUBBENCH-GATE wait 60 s: %s" % (json.dumps(s) if s else "probe failed"), flush=True)
        if time.time() > t_end:
            return None
        time.sleep(60)


def clock_line(info, k2=None):
    """The clock values of a run as one printable line (K0, controller's monotonic rate b, K1, the K3' pair (information, never
    judged), controller's recorded realtime corrections)."""
    k1 = info["k1"]
    return "clock_rule=A2 K0_s=%s u7_mono_rate=%s K1=%s K3_max_e_s=%s K3_bound_s=%s (information) ctl_corrections=%s kept=%d span_s=%.0f" % (
        "%.4f" % info["k0"] if info["k0"] is not None else "none", "%.5f" % info["b"] if info["b"] is not None else "none",
        "none" if k1 is None else ("n/a (span < %d s)" % K1_MIN_SPAN_S if k1 == "n/a" else "%.5f" % k1),
        "%.4f" % info["e"] if info["e"] is not None else "none", "%.4f" % info["bound"] if info["bound"] is not None else "none",
        ";".join("ctl correction %.3f s at pair %d" % x for x in info["corrections"]) or "none", info["kept"], info["span"])


DRY_MIN_KEPT = 50
DRY_MIN_SPAN_S = 1500
GATE_WAIT_MIN = 60


def dry_verdict(samples, restarts):
    """The dry run's verdict lines: K0 and K1 each PASS or FAIL (K2 needs a guest; K3' is information), then PASS, FAIL or
    SETUP-FAIL.  SETUP-FAIL, not PASS, when the run cannot show what the rule needs: fewer than 50 kept samples, a U span under 1500 s,
    a sample without m_u0, or no K1 judgement."""
    info = clock_info(samples)
    k1, k3, kept, k0 = clock_k1_k3(samples)
    bad = clock_verdict(k1, 1.0, k0)
    fl = lambda p: "FAIL" if any(x.startswith(p) for x in bad) else "PASS"
    out = ["PUBBENCH-CLOCKDRY verdict K0 %s K1 %s (K2 needs a guest: not part of the dry run; K3' is information, see the clock line)" % (
        fl("K0"), fl("K1"))]
    pre = []
    if kept < DRY_MIN_KEPT:
        pre.append("kept %d < %d" % (kept, DRY_MIN_KEPT))
    if info["span"] < DRY_MIN_SPAN_S:
        pre.append("span %.0f s < %d s" % (info["span"], DRY_MIN_SPAN_S))
    if any("m_u0" not in x for x in samples):
        pre.append("a sample without m_u0")
    if k1 == "n/a":
        pre.append("K1 not judged")
    if pre:
        out.append("PUBBENCH-CLOCKDRY SETUP-FAIL: %s" % "; ".join(pre))
    else:
        out.append("PUBBENCH-CLOCKDRY %s %s clockd_restarts=%d" % ("FAIL" if bad else "PASS", " ".join(bad) or "no D4", restarts))
    return out


def cmd_clockdry(args):
    g0 = gate(GATE_WAIT_MIN)         # limits first; another project first: a wait is not a failure
    if g0 is None:
        print("PUBBENCH-CLOCKDRY GATE-TIMEOUT: limits kept the dry run waiting over %d min" % GATE_WAIT_MIN, flush=True)
        return 3
    end = time.monotonic() + args.minutes * 60
    samples = []
    n = 0
    cd = ClockD()
    try:
        while True:
            t_slot = time.monotonic()
            s = slot_sample(cd)
            n += 1
            if s:
                samples.append(s)
                print("PUBBENCH-CLOCKDRY-SAMPLE n=%d rtt=%.3f kept=%d mono=%d real=%d umid=%d mmid=%d off_s=%.6f load1=%.2f" % (
                    n, sample_rtt(s), len(kept_samples([s])), s["mono"], s["real"], umid(s), mmid(s), (s["real"] - umid(s)) / 1e9,
                    s["load1"]), flush=True)
            else:
                print("PUBBENCH-CLOCKDRY-SAMPLE n=%d probe failed" % n, flush=True)
            if time.monotonic() >= end:
                break
            time.sleep(max(0.0, 30 - (time.monotonic() - t_slot)))
    finally:
        cd.close()
    info = clock_info(samples)
    rtts = [sample_rtt(x) for x in samples]
    print("PUBBENCH-CLOCKDRY probes=%d kept=%d dropped=%d rtt_min=%.3f rtt_max=%.3f %s clockd_restarts=%d" % (
        len(samples), info["kept"], len(samples) - info["kept"], min(rtts) if rtts else -1, max(rtts) if rtts else -1,
        clock_line(info), cd.restarts), flush=True)
    for line in dry_verdict(samples, cd.restarts):
        print(line, flush=True)
    return 0


# ---- one run ----


def now_stamp():
    return time.strftime("%Y%m%d-%H%M%S", time.gmtime())


# ---- the run manifest: what ran, copied from the logs; a missing key is D6 ----

TEMPLATE_MKFS = "mke2fs 1.47.3 on ctl, -F -q -E lazy_itable_init=0,lazy_journal_init=0"
# the initramfs is pinned by its content (initramfs_content_sha256, mkinitramfs.sh's content lines); the archive's own sha256
# (initramfs_sha256, new on every build: newc stores mtimes) stays a recorded field that nothing compares.
SHA_KEYS = {"bzImage": "bzimage_sha256", "cpte-provisioner": "provisioner_sha256", "template": "template_sha256",
            "initramfs": "initramfs_sha256", "initramfs_content": "initramfs_content_sha256", "pubgen": "pubgen_sha256",
            "qemu": "qemu_sha256"}      # remote-run.sh's local mode prints PUBBENCH-SHA qemu (the remote bench host's log has no such line)
VER_KEYS = {"qemu": "qemu_version", "host_kernel": "host_kernel", "host_thp": "host_thp", "host_thp_defrag": "host_thp_defrag",
            "host_io_sched": "host_io_sched", "host_disk": "host_disk", "harness_sha": "harness_sha_benchhost", "gcc": "gcc", "busybox": "busybox"}
MANIFEST_REQUIRED = ["bzimage_sha256", "provisioner_sha256", "template_sha256", "initramfs_sha256", "initramfs_content_sha256",
                     "pubgen_sha256", "swap_bytes",
                     "qemu_line", "qemu_version", "host_kernel", "host_thp", "host_thp_defrag", "host_io_sched",
                     "harness_sha_benchhost", "harness_sha_ctl", "gcc", "busybox"]


def harness_sha_here():
    """This clone's HEAD, with -dirty when its work tree differs from it."""
    rc, out = run_cmd(["git", "-C", HARNESS, "rev-parse", "HEAD"])
    if rc != 0:
        return ""
    sha = out.strip()
    rc, st = run_cmd(["git", "-C", HARNESS, "status", "--porcelain"])
    return sha + "-dirty" if rc != 0 or st.strip() else sha


def manifest_of(texts, ctl_sha):
    """The manifest fields found in the remote bench host's remote log and the run's guest log (the PUBBENCH-SHA, -VER, -SWAP-BYTES
    and -QEMU lines), and the keys of MANIFEST_REQUIRED that are absent."""
    m = {"template_mkfs": TEMPLATE_MKFS, "harness_sha_ctl": ctl_sha or ""}
    for text in texts:
        for line in deinterleave(text).splitlines():
            i = line.find("PUBBENCH-")
            if i < 0:
                continue
            line = line[i:].rstrip()
            tag, _, rest = line.partition(" ")
            name, _, val = rest.partition(" ")
            val = val.strip()
            if tag == "PUBBENCH-SHA" and name in SHA_KEYS and re.fullmatch(r"[0-9a-f]{64}", val):
                m[SHA_KEYS[name]] = val
            elif tag == "PUBBENCH-VER" and name in VER_KEYS and val:
                m[VER_KEYS[name]] = val
            elif tag == "PUBBENCH-SWAP-BYTES" and name.isdigit():
                m["swap_bytes"] = int(name)
            elif tag == "PUBBENCH-QEMU" and rest:
                m["qemu_line"] = rest
    return m, [k for k in MANIFEST_REQUIRED if not m.get(k)]


def manifest_infra(missing):
    """The D6 reasons for a manifest with missing keys."""
    return ["manifest incomplete: %s" % ",".join(missing)] if missing else []


def csv_append(path, rowd):
    """Append a row. A file whose last header differs from this row's columns gets a new header line first,
    so a row never sits under another run's column names (a pre-fix header misaligned smoke rows)."""
    cols = list(rowd)
    last = None
    if os.path.exists(path):
        with open(path, newline="") as f:
            for r in csv.reader(f):
                if r and r[0] == "run_id":
                    last = r
    with open(path, "a", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        if last != cols:
            w.writerow(cols)
        w.writerow([rowd[c] for c in cols])


# the run timeout by case, seconds.  A main or A run is 3 h of work on the remote bench host (phase 5 alone can take an
# hour); B and smoke are shorter.  An explicit --timeout wins.
DEFAULT_TIMEOUT = {"main": 10800, "A": 10800, "B": 7200, "smoke": 7200}


def default_timeout(case, explicit=None):
    return explicit if explicit else DEFAULT_TIMEOUT[case]


# (trial, not for merge): the kernel and lane override.  Each variable, when set in the environment, is validated
# and goes on the remote command line in front of remote-run.sh, which uses it in place of its default (PUBLIC.pins):
# PUBBENCH_LANE (default pubbench: the remote bench host lane, BENCH_LANE, and its tree <kernel-tree>), PUBBENCH_KBUILD (the build dir of
# the bzImage there; pin kbuild), PUBBENCH_BZ_SHA (that bzImage's sha256; pin bzimage_sha256), PUBBENCH_KSHA (EXPECT_KERNEL;
# pin kernel_commit's 12 hex).  With none set, the remote command and the BENCH_LANE are what they were before.  A set passes all
# of them from its SET line (ProdHooks.set_env).
# PUBBENCH_PR_SHA and PUBBENCH_TPL_SHA (the provisioner and template pins, default PUBLIC.pins') and
# PUBBENCH_START_BY (the remote bench host CLOCK_MONOTONIC ns by which remote-run.sh must have started: the driver gate's probe + 120 s).
KOVR = (("PUBBENCH_LANE", r"[A-Za-z0-9]+"), ("PUBBENCH_KBUILD", r"[A-Za-z0-9-]+"),
        ("PUBBENCH_BZ_SHA", r"[0-9a-f]{64}"), ("PUBBENCH_KSHA", r"[0-9a-f]{12}"),
        ("PUBBENCH_PR_SHA", r"[0-9a-f]{64}"), ("PUBBENCH_TPL_SHA", r"[0-9a-f]{64}"), ("PUBBENCH_START_BY", r"[0-9]{1,19}"),
        # the bench host: a timed run asks run.sh for the hold of a socket and its SSD (hostlimits.sh; only a slots-mode host such as
        # the bench host has one: another host refuses it with SETUP-FAIL).  remote-run.sh passes its environment on to run.sh.
        ("HOLD_TIMED", r"socket[01]"))


def kernel_override(env):
    """The override variables set in env, each checked against its pattern ({} when none is set); a bad value raises ValueError."""
    o = {}
    for name, pat in KOVR:
        if name in env:
            if not re.fullmatch(pat, env[name]):
                raise ValueError("%s=%r does not match %s" % (name, env[name], pat))
            o[name] = env[name]
    return o


def remote_command(runid, arm, case, block, seed, timeout, cmdline_extra, ovr):
    """The command `the bench-host script run` executes on the remote bench host; ovr = kernel_override."""
    remote = "harness/pubbench/remote-run.sh %s %d %s %d %d %d" % (runid, arm, case, block, seed, timeout)
    if ovr:
        remote = "%s %s" % (" ".join("%s=%s" % (k, ovr[k]) for k, _ in KOVR if k in ovr), remote)
    if cmdline_extra:
        remote = "PUBBENCH_CMDLINE_EXTRA=%s %s" % (json.dumps(cmdline_extra), remote)
    return remote


# remote-run.sh's own D2 watch (exit 5) prints this line when it stops the guest job group
ABORT_D2_RE = re.compile(r"^PUBBENCH-ABORT D2 MemAvailable (\d+) kB < (\d+) kB at (\d+) s", re.M)
JOB_ENDED_RE = re.compile(r"^PUBBENCH-JOB ended after (\d+) s", re.M)


def attempt_early(rc, mon_early, *texts):
    """The early stop of an attempt (amendment 5 END `early=`): D2-remote@<s> when remote-run.sh's D2 watch stopped the guest (its
    `PUBBENCH-ABORT D2` line in the driver or remote log, or exit 5), else the driver's own certain rule (mon_early, or None).
    The driver's rule, when it fired too, is kept in the values text."""
    m = next((x for x in (ABORT_D2_RE.search(t or "") for t in texts) if x), None)
    if m or rc == 5:
        if m:
            t_s, values = float(m.group(3)), "MemAvailable %s kB < %s kB (remote-run.sh)" % (m.group(1), m.group(2))
        else:
            j = next((x for x in (JOB_ENDED_RE.search(t or "") for t in texts) if x), None)
            t_s, values = float(j.group(1)) if j else 0.0, "remote-run.sh exit 5 without its ABORT line"
        if mon_early:
            values += "; the driver's own stop: %s" % early_text(mon_early["rule"], mon_early["t_s"])
        return {"rule": "D2-remote", "t_s": t_s, "values": values}
    return mon_early


JOB_GROUP_RE = re.compile(r"^PUBBENCH-JOB group ", re.M)


def job_started_of(*texts):
    """the guest job started iff remote-run.sh's `PUBBENCH-JOB group` line is in the fetched remote log or in the
    driver log (the same remote output, read live): a failed log fetch after a guest ran does not make the attempt a NOSTART."""
    return any(JOB_GROUP_RE.search(t or "") for t in texts)


# a local run is a run only when its guest log shows the BENCH hold's start record and QEMU's start (benchfilt.py's
# first sample, written once QEMU's pidfile names a live process).  run.sh writes the guest log only after the hold, the dd and the
# gate; remote-run.sh's refusals (hold lock busy, disk or template check, dd, an artefact pin) come before it.
QEMU_START_RE = re.compile(r"^PUBBENCH-HOSTV t_ns=\d+ tag=start pid=\d+ ", re.M)
HOLD_START_RE = re.compile(r"^PUBBENCH-HOLD start t=\d+ ", re.M)
# an artefact pin that does not match, or a pin the run needs that is PENDING or missing (remote-run.sh check_sha, pins_used): a rig
# fault, halted as STOP-IDENTITY, never retried
PIN_FAIL_RE = re.compile(r"PUBBENCH: SETUP-FAIL (?:pin \S+ (?:PENDING|missing)\b|\S+ sha256 differs)")
NODE_BUSY_RE = re.compile(r"^PUBBENCH-NODE-BUSY (.*)$", re.M)      # run.sh's last node check (set mode)
NOTRUN_WHY_RE = re.compile(r"(PUBBENCH: SETUP-FAIL .*|PUBBENCH: lock .*|PUBBENCH-ABORT .*|run\.sh: SETUP-FAIL .*|SETUP-FAIL: .*|"
                           r"hostlimits: .*SETUP-FAIL.*)$", re.M)


def qemu_started(text):
    """(started, what is missing) of a local run's guest log text"""
    miss = [w for w, rx in (("no PUBBENCH-HOLD start record", HOLD_START_RE), ("no QEMU start sample", QEMU_START_RE))
            if not rx.search(text or "")]
    return not miss, "; ".join(miss) if text else "no guest log"


def early_stop_on(args):
    """whether run_attempt runs the host-side early stop: `set run` always (its attempt arguments set early_stop),
    a plain `run` only with --early-stop."""
    return bool(getattr(args, "early_stop", False))


def live_feed(mon, lines, prog):
    """The driver log's new complete lines into the early-stop monitor.  `PUBBENCH-JOB group` marks the guest job
    started (prog["job_started"]).  from `PUBBENCH-JOB ended` on (prog["job_ended"]) nothing goes to the monitor: the
    lines after it (run.sh's tail, guest console text) are no live input of the stop, and an ended job has nothing to stop.
    Returns prog["job_ended"]."""
    for line in lines:
        if line.startswith("PUBBENCH-JOB group "):
            prog["job_started"] = True
        if line.startswith("PUBBENCH-JOB ended"):
            prog["job_ended"] = True
        if not prog.get("job_ended"):
            mon.add_hostcpu(line + "\n")
    return bool(prog.get("job_ended"))


def csv_target(args, status, default):
    """(amendment 5 "kept rows go to logs/set-<setid>.csv"): with args.csv_discarded set (the set driver), a row whose
    status is not kept goes there; plain `run` writes every row to its csv, as before (compare drops rows by status)."""
    alt = getattr(args, "csv_discarded", None)
    return default if not alt or status in ("MEASURED", "RESULT") else alt


class StopRequester:
    """the early stop's request to remote-run.sh, asked again every STOP_RETRY_S until one call returns 0 (the
    the remote bench host has the request) or close (the run ended).  It runs beside the sampling loop, so a slow ssh does not stop the samples."""

    def __init__(self, runid, lane, req=None, retry_s=None, out=None):
        self.runid, self.lane, self.req = runid, lane, req or request_stop
        self.retry_s = STOP_RETRY_S if retry_s is None else retry_s
        self.out = out if out is not None else sys.stdout
        self.tries, self.acked, self._ev = [], False, threading.Event()
        self._th = threading.Thread(target=self._loop, daemon=True)
        self._th.start()

    def _loop(self):
        while not self._ev.is_set():
            rc = self.req(self.runid, self.lane)
            self.tries.append(rc)
            print("PUBBENCH-EARLY-STOP-REQUEST %s try=%d rc=%s" % (self.runid, len(self.tries), rc), file=self.out, flush=True)
            if rc == 0:
                self.acked = True
                return
            self._ev.wait(self.retry_s)

    def close(self, wait=5):
        self._ev.set()
        self._th.join(wait)


def run_attempt(args):
    """One attempt: the body of `run`, used by `run` and by `set run` (.6).  Returns (status, rules, reasons, box_s, early):
    status = run_status (MEASURED, DISCARDED, DISCARDED-HOST-IO, RESULT) or SETUP-FAIL / GATE-TIMEOUT / PRINTED (--print-remote);
    local mode also NOTRUN (QEMU never started), STOP-IDENTITY (the disk or an artefact pin), STOP-SLICE, and
    SETUP-FAIL with the reason "node busy ..." (args.set_node_check, run.sh's node check just before QEMU);
    args.progress (dict) gets "row", the CSV row written;
    rules = the names of the rules that fired, reasons = "rule (values)" texts, box_s = the box seconds, early = "rule@t" or None.
    args.runid (optional) names the run; args.pre_gated skips the gate (the set driver has run it); args.set_id and args.attempt
    are recorded in the manifest; args.kernel_env (dict) is added to the environment of the kernel override."""
    arm = int(args.arm)
    case = args.case
    smoke = args.smoke or case == "smoke"
    if smoke:
        case = "smoke"
    args.timeout = default_timeout(case, args.timeout)
    block = int(args.block)
    seed = int(os.environ.get("PUBBENCH_SEED", SEED_DEFAULT))
    s_b = workload_seed(seed, CASE_ID[case], block)
    runid = getattr(args, "runid", None) or "pb-%s-b%d-a%d-%s%s" % (case, block, arm, now_stamp(), "-smoke" if smoke else "")
    if args.runid_suffix and not getattr(args, "runid", None):
        runid += "-" + args.runid_suffix
    try:
        ovr = kernel_override(dict(os.environ, **(getattr(args, "kernel_env", None) or {})))
    except ValueError as e:
        print("PUBBENCH-RESULT-RUN %s SETUP-FAIL: %s" % (runid, e))
        return "SETUP-FAIL", [], [str(e)], 0, None
    lane = ovr.get("PUBBENCH_LANE", "pubbench")
    probe_s = getattr(args, "probe_part_s", None)          # probe: `probe` is a gate-only boot that goes on to the three parts
    gate_only = bool(getattr(args, "gate_only", False)) or bool(probe_s)
    aio = os.environ.get("PUBBENCH_AIO") or "threads"
    # slice: PUBBENCH_SLICE_NS (local mode; unset or 0 = the default slice, nothing is set): 100000..100000000 ns, the
    # range the kernel does not clamp, and the pin vcpu_slice_ns when BENCH.pins has one
    slice_env = os.environ.get("PUBBENCH_SLICE_NS") or "0"
    slice_why = None
    if not slice_env.isdigit() or (int(slice_env) and not SLICE_MIN_NS <= int(slice_env) <= SLICE_MAX_NS):
        slice_why = "PUBBENCH_SLICE_NS=%s: want 0 (the default slice) or %d..%d ns" % (slice_env, SLICE_MIN_NS, SLICE_MAX_NS)
    elif LOCAL and int(slice_env):
        pin = read_public_pins()[0].get("vcpu_slice_ns")
        if pin is not None and pin != str(int(slice_env)):
            slice_why = "PUBBENCH_SLICE_NS=%s differs from the pin vcpu_slice_ns=%s of %s" % (slice_env, pin, os.path.basename(DEFAULT_PINS))
    if probe_s and not slice_why and int(slice_env) == 0:
        slice_why = "probe: PUBBENCH_SLICE_NS (condition B) is not set"
    if slice_why or (slice_env.isdigit() and int(slice_env) and not LOCAL):
        why = slice_why or "PUBBENCH_SLICE_NS is a local-mode setting (PUBBENCH_HOST=local)"
        print("PUBBENCH-RESULT-RUN %s SETUP-FAIL: %s" % (runid, why))
        return "SETUP-FAIL", [], ["PUBBENCH_SLICE_NS"], 0, None
    if LOCAL and aio not in ("threads", "native"):
        print("PUBBENCH-RESULT-RUN %s SETUP-FAIL: PUBBENCH_AIO=%s: want threads or native" % (runid, aio))
        return "SETUP-FAIL", [], ["PUBBENCH_AIO"], 0, None
    if gate_only and not LOCAL:
        print("PUBBENCH-RESULT-RUN %s SETUP-FAIL: --gate-only is a local-mode boot (PUBBENCH_HOST=local)" % runid)
        return "SETUP-FAIL", [], ["--gate-only"], 0, None
    if args.print_remote:
        # the command this run would send, and nothing else (no gate, no ssh, no file)
        print("PUBBENCH-REMOTE-CMD BENCH_LANE=%s %s%s" % (lane, ("PUBBENCH_GATE_ONLY=1 " + ("PUBBENCH_PROBE_S=%d " % probe_s if probe_s else "")) if gate_only else "", remote_command(runid, arm, case, block, seed, args.timeout,
                                                                           args.arm_cmdline_extra, ovr)))
        return "PRINTED", [], [], 0, None
    logname = "pubbench-" + runid
    manifest = os.path.join(LOGS, "pubbench-run-%s.json" % runid)
    # the bench host rows go to their own CSVs, never into the remote bench host's
    csvpath = args.csv or os.path.join(LOGS, ("pubbench-bench-smoke.csv" if smoke else "pubbench-bench-runs.csv") if LOCAL else
                                       ("pubbench-smoke.csv" if smoke else "pubbench-runs.csv"))
    man = {"run_id": runid, "arm": arm, "case": case, "block": block, "seed": seed, "s_b": s_b, "smoke": smoke,
           "started": now_stamp(), "arm_cmdline_extra": args.arm_cmdline_extra}
    if LOCAL:
        man["host"] = "local"       # recorded only in local mode, so a remote bench host manifest is unchanged
        man["aio"] = os.environ.get("PUBBENCH_AIO") or "threads"        # 
        if getattr(args, "gate_only", False):
            man["gate_only"] = True
        man["vcpu_slice_ns"] = int(slice_env)           # slice: 0 = the default slice
        if probe_s:
            man["probe_part_s"] = probe_s
    if ovr:
        man["kernel_override"] = ovr      # recorded only when set, so a run without the variables is unchanged
    print("PUBBENCH-RUN %s arm=%d case=%s block=%d seed=%d s_b=%d smoke=%d" % (runid, arm, case, block, seed, s_b, smoke), flush=True)
    g0 = {} if getattr(args, "pre_gated", False) else gate(args.max_wait)
    if g0 is None:
        man["result"] = "GATE-TIMEOUT"
        json.dump(man, open(manifest, "w"), indent=1)
        print("PUBBENCH-RESULT-RUN %s GATE-TIMEOUT: limits kept the run waiting over %d min" % (runid, args.max_wait))
        return "GATE-TIMEOUT", [], ["gate"], 0, None
    remote = remote_command(runid, arm, case, block, seed, args.timeout, args.arm_cmdline_extra, ovr)
    if gate_only:
        remote = "PUBBENCH_GATE_ONLY=1 " + ("PUBBENCH_PROBE_S=%d " % probe_s if probe_s else "") + remote      # remote-run.sh adds pub_gateonly=1 (and pub_probe=) to the cmdline
    cmd = ["bash", SH_BENCHHOST, "run", remote]
    drv_log = os.path.join(LOGS, "%s-drv.log" % logname)
    samples = []
    infra = []
    t_start = time.time()
    cd = ClockD(lane)
    prog = getattr(args, "progress", None)
    if prog is None:
        prog = {}
    prog["remote_sent"] = True          # from here an exception may leave a remote job behind
    with open(drv_log, "w") as dl:
        cenv = dict(os.environ, BENCH_LANE=lane)
        if LOCAL and getattr(args, "set_node_check", False):
            cenv["PUBBENCH_SET_NODECHECK"] = "1"        # run.sh checks the node once more, just before QEMU
        child = subprocess.Popen(cmd, stdout=dl, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=cenv)
        man["driver_pid"] = child.pid
        nxt = time.time()
        mon, tail, early = EarlyStop(), LogTail(drv_log), None      # the host-side early stop (2.6)
        use_mon = early_stop_on(args)           # `set run` always, plain `run` only with --early-stop
        job_ended, stopper = False, None
        prog["job_ended"] = False
        while child.poll() is None:
            if time.time() >= nxt:
                s = slot_sample(cd)
                nxt = time.time() + 30
                if s:
                    samples.append(s)
                    print("PUBBENCH-HOST n=%d min_rtt=%.3f load1=%.2f memavail_kb=%d pswpout=%d" % (
                        len(samples), sample_rtt(s), s["load1"], s["memavail_kb"], s["pswpout"]), flush=True)
                    if not job_ended:
                        mon.add_sample(s)
            job_ended = live_feed(mon, tail.new_lines(), prog) or job_ended
            if use_mon and early is None and mon.certain():
                rule, t_s, values = mon.certain()
                early = {"rule": rule, "t_s": round(t_s, 2), "values": values}
                man["early_stop"] = early
                print("PUBBENCH-EARLY-STOP %s %s t=%.2f %s" % (runid, rule, t_s, values), flush=True)
                stopper = StopRequester(runid, lane)      # asked again until the remote bench host has it
            if time.time() - t_start > args.timeout + DRIVER_SLACK_S:
                infra.append("timeout: the run exceeded %d s (+%d s of slack) on the driver side" % (args.timeout, DRIVER_SLACK_S))
                break
            time.sleep(1)
        if stopper:
            stopper.close()
            man["early_stop_requests"] = stopper.tries
        s = slot_sample(cd)      # one last sample, so even a run shorter than 30 s has two for K0 and K1
        if s:
            samples.append(s)
        cd.close()
        if child.poll() is None:
            # we started this child: stop it by its own pid (the remote side stops its own group on the timeout).  the
            # remote job may still run, so the END carries check=1 (prod_res) and the next START waits for its guest check.
            man["driver_stopped_child"] = True
            child.terminate()
            try:
                child.wait(30)
            except subprocess.TimeoutExpired:
                child.kill()
        rc = child.returncode
    drv_text = open(drv_log, errors="replace").read()
    if job_started_of(drv_text):
        prog["job_started"] = True          # the lines after the last poll
    man["driver_rc"] = rc
    print("PUBBENCH-DRIVER rc=%s after %.0f s (box-time only)" % (rc, time.time() - t_start), flush=True)
    # fetch the remote bench host logs
    rcl, outl = run_cmd(["bash", SH_BENCHHOST, "logs", logname], timeout=300, env={"BENCH_LANE": lane})
    fetched = LOGS if LOCAL else os.path.join(LOGS, "benchhost")      # a local run's logs are written in LOGS
    files = sorted(f for f in os.listdir(fetched) if f.startswith(logname)) if os.path.isdir(fetched) else []
    guest_logs = [f for f in files if re.fullmatch(r"\d{8}-\d{6}-\w{8}\.log", f[len(logname) + 1:])]
    clkf = [f for f in files if f.endswith(".clk")]
    text = ""
    if guest_logs:
        text = open(os.path.join(fetched, guest_logs[-1]), errors="replace").read()
    else:
        infra.append("no guest log came back from the BENCHHOST (QEMU did not start or the log fetch failed)")
    g = parse_guest(text)
    clk, clk_lines = [], []
    if clkf:
        for line in open(os.path.join(fetched, clkf[-1])):
            clk_lines.append(line)
            w = line.split()
            if len(w) >= 3 and w[0] == "PUBBENCH-CLK" and w[-1].isdigit() and w[-2].isdigit():
                clk.append((int(w[-2]), int(w[-1])))
    if g["setup_fail"] and not (arm == 4 and any("pubbench arm 4" in x for x in g["setup_fail"])):
        # a SETUP-FAIL that is not arm 4's own kernel-caused precondition is the harness's (D6); the R6-INERT counter-case
        # reaches here on purpose (arm 1 with cpte=on) and is reported as the SETUP-FAIL line
        man["setup_fail"] = g["setup_fail"][:3]
        for sf in g["setup_fail"][:3]:
            print("PUBBENCH-SETUP-FAIL %s %s" % (runid, sf))
        if not args.arm_cmdline_extra:
            infra.append("harness SETUP-FAIL: %s" % g["setup_fail"][0])
    rem = os.path.join(fetched, logname + "-remote.log")
    rem_text = open(rem, errors="replace").read() if os.path.exists(rem) else ""
    if LOCAL:
        # the data disk is not the pinned one (remote-run.sh's check before the hold, or run.sh's around its
        # in-place write): no QEMU ran.  G: a pre disk gate FAIL ended the run before set-up.  Neither is an attempt.
        sid = next((l.strip() for l in (rem_text + "\n" + drv_text).splitlines() if "PUBBENCH-STOP-IDENTITY " in l), None)
        if not sid:         # an artefact pin that does not match halts like a disk-identity failure
            pm = PIN_FAIL_RE.search(rem_text + "\n" + drv_text)
            sid = pm.group(0) if pm else None
        # benchfilt.py found the slice not what was asked and stopped this run's QEMU before phase 1
        ssl = next((l[l.find("PUBBENCH-STOP-SLICE "):].strip() for l in text.splitlines() if "PUBBENCH-STOP-SLICE " in l), None)
        if ssl and not sid:
            man.update({"status": "STOP-SLICE", "reason": ssl, "box_seconds": round(time.time() - t_start)})
            json.dump(man, open(manifest, "w"), indent=1)
            print("PUBBENCH-RESULT-RUN %s %sSTOP-SLICE: %s (not an attempt)" % (runid, "SMOKE " if smoke else "", ssl))
            return "STOP-SLICE", [], [ssl], man["box_seconds"], None
        gpre = next((x for x in g["setup_fail"] if "pubbench disk gate pre" in x), None)
        if gate_only and not sid:
            # a gate-only boot ends after the pre gate (bench-run.sh's GATE-ONLY line); its lines are the result
            ge = [l[l.find("PUBBENCH-"):].strip() for l in text.splitlines()
                  if l[max(l.find("PUBBENCH-"), 0):].startswith(("PUBBENCH-DISKGATE", "PUBBENCH-GATE-ONLY", "PUBBENCH-AIO"))]
            for l in ge:
                print(l)
            if probe_s:
                # probe: the slice lines, the block lines and the judge
                pl = [l[l.find("PUBBENCH-"):].strip() for l in text.splitlines()
                      if l[max(l.find("PUBBENCH-"), 0):].startswith(("PUBBENCH-SLICE ", "PUBBENCH-PROBE-CONF", "PUBBENCH-PROBE-BLOCK",
                                                                    "PUBBENCH-PROBE-SLICE", "PUBBENCH-PROBE-PART-END", "PUBBENCH-PROBE end"))]
                for l in pl:
                    print(l)
                jl, jv = probe_judge(text)
                for l in jl:
                    print(l)
                st = "PROBE-" + jv
                man.update({"probe_lines": pl, "probe_judge": jl, "probe_verdict": jv, "status": st, "reason": jl[-1],
                            "gate_lines": ge, "box_seconds": round(time.time() - t_start)})
                json.dump(man, open(manifest, "w"), indent=1)
                print("PUBBENCH-RESULT-RUN %s %s: %s (not an attempt)" % (runid, st, jl[-1]))
                return ("SETUP-FAIL" if jv == "SETUP-FAIL" else st), [], [jl[-1]], man["box_seconds"], None
            end = next((l for l in ge if l.startswith("PUBBENCH-GATE-ONLY end ")), None)
            st = "GATE-ONLY" if end else "SETUP-FAIL"
            why = end or "the gate-only boot printed no PUBBENCH-GATE-ONLY end line"
            man.update({"status": st, "reason": why, "gate_lines": ge, "box_seconds": round(time.time() - t_start)})
            json.dump(man, open(manifest, "w"), indent=1)
            print("PUBBENCH-RESULT-RUN %s %s%s: %s (not an attempt)" % (runid, "SMOKE " if smoke else "", st, why))
            return st, [], [why], man["box_seconds"], None
        started, missing = qemu_started(text)
        if not sid and not started:
            # QEMU never started (a refusal before it, or run.sh's last node check): not a run, never DISCARDED-INVALID.
            # the node check's refusal is SETUP-FAIL "node busy ..." (the set driver pauses on it); the rest is NOTRUN.
            nb = NODE_BUSY_RE.search(text)
            wm = NOTRUN_WHY_RE.search(rem_text + "\n" + drv_text + "\n" + text)
            st = "SETUP-FAIL" if nb else "NOTRUN"
            why = ("node busy " + nb.group(1).strip()) if nb else "QEMU did not start (%s)%s" % (missing, ": " + wm.group(1).strip() if wm else "")
            man.update({"status": st, "reason": why, "job_started": job_started_of(rem_text, drv_text), "driver_rc": rc,
                        "box_seconds": round(time.time() - t_start)})
            json.dump(man, open(manifest, "w"), indent=1)
            print("PUBBENCH-RESULT-RUN %s %s%s: %s (not an attempt)" % (runid, "SMOKE " if smoke else "", st, why))
            return st, [], [why], man["box_seconds"], None
        if sid or gpre:
            st = "STOP-IDENTITY" if sid else "SETUP-FAIL"
            man.update({"status": st, "reason": sid or gpre, "box_seconds": round(time.time() - t_start)})
            json.dump(man, open(manifest, "w"), indent=1)
            print("PUBBENCH-RESULT-RUN %s %s%s: %s (not an attempt)" % (runid, "SMOKE " if smoke else "", st, sid or gpre))
            return st, [], [sid or gpre], man["box_seconds"], None
    early = attempt_early(rc, early, drv_text, rem_text)      # 
    if early and early["rule"] == "D2-remote":
        man["early_stop"] = early
        print("PUBBENCH-EARLY-STOP %s D2-remote t=%.2f %s" % (runid, early["t_s"], early["values"]), flush=True)
    mf, mf_missing = manifest_of([rem_text, text], harness_sha_here())
    man.update(mf)
    man["set_id"] = getattr(args, "set_id", None)          # .6
    man["attempt"] = getattr(args, "attempt", None)
    mr = re.search(r"Linux version (\S+)", text)
    man["release"] = mr.group(1) if mr else None
    man["job_started"] = job_started_of(rem_text, drv_text)      # false: QEMU never started (the set driver's NOSTART); 
    if mf_missing and not g["setup_fail"]:       # a SETUP-FAIL run stops before most of these lines; its own reason is reported
        infra.extend(manifest_infra(mf_missing))
    d1v, d1r, d1i = d1_rule(hostcpu_intervals(rem_text))        # the host's CPU outside QEMU, not load1
    l1 = [x["load1"] for x in samples]
    print("PUBBENCH-D1 %s; load1 median %s (information only)" % (d1i, "%.2f" % statistics.median(l1) if l1 else "n/a"), flush=True)
    man["d1"] = d1i
    man["spill_werr"] = g["spill_werr"]       # None = the guest printed no PUBBENCH-SPILL-WERR line
    d7 = d7_rule(rem_text, text, clk_lines)
    print("PUBBENCH-D7 " + d7["text"], flush=True)
    man["d7"] = d7["text"]
    if d1r and not LOCAL:          # in local mode D1 is information only, its missing source too
        infra.append(d1r)
    if d1v:
        infra.append(D1_TAG + d1v)
    if text and "banner" in text.lower() and "mismatch" in text.lower():
        infra.append("banner mismatch")
    infra.extend(log_infra(text, g, rem_text))
    if LOCAL:
        # slice: the set slice, as benchfilt.py read it back
        sl = next((l[l.find("PUBBENCH-SLICE "):].strip() for l in text.splitlines() if "PUBBENCH-SLICE " in l), None)
        man["vcpu_slice_line"] = sl
        if sl:
            print(sl)
        if int(slice_env) and not sl:
            infra.append("PUBBENCH_SLICE_NS=%s was set but the log has no PUBBENCH-SLICE line" % slice_env)
    k1, k3, kept, k0 = clock_k1_k3(samples)
    cinfo = clock_info(samples)
    k2 = clock_k2(clk)
    fired, classes = discard_rules(samples, g, arm, k1, k2, infra, text, k0, rem_text, d7)
    if "timeout-p5" in classes:
        g["result"] = timeout_result(g, case, block, s_b)      # the row of a run that never printed its PUBBENCH-RESULT
    man.update({"clock_rule": CLOCK_RULE, "k1": k1, "k2": k2, "k3_max_e_s": cinfo["e"], "k3_bound_s": cinfo["bound"], "k0_s": k0, "u7_mono_rate": cinfo["b"],
                "ctl_corrections": cinfo["corrections"],
                "clockd_restarts": cd.restarts, "kept_samples": kept, "samples": len(samples),
                "discards": fired, "classes": classes, "box_seconds": round(time.time() - t_start),
                "host_samples": samples, "guest_log": guest_logs[-1] if guest_logs else None})
    print("PUBBENCH-CLOCK %s K2=%s samples=%d clockd_restarts=%d min_rtt_s=%s" % (
        clock_line(cinfo), "%.5f" % k2 if k2 else "none", len(samples), cd.restarts,
        ",".join("%.3f" % sample_rtt(x) for x in samples)))
    status, fired, d17_info, vres = judge_status(fired, classes, LOCAL, text)      # local mode's V1-V6
    if LOCAL:
        print("PUBBENCH-D1-D7-INFO local mode, information only: %s" % ("; ".join("%s (%s)" % x for x in d17_info) or "neither fired"))
        print(vres["line"])
        print(vres["info"])
        sdl = stalldisk(text)
        for l in sdl:
            print(l)
        man["stalldisk"] = sdl
        man.update({"d1_d7_info": d17_info, "valid": vres["line"], "valid_info": vres["info"], "discards": fired})
        logged = [l.strip() for l in text.splitlines() if l.startswith("PUBBENCH-VALID ")]
        if logged and logged[-1] != vres["line"]:
            print("PUBBENCH-VALID-MISMATCH run.sh logged %r; recomputed %r (the recomputed line judges)" % (logged[-1], vres["line"]))
    man["status"] = status
    rowd = None
    if g["result"]:
        rowd = row_of(g, runid, smoke)
        rowd.update({"clock_rule": CLOCK_RULE, "k1": k1 if k1 == "n/a" else ("%.5f" % k1 if k1 else ""), "k2": "%.5f" % k2 if k2 else "",
                     "k0_s": "%.4f" % k0 if k0 is not None else "", "k3_max_e_s": "%.4f" % k3[0] if k3 is not None else "", "k3_bound_s": "%.4f" % k3[1] if k3 is not None else "",
                     "discard": ",".join(x[0] for x in fired), "classes": ",".join(classes), "status": status,
                     "early": early_text(early["rule"], early["t_s"]) if early else "none",
                     "spill_werr": "" if g["spill_werr"] is None else g["spill_werr"]})      # RESPLIT8-EQUIV reads it
        if LOCAL:
            rowd["valid"] = vres["line"][len("PUBBENCH-VALID "):]      # the bench host CSVs only
        cp = csv_target(args, status, csvpath)      # 
        csv_append(cp, rowd)
        prog["row"] = rowd          # the local set driver keeps the row in its END record
        print("PUBBENCH-CSV %s" % cp)
    if fired:
        print("PUBBENCH-%s %s %s" % ("DISCARD" if status in ("DISCARDED", "DISCARDED-HOST-IO", "DISCARDED-INVALID") else "WAIVED", runid,
                                     "; ".join(rule_text(x) for x in fired)))
    json.dump(man, open(manifest, "w"), indent=1)
    if status == "RESULT":
        line = "RESULT never-discard=%s rules-fired=%s" % (",".join(c for c in classes if c in NEVER_DISCARD),
                                                           ",".join(x[0] for x in fired) or "none")
    else:
        line = status
    if smoke:
        line = "SMOKE " + line
    print("PUBBENCH-RESULT-RUN %s %s classes=%s%s" % (runid, line, ",".join(classes) or "none",
                                                      " early=" + early_text(early["rule"], early["t_s"]) if early else ""))
    return (status, [x[0] for x in fired], [rule_text(x) for x in fired], man["box_seconds"],
            early_text(early["rule"], early["t_s"]) if early else None)


def cmd_run(args):
    # STOP-IDENTITY and STOP-SLICE are rig faults the caller must not read as a finished run: the set driver's halt code (4)
    # NOTRUN (local: QEMU never started) is not a run, as SETUP-FAIL
    return {"SETUP-FAIL": 2, "NOTRUN": 2, "GATE-TIMEOUT": 3, "STOP-IDENTITY": 4, "STOP-SLICE": 4}.get(run_attempt(args)[0], 0)


def cmd_probe(args):
    """probe: arm 1, the smoke guest (512 MiB, 2 vCPUs), block 0, gate-only plus the three parts; exit 0 GO, 1 NOGO, 2 SETUP-FAIL"""
    if not LOCAL:
        print("PUBBENCH-PROBE-VERDICT SETUP-FAIL probe is a local-mode boot (PUBBENCH_HOST=local)")
        return 2
    ps = args.probe_part_s
    if ps < 8 or ps % 4:
        print("PUBBENCH-PROBE-VERDICT SETUP-FAIL --probe-part-s %d: want a multiple of 4, at least 8" % ps)
        return 2
    args.arm, args.case, args.block, args.smoke = "1", "smoke", "0", True
    args.timeout = args.timeout or 3 * ps + 900
    args.arm_cmdline_extra, args.csv, args.early_stop, args.gate_only = "", "", False, False
    st = run_attempt(args)[0]
    return {"PROBE-GO": 0, "PROBE-NOGO": 1}.get(st, 2)


# ---- (trial, not for merge): killroom, whether the disk had room left at each OOM kill of an arm 4 guest log ----

KR_FLOOR_MIN = 2 << 30          # the provisioner's FLOOR_MIN (tools/cpte-provisioner/cpte-provisioner.c:146)
KR_ROOM_A = 536870912           # A: two 256 MiB chunks above the floor
KR_ROOM_B_SEGS = 8194           # B: 512 MiB of free 64 KiB segments (2 x CPTE_SEG_NR 4096) beyond CPTE_GC_RESERVE_SEGS 2


def kr_fs_room(s):
    """F(s) = fs_bavail x fs_bsize - max(fs_blocks x fs_bsize / 20, 2 GiB), the provisioner's floor_ok (cpte-provisioner.c:
    1217-1238; ext4 has no pinned groups); None when the sample lacks a statfs key."""
    try:
        bs = int(s["fs_bsize"])
        return int(s["fs_bavail"]) * bs - max(int(s["fs_blocks"]) * bs // 20, KR_FLOOR_MIN)
    except (KeyError, ValueError, TypeError):
        return None


def killroom(text):
    """(kill records, the log's `oom-kill:` line count).  A kill is each unit of rise of vm_oom_kill between consecutive
    PUBBENCH-SAMPLE lines k-1 and k; kills the log shows after the last sample (oom-kill: lines beyond the samples' rise) use
    sample k-1 = the last one only.  Disk room left iff A: min(F(k-1), F(k)) >= KR_ROOM_A (both samples: the fs only fills
    between them), or B: cpte_free_segs(k-1) >= KR_ROOM_B_SEGS (not k: the victim's exit frees segments)."""
    smp = [s for s in parse_guest(text)["samples"] if isinstance(s.get("vm_oom_kill"), int)]
    n_lines = sum(1 for line in text.splitlines() if "oom-kill:" in line)
    pairs = []
    for k in range(1, len(smp)):
        pairs += [(smp[k - 1], smp[k])] * max(0, smp[k]["vm_oom_kill"] - smp[k - 1]["vm_oom_kill"])
    if smp:
        pairs += [(smp[-1], None)] * max(0, n_lines - len(pairs))
    out = []
    for i, (a, b) in enumerate(pairs):
        fa = kr_fs_room(a)
        fb = kr_fs_room(b) if b is not None else None
        if b is None:                       # after the last sample: k-1 only
            ra = fa is not None and fa >= KR_ROOM_A
        else:                               # both samples must show the room; a missing one is no room
            ra = fa is not None and fb is not None and min(fa, fb) >= KR_ROOM_A
        segs = a.get("cpte_free_segs")
        rb = isinstance(segs, int) and segs >= KR_ROOM_B_SEGS
        room = ("A" if ra else "") + ("B" if rb else "")
        t = a.get("t")
        out.append({"i": i + 1, "phase": (b if b is not None else a).get("phase"), "t_prev": t / 1e9 if isinstance(t, int) else None,
                    "F_prev": fa, "F_next": fb, "segs_prev": segs, "room": room or "none"})
    return out, n_lines


def killroom_lines(text):
    kills, n_lines = killroom(text)
    na = lambda v: "NA" if v is None else str(v)
    lines = ["PUBBENCH-KILLROOM i=%d phase=%s t_prev=%s F_prev=%s F_next=%s segs_prev=%s room=%s" % (
        k["i"], na(k["phase"]), "NA" if k["t_prev"] is None else "%.1f" % k["t_prev"], na(k["F_prev"]), na(k["F_next"]),
        na(k["segs_prev"]), k["room"]) for k in kills]
    room = sum(1 for k in kills if k["room"] != "none")
    lines.append("PUBBENCH-KILLROOM-TOTAL kills=%d oom_kill_lines=%d room_kills=%d none=%d match=%d" % (
        len(kills), n_lines, room, len(kills) - room, int(len(kills) == n_lines)))
    return kills, n_lines, lines


def cmd_killroom(args):
    kills, n_lines, lines = killroom_lines(open(args.guestlog, errors="replace").read())
    print("\n".join(lines))
    return 0 if len(kills) == n_lines else 1


# ---- rejudge: the six pilot runs under amendment 2, offline (PA-1..PA-5) ----

PILOT_PREFIX = "PILOT-"


def rejudge_core(man, text, rem_text, clk_lines):
    """The row and the verdict values of one finished run, recomputed from what the run left behind: the manifest (host_samples, driver
    reasons), the guest log, the remote log and the .clk lines.  Same order as cmd_run; the status carries PILOT_PREFIX, so compare
    (CMP_STATUS) never keeps the row: a run judged by a rule that was changed after it ran is not a result."""
    arm, case = man["arm"], man["case"]
    samples = man["host_samples"]
    infra = []
    for rule, val in man.get("discards", []):
        if rule == "D6":
            infra.extend(x for x in val.split("; ") if x.startswith("timeout: the run exceeded"))      # the driver's own timeout reasons
    g = parse_guest(text)
    if g["setup_fail"] and not (arm == 4 and any("pubbench arm 4" in x for x in g["setup_fail"])) and not man.get("arm_cmdline_extra"):
        infra.append("harness SETUP-FAIL: %s" % g["setup_fail"][0])
    infra.extend(manifest_infra([k for k in MANIFEST_REQUIRED if not man.get(k)]) if not g["setup_fail"] else [])
    d1v, d1r, d1i = d1_rule(hostcpu_intervals(rem_text))
    if d1r:
        infra.append(d1r)
    if d1v:
        infra.append(D1_TAG + d1v)
    if text and "banner" in text.lower() and "mismatch" in text.lower():
        infra.append("banner mismatch")
    infra.extend(log_infra(text, g, rem_text))
    k1, k3, kept, k0 = clock_k1_k3(samples)
    cinfo = clock_info(samples)
    clk = []
    for line in clk_lines:
        w = line.split()
        if len(w) >= 3 and w[0] == "PUBBENCH-CLK" and w[-1].isdigit() and w[-2].isdigit():
            clk.append((int(w[-2]), int(w[-1])))
    k2 = clock_k2(clk)
    d7 = d7_rule(rem_text, text, clk_lines)
    fired, classes = discard_rules(samples, g, arm, k1, k2, infra, text, k0, rem_text, d7)
    if "timeout-p5" in classes:
        g["result"] = timeout_result(g, case, man["block"], man["s_b"])
    status = run_status(fired, classes)
    row = None
    if g["result"]:
        row = row_of(g, man["run_id"], bool(man.get("smoke")))
        row.update({"clock_rule": CLOCK_RULE, "k1": k1 if k1 == "n/a" else ("%.5f" % k1 if k1 else ""), "k2": "%.5f" % k2 if k2 else "",
                    "k0_s": "%.4f" % k0 if k0 is not None else "", "k3_max_e_s": "%.4f" % k3[0] if k3 is not None else "",
                    "k3_bound_s": "%.4f" % k3[1] if k3 is not None else "", "discard": ",".join(x[0] for x in fired),
                    "classes": ",".join(classes), "status": PILOT_PREFIX + status})
    return {"row": row, "status": PILOT_PREFIX + status, "fired": fired, "classes": classes, "k0": k0, "k1": k1, "k2": k2, "k3": k3, "d1": d1i, "d7": d7["text"],
            "clock_line": clock_line(cinfo)}


def rejudge_line(runid, r):
    row = r["row"] or {}
    k = lambda v, f: f % v if isinstance(v, float) else str(v)
    return ("PUBBENCH-REJUDGE %s arm=%s K0_s=%s K1=%s K2=%s K3=%s D=%s d1=\"%s\" status=%s classes=%s stop=%s/%s M3=%s M4=%s(%s) M9=%s partial=%s/%s/%s" % (
        runid, row.get("arm", "-"), k(r["k0"], "%.4f"), k(r["k1"], "%.5f"), k(r["k2"], "%.5f"),
        "%.4f/%.4f" % r["k3"] if r["k3"] else "-", ",".join(x[0] for x in r["fired"]) or "none", r["d1"], r["status"], ",".join(r["classes"]) or "none",
        row.get("stop", "-"), row.get("stop_phase", "-"), row.get("M3_held_per_mem") or "-", row.get("M4_GiB") or "-", row.get("M4_stop_reason") or "-",
        row.get("M9_s_per_GiB") or ("RW" if row.get("M9_rankworst") == 1 else "-"),
        row.get("M9_partial_s_info") or "-", row.get("M9_partial_GiB_info") or "-", row.get("M9_partial_s_per_GiB_info") or "-")
            + " d7=\"%s\"" % r["d7"])


def cmd_rejudge(args):
    print(RULES_LINE)
    out = args.out or os.path.join(LOGS, "pubamend-rejudge.csv")
    if os.path.basename(out) == "pubbench-runs.csv":
        print("PUBBENCH-REJUDGE refused: the results CSV is never written by rejudge")
        return 2
    fetched = os.path.join(LOGS, "benchhost")
    rc = 0
    for runid in args.runids:
        mf = os.path.join(LOGS, "pubbench-run-%s.json" % runid)
        if not os.path.exists(mf):
            print("PUBBENCH-REJUDGE %s: no manifest %s" % (runid, mf))
            rc = 1
            continue
        man = json.load(open(mf))
        gl = man.get("guest_log")
        if not gl:
            print("PUBBENCH-REJUDGE %s: the manifest names no guest log" % runid)
            rc = 1
            continue
        text = open(os.path.join(fetched, gl), errors="replace").read()
        clkp = os.path.join(fetched, gl[:-4] + ".clk")
        clk_lines = open(clkp).read().splitlines() if os.path.exists(clkp) else []
        rem = os.path.join(fetched, "pubbench-%s-remote.log" % runid)
        rem_text = open(rem, errors="replace").read() if os.path.exists(rem) else ""
        r = rejudge_core(man, text, rem_text, clk_lines)
        print(rejudge_line(runid, r))
        print("PUBBENCH-CLOCK %s" % r["clock_line"])
        if r["row"]:
            csv_append(out, r["row"])
        else:
            print("PUBBENCH-REJUDGE %s: no result row (the guest printed no RESULT and the run is not a phase-5 timeout)" % runid)
    print("PUBBENCH-CSV %s" % out)
    return rc


# ---- (Amendment 5): the resumable set ----
# A set is one queue file logs/set-<SETID>.queue: a SET line (the nine pins), an ORDER line, WINDOW lines, one GO line, then
# START / END per attempt, HALT and CLOSE.  Lines are `TAG <utc> key=value ...` (values percent-quoted) and end with ` eol=1`
# (GO excepted: `GO <utc> ref=D<n>`); a line that fails this, or a last line without its newline, is a torn write: ignored
# and reported.  The order is a pure function of (seed, cases); the state is the replay of the file.

SET_N = 5
ATTEMPT_CAP = 1 + MAX_REPEATS             # an item has at most 4 attempts
ARM_DISCARD_CAP = 8
QUEUE_CAP_FACTOR = 2
DISCARD_OUTCOMES = ("DISCARDED", "DISCARDED-HOST-IO", "LOST", "DRIVER-ERROR", "OPERATOR")
KEPT_OUTCOMES = ("MEASURED", "RESULT")
SELF_ENDED = ("MEASURED", "RESULT", "DISCARDED", "DISCARDED-HOST-IO")
PIN_NAMES = ("kernel_commit", "bzimage_sha256", "release", "config_sha256", "provisioner_sha256", "harness_commit", "pubgen_sha256",
             "template_sha256", "initramfs_content_sha256")
SETID_RE = re.compile(r"[a-z0-9]{1,16}")
PILOT_L = {1: 2221, 2: 3692, 3: 5225}      # DESIGN: main pilot box seconds of arms 1-3
RUN_TIMEOUT = {"main": 10800, "A": 10800, "B": 7200}
L_FACTOR = 1.2
WINDOW_WAIT_S = 300
NOSTART_WAIT_S = 60                         # after a NOSTART only (a failed gate waits GATE_FAIL_WAIT_S)
GATE_FAIL_WAIT_S = 240                      # amendment 5: "FAIL or exit 2: wait 240 s and try again"
GATE_STARVE_S = 86400                       # a gate that fails this long in a row: HALT GATE-STARVED
GATE_STREAK_GAP_S = 3600                    # two failed tries further apart than this (no driver ran) do not make one streak
NOSTART_HALT = 5                           # this many NOSTARTs of one head item in a row: HALT NOSTART
DATAFAIL_CLASSES = ("DATA-FAIL", "APP-LOST")
# (amendment 5 "Queue file", the resume rule): an END whose guest may outlive it (the driver did not see the guest job end) is
# followed, before the next START, by a check of that run's own live lock logs/pubbench-<RUNID>.live, held by remote-run.sh and its
# guest job (`the bench-host script stopreq check`; the recorded job.pgid / qemu.pid are sandbox-namespace numbers, printed, not judged); a live one
# is stopped only through its own stop request (remote-run.sh stops its recorded group), then checked every LOST_POLL_S for at most
# LOST_WAIT_S; still alive (or no answer): HALT LOST-ALIVE, nothing starts.
GUEST_CHECK_OUTCOMES = ("LOST", "DRIVER-ERROR", "OPERATOR")
LOST_WAIT_S = 300
LOST_POLL_S = 30
RUNID_RE = re.compile(r"pb-(main|A|B)-b[0-9]+-a[0-9]+-[0-9]{8}-[0-9]{6}(-smoke)?(-[A-Za-z0-9]+)?")     # the bench-host script's RUNID_RE
START_WITHIN_S = 120            # (amendment 5 "the attempt starts within 120 s of the PASS"): remote-run.sh refuses a later start
STOP_RETRY_S = 30               # an early-stop request that was not acknowledged is asked again this often
TABLE_PARAGRAPH = ("Arm 4 runs longest, so host noise discards it more often. Possible biases: survivorship towards quiet host periods "
                   "for arm 4; time-of-day and calendar confounding (re-queued items run later); D7 reads QEMU's own CPU. This table is "
                   "information only: it removes, adds or re-runs nothing.")


class Item:
    """(case, block, arm[, stock]).  A stock item is main block b, arm 1, on the stock-control build."""
    __slots__ = ("case", "block", "arm", "stock")

    def __init__(self, case, block, arm, stock=False):
        self.case, self.block, self.arm, self.stock = case, block, arm, stock

    @property
    def key(self):
        return "stock-b%d-a%d" % (self.block, self.arm) if self.stock else "%s-b%d-a%d" % (self.case, self.block, self.arm)

    @property
    def group(self):
        return ("stock" if self.stock else self.case, self.arm)

    def __eq__(self, o):
        return isinstance(o, Item) and self.key == o.key

    def __hash__(self):
        return hash(self.key)

    def __repr__(self):
        return "Item(%s)" % self.key


def set_order(cases, seed=SEED_DEFAULT):
    """The fixed order of a queue, from make_plan only (it never reads an outcome).  main: block 0 first, then the other main blocks in
    plan order; AB: the A/B blocks in plan order, stock item b after the (2b+2)-th block.  Each block's arms in the plan's order."""
    plan = make_plan(seed)["order"]
    blk = lambda e: [Item(e["case"], e["block"], a) for a in e["arms"]]
    if cases == "main":
        mains = sorted((e for e in plan if e["case"] == "main"), key=lambda e: e["block"] != 0)      # stable: block 0 first
        return [it for e in mains for it in blk(e)]
    out = []
    for i, e in enumerate([e for e in plan if e["case"] in ("A", "B")]):
        out += blk(e)
        if i % 2 == 1:
            out.append(Item("main", (i - 1) // 2, 1, True))
    return out


def order_sha(items):
    return hashlib.sha256("\n".join(i.key for i in items).encode()).hexdigest()


def fmt_utc(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def utc_epoch(s):
    return calendar.timegm(time.strptime(s, "%Y-%m-%dT%H:%M:%SZ"))


def q_line(tag, now, **kv):
    q = lambda v: urllib.parse.quote(str(v), safe="@:,/._-+()|")
    return "%s %s %s eol=1" % (tag, fmt_utc(now), " ".join("%s=%s" % (k, q(v)) for k, v in kv.items()))


GO_RE = re.compile(r"^GO (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ) ref=(D\d+)$")


def q_parse(text):
    """-> (records, torn, junk).  A record is {tag, utc, kv, n}; torn is the last line when it has no newline (ignored); junk lists
    the complete lines that do not parse."""
    recs, junk, torn = [], [], None
    pieces = text.split("\n")
    if pieces and pieces[-1] != "":
        torn = pieces[-1]
    for n, line in enumerate(pieces[:-1]):
        if not line.strip():
            continue
        m = GO_RE.match(line)
        if m:
            recs.append({"tag": "GO", "utc": m.group(1), "kv": {"ref": m.group(2)}, "n": n})
            continue
        w = line.split(" ")
        if len(w) < 3 or w[-1] != "eol=1" or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", w[1]) or w[0] not in (
                "SET", "ORDER", "WINDOW", "START", "END", "HALT", "CLOSE"):
            junk.append(line)
            continue
        kv = {}
        for tok in w[2:-1]:
            k, _, v = tok.partition("=")
            kv[k] = urllib.parse.unquote(v)
        recs.append({"tag": w[0], "utc": w[1], "kv": kv, "n": n})
    return recs, torn, junk


class SetState:
    """The replay of a queue file.  Never writes."""

    def __init__(self, text):
        self.recs, self.torn, self.junk = q_parse(text)
        self.set = next((r["kv"] for r in self.recs if r["tag"] == "SET"), None)
        self.items = set_order(self.set["cases"], int(self.set.get("seed", SEED_DEFAULT))) if self.set else []
        self.by_key = {i.key: i for i in self.items}
        order = next((r["kv"] for r in self.recs if r["tag"] == "ORDER"), None)
        self.order_ok = bool(order) and order.get("sha256") == order_sha(self.items)
        self.ends = {i.key: [] for i in self.items}
        self.opens = {}
        self.window = None
        self.last_go = -1
        self.closed = False
        for r in self.recs:
            t, kv = r["tag"], r["kv"]
            if t == "GO":
                self.last_go = r["n"]
            elif t == "WINDOW":
                self.window = r
            elif t == "CLOSE":
                self.closed = True
            elif t == "START" and kv.get("item") in self.ends:
                self.opens.setdefault(kv["item"], []).append(r)
            elif t == "END" and kv.get("item") in self.ends:
                self.ends[kv["item"]].append(r)
                if self.opens.get(kv["item"]):
                    self.opens[kv["item"]].pop()
        self.go = self.last_go >= 0

    def open_starts(self):
        return [r for rs in self.opens.values() for r in rs]

    def counted(self, key):
        # a STOP-SLICE (benchfilt.py: the vCPU slice is not what was asked) is a rig fault like a NOSTART, not an attempt
        return [e for e in self.ends[key] if e["kv"].get("outcome") not in ("NOSTART", "STOP-SLICE")]

    def kept(self, key):
        return any(e["kv"].get("outcome") in KEPT_OUTCOMES for e in self.counted(key))

    def discards(self, key):
        return [e for e in self.counted(key) if e["kv"].get("outcome") in DISCARD_OUTCOMES]

    def unmeasured(self, key):
        return not self.kept(key) and len(self.counted(key)) >= ATTEMPT_CAP

    def identity_bad(self, key):
        return any(e["kv"].get("outcome") == "STOP-IDENTITY" for e in self.counted(key))

    def slice_bad(self):
        return any(e["kv"].get("outcome") == "STOP-SLICE" for i in self.items for e in self.ends[i.key])

    def pending(self):
        """Never-attempted items in queue order, then re-queued items in the order of their last discard END."""
        fresh, again = [], []
        for i in self.items:
            k = i.key
            if self.kept(k) or self.unmeasured(k) or self.identity_bad(k):
                continue
            c = self.counted(k)
            (again if c else fresh).append((c[-1]["n"] if c else 0, i))
        return [i for _, i in fresh] + [i for _, i in sorted(again, key=lambda x: x[0])]

    def head(self):
        p = self.pending()
        return p[0] if p else None

    def next_attempt(self, item):
        return len(self.counted(item.key)) + 1

    def n_attempts(self):
        return sum(len(self.counted(i.key)) for i in self.items)

    def group_discards(self):
        d = {}
        for i in self.items:
            d[i.group] = d.get(i.group, 0) + len(self.discards(i.key))
        return d

    def halt_reason(self):
        """A halt the file itself shows (the driver adds NOWINDOW, STOCK-BUILD and NOSTART from its own loop)."""
        if any(self.identity_bad(i.key) for i in self.items):
            return "STOP-IDENTITY"
        if self.slice_bad():
            return "STOP-SLICE"
        if self.head() is None:
            return None
        if any(n >= ARM_DISCARD_CAP for n in self.group_discards().values()) or self.n_attempts() >= QUEUE_CAP_FACTOR * len(self.items):
            return "CAPPED"
        for i in self.items:
            for e in self.counted(i.key):
                if e["kv"].get("outcome") == "RESULT" and e["n"] > self.last_go and any(
                        c in e["kv"].get("classes", "").split(",") for c in DATAFAIL_CLASSES):
                    return "PAUSED-DATAFAIL"
        return None

    def queue_name(self):
        return "main" if self.set and self.set["cases"] == "main" else "second"

    def L(self, item):
        """The run length of an item's arm, seconds (3.7)."""
        own = []
        for i in self.items:
            if i.group == item.group:
                for e in self.counted(i.key):
                    kv = e["kv"]
                    if kv.get("outcome") in SELF_ENDED and kv.get("early", "none") == "none" and kv.get("timeout") != "1" and float(kv.get("box_s", 0) or 0) > 0:
                        own.append(float(kv["box_s"]))
        if own:
            return L_FACTOR * max(own)
        if item.case == "main" and item.arm in PILOT_L:
            return float(PILOT_L[item.arm])
        return float(RUN_TIMEOUT[item.case] + DRIVER_SLACK_S)        # the driver's own bound: timeout + its slack (run_attempt)

    def in_window(self, now, item):
        """(now is in W(L(item)), W(L(item)) is not empty)."""
        w = self.window
        if w is None or w["kv"].get("any") == "1":
            return True, True
        s2 = [int(x) for x in w["kv"]["s2"].split(",")]
        L = self.L(item)
        m = int(now % 86400) // 60
        return s2[m] >= L, any(x >= L for x in s2)


def q_append(path, line):
    """Append one line and fsync it.  A torn last line (no newline) is closed with " torn=1" first, so the new line stands alone
    and the torn one stays unparsable (a cut `GO ... ref=` must not become a valid `ref=D4`; a cut
    line of any other tag has no eol=1 anyway)."""
    with open(path, "ab+") as f:
        f.seek(0, os.SEEK_END)
        if f.tell():
            f.seek(-1, os.SEEK_END)
            if f.read(1) != b"\n":
                f.write(b" torn=1\n")
        f.write(line.encode() + b"\n")
        f.flush()
        os.fsync(f.fileno())


def queue_path(sid, logdir=None, ext="queue"):
    return os.path.join(logdir or LOGS, "set-%s.%s" % (sid, ext))


def read_queue(path):
    return SetState(open(path, errors="replace").read())


def recover(path, now):
    """Close every START without an END as LOST (reason D6 "attempt lost"), once: the END it writes closes the START for the next replay."""
    st = read_queue(path)
    n = 0
    for r in sorted(st.open_starts(), key=lambda r: r["n"]):
        kv = r["kv"]
        q_append(path, q_line("END", now, item=kv["item"], attempt=kv["attempt"], outcome="LOST", runid=kv.get("runid", "-"), box_s=0,
                              early="none", rules="D6", classes="none", timeout=0, started=r["utc"], reasons="D6 (attempt lost)"))
        n += 1
    return n


def gate_log_path(qp):
    """logs/set-<setid>-gate.log beside the queue file (amendment 5: gate tries are logged there, never in the queue)."""
    return re.sub(r"\.queue$", "", qp) + "-gate.log"


def gate_tries(path):
    """The gate log's tries, in file order: [{utc, t, try, item, result, text}]; lines that do not parse are left out."""
    out = []
    if not os.path.exists(path):
        return out
    for line in open(path, errors="replace").read().split("\n"):
        w = line.split(" ")
        if len(w) < 4 or w[0] != "GATE-TRY" or w[-1] != "eol=1":
            continue
        kv = dict(t.partition("=")[::2] for t in w[2:-1])
        try:
            t = calendar.timegm(time.strptime(w[1], "%Y-%m-%dT%H:%M:%SZ"))
        except ValueError:
            continue
        out.append({"utc": w[1], "t": t, "try": kv.get("try"), "item": kv.get("item"), "result": kv.get("result"),
                    "text": urllib.parse.unquote(kv.get("text", ""))})
    return out


def gate_streak_s(tries, now):
    """Seconds from the first try of the trailing run of FAILs to now (0 when the last try passed); a gap over GATE_STREAK_GAP_S
    between two tries, or between the last try and now, starts a new run."""
    first, prev = None, None
    for g in tries:
        if g["result"] != "FAIL":
            first, prev = None, g["t"]
            continue
        if first is None or (prev is not None and g["t"] - prev > GATE_STREAK_GAP_S):
            first = g["t"]
        prev = g["t"]
    if first is None or now - prev > GATE_STREAK_GAP_S:
        return 0
    return now - first


def gate_summary(tries):
    p = sum(1 for g in tries if g["result"] == "PASS")
    return "gate_tries=%d pass=%d fail=%d" % (len(tries), p, len(tries) - p)


def gate_try(hk):
    """One gate try: (passed, text).  hk.gate returns a bool or (bool, text); an exception is a failed try, never a crash."""
    try:
        r = hk.gate()
    except Exception as e:
        return False, "gate error %s: %s" % (type(e).__name__, e)
    if isinstance(r, tuple):
        return bool(r[0]), str(r[1])
    return bool(r), "PASS" if r else "FAIL"


def guest_checks(st):
    """the run ids whose guest must be shown gone before the next START: every END after the last START line that is
    LOST, DRIVER-ERROR or OPERATOR, or carries check=1 (the driver stopped its own child before the remote job was seen to end).  A
    pure function of the file: a driver that dies between the LOST END and the check checks again on its next resume."""
    last = max((r["n"] for r in st.recs if r["tag"] == "START"), default=-1)
    out = []
    for r in st.recs:
        kv = r["kv"]
        if r["tag"] == "END" and r["n"] > last and (kv.get("outcome") in GUEST_CHECK_OUTCOMES or kv.get("check") == "1"):
            if kv.get("runid", "-") not in out:
                out.append(kv.get("runid", "-"))
    return out


def guest_state_of(rc, out):
    """The answer of `the bench-host script stopreq check RUNID`: "alive" when the run's live lock is held (remote-run.sh or its guest job still
    runs), "gone" when it is free or was never taken (and the answer is complete: rc 0 and the END line), None otherwise (ssh
    failed, a cut answer).  The recorded job.pgid / qemu.pid lines are information only: they are PIDs of the run's own PID
    namespace on the remote bench host (agent-sandbox.sh), not of the namespace the check runs in."""
    live = [line.split()[2] for line in out.splitlines() if line.startswith("PUBBENCH-ALIVE live ") and len(line.split()) == 3]
    if "held" in live:
        return "alive"
    if rc == 0 and "PUBBENCH-ALIVE-END" in out.splitlines() and live in (["free"], ["none"]):
        return "gone"
    return None


# ---- the load-log windows (3.7) ----

LOAD_RE = re.compile(r"^T (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ) up (\d+) dt ([0-9.]+) GATE (PASS|FAIL)\b")
TIME_RE = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)")
GAP_S = 90


def load_stretches(text, excl=()):
    """-> (stretches [(start, end)], first_t, last_t) from `T <utc> up <s> dt <s> GATE PASS|FAIL ...` lines.  A stretch is a run of PASS
    lines; a FAIL, a MISS (a line that is not a GATE line), a gap over 90 s between two lines or `up` going back ends it.  Lines inside
    `excl` (epoch intervals: this set's own START..END) are left out first.  A PASS line at T covers [T - dt, T]."""
    rows = []
    for line in text.splitlines():
        m = LOAD_RE.match(line)
        if m:
            rows.append((utc_epoch(m.group(1)), m.group(4), int(m.group(2)), float(m.group(3))))
        elif line.startswith("T ") or "MISS" in line:
            m2 = TIME_RE.search(line)
            rows.append((utc_epoch(m2.group(1)) if m2 else None, "MISS", None, 0.0))
    rows = [r for r in rows if r[0] is None or not any(a <= r[0] <= b for a, b in excl)]
    stretches, cur, prev = [], None, None
    for t, kind, up, dt in rows:
        if t is None:
            if cur:
                stretches.append(tuple(cur))
            cur, prev = None, None
            continue
        if prev is not None and (t - prev[0] > GAP_S or (up is not None and prev[2] is not None and up < prev[2])) and cur:
            stretches.append(tuple(cur))
            cur = None
        if kind == "PASS":
            if cur is None:
                cur = [t - dt, t]
            else:
                cur[1] = t
        else:
            if cur:
                stretches.append(tuple(cur))
            cur = None
        prev = (t, kind, up)
    if cur:
        stretches.append(tuple(cur))
    ts = [r[0] for r in rows if r[0] is not None]
    return stretches, (min(ts) if ts else None), (max(ts) if ts else None)


def window_s2(text, excl=()):
    """s2[m] for each minute of the UTC day: the second-largest, over the 3 newest UTC days on which minute m has already happened, of
    S_d(m) = the seconds from minute m of day d to the end of the PASS stretch that holds that instant (0 when none does).  Then
    m is in W(L) iff s2[m] >= L, i.e. S_d(m) >= L on at least 2 of the 3 days."""
    import bisect
    stretches, first_t, last_t = load_stretches(text, excl)
    if first_t is None:
        return [0] * 1440
    stretches.sort()
    starts = [s[0] for s in stretches]

    def S(t):
        i = bisect.bisect_right(starts, t) - 1
        return stretches[i][1] - t if i >= 0 and t <= stretches[i][1] else 0

    out = []
    for m in range(1440):
        vals, d = [], int(last_t // 86400)
        while len(vals) < 3 and d >= int(first_t // 86400) - 1:
            if d * 86400 + m * 60 <= last_t:
                vals.append(S(d * 86400 + m * 60))
            d -= 1
        vals += [0] * (3 - len(vals))
        out.append(int(sorted(vals, reverse=True)[1]))
    return out


def set_excl(st, now):
    """This set's own START..END intervals (an open START runs to now), epoch seconds.  a LOST END closes its START
    at the END's utc (the resume that wrote it), not at now."""
    out = []
    starts = [r for r in st.recs if r["tag"] == "START"]
    ends = [r for r in st.recs if r["tag"] == "END"]
    for s in starts:
        e = next((x for x in ends if x["kv"].get("item") == s["kv"].get("item") and x["n"] > s["n"]), None)
        out.append((utc_epoch(s["utc"]), utc_epoch(e["utc"]) if e else now))
    return out


def l_table(st):
    """(amendment 5 "L, W and their source logs with every WINDOW line"): L(case, arm) of each group, `case/arm:seconds`."""
    seen = {}
    for i in st.items:
        if i.group not in seen:
            seen[i.group] = st.L(i)
    return ",".join("%s/%d:%d" % (g[0], g[1], seen[g]) for g in seen)


def window_line(now, loadlog, st=None):
    L = {"L": l_table(st)} if st and st.set else {}
    if not loadlog:
        return q_line("WINDOW", now, any=1, note="no-loadlog", **L)
    excl = set_excl(st, now) if st else []
    s2 = window_s2(open(loadlog, errors="replace").read(), excl)
    return q_line("WINDOW", now, loadlog=loadlog, s2=",".join(str(x) for x in s2), **L)


# ---- the per-arm table (3.9) ----


def binom_p(n, x, s):
    """The box-hour check: P(k) = C(n,k) s^k (1-s)^(n-k); p = the sum of P(k) over the k with P(k) <= P(x) (+ 1e-12)."""
    P = lambda k: math.comb(n, k) * s ** k * (1 - s) ** (n - k)
    px = P(x)
    return sum(P(k) for k in range(n + 1) if P(k) <= px + 1e-12)


def early_split(e):
    if not e or e == "none" or "@" not in e:
        return None, None
    r, _, t = e.partition("@")
    return r, float(t)


def table_rows(recs, unmeasured=None):
    """recs: one dict per counted END: group (case, arm), outcome, box_s, early, rules (list), timeout, d1med, maxio, started.
    unmeasured: {group: count}.  Returns {group: row}."""
    groups = {}
    for r in recs:
        g = groups.setdefault(r["group"], {"group": r["group"], "attempts": 0, "kept": 0, "discards": 0, "early": {}, "reasons": {}, "box_h": 0.0,
                                           "timeouts": 0, "d1": [], "io": [], "hours": []})
        g["attempts"] += 1
        er, et = early_split(r.get("early"))
        if er:
            g["early"][er] = g["early"].get(er, 0) + 1
        g["box_h"] += (et if et is not None else float(r.get("box_s") or 0)) / 3600.0
        if r["outcome"] in KEPT_OUTCOMES:
            g["kept"] += 1
            if r.get("d1med") not in (None, ""):
                g["d1"].append(float(r["d1med"]))
            if r.get("maxio") not in (None, ""):
                g["io"].append(float(r["maxio"]))
            if r.get("started"):
                g["hours"].append(int(r["started"][11:13]))
        elif r["outcome"] in DISCARD_OUTCOMES:
            g["discards"] += 1
            for name in ([r["outcome"]] if r["outcome"] in ("LOST", "DRIVER-ERROR", "OPERATOR") else sorted(set(r.get("rules") or []))):
                g["reasons"][name] = g["reasons"].get(name, 0) + 1
            if r.get("timeout"):
                g["timeouts"] += 1
    for gk, g in groups.items():
        g["unmeasured"] = (unmeasured or {}).get(gk, 0)
        case = gk[0]
        mates = [h for k, h in groups.items() if k[0] == case]
        n = sum(h["discards"] for h in mates)
        tot = sum(h["box_h"] for h in mates)
        g["n"] = n
        g["s"] = g["box_h"] / tot if tot > 0 else 0.0
        g["p"] = binom_p(n, g["discards"], g["s"]) if case != "stock" else None
        g["flag"] = (g["p"] is not None and g["p"] < 0.05) or g["timeouts"] > 0
    return groups


def table_lines(groups):
    out = ["PUBBENCH-SET-TABLE per case and arm (information only)"]
    for gk in sorted(groups, key=lambda k: (["main", "A", "B", "stock"].index(k[0]), k[1])):
        g = groups[gk]
        fmt = lambda d: ",".join("%s:%d" % x for x in sorted(d.items())) or "none"
        out.append("  %s arm %d: attempts=%d kept=%d discards=%d UNMEASURED=%d early=[%s] reasons=[%s] box_h=%.2f discards/attempt=%.3f "
                   "discards/box_h=%.3f p=%s%s" % (
                       gk[0], gk[1], g["attempts"], g["kept"], g["discards"], g["unmeasured"], fmt(g["early"]), fmt(g["reasons"]), g["box_h"],
                       g["discards"] / g["attempts"] if g["attempts"] else 0.0, g["discards"] / g["box_h"] if g["box_h"] else 0.0,
                       "-" if g["p"] is None else "%.3f" % g["p"], "  <-- discard imbalance" if g["flag"] else ""))
    out.append("PUBBENCH-SET-TABLE kept runs: median D1 other cores, max host iowait, start hours (UTC, 4 h buckets)")
    for gk in sorted(groups, key=lambda k: (["main", "A", "B", "stock"].index(k[0]), k[1])):
        g = groups[gk]
        b = [0] * 6
        for h in g["hours"]:
            b[h // 4] += 1
        out.append("  %s arm %d: D1 median %s, max iowait %s, hours %s" % (
            gk[0], gk[1], "%.2f" % statistics.median(g["d1"]) if g["d1"] else "n/a", "%.2f" % max(g["io"]) if g["io"] else "n/a",
            " ".join("%02d-%02d:%d" % (4 * i, 4 * i + 4, b[i]) for i in range(6))))
    out.append(TABLE_PARAGRAPH)
    return out


def end_rec(st, i, e):
    kv = e["kv"]
    return {"group": i.group, "outcome": kv.get("outcome"), "box_s": float(kv.get("box_s", 0) or 0), "early": kv.get("early", "none"),
            "rules": [x for x in kv.get("rules", "").split(",") if x and x != "none"], "timeout": kv.get("timeout") == "1",
            "d1med": kv.get("d1med", ""), "maxio": kv.get("maxio", ""), "started": kv.get("started", ""),
            "arm": i.arm, "runid": kv.get("runid", "?"), "werr": kv.get("werr", "")}


# ---- RESPLIT8-EQUIV ----
# The check was written when the benchmarked cut of the series and the cut meant for publication differed only in
# cpte_file_snapshot (bad_dead is read before nr_free), which can mislead the once-a-second size work only after a spill write
# failed.  So the numbers of the earlier cut hold for the later one iff every kept cpte run had no spill write error.  Source: the run's
# guest console log, the file its manifest names (`guest_log`, under logs/benchhost/).  A spill write that the virtio disk fails is a
# failed bio; the block layer prints `I/O error, dev vda, sector N op 0x1:(WRITE) flags ...` for it (blk_print_req_error, KERN_ERR,
# ratelimited: one line can stand for many errors, so any such line fails the run and a count is never used).  Verified once with
# a real device write error (QEMU blkdebug, row SPILLWERR-CONSOLE, logs/b12log-inj1-*.log); the line is in the bench's console
# (console=ttyS0, no quiet, default loglevel).  The guest's `PUBBENCH-SPILL-WERR N` (debugfs cpte/spill write_err), when a run has
# it, must agree.  The check does not see a write error cpte raises before any bio exists (-ENODEV, a mapping error): those
# leave no console line.  A kept run stays kept whatever is found (D1-D7 do not change); the report only says so.
EQUIV = "RESPLIT8-EQUIV: "
# the block layer's request error line; the op name is READ, WRITE, FLUSH, DISCARD, ... (blk_op_name)
BLK_ERR = re.compile(r"I/O error, dev (\S+), sector (\d+) op (0x[0-9a-f]+):\((\w+)\)")
BLK_WRITE_OPS = ("WRITE",)


def equiv_werr(v):
    """The write_err of one run (int, or the CSV / END text of it) or None when the run has no reading."""
    return int(v) if str(v).isdigit() else None


def console_scan(text):
    """(first write error line, first read error line) of a console text; None for one that has none.  A guest fragment can
    stand in front of the kernel's own text on a physical line: the match is a search, not an anchor."""
    w = r = None
    for line in text.replace("\r", "").split("\n"):
        m = BLK_ERR.search(line)
        if not m:
            continue
        if m.group(4) in BLK_WRITE_OPS:
            w = w or line.strip()
        elif m.group(4) == "READ":
            r = r or line.strip()
    return w, r


def equiv_console_of(runid):
    """The console reading of one run: ("write", first line), ("clean", ""), or ("none", why) when the manifest, its guest_log
    or the log is missing, or the log is empty; plus the first read error line (a note, never a failure) or None."""
    try:
        man = json.load(open(os.path.join(LOGS, "pubbench-run-%s.json" % runid)))
    except (OSError, ValueError):
        return "none", "no manifest", None
    gl = man.get("guest_log") if isinstance(man, dict) else None
    if not gl:
        return "none", "the manifest names no console log", None
    try:
        text = open(os.path.join(LOGS, "benchhost", gl), errors="replace").read()
    except OSError:
        return "none", "console log %s missing" % gl, None
    if not text.strip():
        return "none", "console log %s empty" % gl, None
    w, r = console_scan(text)
    return ("write", w, r) if w else ("clean", "", r)


def equiv_set_runs(recs):
    """(run id, arm, write_err) of the kept runs among a set's END records (end_rec dicts); a discarded attempt is no result.  The stock
    item is arm 1."""
    return [(r["runid"], r["arm"], equiv_werr(r["werr"])) for r in recs if r["outcome"] in KEPT_OUTCOMES]


def equiv_lines(runs):
    """The RESPLIT8-EQUIV lines of kept runs [(run id, arm, write_err or None)].  Arms 1-3 (and the stock build) have no cpte:
    exempt, one `n/a` line.  A kept arm 4 run is read from its console log (equiv_console_of): a block-layer WRITE error line is
    FAIL (`console: <the line>`); with a write_err of 0 beside it, or a clean console beside a write_err over 0, the two sources
    disagree: FAIL, said loudly, never averaged.  A missing or empty console is UNKNOWN (a write_err over 0 beside it is FAIL).  A
    read error line is a note.  The summary is FAIL when any run failed, else UNKNOWN when any is, else ok (n/a with no cpte run)."""
    cpte = [x for x in runs if x[1] == 4]
    out = []
    na = len(runs) - len(cpte)
    if na:
        out.append(EQUIV + "n/a %d kept runs of arms without cpte (exempt)" % na)
    bad, unk = [], []
    for rid, _, werr in cpte:
        state, line, rd = equiv_console_of(rid)
        if rd:
            out.append(EQUIV + "note: read error run %s console: %s" % (rid, rd))
        if state == "write":
            bad.append(rid)
            out.append(EQUIV + ("FAIL run %s console/werr disagree (console: %s; write_err 0)" % (rid, line) if werr == 0
                                else "FAIL run %s console: %s" % (rid, line)))
        elif state == "clean" and werr:
            bad.append(rid)
            out.append(EQUIV + "FAIL run %s console/werr disagree (console has no block-layer write error; write_err %d)" % (rid, werr))
        elif state == "none" and werr:
            bad.append(rid)
            out.append(EQUIV + "FAIL run %s write_err %d (%s)" % (rid, werr, line))
        elif state == "none":
            unk.append(rid)
            out.append(EQUIV + "UNKNOWN run %s (%s)" % (rid, line))
    if bad:
        out.append(EQUIV + "FAIL %d of %d kept cpte runs" % (len(bad), len(cpte)))
    elif unk:
        out.append(EQUIV + "UNKNOWN %d of %d kept cpte runs (console log missing or empty)" % (len(unk), len(cpte)))
    elif cpte:
        out.append(EQUIV + "ok %d kept cpte runs, no block-layer write error in the console logs" % len(cpte))
    else:
        out.append(EQUIV + "n/a no kept cpte run")
    return out


def state_table(st, gates=None):
    recs = [end_rec(st, i, e) for i in st.items for e in st.counted(i.key)]
    unm = {}
    for i in st.items:
        if st.unmeasured(i.key):
            unm[i.group] = unm.get(i.group, 0) + 1
    out = table_lines(table_rows(recs, unm))
    if gates is not None:           # amendment 5: the gate-try count is published with the set
        out.insert(len(out) - 1, "  gate: %s (logs/set-<setid>-gate.log; a try costs no attempt)" % gate_summary(gates))
    return out + equiv_lines(equiv_set_runs(recs))


def state_lines(st, gates=None):
    p = st.pending()
    kept = sum(1 for i in st.items if st.kept(i.key))
    unm = sum(1 for i in st.items if st.unmeasured(i.key))
    h = st.head()
    out = ["PUBBENCH-SET %s queue=%s items=%d kept=%d unmeasured=%d pending=%d attempts=%d head=%s next_attempt=%s halt=%s closed=%s go=%s" % (
        st.set["id"] if st.set else "?", st.queue_name(), len(st.items), kept, unm, len(p), st.n_attempts(), h.key if h else "none",
        st.next_attempt(h) if h else "-", st.halt_reason() or "none", st.closed, st.go)]
    if gates is not None:
        out[0] += " " + gate_summary(gates)
    if st.torn is not None:
        out.append("PUBBENCH-SET torn last line ignored: %r" % st.torn[:80])
    for j in st.junk:
        out.append("PUBBENCH-SET unparsable line ignored: %r" % j[:80])
    if st.set and not st.order_ok:
        out.append("PUBBENCH-SET WARNING: the ORDER line's sha256 differs from the order this code computes")
    return out


# ---- the set driver ----


class SetHooks:
    """The injected world of `set run`: the clock, the sleep, the gate, one attempt, the window recomputation."""

    allow_any_window = False        # only the scripted rows may run on `WINDOW any=1`

    def now(self):
        return time.time()

    def sleep(self, s):
        time.sleep(s)

    def clock(self):
        """the clock a guest check's own duration is measured with.  Production: time.monotonic (one
        `stopreq check` may take up to its 300 s timeout); the scripted hooks' clock moves by their sleeps and per-check cost."""
        return time.monotonic()

    def gate(self):
        raise NotImplementedError

    def attempt(self, item, attempt, runid, st):
        raise NotImplementedError

    def windows(self, sid, st):
        pass

    def config_errors(self, st):
        """the CLI/config errors that would make an attempt fail before its guest starts, checked before the loop."""
        return []

    def attempt_info(self):
        """how far the last attempt got: {"remote_sent": the remote command went out, "job_started": its guest job
        group was seen}.  Unknown is not started."""
        return {}

    def guest_state(self, runid):
        """"alive", "gone" or None (no answer) for the run's own live lock (held by remote-run.sh and its guest job)."""
        raise NotImplementedError

    def stop_guest(self, runid):
        """the run's stop request (remote-run.sh stops its own recorded group); 0 when the request was placed."""
        raise NotImplementedError


def _guest_gone(hk, sid, runid):
    """True once the run's guest is shown gone; False (alive, or no answer) after LOST_WAIT_S of LOST_POLL_S checks.
    The target is only the run's own recorded numbers, read on the remote bench host by `stopreq check`; the stop is only its stop request.
    the LOST_WAIT_S budget counts the checks' own time (hk.clock) besides the sleeps, so checks that
    each take their 300 s timeout end the wait after LOST_WAIT_S, not after 11 checks (100 s checks: 3 checks, at 100, 230, 360 s)."""
    def check():
        c0 = hk.clock()
        st_ = hk.guest_state(runid)
        return st_, max(0.0, hk.clock() - c0)
    (state, waited), asked = check(), False
    print("PUBBENCH-SET %s: guest check of %s: %s" % (sid, runid, state or "no answer"), flush=True)
    while state != "gone" and waited < LOST_WAIT_S:
        if state == "alive" and not asked:
            rc = hk.stop_guest(runid)
            asked = rc == 0
            print("PUBBENCH-SET %s: stop request for %s rc=%s" % (sid, runid, rc), flush=True)
        hk.sleep(LOST_POLL_S)
        waited += LOST_POLL_S
        state, dur = check()
        waited += dur
        print("PUBBENCH-SET %s: guest check of %s after %d s: %s" % (sid, runid, waited, state or "no answer"), flush=True)
    return state == "gone"


def pin_diff(setkv, item, res):
    """Names of the pins an attempt shows that differ from the SET line (a pin the attempt does not show is not compared)."""
    want = {"bzimage_sha256": setkv.get("stock_bz") if item.stock else setkv.get("bzimage_sha256"),
            "release": None if item.stock else setkv.get("release"), "provisioner_sha256": setkv.get("provisioner_sha256"),
            "pubgen_sha256": setkv.get("pubgen_sha256"), "template_sha256": setkv.get("template_sha256"),
            "initramfs_content_sha256": setkv.get("initramfs_content_sha256")}
    pins = res.get("pins") or {}
    bad = [k for k, v in want.items() if v and pins.get(k) and pins[k] != v]
    for k in ("harness_ctl", "harness_benchhost"):
        if pins.get(k) and pins[k] != setkv.get("harness_commit"):
            bad.append(k)
    return bad


def set_run(sid, hk, max_attempts=None, logdir=None):
    """The resumable driver.  Returns 0 (complete, or max-attempts reached), 2 (refused), 3 (another driver holds the lock), 4 (HALT)."""
    qp = queue_path(sid, logdir)
    if not os.path.exists(qp):
        print("PUBBENCH-SET %s refused: no queue file %s" % (sid, qp))
        return 2
    lk = open(queue_path(sid, logdir, "lock"), "a+")
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lk.seek(0)
        print("PUBBENCH-SET %s: another driver holds %s (pid %s)" % (sid, lk.name, lk.read().strip() or "unknown"))
        lk.close()
        return 3
    lk.seek(0)
    lk.truncate()
    lk.write("%d\n" % os.getpid())
    lk.flush()
    try:
        return _set_run_locked(sid, hk, max_attempts, logdir, qp)
    finally:
        lk.close()


def _halt(qp, hk, st, reason, extra="", **kv):
    last = st.recs[-1] if st.recs else None
    if not (last and last["tag"] == "HALT" and last["kv"].get("reason") == reason and all(last["kv"].get(k) == str(v) for k, v in kv.items())):
        q_append(qp, q_line("HALT", hk.now(), reason=reason, detail=extra or "-", **kv))
        st = read_queue(qp)
    print("PUBBENCH-SET %s HALT %s %s" % (st.set["id"], reason, extra))
    g = gate_tries(gate_log_path(qp))
    for l in state_lines(st, g) + state_table(st, g):
        print(l)
    return 4


def end_kv(item, attempt, outcome, runid, res, started, ident=()):
    """The fields of an attempt's END line."""
    kv = dict(item=item.key, attempt=attempt, outcome=outcome, runid=runid, box_s=res.get("box_s", 0), early=res.get("early") or "none",
              rules=",".join(res.get("rules") or []) or "none", classes=",".join(res.get("classes") or []) or "none",
              timeout=1 if res.get("timeout") else 0, started=started, d1med=res.get("d1med", ""), maxio=res.get("maxio", ""),
              werr=res.get("werr", ""), reasons="; ".join(res.get("reasons") or []) or "-")
    if ident:
        kv["identity"] = ",".join(ident)
    if res.get("check"):
        kv["check"] = 1         # the remote job may have started: its guest is checked before the next START (M1)
    return kv


def _set_run_locked(sid, hk, max_attempts, logdir, qp):
    st = read_queue(qp)
    if not st.set or st.set.get("id") != sid:
        print("PUBBENCH-SET %s refused: the queue file has no SET line for this id" % sid)
        return 2
    if not st.go:
        print("PUBBENCH-SET %s refused: no GO line (the decision reference: `pubbench.py set go %s --ref D<n>`)" % (sid, sid))
        return 2
    if st.set.get("after"):
        ap = queue_path(st.set["after"], logdir)
        if not (os.path.exists(ap) and read_queue(ap).closed):
            print("PUBBENCH-SET %s refused: the queue %s has no CLOSE yet; this queue starts after it" % (sid, st.set["after"]))
            return 2
    w = st.window
    if (w is None or w["kv"].get("any") == "1") and not getattr(hk, "allow_any_window", False):
        print("PUBBENCH-SET %s refused: no start window W (WINDOW %s): `pubbench.py set windows %s logs/pm-benchhost-load.log` first (A5.1, A5.3)" % (
            sid, "any=1" if w else "missing", sid))
        return 2
    errs = hk.config_errors(st)         # before the loop, so a CLI/config error costs no attempt and starts nothing
    if errs:
        return _halt(qp, hk, st, "STOP-CONFIG", "; ".join(errs))
    t0 = read_queue(qp)
    if t0.torn is not None:
        print("PUBBENCH-SET %s: torn last line ignored (no newline): %r" % (sid, t0.torn[:80]))
    lost = recover(qp, hk.now())
    if lost:
        print("PUBBENCH-SET %s: %d START without END closed as LOST" % (sid, lost))
    done = nostarts = 0
    last_head = None
    gone = set()          # run ids whose guest this driver has seen gone (a guest that is gone stays gone)
    st = read_queue(qp)
    for l in st.junk + ([st.torn] if st.torn else []):      # a torn write (no newline, or no eol=1) is ignored and reported
        print("PUBBENCH-SET ignored torn/unparsable line: %r" % l[:80])
    while True:
        st = read_queue(qp)
        halt = st.halt_reason()
        if halt:
            return _halt(qp, hk, st, halt)
        item = st.head()
        if item is None:
            if not st.closed:
                q_append(qp, q_line("CLOSE", hk.now(), queue=st.queue_name(), result="COMPLETE"))
                st = read_queue(qp)
            print("PUBBENCH-SET %s CLOSE %s COMPLETE" % (sid, st.queue_name()))
            g = gate_tries(gate_log_path(qp))
            for l in state_lines(st, g) + state_table(st, g):
                print(l)
            return 0
        if max_attempts is not None and done >= max_attempts:
            print("PUBBENCH-SET %s: --max-attempts %d reached" % (sid, max_attempts))
            return 0
        for rid in guest_checks(st):          # a guest that may outlive its END is shown gone before the next START
            if rid in gone:
                continue
            if not _guest_gone(hk, sid, rid):
                return _halt(qp, hk, st, "LOST-ALIVE", "the guest of %s is not shown gone after %d s: nothing starts" % (rid, LOST_WAIT_S))
            gone.add(rid)
        pend, nstop = opstop_pending(st, qp)      # the operator's OPERATOR-STOP; nothing starts after it
        if pend:
            return _halt(qp, hk, st, "OPERATOR", "operator: %s, %s" % (pend[-1]["why"], pend[-1]["utc"]), opstop=nstop)
        if item.stock and not st.set.get("stock_bz"):
            return _halt(qp, hk, st, "STOCK-BUILD", "a stock item needs --stock-bz at init")
        in_w, nonempty = st.in_window(hk.now(), item)
        if not nonempty:
            return _halt(qp, hk, st, "NOWINDOW", "no minute of the day fits L=%d s for %s" % (st.L(item), item.key))
        if not in_w:
            print("PUBBENCH-SET %s: head %s (L=%d s) is outside its window; wait %d s" % (sid, item.key, st.L(item), WINDOW_WAIT_S), flush=True)
            hk.sleep(WINDOW_WAIT_S)
            continue
        if item != last_head:
            last_head, nostarts = item, 0
        ok, gtext = gate_try(hk)          # every try is a line of the gate log (never of the queue), numbered over restarts
        glp = gate_log_path(qp)
        q_append(glp, q_line("GATE-TRY", hk.now(), **{"try": len(gate_tries(glp)) + 1, "item": item.key, "result": "PASS" if ok else "FAIL",
                                                       "text": gtext[:300]}))
        if not ok:
            streak = gate_streak_s(gate_tries(glp), hk.now())
            if streak >= GATE_STARVE_S:
                return _halt(qp, hk, st, "GATE-STARVED", "the gate failed for %d s in a row (last: %s)" % (streak, gtext[:160]))
            print("PUBBENCH-SET %s: the gate did not pass for %s (%s): no START, no cost; wait %d s" % (sid, item.key, gtext[:160], GATE_FAIL_WAIT_S),
                  flush=True)
            hk.sleep(GATE_FAIL_WAIT_S)
            continue
        attempt = st.next_attempt(item)
        runid = "pb-%s-b%d-a%d-%s-%s%s" % (item.case, item.block, item.arm, time.strftime("%Y%m%d-%H%M%S", time.gmtime(hk.now())), sid,
                                           "stock" if item.stock else "")
        started = fmt_utc(hk.now())
        q_append(qp, q_line("START", hk.now(), item=item.key, attempt=attempt, runid=runid))
        print("PUBBENCH-SET %s START %s attempt %d runid %s" % (sid, item.key, attempt, runid), flush=True)
        res = None
        try:
            res = hk.attempt(item, attempt, runid, st)
            outcome = res["status"]
            ident = pin_diff(st.set, item, res)      # a NOSTART's shown pins too (remote-run.sh refused a changed one)
            if ident:
                outcome = "STOP-IDENTITY"
        except KeyboardInterrupt:
            q_append(qp, q_line("END", hk.now(), item=item.key, attempt=attempt, outcome="OPERATOR", runid=runid, box_s=0, early="none",
                                rules="none", classes="none", timeout=0, started=started,
                                reasons="operator: interrupt of the driver (KeyboardInterrupt), %s" % fmt_utc(hk.now())))
            print("PUBBENCH-SET %s END %s OPERATOR (its guest is checked, and stopped if alive, before the next START)" % (sid, item.key))
            return 130
        except Exception as e:      # a discard (D6) only once the guest job had started; before that a NOSTART
            info, ident = hk.attempt_info() or {}, []
            why = "%s: %s" % (type(e).__name__, e)
            if info.get("job_started"):
                outcome = "DRIVER-ERROR"
                res = {"rules": ["D6"], "reasons": ["D6 (driver error: %s)" % why], "box_s": info.get("box_s", 0), "early": None, "classes": [],
                       "timeout": False}
            else:
                outcome = "NOSTART"
                res = {"reasons": ["driver error before the guest job started: %s" % why], "check": bool(info.get("remote_sent"))}
        pend, nstop = opstop_pending(read_queue(qp), qp)      # `set stop` during the attempt
        if pend and outcome not in KEPT_OUTCOMES + ("NOSTART", "STOP-IDENTITY", "STOP-SLICE"):
            outcome = "OPERATOR"
            res = dict(res, reasons=["operator: %s, %s" % (pend[-1]["why"], pend[-1]["utc"])] + list(res.get("reasons") or []))
        kv = end_kv(item, attempt, outcome, runid, res, started, ident)
        q_append(qp, q_line("END", hk.now(), **kv))
        print("PUBBENCH-SET %s END %s attempt %d %s early=%s" % (sid, item.key, attempt, outcome, kv["early"]), flush=True)
        if pend:
            return _halt(qp, hk, read_queue(qp), "OPERATOR", "operator: %s, %s" % (pend[-1]["why"], pend[-1]["utc"]), opstop=nstop)
        if outcome == "NOSTART":
            nostarts += 1
            if nostarts >= NOSTART_HALT:
                return _halt(qp, hk, read_queue(qp), "NOSTART", "%d NOSTARTs of %s in a row" % (nostarts, item.key))
            hk.sleep(NOSTART_WAIT_S)
            continue
        nostarts = 0
        done += 1
        n = read_queue(qp).n_attempts()
        if n == 4 or n % 10 == 0:
            hk.windows(sid, read_queue(qp))


def early_end_rules(early, rules, reasons):
    """a: the END rules of an early-stopped attempt.  amendment 5: the stop rule fires at the end too and the attempt is
    recorded with it; the D6 "never printed PUBBENCH-RESULT" that the stop itself causes is not added for it (when D6 has no other
    reason).  When the end judgement does not confirm the stop rule (a counter that went back), nothing is dropped and a note says
    so: the attempt then ends by its own rules (D6), as amendment 5 says.  Status and the manifest are not changed (run_status's)."""
    if not early or early == "none":
        return rules, reasons
    rule = early.partition("@")[0]
    rule = "D2" if rule == "D2-remote" else rule
    if rule not in rules:
        return rules, reasons + ["note: the early stop %s is not confirmed by the end judgement" % early]
    lone = "D6 (%s)" % NEVER_PRINTED
    if lone in reasons:
        return [r for r in rules if r != "D6"], [x for x in reasons if x != lone]
    return rules, reasons


def attempt_res(status, rules, reasons, box_s, early, man):
    """The set driver's view of one started attempt (run_attempt's return and its manifest).  an attempt that
    remote-run.sh's D2 watch stopped (early=D2-remote@<s>) carries D2 among its END rules with the abort as its reason (amendment 5
    "reason D2"); its status stays run_status's."""
    rules, reasons = list(rules), list(reasons)
    if early and early.startswith("D2-remote@") and "D2" not in rules:
        rules.append("D2")
        reasons.append("D2 (remote-run.sh abort at %s s)" % early.partition("@")[2])
    rules, reasons = early_end_rules(early, rules, reasons)
    mio = re.search(r"max_iowait=([0-9.]+)", man.get("d7", "") or "")
    md1 = re.search(r"median ([0-9.]+)", man.get("d1", "") or "")
    return {"status": status, "rules": rules, "reasons": reasons, "box_s": box_s, "early": early, "classes": man.get("classes", []),
            "timeout": any(x.startswith("D6") and "timeout:" in x for x in reasons), "d1med": md1.group(1) if md1 else "", "maxio": mio.group(1) if mio else "",
            "werr": "" if man.get("spill_werr") is None else str(man["spill_werr"]),
            "pins": {"bzimage_sha256": man.get("bzimage_sha256"), "release": man.get("release"), "provisioner_sha256": man.get("provisioner_sha256"),
                     "pubgen_sha256": man.get("pubgen_sha256"), "template_sha256": man.get("template_sha256"),
                     "initramfs_content_sha256": man.get("initramfs_content_sha256"),
                     "initramfs_sha256": man.get("initramfs_sha256"),        # shown and recorded, compared by nothing
                     "harness_ctl": man.get("harness_sha_ctl"),
                     "harness_benchhost": man.get("harness_sha_benchhost")}}


def prod_res(status, rules, reasons, box_s, early, man):
    """ProdHooks' view of one attempt.  A NOSTART (no guest job) still carries the pins the attempt showed (remote-run.sh prints each PUBBENCH-SHA before it refuses a different one), so a changed pin halts STOP-IDENTITY at once."""
    res = attempt_res(status, rules, reasons, box_s, early, man)
    if status in ("SETUP-FAIL", "GATE-TIMEOUT", "PRINTED") or (status != "STOP-SLICE" and not man.get("job_started")):
        res = {"status": "NOSTART", "pins": res["pins"], "reasons": list(reasons)[:3]}
    if man.get("driver_stopped_child"):
        res["check"] = True         # the driver ended its own child, the remote job may live on: check its guest
    return res


class ProdHooks(SetHooks):
    """The real world: the remote bench host through the bench-host script, one attempt through run_attempt."""

    allow_any_window = False      # a real set needs a WINDOW from a load log (amendment 5 start condition)

    def __init__(self, sid, logdir=None, stock_kbuild=None):
        self.sid, self.logdir, self.stock_kbuild = sid, logdir, stock_kbuild
        self.progress = {}
        self.gate_mono = None       # the remote bench host CLOCK_MONOTONIC (ns) of the last passed driver gate

    def set_env(self, st, item):
        """the pins of the SET line the attempt runs with (remote-run.sh checks them before QEMU): bzImage sha256 and
        EXPECT_KERNEL (the kernel commit's 12 hex), provisioner and template sha256, and the build dir of the SET line's
        kbuild=; the stock item's own build and bzImage."""
        s = st.set
        env = {"PUBBENCH_BZ_SHA": s["bzimage_sha256"], "PUBBENCH_KSHA": s["kernel_commit"][:12], "PUBBENCH_PR_SHA": s["provisioner_sha256"],
               "PUBBENCH_TPL_SHA": s["template_sha256"], "PUBBENCH_KBUILD": s.get("kbuild", "")}
        if item.stock:
            env.update({"PUBBENCH_KBUILD": self.stock_kbuild or "", "PUBBENCH_BZ_SHA": s.get("stock_bz", "")})
        return env

    def config_errors(self, st):
        errs = []
        if any(i.stock for i in st.items) and not self.stock_kbuild:
            errs.append("a stock item needs --stock-kbuild (the stock build's directory under build/)")
        if self.stock_kbuild and not re.fullmatch(r"[A-Za-z0-9-]+", self.stock_kbuild):
            errs.append("--stock-kbuild %r does not match [A-Za-z0-9-]+" % self.stock_kbuild)
        try:
            kernel_override(os.environ)
        except ValueError as e:
            errs.append("kernel override: %s" % e)
        if st.set and st.items:       # the SET line's pins decide; an environment that names others is an error
            want = self.set_env(st, st.items[0])
            # the build dir of the non-stock items is the SET line's kbuild=; a SET line without it (written before
            #) is an error, not the remote's default
            ns = next((i for i in st.items if not i.stock), None)
            kb = self.set_env(st, ns).get("PUBBENCH_KBUILD", "") if ns else None
            if "kbuild" not in st.set:
                errs.append("the SET line has no kbuild= (a set written before PINPORT): init a new set")
            elif ns and not kb:
                errs.append("PUBBENCH_KBUILD missing: the attempt would run the remote's default build")
            elif ns and not kbuild_ok(kb):
                errs.append("PUBBENCH_KBUILD=%s refused ([A-Za-z0-9-]+, not pubbench-kit)" % kb)
            elif ns and kb != st.set["kbuild"]:
                errs.append("PUBBENCH_KBUILD=%s differs from the SET line's kbuild=%s" % (kb, st.set["kbuild"]))
            if ns:
                want = dict(want, PUBBENCH_KBUILD=kb)
            for k in ("PUBBENCH_BZ_SHA", "PUBBENCH_KSHA", "PUBBENCH_PR_SHA", "PUBBENCH_TPL_SHA", "PUBBENCH_KBUILD", "PUBBENCH_START_BY"):
                if k in os.environ and os.environ[k] != want.get(k):
                    errs.append("%s=%s in the environment differs from the set's pin %s (unset it)" % (k, os.environ[k], want.get(k, "-")))
        return errs

    def attempt_info(self):
        return dict(self.progress)

    def gate(self):
        lane = os.environ.get("PUBBENCH_LANE", "pubbench")      # the attempt's own lane tree (its hostgate.sh)
        self.gate_mono = None
        rc, out = run_cmd(["bash", SH_BENCHHOST, "run", "harness/pubbench/hostgate.sh"], timeout=900,
                          env={"BENCH_LANE": lane})
        last = (out.strip().splitlines() or [""])[-1][:160]
        print("PUBBENCH-SET hostgate rc=%s %s" % (rc, last), flush=True)
        if not (rc == 0 and "HOSTGATE PASS" in out):
            return False, "hostgate rc=%s %s" % (rc, last)
        s = gate(0)
        if s is not None:
            self.gate_mono = s["mono"]
        return s is not None, "hostgate PASS; driver gate %s" % ("PASS" if s is not None else "FAIL")

    def attempt_args(self, item, attempt, runid, st):
        """The `run` arguments of one attempt (a pure function of the hooks' state, so the rows can read it)."""
        env = self.set_env(st, item)
        if self.gate_mono is not None:      # amendment 5, judged by the remote bench host's own monotonic clock (no cross-host time)
            env["PUBBENCH_START_BY"] = str(self.gate_mono + START_WITHIN_S * 10 ** 9)
        return argparse.Namespace(arm=str(item.arm), case=item.case, block=str(item.block), smoke=False, timeout=None, max_wait=60,
                                  arm_cmdline_extra="", runid_suffix="", csv=queue_path(self.sid, self.logdir, "csv"),
                                  csv_discarded=os.path.join(self.logdir or LOGS, "set-%s-discarded.csv" % self.sid), print_remote=False,
                                  runid=runid, pre_gated=True, set_id=self.sid, attempt=attempt, kernel_env=env, progress=self.progress,
                                  early_stop=True)

    def attempt(self, item, attempt, runid, st):
        if item.stock and not self.stock_kbuild:
            raise RuntimeError("a stock item needs --stock-kbuild (the stock build's directory under build/)")
        self.progress = {}
        args = self.attempt_args(item, attempt, runid, st)
        self.gate_mono = None           # one gate PASS starts one attempt
        status, rules, reasons, box_s, early = run_attempt(args)
        mf = os.path.join(LOGS, "pubbench-run-%s.json" % runid)
        man = json.load(open(mf)) if os.path.exists(mf) else {}
        return prod_res(status, rules, reasons, box_s, early, man)

    def windows(self, sid, st):
        ll = st.window["kv"].get("loadlog") if st.window else None
        if ll and os.path.exists(ll):
            q_append(queue_path(sid, self.logdir), window_line(self.now(), ll, st))

    def guest_state(self, runid):
        if not RUNID_RE.fullmatch(runid):
            return None
        try:
            rc, out = run_cmd(["bash", SH_BENCHHOST, "stopreq", "check", runid], timeout=300,
                              env={"BENCH_LANE": os.environ.get("PUBBENCH_LANE", "pubbench")})      # the lane, like stop_guest
        except subprocess.TimeoutExpired:
            return None
        for line in out.splitlines():
            if line.startswith("PUBBENCH-ALIVE"):
                print("PUBBENCH-SET   %s" % line[:160], flush=True)
        return guest_state_of(rc, out)

    def stop_guest(self, runid):
        return request_stop(runid, os.environ.get("PUBBENCH_LANE", "pubbench"))


# ---- the public kernel's one pin file (R3, R4) ----
# bench/pubbench/PUBLIC.pins holds every value of the public kernel and of the artefacts (no other file in harness/ does): an 
# fold is an edit of that file and a rebuild.  `key=value` lines, `#` comments.  Its readers: remote-run.sh (its defaults and its
# `pins` mode), the bench-host script put, `set init` (the SET line's kbuild), `pins` (the nine-pin file of `set init --pins`), `pincheck`.
PUBLIC_PINS = os.path.join(HERE, "PUBLIC.pins")
PUBLIC_KEYS = ("kernel_commit", "kernel_tree", "kernel_source", "release", "kbuild", "bzimage_sha256", "config_sha256",
               "initramfs_content_sha256", "provisioner_sha256", "provisioner_src", "pubgen_sha256", "template_sha256")
KUNIT_KEY_RE = re.compile(r"kunit_(\w+)")
PENDING = "PENDING"
# the bench host run's pin file (PUBBENCH_HOST=local): PUBLIC.pins' keys with the kernel's values, plus bench_node (R3),
# disk_extents_sha256 (R1) and qemu_sha256.  A pin file named BENCH.pins must have these keys too; PUBLIC.pins is unchanged.
BENCH_PINS = os.path.join(HERE, "BENCH.pins")
BENCH_KEYS = ("bench_node", "disk_extents_sha256", "qemu_sha256")
BENCH_OPT_KEYS = ("vcpu_slice_ns",)       # the arm runs' custom slice in ns; optional, so the earlier pin files stay valid
DEFAULT_PINS = BENCH_PINS if LOCAL else PUBLIC_PINS


def kbuild_ok(kb):
    """A build dir name on the remote bench host: [A-Za-z0-9-]+, and never the old kit's pubbench-kit (its bzImage is not the public kernel)."""
    return bool(re.fullmatch(r"[A-Za-z0-9-]+", kb or "")) and kb != "pubbench-kit"


def read_public_pins(path=None):
    """PUBLIC.pins -> (pins in file order, errors).  The errors are R3's validity rules that need no other file: every key known,
    none twice, kernel_commit / kernel_tree 40 hex, release ending in -g<kernel_commit's 12 hex>, kbuild_ok, provisioner_src a
    relative path without .., each *_sha256 64 hex or PENDING, each kunit_<suite> <suite pass>/<following Totals pass>.  (`pins
    --check` adds the kernel tree id.)"""
    path = path or DEFAULT_PINS
    bench = os.path.basename(path) == "BENCH.pins"
    keys = PUBLIC_KEYS + (BENCH_KEYS if bench else ())
    known = keys + (BENCH_OPT_KEYS if bench else ())
    try:
        text = open(path).read()
    except OSError as e:
        return {}, ["cannot read %s: %s" % (path, e)]
    pins, errs = {}, []
    for n, ln in enumerate(text.splitlines(), 1):
        if not ln.strip() or ln.lstrip().startswith("#"):
            continue
        k, sep, v = ln.partition("=")
        if not sep:
            errs.append("line %d has no '='" % n)
        elif k in pins:
            errs.append("line %d: duplicate key %s" % (n, k))
        elif k not in known and not KUNIT_KEY_RE.fullmatch(k):
            errs.append("line %d: unknown key %s" % (n, k))
        else:
            pins[k] = v
    miss = [k for k in keys if k not in pins]
    if miss:
        errs.append("missing %s" % ",".join(miss))
    if not any(KUNIT_KEY_RE.fullmatch(k) for k in pins):
        errs.append("no kunit_<suite> key")
    for k in ("kernel_commit", "kernel_tree"):
        if k in pins and not re.fullmatch(r"[0-9a-f]{40}", pins[k]):
            errs.append("%s %r is not 40 hex" % (k, pins[k]))
    kc = pins.get("kernel_commit", "")
    if "release" in pins and re.fullmatch(r"[0-9a-f]{40}", kc) and not pins["release"].endswith("-g" + kc[:12]):
        errs.append("release %r does not end in -g%s (kernel_commit)" % (pins["release"], kc[:12]))
    if "kernel_source" in pins and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", pins["kernel_source"]):
        errs.append("kernel_source %r is not a directory name under ~/bench-root" % pins["kernel_source"])
    ps = pins.get("provisioner_src")        # the bench-host script put's provisioner, a file under <workdir>
    if ps is not None and not (re.fullmatch(r"[A-Za-z0-9._/-]+", ps) and not ps.startswith("/") and ".." not in ps):
        errs.append("provisioner_src %r is not a path under ~/bench-root ([A-Za-z0-9._/-]+, relative, no ..)" % ps)
    if bench and "bench_node" in pins and not re.fullmatch(r"[0-9]|PENDING", pins["bench_node"]):
        errs.append("bench_node %r is neither a node 0-9 nor PENDING" % pins["bench_node"])
    if "vcpu_slice_ns" in pins and not (re.fullmatch(r"[0-9]+", pins["vcpu_slice_ns"]) and
                                        SLICE_MIN_NS <= int(pins["vcpu_slice_ns"]) <= SLICE_MAX_NS):
        errs.append("vcpu_slice_ns %r is not an integer of %d..%d ns" % (pins["vcpu_slice_ns"], SLICE_MIN_NS, SLICE_MAX_NS))
    if "kbuild" in pins and not kbuild_ok(pins["kbuild"]):
        errs.append("kbuild %r must match [A-Za-z0-9-]+ and not be pubbench-kit" % pins["kbuild"])
    for k, v in pins.items():
        if k.endswith("_sha256") and v != PENDING and not re.fullmatch(r"[0-9a-f]{64}", v):
            errs.append("%s %r is neither 64 hex nor PENDING" % (k, v))
        if KUNIT_KEY_RE.fullmatch(k) and not re.fullmatch(r"[0-9]+/[0-9]+", v):
            errs.append("%s %r is not <suite pass>/<Totals pass>" % (k, v))
    return pins, errs


TREE_ABSENT_REFUSAL = "kernel_source tree missing: cannot confirm kernel_tree"


def tree_ok(pins):
    """the kernel tree id of a pin file whose read_public_pins rules hold (read-only git rev-parse) -> (state, text).
    "ok": kernel_tree is <kernel_commit>^{tree} in <workdir>/<kernel_source>; "bad": it is not, or the commit is not there;
    "absent": no such tree here.  `pins` and `set init` (they make run inputs) refuse "bad" and "absent"; `pins --check` reports
    "absent" as INFO."""
    src = os.path.join(os.path.expanduser("~/bench-root"), pins.get("kernel_source", ""))
    if not pins.get("kernel_source") or not os.path.isdir(src):
        return "absent", "no %s here: kernel_tree not checked" % src
    rc, out = run_cmd(["git", "-C", src, "rev-parse", "-q", "--verify", pins["kernel_commit"] + "^{tree}"])
    got = out.strip() if rc == 0 else ""
    if got != pins["kernel_tree"]:
        return "bad", "kernel_tree %s differs from %s's tree of %s (%s)" % (pins["kernel_tree"], src, pins["kernel_commit"][:12],
                                                                          got or "commit absent")
    return "ok", "tree %s = %s:%s^{tree}" % (got, pins["kernel_source"], pins["kernel_commit"][:12])


def pins_check(path=None):
    """`pins --check`: read_public_pins' rules, and the kernel tree id (tree_ok) when <workdir>/<kernel_source> exists.
    Prints one line per finding and PINS-CHECK <path>: PASS|FAIL; returns 0 or 2."""
    path = path or DEFAULT_PINS
    pins, errs = read_public_pins(path)
    if not errs:
        state, text = tree_ok(pins)
        if state == "bad":
            errs.append(text)
        else:
            print("PINS-CHECK %s%s" % ("" if state == "ok" else "INFO ", text))
    for e in errs:
        print("PINS-CHECK error: %s" % e)
    pend = [k for k, v in pins.items() if v == PENDING]
    if pend:
        print("PINS-CHECK INFO PENDING (allowed here, refused by `pins` and by remote-run.sh): %s" % " ".join(pend))
    print("PINS-CHECK %s: %s" % (path, "FAIL" if errs else "PASS"))
    return 2 if errs else 0


def pins_nine(path=None):
    """`pins`: the nine-pin file of `set init --pins`, from PUBLIC.pins plus harness_commit = this clone's HEAD.  Refuses (2) a pin
    file with errors, a kernel tree id tree_ok does not confirm, a PENDING value among the nine and a -dirty or unknown clone,
    naming each."""
    pins, errs = read_public_pins(path)
    hs = harness_sha_here()
    refused = ["%s: %s" % (path or DEFAULT_PINS, e) for e in errs]
    if not errs:
        state, text = tree_ok(pins)
        if state == "absent":
            text = TREE_ABSENT_REFUSAL      # a refusal, not information: the old "not checked" text read as INFO
        if state != "ok":
            refused.append("%s: %s" % (path or DEFAULT_PINS, text))
    pend = [k for k in PIN_NAMES if k != "harness_commit" and pins.get(k) == PENDING]
    if pend:
        refused.append("PENDING %s" % " ".join(pend))
    if not re.fullmatch(r"[0-9a-f]{40}", hs):
        refused.append("this clone is %s (harness_commit must be a clean HEAD)" % (hs or "not a git tree"))
    if refused:
        for r in refused:
            print("PUBBENCH-PINS refused: %s" % r, file=sys.stderr)
        return 2
    vals = dict(pins, harness_commit=hs)
    for k in PIN_NAMES:
        print("%s=%s" % (k, vals[k]))
    return 0


PINCHECK_TOP_RE = re.compile(r"^(?:\[[ .0-9]+\] )?# (\w+): (.*)$")


def pincheck_text(text, pins):
    """R4: the reasons a boot log does not show the pinned kernel and KUnit counters ([] = PASS)."""
    lines = text.splitlines()
    reasons = []
    rel = next((m.group(1) for m in (re.search(r"Linux version (\S+) ", l) for l in lines) if m), None)
    if rel is None:
        reasons.append("no Linux version line")
    elif rel != pins.get("release"):
        reasons.append("release %s != pin %s" % (rel, pins.get("release")))
    top = [(i, m.group(1), m.group(2).rstrip()) for i, m in ((i, PINCHECK_TOP_RE.match(l)) for i, l in enumerate(lines)) if m]
    suites = sorted({n for _, n, r in top if n != "Totals" and r.startswith("pass:")})
    want = {m.group(1): pins[k] for k, m in ((k, KUNIT_KEY_RE.fullmatch(k)) for k in pins) if m}
    if set(suites) != set(want):
        reasons.append("suites %s != pinned %s" % (",".join(suites) or "none", ",".join(sorted(want)) or "none"))
    for s, v in sorted(want.items()):
        p, _, t = v.partition("/")
        at = [(i, r) for i, n, r in top if n == s and r.startswith("pass:")]
        if len(at) != 1:
            reasons.append("%d suite lines of %s" % (len(at), s))
            continue
        if at[0][1] != "pass:%s fail:0 skip:0 total:%s" % (p, p):
            reasons.append("%s: %s (pin pass:%s total:%s)" % (s, at[0][1], p, p))
        tot = next((r for i, n, r in top if i > at[0][0] and n == "Totals"), None)
        if tot != "pass:%s fail:0 skip:0 total:%s" % (t, t):
            reasons.append("%s Totals: %s (pin pass:%s total:%s)" % (s, tot or "none", t, t))
    nok = [l for l in lines if re.search(r"(^|\] )\s*not ok ", l)]
    if nok:
        reasons.append("%d not ok lines (first: %s)" % (len(nok), nok[0].strip()[:80]))
    return reasons


def cmd_pins(args):
    if args.check:
        return pins_check(args.pins or None)
    return pins_nine(args.pins or None)


def cmd_pincheck(args):
    pins, errs = read_public_pins(args.pins or None)
    if errs:
        print("PINCHECK refused: %s: %s" % (args.pins or DEFAULT_PINS, "; ".join(errs)))
        return 2
    bad = 0
    for lg in args.logs:
        try:
            text = open(lg, errors="replace").read()
        except OSError as e:
            text, r = "", ["cannot read: %s" % e]
        else:
            r = pincheck_text(text, pins)
        print("PINCHECK %s: %s" % (lg, "FAIL " + "; ".join(r) if r else "PASS"))
        bad |= bool(r)
    return 1 if bad else 0


# ---- the set commands ----


def read_pins(path):
    """The pins file: `name=value` lines, all nine names, nothing else.  Returns (pins, error text or None)."""
    pins, extra = {}, []
    for ln in open(path).read().splitlines():
        if not ln.strip():
            continue
        k, _, v = ln.partition("=")
        if k in PIN_NAMES and k not in pins:
            pins[k] = v.strip()
        else:
            extra.append(k)
    miss = [k for k in PIN_NAMES if k not in pins]
    if miss or extra:
        return None, "pins file %s: missing %s; extra %s" % (path, ",".join(miss) or "none", ",".join(extra) or "none")
    for k, v in pins.items():
        if k.endswith("_sha256") and not re.fullmatch(r"[0-9a-f]{64}", v):
            return None, "pin %s is not 64 hex" % k
        if k in ("kernel_commit", "harness_commit"):
            if v.endswith("-dirty"):
                return None, "pin %s names a dirty tree (%s): refused" % (k, v)
            if not re.fullmatch(r"[0-9a-f]{40}", v):        # pin_diff compares the full sha the attempt shows
                return None, "pin %s is not a full 40-hex commit id" % k
        if not v:
            return None, "pin %s is empty" % k
    return pins, None


def set_init(sid, cases, pinsfile, stock_bz=None, after=None, loadlog=None, logdir=None, now=None, kbuild=None, public=PUBLIC_PINS):
    """kbuild: the build dir of the set's bzImage on the remote bench host (default PUBLIC.pins kbuild), written on the SET line.
    public: the pin file the nine pins must agree with: each of PIN_NAMES but harness_commit whose value there is not
    PENDING must be the pins file's value, and its kernel tree id must hold (tree_ok); else refused, naming each key.  None only
    for the self-test's made-up sets (their pins are no public kernel's)."""
    now = time.time() if now is None else now
    qp = queue_path(sid, logdir)
    if not SETID_RE.fullmatch(sid):
        print("PUBBENCH-SET refused: SETID %r is not [a-z0-9]{1,16}" % sid)
        return 2
    if os.path.exists(qp):
        print("PUBBENCH-SET refused: %s exists" % qp)
        return 2
    if cases not in ("main", "AB"):
        print("PUBBENCH-SET refused: --cases main|AB")
        return 2
    pins, err = read_pins(pinsfile)
    if err:
        print("PUBBENCH-SET refused: " + err)
        return 2
    pub = None
    if kbuild is None or public is not None:
        pub, perrs = read_public_pins(public or PUBLIC_PINS)
        if perrs:
            print("PUBBENCH-SET refused: %s: %s" % (public or PUBLIC_PINS, "; ".join(perrs)))
            return 2
    if kbuild is None:
        kbuild = pub["kbuild"]
    if not kbuild_ok(kbuild):
        print("PUBBENCH-SET refused: kbuild %r must match [A-Za-z0-9-]+ and not be pubbench-kit" % kbuild)
        return 2
    if cases == "AB" and not (stock_bz and after):
        print("PUBBENCH-SET refused: the second queue needs --stock-bz SHA256 and --after <the main queue's SETID>")
        return 2
    if stock_bz and not re.fullmatch(r"[0-9a-f]{64}", stock_bz):
        print("PUBBENCH-SET refused: --stock-bz is not 64 hex")
        return 2
    if after and not SETID_RE.fullmatch(after):
        print("PUBBENCH-SET refused: --after is not a SETID")
        return 2
    if public is not None:
        diff = [k for k in PIN_NAMES if k != "harness_commit" and pub[k] != PENDING and pins[k] != pub[k]]
        if diff:
            print("PUBBENCH-SET refused: the pins file %s differs from %s: %s" % (
                pinsfile, public, "; ".join("%s %s (pinned %s)" % (k, pins[k], pub[k]) for k in diff)))
            return 2
        state, text = tree_ok(pub)
        if state == "absent":
            text = TREE_ABSENT_REFUSAL
        if state != "ok":
            print("PUBBENCH-SET refused: %s: %s" % (public, text))
            return 2
    items = set_order(cases)
    kv = dict(id=sid, cases=cases, seed=SEED_DEFAULT, N=SET_N, caps="4/8/2x", rules="A5", **pins)
    kv["kbuild"] = kbuild
    if stock_bz:
        kv["stock_bz"] = stock_bz
    if after:
        kv["after"] = after
    q_append(qp, q_line("SET", now, **kv))
    q_append(qp, q_line("ORDER", now, n=len(items), sha256=order_sha(items), first=items[0].key))
    q_append(qp, window_line(now, loadlog, read_queue(qp)))
    print("PUBBENCH-SET %s initialised: %s, %d items, order sha256 %s; no GO line yet" % (sid, qp, len(items), order_sha(items)))
    return 0


def set_go(sid, ref, logdir=None, now=None):
    qp = queue_path(sid, logdir)
    if not os.path.exists(qp):
        print("PUBBENCH-SET %s refused: no queue file" % sid)
        return 2
    if not re.fullmatch(r"D\d+", ref or ""):
        print("PUBBENCH-SET refused: --ref D<n> (the decision reference)")
        return 2
    q_append(qp, "GO %s ref=%s" % (fmt_utc(time.time() if now is None else now), ref))
    print("PUBBENCH-SET %s GO ref=%s" % (sid, ref))
    return 0


def opstop_path(qp):
    """logs/set-<setid>.opstop, the operator's OPERATOR-STOP requests (`set stop`), one OPSTOP line each."""
    return re.sub(r"\.queue$", "", qp) + ".opstop"


def opstops(path):
    """The OPSTOP lines of an opstop file, in order: [{utc, why}]; a line that does not parse is left out."""
    out = []
    if os.path.exists(path):
        for line in open(path, errors="replace").read().split("\n"):
            w = line.split(" ")
            if len(w) == 4 and w[0] == "OPSTOP" and w[3] == "eol=1" and w[2].startswith("why="):
                out.append({"utc": w[1], "why": urllib.parse.unquote(w[2][4:])})
    return out


def opstop_pending(st, qp):
    """The OPSTOP requests no HALT OPERATOR has taken yet (each such HALT records opstop=<the count it took>): a pure function of the
    two files, so a restarted driver neither loses a request nor halts twice on one."""
    used = max([int(r["kv"].get("opstop", "0") or 0) for r in st.recs if r["tag"] == "HALT" and r["kv"].get("reason") == "OPERATOR"
                and r["kv"].get("opstop", "").isdigit()] or [0])
    allp = opstops(opstop_path(qp))
    return allp[used:], len(allp)


def set_stop(sid, why, logdir=None, now=None, stopper=None):
    """the operator's OPERATOR-STOP (amendment 5: the remote bench host owner needs the box; a host reason, printed with it).  Records the
    request (the driver ends a running attempt OPERATOR, re-queued, and halts OPERATOR before the next START) and asks the open
    attempt's remote-run.sh to stop its own guest group (the early stop's path).  A request after the guest's result changes nothing
    of that result (the driver keeps a MEASURED or RESULT)."""
    qp = queue_path(sid, logdir)
    if not os.path.exists(qp):
        print("PUBBENCH-SET %s refused: no queue file" % sid)
        return 2
    why = (why or "").strip()
    if not why or len(why) > 200:
        print("PUBBENCH-SET refused: set stop needs --why TEXT (1-200 characters: the host reason)")
        return 2
    now = time.time() if now is None else now
    q_append(opstop_path(qp), q_line("OPSTOP", now, why=why))
    print("PUBBENCH-SET %s OPERATOR-STOP requested: %s, %s" % (sid, why, fmt_utc(now)))
    for r in read_queue(qp).open_starts():
        rid = r["kv"].get("runid", "-")
        rc = stopper(rid) if stopper and RUNID_RE.fullmatch(rid) else None
        print("PUBBENCH-SET %s stop request for the open attempt %s rc=%s" % (sid, rid, rc))
    return 0


def set_windows(sid, loadlog, logdir=None, now=None):
    qp = queue_path(sid, logdir)
    if not os.path.exists(qp):
        print("PUBBENCH-SET %s refused: no queue file" % sid)
        return 2
    now = time.time() if now is None else now
    st = read_queue(qp)
    q_append(qp, window_line(now, loadlog, st))
    st = read_queue(qp)
    s2 = [int(x) for x in st.window["kv"]["s2"].split(",")]
    print("PUBBENCH-SET %s WINDOW from %s: minutes of the day in W(L) for each arm: %s" % (
        sid, loadlog, " ".join("%s/%d:L=%d:%d" % (c, a, st.L(Item(c, 0, a)), sum(1 for x in s2 if x >= st.L(Item(c, 0, a))))
                               for c in (["main"] if st.set["cases"] == "main" else ["A", "B"]) for a in ARMS)))
    return 0


def cmd_set(args):
    sub = args.setcmd
    if sub == "init":
        if not (args.loadlog_opt or args.loadlog):     # amendment 5 "a start window W exists from the passive sampler's log"
            print("PUBBENCH-SET refused: set init needs --loadlog (the passive sampler's log, logs/pm-benchhost-load.log): W comes from it")
            return 2
        return set_init(args.setid, args.cases, args.pins, args.stock_bz, args.after, args.loadlog_opt or args.loadlog,
                        logdir=getattr(args, "logdir", None), kbuild=args.kbuild)
    if sub == "stop":
        return set_stop(args.setid, args.why, getattr(args, "logdir", None),
                        stopper=lambda r: request_stop(r, os.environ.get("PUBBENCH_LANE", "pubbench")))
    if sub == "go":
        return set_go(args.setid, args.ref)
    if sub == "windows":
        return set_windows(args.setid, args.loadlog or args.loadlog_opt)
    if sub == "status":
        qp = queue_path(args.setid, getattr(args, "logdir", None))
        if not os.path.exists(qp):
            print("PUBBENCH-SET %s: no queue file" % args.setid)
            return 2
        st = read_queue(qp)
        g = gate_tries(gate_log_path(qp))
        for l in state_lines(st, g) + state_table(st, g):
            print(l)
        return 0
    return set_run(args.setid, ProdHooks(args.setid, stock_kbuild=args.stock_kbuild), args.max_attempts)


# ---- the bench host set driver, PUBBENCH_HOST=local `set --seed HEX8 | --resume` ----
# 5 blocks of the 4 arms, main case; the arm order of block b is the b-th draw of random.Random(int(seed, 16)).sample([1, 2, 3, 4], 4).
# the remote bench host's `set` (init/go/run, queue file set-<id>.queue, windows) is not used and not changed.  State: an append-only file
# logs/pubbench-bench-set-<id>.state (default id `bench`); the run queue is a pure function of it (lset_replay).
#   S2 a run whose status is DISCARDED* is invalid: its arm is repeated at the end of its block, before the next block starts.
#   S3 three invalid runs in the set, or two in a row (execution order, repeats included): PUBBENCH-SET-STOP, exit 5.
#   S4 SETUP-FAIL / GATE-TIMEOUT is no run: wait 240 s, the same slot again; three in a row: STOP reason=gate (resumable).
#   S5 before each run the bench node (BENCH.pins bench_node) must be free over 60 s, else PAUSE, exit 6.  Free (amendment 4a): the
#   node as a whole < 5 % busy (interrupts included) and every CPU of it < 5 % process time (user+nice+system+steal+guest).
#   S7 resume voids a run that has a START and no end (not counted, not invalid) and runs that slot again.
#   S8 the run's own stdout goes to logs/pubbench-<runid>-set.log; the set prints run ids, valid/invalid with the rule, durations, the plan.
LSET_BLOCKS = 5
LSET_GATE_WAIT_S = 240
LSET_GATE_STOP = 3
LSET_INVALID_ROW = 2
LSET_INVALID_TOTAL = 3
LSET_NODE_WINDOW_S = 60
LSET_NODE_BUSY_PCT = 5.0
LSET_LIVE_WAIT_S = 900          # how long a START waits for the previous run's .live lock to be free
LSET_LIVE_POLL_S = 30
LSET_GATE_KINDS = ("SETUP-FAIL", "GATE-TIMEOUT", "NOTRUN")      # the not-runs of the S4 streak (NOTRUN too)
LSET_EXIT = {"done": 0, "refused": 2, "locked": 3, "halt": 4, "stop": 5, "pause": 6}
LSET_TAGS = ("SET", "PLAN", "START", "END", "NOTRUN", "VOID", "PAUSE", "HALT", "STOP", "DONE", "RESUME")
LSET_SEED_RE = re.compile(r"[0-9a-fA-F]{8}")
LSET_ID_RE = re.compile(r"[A-Za-z0-9]{1,16}")


def lset_plan(seed):
    """S1: the arm order of every block, drawn once per block, in turn, from one Random made from the seed."""
    rnd = random.Random(int(seed, 16))
    return [rnd.sample([1, 2, 3, 4], 4) for _ in range(LSET_BLOCKS)]


def lset_path(sid, logdir=None, ext="state"):
    return os.path.join(logdir or LOGS, "pubbench-bench-set-%s.%s" % (sid, ext))


def lset_parse(text):
    """-> records [{tag, utc, kv}] of the complete lines of a state file (a torn last line is ignored; q_append closes it)."""
    recs = []
    for line in text.split("\n")[:-1]:
        w = line.split(" ")
        if len(w) < 3 or w[0] not in LSET_TAGS or w[-1] != "eol=1":
            continue
        kv = {}
        for tok in w[2:-1]:
            k, _, v = tok.partition("=")
            kv[k] = urllib.parse.unquote(v)
        recs.append({"tag": w[0], "utc": w[1], "kv": kv})
    return recs


class LsetState:
    """The replay of a state file.  Never writes.  err is set when the file contradicts itself (a run not at the head of its queue)."""

    def __init__(self, text):
        self.recs = lset_parse(text)
        self.set = next((r["kv"] for r in self.recs if r["tag"] == "SET"), None)
        self.plan = {}
        for r in self.recs:
            if r["tag"] == "PLAN":
                self.plan[int(r["kv"]["block"])] = [int(x) for x in r["kv"]["order"].split(",")]
        self.err = None
        self.plan_ok = sorted(self.plan) == list(range(LSET_BLOCKS)) and all(sorted(v) == [1, 2, 3, 4] for v in self.plan.values())
        self.runs = []                  # the ended runs, in execution order: {runid, block, arm, valid, outcome}
        self.voided = []
        self.open = None                # the START without an end: {runid, block, arm, n}
        self.last_runid = None          # the runid of the last START (its .live must be free before the next)
        # NOTRUN of LSET_GATE_KINDS since the last run or void.  replayed across a resume (a driver killed in the
        # 240 s wait keeps its streak); only the resume after a STOP reason=gate starts a new one.  A node-busy NOTRUN and a HALT's
        # NOTRUN neither count nor break it.
        self.gate_streak = 0
        self.stopped = None             # the STOP record's reason, resumable only for reason=gate
        self.halted = False
        self.done = False
        self.block = 0
        self.queue = list(self.plan.get(0, []))
        for r in self.recs:
            t, kv = r["tag"], r["kv"]
            if t == "START":
                self.open = {"runid": kv["runid"], "block": int(kv["block"]), "arm": int(kv["arm"]), "n": int(kv["n"])}
                self.last_runid = kv["runid"]
            elif t == "END" and self.open and self.open["runid"] == kv["runid"]:
                o, self.open = self.open, None
                self.gate_streak = 0
                valid = kv["valid"] == "1"
                row = None
                if kv.get("row", "-") != "-":
                    try:
                        row = json.loads(kv["row"])
                    except ValueError:
                        self.err = "run %s: its END record's row does not parse" % o["runid"]
                self.runs.append({"runid": o["runid"], "block": o["block"], "arm": o["arm"], "valid": valid, "outcome": kv["outcome"],
                                  "row": row})
                if not self.queue or self.queue[0] != o["arm"] or o["block"] != self.block:
                    self.err = "run %s (block %d arm %d) is not the head of the queue %s of block %d" % (
                        o["runid"], o["block"], o["arm"], self.queue, self.block)
                    continue
                self.queue.pop(0)
                if not valid:
                    self.queue.append(o["arm"])             # S2: at the end of its block
                if not self.queue and self.block + 1 < LSET_BLOCKS:
                    self.block += 1
                    self.queue = list(self.plan.get(self.block, []))
            elif t == "NOTRUN" and self.open and self.open["runid"] == kv["runid"]:
                self.open = None
                if kv.get("kind") in LSET_GATE_KINDS:
                    self.gate_streak += 1
            elif t == "VOID" and self.open and self.open["runid"] == kv["runid"]:
                self.voided.append(self.open["runid"])
                self.open = None
                self.gate_streak = 0
            elif t == "RESUME":
                if self.stopped == "gate":
                    self.gate_streak = 0
                self.stopped = None if (self.stopped or "") == "gate" else self.stopped
                self.halted = False
            elif t == "STOP":
                self.stopped = kv.get("reason", "?")
            elif t == "HALT":
                self.halted = True
            elif t == "DONE":
                self.done = True

    def invalid_count(self):
        return sum(1 for x in self.runs if not x["valid"])

    def stop_reason(self):
        """S3 over the ended runs, in execution order."""
        v = [x["valid"] for x in self.runs]
        if any(not a and not b for a, b in zip(v, v[1:])):
            return "invalid_%d_in_a_row" % LSET_INVALID_ROW
        if self.invalid_count() >= LSET_INVALID_TOTAL:
            return "invalid_%d_in_total" % LSET_INVALID_TOTAL
        return None

    def finished(self):
        return not self.queue and self.block == LSET_BLOCKS - 1

    def head(self):
        return (self.block, self.queue[0]) if self.queue else None


def lset_node_cpus(node):
    with open("/sys/devices/system/node/node%d/cpulist" % node) as f:
        cpus = []
        for part in f.read().strip().split(","):
            a, _, b = part.partition("-")
            cpus += list(range(int(a), int(b or a) + 1))
    return cpus


def lset_cpustat(text=None):
    """cpuN -> (total, idle + iowait, process) from /proc/stat (or text): total = the first eight fields (user .. steal, as
    nodewatch.py; guest is inside user), process = user + nice + system + steal + guest (amendment 4a, as the operator gave it;
    irq, softirq and iowait are not process time)."""
    if text is None:
        with open("/proc/stat") as f:
            text = f.read()
    r = {}
    for l in text.splitlines():
        if l.startswith("cpu") and l[3:4].isdigit():
            w = l.split()
            v = ([int(x) for x in w[1:11]] + [0] * 10)[:10]
            r[int(w[0][3:])] = (sum(v[:8]), v[3] + v[4], v[0] + v[1] + v[2] + v[7] + v[8])
    return r


def lset_node_busy(a, b, cpus, limit=LSET_NODE_BUSY_PCT):
    """S5 (amendment 4a): the node is free iff, between the two /proc/stat readings, the node as a whole
    is under limit % busy (total - idle - iowait over all its CPUs, interrupts included) AND every CPU of it has under limit %
    process time.  -> [] when free, else [("node", busy %)] if the whole node is over, then [(cpu, process %)] of each CPU over.
    Why: a CPU that takes a device's interrupts (7 % softirq on CPU 16 of node 2) must not hold the node busy for ever."""
    out = []
    tot = idle = 0
    for c in cpus:
        if c in a and c in b:
            dt = b[c][0] - a[c][0]
            tot += dt
            idle += b[c][1] - a[c][1]
            proc = 100.0 * (b[c][2] - a[c][2]) / dt if dt > 0 else 0.0
            if proc >= limit:
                out.append((c, proc))
    node = 100.0 * (tot - idle) / tot if tot > 0 else 0.0
    if node >= limit:
        out.insert(0, ("node", node))
    return out


class LsetHooks:
    """The injected world of the local set driver (the tests script it): the clock, the sleep, the node check, one run, the .live lock."""

    def now(self):
        return time.time()

    def sleep(self, s):
        time.sleep(s)

    def node_busy(self):
        """S5 (amendment 4a): lset_node_busy over a 60 s window of the bench node; empty = free."""
        pins = read_public_pins()[0]
        node = int(pins.get("bench_node", "-1"))
        return lset_node_window(node, LSET_NODE_WINDOW_S)

    def live_held(self, runid):
        """S7: True when the run's own liveness lock (held by remote-run.sh and its guest job) is held."""
        f = os.path.join(LOGS, "pubbench-%s.live" % runid)
        if not os.path.exists(f):
            return False
        with open(f, "rb") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
        return False

    def attempt(self, arm, block, runid, n, sid):
        """One run through run_attempt, its stdout in logs/pubbench-<runid>-set.log -> (status, rules, reasons, box_s, early, row):
        row = the CSV row run_attempt wrote (None without one;).  set_node_check: run.sh checks the node again just
        before QEMU."""
        prog = {}
        args = argparse.Namespace(arm=str(arm), case="main", block=str(block), smoke=False, timeout=None, max_wait=60,
                                  arm_cmdline_extra="", runid_suffix="", csv="", print_remote=False, early_stop=False, gate_only=False,
                                  runid=runid, set_id=sid, attempt=n, progress=prog, set_node_check=True)
        with open(os.path.join(LOGS, "pubbench-%s-set.log" % runid), "w") as lf, contextlib.redirect_stdout(lf):
            return tuple(run_attempt(args)) + (prog.get("row"),)


def lset_node_window(node, window_s):
    """lset_node_busy over window_s seconds of /proc/stat (S5 and run.sh's nodecheck; amendment 4a): [] = free."""
    cpus = lset_node_cpus(node)
    a = lset_cpustat()
    time.sleep(window_s)
    return lset_node_busy(a, lset_cpustat(), cpus)


def lset_busy_text(busy):
    return ",".join("%s:%.0f" % (c, p) for c, p in busy)


def cmd_nodecheck(args):
    """run.sh's node check in set mode, after the box gate and the BENCH hold, just before QEMU.  Exit 0 quiet,
    1 busy (one PUBBENCH-NODE-BUSY line, which run_attempt maps to SETUP-FAIL "node busy ..."), 2 error."""
    if args.window_s <= 0:
        print("PUBBENCH-NODE-CHECK error: window_s=%d: want > 0" % args.window_s)
        return 2
    try:
        busy = lset_node_window(args.node, args.window_s)
    except (OSError, ValueError) as e:
        print("PUBBENCH-NODE-CHECK error node=%d: %s" % (args.node, e))
        return 2
    if busy:
        print("PUBBENCH-NODE-BUSY node=%d window_s=%d busy_cpus=%s" % (args.node, args.window_s, lset_busy_text(busy)), flush=True)
        return 1
    print("PUBBENCH-NODE-QUIET node=%d window_s=%d" % (args.node, args.window_s), flush=True)
    return 0


def lset_write_csv(sid, st, logdir=None):
    """the set's own CSV logs/pubbench-bench-set-<id>.csv, made only from the END records' rows (a voided run has no
    END, so no row, whatever logs/pubbench-bench-runs.csv got).  Written whole, then renamed over the old one.  -> (path, rows)."""
    path = lset_path(sid, logdir, "csv")
    tmp = path + ".tmp"
    if os.path.exists(tmp):
        os.unlink(tmp)
    rows = [r["row"] for r in st.runs if r.get("row")]
    open(tmp, "w").close()
    for rowd in rows:
        csv_append(tmp, rowd)
    with open(tmp, "rb+") as f:
        os.fsync(f.fileno())
    os.replace(tmp, path)
    return path, len(rows)


def lset_csv_rows(path):
    """the data rows of a set CSV (header lines are the ones starting with run_id)"""
    if not os.path.exists(path):
        return 0
    with open(path, newline="") as f:
        return sum(1 for r in csv.reader(f) if r and r[0] != "run_id")


def lset_wait_live(hk, runid):
    """True once the run's .live lock is free, checked every 30 s for up to 15 min; False if it is still held.  The
    run's processes are never signalled."""
    t_end = hk.now() + LSET_LIVE_WAIT_S
    said = False
    while hk.live_held(runid):
        if hk.now() >= t_end:
            return False
        if not said:
            lset_say("PUBBENCH-SET-WAIT the previous run %s is still alive (its .live lock is held): up to %d s, checked every %d s" % (
                runid, LSET_LIVE_WAIT_S, LSET_LIVE_POLL_S))
            said = True
        hk.sleep(LSET_LIVE_POLL_S)
    return True


def lset_say(msg):
    print(msg, flush=True)


def lset_status_line(st):
    return "PUBBENCH-SET-STATE runs=%d invalid=%d voided=%d block=%d queue=%s" % (
        len(st.runs), st.invalid_count(), len(st.voided), st.block, ",".join(map(str, st.queue)) or "-")


def lset_run(sid, seed, resume, hk, logdir=None):
    """The driver.  Returns 0 done, 2 refused, 3 locked (another driver, or a run of the set still alive), 4 HALT, 5 STOP, 6 PAUSE."""
    sp, lp = lset_path(sid, logdir), lset_path(sid, logdir, "lock")
    exists = os.path.exists(sp)
    if resume and not exists:
        lset_say("PUBBENCH-SET refused: --resume: no state file %s" % sp)
        return LSET_EXIT["refused"]
    if not resume and exists:
        lset_say("PUBBENCH-SET refused: %s exists: `set --resume` goes on with it, or give another --set-id" % sp)
        return LSET_EXIT["refused"]
    lk = open(lp, "a+")
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lk.seek(0)
        lset_say("PUBBENCH-SET-BUSY another driver holds %s (pid %s)" % (lp, lk.read().strip() or "unknown"))
        lk.close()
        return LSET_EXIT["locked"]
    lk.seek(0)
    lk.truncate()
    lk.write("%d\n" % os.getpid())
    lk.flush()
    try:
        return _lset_locked(sid, seed, resume, hk, sp)
    finally:
        lk.close()


def _lset_locked(sid, seed, resume, hk, sp):
    def put(tag, **kv):
        q_append(sp, q_line(tag, hk.now(), **kv))

    def load():
        return LsetState(open(sp, errors="replace").read())
    if not resume:
        plan = lset_plan(seed)
        put("SET", id=sid, seed=seed.lower(), case="main", blocks=LSET_BLOCKS, host="local")
        for b, order in enumerate(plan):
            put("PLAN", block=b, order=",".join(map(str, order)))
    st = load()
    if not st.set or not st.plan_ok:
        lset_say("PUBBENCH-SET refused: %s has no SET line or no valid PLAN (5 blocks of a permutation of 1-4)" % sp)
        return LSET_EXIT["refused"]
    if st.err:
        lset_say("PUBBENCH-SET refused: the state file contradicts itself: %s" % st.err)
        return LSET_EXIT["refused"]
    for b in range(LSET_BLOCKS):                    # S1: the plan, from the file (a resumed set prints what it read back)
        lset_say("PUBBENCH-SETPLAN block=%d order=%s" % (b, ",".join(map(str, st.plan[b]))))
    lset_write_csv(sid, st, os.path.dirname(sp))     # the set CSV is the END records' rows, also after a void
    if resume:
        if st.done:
            lset_say("PUBBENCH-SET-DONE already complete: runs=%d invalid=%d" % (len(st.runs), st.invalid_count()))
            return LSET_EXIT["done"]
        if st.stopped and st.stopped != "gate":
            lset_say("PUBBENCH-SET-STOP reason=%s (the set stopped; it is not resumed: %s)" % (st.stopped, lset_status_line(st)))
            return LSET_EXIT["stop"]
        if st.open:                                 # S7: the run that was open when the driver died
            if hk.live_held(st.open["runid"]):
                lset_say("PUBBENCH-SET-BUSY the run %s of this set is still alive (its .live lock is held): not resumed" % st.open["runid"])
                return LSET_EXIT["locked"]
            put("VOID", runid=st.open["runid"], block=st.open["block"], arm=st.open["arm"])
            lset_say("PUBBENCH-SET-VOID runid=%s" % st.open["runid"])
        put("RESUME", runs=len(st.runs))
        st = load()
    while True:
        why = st.stop_reason()
        if why:
            put("STOP", reason=why, runs=len(st.runs), invalid=st.invalid_count())
            lset_say("PUBBENCH-SET-STOP reason=%s %s" % (why, lset_status_line(st)))
            return LSET_EXIT["stop"]
        if st.finished():
            put("DONE", runs=len(st.runs), invalid=st.invalid_count(), voided=len(st.voided))
            cp, _ = lset_write_csv(sid, st, os.path.dirname(sp))
            lset_say("PUBBENCH-SET-DONE runs=%d invalid=%d voided=%d csv=%s rows=%d (the set's rows are only in that CSV, made from the "
                     "END records; logs/pubbench-bench-runs.csv may hold rows of voided runs)" % (
                         len(st.runs), st.invalid_count(), len(st.voided), cp, lset_csv_rows(cp)))
            return LSET_EXIT["done"]
        block, arm = st.head()
        n = len(st.runs) + 1
        if st.last_runid and not lset_wait_live(hk, st.last_runid):        # 
            put("HALT", reason="previous-run-alive", runid=st.last_runid)
            lset_say("PUBBENCH-SET-HALT reason=previous-run-alive runid=%s (its .live lock is still held after %d s; the set never "
                     "signals it: when it has ended, `set --resume`)" % (st.last_runid, LSET_LIVE_WAIT_S))
            return LSET_EXIT["halt"]
        busy = hk.node_busy()                       # S5
        if busy:
            txt = lset_busy_text(busy)
            put("PAUSE", n=n, block=block, arm=arm, busy_cpus=txt)
            lset_say("PUBBENCH-SET-PAUSE reason=node busy_cpus=%s before run n=%d block=%d arm=%d (resume with `set --resume`)" % (txt, n, block, arm))
            return LSET_EXIT["pause"]
        runid = "pb-main-b%d-a%d-%s" % (block, arm, time.strftime("%Y%m%d-%H%M%S", time.gmtime(hk.now())))
        put("START", n=n, block=block, arm=arm, runid=runid)
        lset_say("PUBBENCH-SET-RUN n=%d block=%d arm=%d runid=%s started" % (n, block, arm, runid))
        t0 = hk.now()
        status, rules, reasons, box_s, early, row = hk.attempt(arm, block, runid, n, sid)
        dur = int(hk.now() - t0)
        if status == "SETUP-FAIL" and reasons and reasons[0].startswith("node busy"):
            # run.sh's check after the box gate and the hold, just before QEMU: no guest ran; a pause, this slot again
            m = re.search(r"busy_cpus=(\S+)", reasons[0])
            txt = m.group(1) if m else "?"
            put("NOTRUN", runid=runid, kind="NODE-BUSY", reason=reasons[0][:200])
            put("PAUSE", n=n, block=block, arm=arm, busy_cpus=txt, at="qemu-start")
            lset_say("PUBBENCH-SET-NOTRUN runid=%s NODE-BUSY dur_s=%d (not a run)" % (runid, dur))
            lset_say("PUBBENCH-SET-PAUSE reason=node busy_cpus=%s just before QEMU of run n=%d block=%d arm=%d (resume with `set --resume`)" % (
                txt, n, block, arm))
            return LSET_EXIT["pause"]
        if status in LSET_GATE_KINDS:               # S4: not a run (NOTRUN = QEMU never started)
            put("NOTRUN", runid=runid, kind=status, reason="; ".join(reasons)[:200] or "-")
            st = load()
            lset_say("PUBBENCH-SET-NOTRUN runid=%s %s dur_s=%d (not a run; streak %d of %d)" % (runid, status, dur, st.gate_streak, LSET_GATE_STOP))
            if st.gate_streak >= LSET_GATE_STOP:
                put("STOP", reason="gate", runs=len(st.runs), invalid=st.invalid_count())
                lset_say("PUBBENCH-SET-STOP reason=gate %s" % lset_status_line(st))
                return LSET_EXIT["stop"]
            lset_say("PUBBENCH-SET-WAIT %d s, then the same slot again" % LSET_GATE_WAIT_S)
            hk.sleep(LSET_GATE_WAIT_S)
            continue
        if status in ("STOP-IDENTITY", "STOP-SLICE"):  # rig faults, as in `run`: not an attempt, halt
            put("NOTRUN", runid=runid, kind=status, reason="; ".join(reasons)[:200] or "-")
            put("HALT", reason=status, runid=runid)
            lset_say("PUBBENCH-SET-HALT reason=%s runid=%s (not a run; fix the rig, then `set --resume`)" % (status, runid))
            return LSET_EXIT["halt"]
        if status not in ("MEASURED", "RESULT") and not status.startswith("DISCARDED"):
            put("NOTRUN", runid=runid, kind=status, reason="; ".join(reasons)[:200] or "-")
            put("HALT", reason="status", runid=runid, status=status)
            lset_say("PUBBENCH-SET-HALT reason=status runid=%s status=%s (not a run; look at logs/pubbench-%s-set.log)" % (runid, status, runid))
            return LSET_EXIT["halt"]
        valid = not status.startswith("DISCARDED")
        put("END", runid=runid, outcome=status, valid=1 if valid else 0, rules=",".join(rules) or "none", box_s=box_s, dur_s=dur,
            reasons="; ".join(reasons) or "-", row=json.dumps(row, sort_keys=False, separators=(",", ":")) if row else "-")
        st = load()
        lset_write_csv(sid, st, os.path.dirname(sp))
        lset_say("PUBBENCH-SET-RUN n=%d runid=%s %s dur_s=%d box_s=%s" % (
            n, runid, "valid" if valid else "invalid rule=%s" % ("; ".join(reasons) or ",".join(rules) or "?"), dur, box_s))
        if st.err:
            lset_say("PUBBENCH-SET refused: the state file contradicts itself: %s" % st.err)
            return LSET_EXIT["refused"]


def lset_main(argv):
    ap = argparse.ArgumentParser(prog="pubbench.py set", description="bench set: blocks of the 4 arms, repeats at the block's end")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--seed", help="8 hex digits (given by the operator): the arm orders of the blocks")
    g.add_argument("--resume", action="store_true", help="go on with the set (voids the run that was open when the driver died)")
    ap.add_argument("--set-id", default="bench", help="the state file logs/pubbench-bench-set-<id>.state (default bench)")
    ap.add_argument("--dry-run", action="store_true", help="with --seed: print the plan (PUBBENCH-SETPLAN lines) and the 20 slots, write nothing, run nothing")
    a = ap.parse_args(argv)
    if a.seed is not None and not LSET_SEED_RE.fullmatch(a.seed):
        lset_say("PUBBENCH-SET refused: --seed %r: want 8 hex digits" % a.seed)
        return LSET_EXIT["refused"]
    if not LSET_ID_RE.fullmatch(a.set_id):
        lset_say("PUBBENCH-SET refused: --set-id %r: want 1-16 letters and digits" % a.set_id)
        return LSET_EXIT["refused"]
    if a.dry_run:
        if a.seed is None:
            lset_say("PUBBENCH-SET refused: --dry-run needs --seed")
            return LSET_EXIT["refused"]
        plan = lset_plan(a.seed)
        for b, order in enumerate(plan):
            lset_say("PUBBENCH-SETPLAN block=%d order=%s" % (b, ",".join(map(str, order))))
        lset_say("PUBBENCH-SET-DRYRUN slots=%s (a repeat of an invalid run goes to the end of its block)" % " ".join(
            "b%d:a%d" % (b, x) for b, order in enumerate(plan) for x in order))
        return LSET_EXIT["done"]
    return lset_run(a.set_id, a.seed, a.resume, LsetHooks())


# ---- the host-only counter-cases (R2) ----


def _samples(loads=None, mem=None, pswp=None, n=10):
    n = len(loads or mem or pswp or [0] * n)
    out = []
    base = 1_800_000_000_000_000_000
    for i in range(n):
        out.append({"t_u0": base + i * 30_000_000_000, "t_u1": base + i * 30_000_000_000 + 200_000_000,
                    "m_u0": 7_000_000_000_000 + i * 30_000_000_000, "m_u1": 7_000_000_000_000 + i * 30_000_000_000 + 200_000_000,
                    "mono": 5_000_000_000_000 + i * 30_000_000_000, "real": base + i * 30_000_000_000 + 100_000_000,
                    "load1": (loads[i] if loads else 1.0), "memavail_kb": (mem[i] if mem else 14 * 1048576),
                    "swapfree_kb": 1, "pswpin": 0, "pswpout": (pswp[i] if pswp else 1000)})
    return out


def _g_empty():
    return parse_guest("")


def _fires(rule, samples, **kw):
    g = kw.pop("guest", _g_empty())
    k1, k3, _, k0 = clock_k1_k3(samples)
    k2 = kw.pop("k2", 1.0)
    text = kw.pop("text", "")
    fired, classes = discard_rules(samples, g, kw.pop("arm", 1), k1, k2, kw.pop("infra", []), text, k0, kw.pop("rem", ""), kw.pop("d7", None))
    return [f[0] for f in fired], classes, fired


def _smp(edge, **kv):
    """One PUBBENCH-SAMPLE fixture line."""
    return "PUBBENCH-SAMPLE n=0 t=0 phase=- edge=%s %s" % (edge, " ".join("%s=%s" % x for x in kv.items()))


def _res(arm, **kw):
    """One PUBBENCH-RESULT fixture line (defaults: a run that never stopped)."""
    d = {"arm": arm, "case": "main", "block": 0, "s_b": 1, "stop": "none", "stop_phase": 0, "datafail": 0, "oom_kills": 0,
         "apps_started": 16, "apps_killed": 0, "apps_lost": 0, "memtotal_kb": 2000000, "held_stop_bytes": 0, "m4_bytes": -1,
         "p5_bytes": 0, "total_ns": 1}
    d.update(kw)
    return "PUBBENCH-RESULT " + " ".join("%s=%s" % x for x in d.items())


def _fx_row(lines, smoke=False):
    """row_of of a fixture guest log given as a list of lines."""
    return row_of(parse_guest("\n".join(lines) + "\n"), "fx", smoke)


# lines 61-76 of the remote log of run ...-20261225-055712-childcg (the remote bench host's iowait stall of the CHILDCG main run), as text
C_LINES_61_76 = (
    "PUBBENCH-HOSTCPU t_ns=1642224616241377 cpu=267262,428312225,23343558,2126673680,43987113,0,7469336,0 qemu=26660 hz=100\n"
    "PUBBENCH-HOSTCPU t_ns=1642234635614798 cpu=267269,428312413,23343642,2126687897,43988655,0,7469345,0 qemu=26863 hz=100\n"
    "PUBBENCH-HOSTCPU t_ns=1642244656911814 cpu=267271,428312517,23343676,2126700743,43991656,0,7469350,0 qemu=26893 hz=100\n"
    "PUBBENCH-HOSTCPU t_ns=1642254696240746 cpu=267272,428312552,23343702,2126713431,43994904,0,7469369,0 qemu=26934 hz=100\n"
    "PUBBENCH-HOSTCPU t_ns=1642264718483102 cpu=267273,428312576,23343717,2126726142,43998109,0,7469392,0 qemu=26963 hz=100\n"
    "PUBBENCH-HOSTCPU t_ns=1642274740709734 cpu=267275,428312629,23343736,2126739200,44000953,0,7469416,0 qemu=26993 hz=100\n"
    "PUBBENCH-HOSTCPU t_ns=1642284762576978 cpu=267279,428312674,23343776,2126751496,44004555,0,7469441,0 qemu=27036 hz=100\n"
    "PUBBENCH-HOSTCPU t_ns=1642294783955083 cpu=267281,428312682,23343800,2126762933,44009056,0,7469455,0 qemu=27066 hz=100\n"
    "PUBBENCH-HOSTCPU t_ns=1642304804535465 cpu=267285,428312704,23343810,2126775472,44012441,0,7469476,0 qemu=27105 hz=100\n"
    "PUBBENCH-HOSTCPU t_ns=1642314833090859 cpu=267286,428312726,23343832,2126788392,44015445,0,7469492,0 qemu=27144 hz=100\n"
    "PUBBENCH-HOSTCPU t_ns=1642324855159583 cpu=267287,428312745,23343851,2126800693,44019063,0,7469509,0 qemu=27183 hz=100\n"
    "PUBBENCH-HOSTCPU t_ns=1642334875777839 cpu=267288,428312770,23343871,2126813137,44022542,0,7469527,0 qemu=27211 hz=100\n"
    "PUBBENCH-HOSTCPU t_ns=1642344897118291 cpu=267290,428312790,23343898,2126825919,44025669,0,7469544,0 qemu=27251 hz=100\n"
    "PUBBENCH-HOSTCPU t_ns=1642354917477050 cpu=267300,428312886,23343970,2126838195,44029173,0,7469566,0 qemu=27324 hz=100\n"
    "PUBBENCH-HOSTCPU t_ns=1642364937065501 cpu=267300,428312953,23344005,2126849664,44033565,0,7469594,0 qemu=27357 hz=100\n"
    "PUBBENCH-HOSTCPU t_ns=1642374957034647 cpu=267304,428313091,23344127,2126863838,44035090,0,7469600,0 qemu=27526 hz=100\n"
)


# ---- counter-cases (Amendment 5), each prints SELFTEST-ROW <name>: PASS|FAIL|SETUP-FAIL ----


def _hc_lines(specs, t0=5_000_000_000_000, step=10_000_000_000):
    """PUBBENCH-HOSTCPU lines for a list of (io cores, qemu cores, other cores) per 10 s interval; the first line is the base."""
    lines, iow, q, usr, t = [], 0, 0, 0, t0
    mk = lambda: "PUBBENCH-HOSTCPU t_ns=%d cpu=%d,0,0,0,%d,0,0,0 qemu=%d hz=100 dsk=none" % (t, usr, iow, q)
    lines.append(mk())
    for io, qq, oth in specs:
        t += step
        iow += int(round(io * 1000))
        q += int(round(qq * 1000))
        usr += int(round((oth + qq) * 1000))
        lines.append(mk())
    return lines


def _mon_feed(lines=(), samples=()):
    m = EarlyStop()
    for s in samples:
        m.add_sample(s)
    for l in lines:
        m.add_hostcpu(l + "\n")
    return m


def _smp_e(i, mem=14 * 1048576, pswp=1000, t0=5_000_000_000_000):
    return {"mono": t0 + i * 30_000_000_000, "memavail_kb": mem, "pswpout": pswp}


def selftest_early(row, setup_fail):
    import inspect
    # D2: the limit is 6 GiB = 6291456 kB, strictly below
    c = lambda mem: _mon_feed(samples=[_smp_e(0), _smp_e(1, mem=mem)]).certain()
    a, b = c(6291456), c(6291455)
    row("CC-EARLY-D2", a is None and b is not None and b[0] == "D2" and abs(b[1] - 30.0) < 1e-9, "6291456 -> %s, 6291455 -> %s" % (a, b))
    # D3: > 16384 pages over the first sample; 16384 is not enough
    c = lambda d: _mon_feed(samples=[_smp_e(0, pswp=500), _smp_e(1, pswp=500 + d)]).certain()
    a, b = c(16384), c(16385)
    row("CC-EARLY-D3", a is None and b is not None and b[0] == "D3", "+16384 -> %s, +16385 -> %s" % (a, b))
    # D7: three consecutive qualifying intervals (io > 2.5, q < 0.1); two are not enough; io exactly 2.5 does not qualify
    q = (3.0, 0.02, 0.0)
    base = [(0.1, 0.5, 0.0)] * 2
    m2 = _mon_feed(_hc_lines(base + [q, q] + [(0.1, 0.5, 0.0)]), [_smp_e(0)])
    m3 = _mon_feed(_hc_lines(base + [q, q, q]), [_smp_e(0)])
    me = _mon_feed(_hc_lines(base + [(2.5, 0.02, 0.0)] * 5), [_smp_e(0)])
    mq = _mon_feed(_hc_lines(base + [(3.0, 0.1, 0.0)] * 5), [_smp_e(0)])
    e3 = m3.events()
    row("CC-EARLY-D7", m2.certain() is None and me.certain() is None and mq.certain() is None and len(e3) == 1 and e3[0]["rule"] == "D7"
        and e3[0]["n"] == 5 and abs(e3[0]["t_s"] - 50.0) < 1e-6,
        "two=%s io2.5=%s q0.1=%s three=%s" % (m2.certain(), me.certain(), mq.certain(), e3))
    # a pswpout that goes back after a +20000 rise: D3 is never certain in that attempt
    m = _mon_feed(samples=[_smp_e(0, pswp=1000), _smp_e(1, pswp=900), _smp_e(2, pswp=21000)])
    m_ok = _mon_feed(samples=[_smp_e(0, pswp=1000), _smp_e(1, pswp=21000)])
    row("CC-EARLY-RESET", m.certain() is None and m_ok.certain() is not None and m_ok.certain()[0] == "D3", "reset -> %s, no reset -> %s" % (m.certain(), m_ok.certain()))
    # no arm, case, block, kernel or guest argument; the same inputs give the same answer for monitors made for every arm
    names = set()
    for fn in (EarlyStop.__init__, EarlyStop.add_sample, EarlyStop.add_hostcpu, EarlyStop.certain, EarlyStop.events):
        names |= set(inspect.signature(fn).parameters)
    bad = {n for n in names if re.search(r"arm|case|block|kernel|guest|log|file|path", n)}
    outs = []
    for _arm in (1, 2, 3, 4):
        mm = _mon_feed(_hc_lines(base + [q, q, q]), [_smp_e(0, pswp=0), _smp_e(1, mem=1, pswp=99999)])
        outs.append(json.dumps(mm.events(), sort_keys=True))
    row("CC-EARLY-ARM", not bad and len(set(outs)) == 1 and len(json.loads(outs[0])) == 3, "parameter names %s; bad %s" % (sorted(names), sorted(bad)))
    # guest-side lines fed through add_hostcpu are ignored; D1-only input (other cores 15 for 6+ intervals) makes nothing certain
    g = ["PUBBENCH-STOP phase 3 reason stall held_before_bytes 1", "[ 12.000000] Out of memory: Killed process 77 (app)",
         "PUBBENCH-SAMPLE n=9 t=1 phase=3 edge=- cpu_steal=500 cpu_user=500 cpu_idle=0", "PUBBENCH-RESULT arm=4 stop=oom datafail=1",
         "PUBBENCH-HOSTCPU garbage"]
    mg = _mon_feed(g * 5, [_smp_e(0), _smp_e(1)])
    md = _mon_feed(_hc_lines([(0.1, 0.5, 15.0)] * 8), [_smp_e(0), _smp_e(1)])
    # the live reader: a torn last line waits for its newline, complete lines come once
    import tempfile
    td = tempfile.mkdtemp(dir=os.path.expanduser("~/bench-root/.tmp-harness"), prefix="queue-tail.")
    tp = os.path.join(td, "t.log")
    tail_ok = False
    try:
        tl = LogTail(tp)
        r0 = tl.new_lines()
        with open(tp, "a") as f:
            f.write("one\ntw")
        r1 = tl.new_lines()
        with open(tp, "a") as f:
            f.write("o\n")
        r2 = tl.new_lines()
        tail_ok = r0 == [] and r1 == ["one"] and r2 == ["two"] and tl.new_lines() == []
    finally:
        os.remove(tp)
        os.rmdir(td)
    row("CC-EARLY-G", mg.certain() is None and md.certain() is None and not mg.events() and not md.events() and tail_ok,
        "guest %s, D1-only %s, tail %s" % (mg.certain(), md.certain(), tail_ok))
    # an early-stopped attempt (D3 fired) whose guest log holds a DATA-FAIL class is a RESULT
    smp = _samples(pswp=[0, 20000, 20000, 20000, 20000])
    txt = "PUBBENCH-DATA-FAIL app 3 page 77 version 1 class 2 byte 1234\n"
    f, cl, fi = _fires("D3", smp, guest=parse_guest(txt), arm=1, text=txt)
    f2, cl2, fi2 = _fires("D3", smp)
    row("CC-NEVER-E", "D3" in f and run_status(fi, cl) == "RESULT" and "D3" in f2 and run_status(fi2, cl2) == "DISCARDED", "%s %s | %s" % (run_status(fi, cl), f, run_status(fi2, cl2)))


RP_RUNS = {"R1": "pb-main-b0-a4-20261225-225103-childcg3", "R2": "pb-main-b0-a4-20261225-055712-childcg",
           "R3": "pb-main-b0-a4-20261224-044009", "R4": "pb-main-b0-a4-20261224-134909-metatrial"}


def _load_run(runid):
    mf = os.path.join(LOGS, "pubbench-run-%s.json" % runid)
    drv = os.path.join(LOGS, "pubbench-%s-drv.log" % runid)
    rem = os.path.join(LOGS, "benchhost", "pubbench-%s-remote.log" % runid)
    if not (os.path.exists(mf) and os.path.exists(drv)):
        return None
    man = json.load(open(mf))
    return man, open(drv, errors="replace").read(), open(rem, errors="replace").read() if os.path.exists(rem) else ""


def selftest_replay(row, setup_fail):
    runs = {k: _load_run(v) for k, v in RP_RUNS.items()}
    miss = [k for k, v in runs.items() if v is None]
    if miss:
        for n in ("RP-1", "RP-2", "RP-3", "RP-4", "RP-5", "RP-6"):
            setup_fail(n, "the recorded run(s) %s are missing under %s" % (",".join(miss), LOGS))
        return
    mons = {k: replay_early(v[0]["host_samples"], drv_hostcpu_lines(v[1])) for k, v in runs.items()}
    ev = {k: {e["rule"]: e for e in m.events()} for k, m in mons.items()}
    near = lambda e, n, t: e is not None and e["n"] == n and abs(e["t_s"] - t) < 0.005
    e1, e2 = ev["R1"], ev["R2"]
    row("RP-1", mons["R1"].certain()[0] == "D3" and near(e1.get("D3"), 23, 689.25) and near(e1.get("D7"), 272, 2782.04) and near(e1.get("D2"), 123, 3803.62),
        replay_line("R1", mons["R1"]))
    row("RP-2", mons["R2"].certain()[0] == "D7" and near(e2.get("D7"), 51, 526.39) and near(e2.get("D3"), 32, 947.64) and "D2" not in e2
        and not any(e["rule"] == "D1" for e in mons["R2"].events()), replay_line("R2", mons["R2"]))
    row("RP-3", mons["R3"].certain() is None and not mons["R3"].events(), replay_line("R3", mons["R3"]))
    row("RP-4", mons["R4"].certain() is None and not mons["R4"].events(), replay_line("R4", mons["R4"]))
    # RP-5: a recorded run cut where the rule became certain judges the rule; one step earlier does not
    g0 = parse_guest("")
    k1c, _, _, k0c = clock_k1_k3(runs["R1"][0]["host_samples"][:23])

    def judge(R, ns, nlines):
        man, drv, rem = runs[R]
        smp = man["host_samples"][:ns]
        lines = drv.splitlines()[:nlines]
        rem_cut = "\n".join(lines) + "\n"
        k1, _, _, k0 = clock_k1_k3(smp)
        d7 = d7_rule(rem_cut)
        fired, _ = discard_rules(smp, g0, 4, k1, 1.0, [], "", k0, rem_cut, d7)
        return fired, d7
    s1 = runs["R1"][0]["host_samples"]
    t23 = s1[22]["mono"]
    cut1 = len([l for l in runs["R1"][1].splitlines() if (hostcpu_t(l) or 0) <= t23 and "PUBBENCH-HOSTCPU " in l])
    drv1 = runs["R1"][1].splitlines()
    k = 0
    while k < len(drv1) and not ("PUBBENCH-HOSTCPU " in drv1[k] and (hostcpu_t(drv1[k]) or 0) > t23):
        k += 1
    f23, _ = judge("R1", 23, k)
    f22, _ = judge("R1", 22, k)
    man2, drv2, _ = runs["R2"]
    t65 = hostcpu_t(drv2.splitlines()[64])
    ns65 = len([s for s in man2["host_samples"] if s["mono"] <= t65])
    f65, d65 = judge("R2", ns65, 65)
    f64, d64 = judge("R2", ns65 - 1 if hostcpu_t(drv2.splitlines()[63]) < man2["host_samples"][ns65 - 1]["mono"] else ns65, 64)
    names = lambda f: {x[0] for x in f}
    row("RP-5", "D3" in names(f23) and any("20023" in x[1] for x in f23 if x[0] == "D3") and "D3" not in names(f22) and "D7" in names(f65)
        and "first window fired at 511.10 s" in dict(f65)["D7"] and ns65 == 18 and "D7" not in names(f64) and cut1 > 0,
        "R1 [:23] %s [:22] %s; R2 line 65 (%d samples) %s line 64 %s" % (sorted(names(f23)), sorted(names(f22)), ns65, sorted(names(f65)), sorted(names(f64))))
    # RP-6: the rules the replay makes certain at the end of the data are the D2/D3/D7 discard_rules gives on the full data
    want = {"R1": {"D2", "D3", "D7"}, "R2": {"D3", "D7"}, "R3": set(), "R4": set()}
    got, judged = {}, {}
    for R, (man, drv, rem) in runs.items():
        gl = man.get("guest_log")
        text = open(os.path.join(LOGS, "benchhost", gl), errors="replace").read() if gl and os.path.exists(os.path.join(LOGS, "benchhost", gl)) else None
        clkp = os.path.join(LOGS, "benchhost", gl[:-4] + ".clk") if gl else ""
        if text is None:
            setup_fail("RP-6", "guest log of %s missing" % R)
            return
        clk = open(clkp).read().splitlines() if os.path.exists(clkp) else []
        r = rejudge_core(man, text, rem, clk)
        judged[R] = {x[0] for x in r["fired"]} & {"D2", "D3", "D7"}
        got[R] = {e["rule"] for e in mons[R].events()}
    row("RP-6", got == judged == want, "replay %s, discard_rules %s" % ({k: sorted(v) for k, v in got.items()}, {k: sorted(v) for k, v in judged.items()}))


def selftest_d2remote(row, setup_fail):
    """row D2REMOTE: R1 (childcg3, remote-run.sh's D2 abort at 3875 s, exit 5) gives early=D2-remote@3875 (R2, childcg: D2-remote@3268, drv log line 340) with D2 among
    the END rules, also when the driver's own monitor had fired first (D3@689.25); R3, R4 (no abort) keep the monitor's value; and
    L(main a4) with only that END stays 11400 s (early=none gives 4650 s)."""
    import shutil
    import tempfile
    runs = {k: _load_run(v) for k, v in RP_RUNS.items()}
    if any(v is None for v in runs.values()):
        setup_fail("CC-D2REMOTE", "a recorded run is missing: %s" % [k for k, v in runs.items() if v is None])
        return
    got = {}
    for k, (man, drv, rem) in runs.items():
        e = attempt_early(man.get("driver_rc"), None, drv, rem)
        got[k] = early_text(e["rule"], e["t_s"]) if e else "none"
    d3 = {"rule": "D3", "t_s": 689.25, "values": "x"}
    man1, drv1, rem1 = runs["R1"]
    e_both = attempt_early(man1.get("driver_rc"), d3, drv1, rem1)
    e_mon = attempt_early(0, d3, runs["R3"][1], runs["R3"][2])
    e_rc5 = attempt_early(5, None, "PUBBENCH-JOB ended after 3880 s (box-time only) ABORT=D2\n")
    res = attempt_res("DISCARDED", ["D6"], ["D6 (no result)"], 3875, early_text(e_both["rule"], e_both["t_s"]), man1)
    base = os.path.expanduser("~/bench-root/.tmp-harness")
    os.makedirs(base, exist_ok=True)
    td = tempfile.mkdtemp(dir=base, prefix="queue-d2r.")
    try:
        Ls = {}
        for tag, r in (("D2-remote", res), ("none", dict(res, early=None))):
            sid = "d2r" + tag.replace("-", "").lower()
            qp = _set_new(td, sid)
            st0 = read_queue(qp)
            it = st0.by_key["main-b0-a4"]
            q_append(qp, q_line("START", _T0, item=it.key, attempt=1, runid="pb-main-b0-a4-20261226-000000-" + sid))
            q_append(qp, q_line("END", _T0 + 3875, **end_kv(it, 1, r["status"], "pb-main-b0-a4-20261226-000000-" + sid, r, fmt_utc(_T0))))
            st = read_queue(qp)
            Ls[tag] = (st.L(it), st.ends[it.key][-1]["kv"])
    finally:
        shutil.rmtree(td, ignore_errors=True)
    kv = Ls["D2-remote"][1]
    eb, e5 = e_both or {}, e_rc5 or {}      # a None (no early stop seen) is a FAIL of the row, not a crash of the self-test
    et = lambda e: early_text(e["rule"], e["t_s"]) if e else "none"
    row("CC-D2REMOTE", got == {"R1": "D2-remote@3875.00", "R2": "D2-remote@3268.00", "R3": "none", "R4": "none"} and eb.get("rule") == "D2-remote"
        and "D3@689.25" in eb.get("values", "") and e_mon is d3 and e5.get("rule") == "D2-remote" and e5.get("t_s") == 3880
        and kv["early"] == "D2-remote@3875.00" and "D2" in kv["rules"].split(",") and "remote-run.sh abort at 3875.00 s" in kv["reasons"]
        and Ls["D2-remote"][0] == 11400 and Ls["none"][0] == 4650,
        "recorded %s; R1 with the monitor's D3 %s; exit 5 alone %s; END early=%s rules=%s; L(main a4) %s (early=none: %s)" % (
            got, et(e_both), et(e_rc5), kv["early"], kv["rules"], Ls["D2-remote"][0], Ls["none"][0]))


class _Stop(BaseException):
    pass


_PINS = {"kernel_commit": "a" * 40, "bzimage_sha256": "b" * 64, "release": "7.4.0-rc3-cpte", "config_sha256": "c" * 64,
         "provisioner_sha256": "d" * 64, "harness_commit": "e" * 40, "pubgen_sha256": "f" * 64, "template_sha256": "1" * 64,
         "initramfs_content_sha256": "2" * 64}
_STOCK_BZ = "9" * 64
_KBUILD = "pubbench-sel"       # the SET line's kbuild in the rows (explicit: the rows do not follow PUBLIC.pins)
_T0 = 1798243200      # 2026-12-26T00:00:00Z


class _FakeHooks(SetHooks):
    """A scripted world: script(key, attempt) -> status or (status, overrides); the clock moves by the box seconds and the sleeps."""

    allow_any_window = True

    def __init__(self, script, t0=_T0, gates=None, max_sleeps=400, on_attempt=None, guests=None, check_cost=0):
        self.t, self.script, self.gates, self.sleeps, self.max_sleeps = t0, script, list(gates or []), [], max_sleeps
        self.check_cost = check_cost        # the seconds one guest check takes on this clock
        self.log, self.on_attempt, self.wcalls = [], on_attempt, 0
        self.guests, self.ev = {k: list(v) for k, v in (guests or {}).items()}, []      # runid -> answers (the last one repeats)

    def guest_state(self, runid):
        g = self.guests.get(runid) or ["gone"]
        s = g.pop(0) if len(g) > 1 else g[0]
        self.ev.append(("check", runid, s))
        self.t += self.check_cost
        return s

    def stop_guest(self, runid):
        self.ev.append(("stop", runid))
        return 0

    def now(self):
        return self.t

    def clock(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s
        if len(self.sleeps) > self.max_sleeps:
            raise _Stop("too many sleeps")

    def gate(self):
        return self.gates.pop(0) if self.gates else True

    def attempt(self, item, attempt, runid, st):
        self.log.append((item.key, attempt))
        self.ev.append(("START", item.key))
        if len(self.log) > 300:       # a driver that never stops (a broken cap) ends the row, it does not hang the suite
            raise _Stop("runaway: more than 300 attempts")
        if self.on_attempt:
            self.on_attempt(item, attempt)
        r = self.script(item.key, attempt)
        status, ov = (r, {}) if isinstance(r, str) else r
        pins = {"bzimage_sha256": _STOCK_BZ if item.stock else _PINS["bzimage_sha256"], "release": _PINS["release"],
                "provisioner_sha256": _PINS["provisioner_sha256"], "pubgen_sha256": _PINS["pubgen_sha256"],
                "template_sha256": _PINS["template_sha256"], "initramfs_content_sha256": _PINS["initramfs_content_sha256"],
                "harness_ctl": _PINS["harness_commit"], "harness_benchhost": _PINS["harness_commit"]}
        res = {"status": status, "rules": [], "reasons": [], "box_s": 3000, "early": None, "classes": [], "timeout": False, "pins": pins}
        res.update(ov)
        self.t += res["box_s"]
        return res

    def windows(self, sid, st):
        self.wcalls += 1


def _set_new(td, sid, cases="main", after=None, go=True, loadlog=None):
    pf = os.path.join(td, "pins-%s.txt" % sid)
    with open(pf, "w") as f:
        f.write("".join("%s=%s\n" % kv for kv in _PINS.items()))
    with contextlib.redirect_stdout(io.StringIO()):
        rc = set_init(sid, cases, pf, _STOCK_BZ if cases == "AB" else None, after, loadlog, logdir=td, now=_T0, kbuild=_KBUILD,
                      public=None)       # _PINS are made up: no PUBLIC.pins cross-check
        if go and rc == 0:
            set_go(sid, "D1", logdir=td, now=_T0)
    return queue_path(sid, td)


def _set_drive(sid, hk, td, **kw):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        try:
            rc = set_run(sid, hk, logdir=td, **kw)
        except _Stop as e:
            rc = "STOP:%s" % e
    return rc, buf.getvalue()


def _synthetic(td_path, sid, specs):
    """specs: [(item key, attempt, outcome, extra kv)] -> queue text appended to the init lines (START and END per spec)."""
    t = _T0
    for key, att, outc, kv in specs:
        q_append(td_path, q_line("START", t, item=key, attempt=att, runid="x"))
        t += 100
        q_append(td_path, q_line("END", t, item=key, attempt=att, outcome=outc, runid="x", box_s=kv.get("box_s", 3000), early="none",
                                 rules=kv.get("rules", "none"), classes=kv.get("classes", "none"), timeout=kv.get("timeout", 0), started=fmt_utc(t - 100)))
        t += 1


def _pass_text(stretches, dt=60.0):
    """A load log: for each (start_epoch, seconds) a PASS line every 60 s; between them one FAIL line."""
    lines, up = [], 1000
    for s, secs in stretches:
        t = s
        while t <= s + secs:
            lines.append("T %s up %d dt %.1f GATE PASS iowait=0 other=0" % (fmt_utc(t), up + int(t - stretches[0][0]), dt))
            t += 60
        lines.append("T %s up %d dt %.1f GATE FAIL fail=other" % (fmt_utc(s + secs + 60), up + int(s + secs + 60 - stretches[0][0]), dt))
    return "\n".join(lines) + "\n"


def selftest_set(row, setup_fail):
    import shutil
    import tempfile
    import threading
    base = os.path.expanduser("~/bench-root/.tmp-harness")
    os.makedirs(base, exist_ok=True)
    td = tempfile.mkdtemp(dir=base, prefix="queue-set.")
    try:
        _selftest_set_rows(row, td, threading, tempfile)
    finally:
        shutil.rmtree(td, ignore_errors=True)


def _selftest_set_rows(row, td, threading, tempfile):
    # row ORDER: a pure function of (seed, cases); the attempt-1 order never moves with outcomes
    want_main = [(0, [4, 3, 1, 2]), (3, [2, 4, 3, 1]), (2, [4, 1, 2, 3]), (4, [1, 2, 3, 4]), (1, [2, 3, 4, 1])]
    keys_main = ["main-b%d-a%d" % (b, a) for b, arms in want_main for a in arms]
    ab = [("B", 2), ("B", 0), ("A", 0), ("A", 3), ("B", 3), ("A", 4), ("B", 4), ("A", 1), ("B", 1), ("A", 2)]
    keys_ab, plan = [], {(e["case"], e["block"]): e["arms"] for e in make_plan(SEED_DEFAULT)["order"]}
    for i, (c, b) in enumerate(ab):
        keys_ab += ["%s-b%d-a%d" % (c, b, a) for a in plan[(c, b)]]
        if i % 2 == 1:
            keys_ab.append("stock-b%d-a1" % ((i - 1) // 2))
    k_main, k_ab = [i.key for i in set_order("main")], [i.key for i in set_order("AB")]

    def first_attempts(script, sid):
        qp = _set_new(td, sid)
        hk = _FakeHooks(script)
        rc, out = _set_drive(sid, hk, td)
        return rc, [k for k, a in hk.log if a == 1], hk

    s_clean = lambda k, a: "MEASURED"
    s_noisy = lambda k, a: "DISCARDED" if (k.endswith("a4") or k.endswith("a2")) and a < 2 else "MEASURED"
    rc1, f1, _ = first_attempts(s_clean, "ordera")
    rc2, f2, _ = first_attempts(s_noisy, "orderb")
    row("CC-ORDER", k_main == keys_main and k_ab == keys_ab and len(keys_ab) == 45 and f1 == keys_main and f2 == keys_main and rc1 == 0 and rc2 == 0
        and set_order("main") == set_order("main", SEED_DEFAULT),
        "main %s; AB %s; clean %s noisy %s rc %s %s" % (k_main == keys_main, k_ab == keys_ab, f1 == keys_main, f2 == keys_main, rc1, rc2))

    # row REQ: re-queue after every fresh item, in the order of the last discard; 4 attempts then UNMEASURED; a NOSTART is no attempt
    def s_req(k, a):
        if k == "main-b0-a4":
            return "DISCARDED"
        if k == "main-b0-a3":
            return "DISCARDED" if a == 1 else "MEASURED"
        if k == "main-b3-a2":
            return "NOSTART" if a == 1 and not s_req.done else "MEASURED"
        return "MEASURED"
    s_req.done = False

    def on_att(item, attempt):
        if item.key == "main-b3-a2" and attempt == 1 and s_req.seen:
            s_req.done = True
        if item.key == "main-b3-a2" and attempt == 1:
            s_req.seen = True
    s_req.seen = False
    qp = _set_new(td, "req")
    hk = _FakeHooks(s_req, on_attempt=on_att)
    rc, out = _set_drive("req", hk, td)
    st = read_queue(qp)
    seq = [(k, a) for k, a in hk.log]
    tail = [x for x in seq if x[1] > 1]
    want_tail = [("main-b0-a4", 2), ("main-b0-a3", 2), ("main-b0-a4", 3), ("main-b0-a4", 4)]
    nos = [e for e in st.ends["main-b3-a2"]]
    row("CC-REQ", rc == 0 and tail == want_tail and st.unmeasured("main-b0-a4") and st.closed and len(st.counted("main-b3-a2")) == 1
        and [e["kv"]["attempt"] for e in nos][-1] == "1" and not st.pending() and max(a for k, a in seq) == 4,
        "rc=%s tail=%s unmeasured=%s main-b3-a2 ends=%s" % (rc, tail, st.unmeasured("main-b0-a4"), [(e["kv"]["attempt"], e["kv"]["outcome"]) for e in nos]))

    # row CAP: an arm at 8 discards halts; the queue at 2 x items attempts halts (state-derived, so it stays halted)
    qp = _set_new(td, "capa")
    hk = _FakeHooks(lambda k, a: "DISCARDED" if k.endswith("-a4") else "MEASURED")
    rc, out = _set_drive("capa", hk, td)
    st = read_queue(qp)
    n4 = sum(len(st.discards(i.key)) for i in st.items if i.arm == 4)
    halts = [r for r in st.recs if r["tag"] == "HALT"]
    hk2 = _FakeHooks(lambda k, a: "MEASURED")
    rc_b, out_b = _set_drive("capa", hk2, td)
    ok_a = rc == 4 and n4 == 8 and len(halts) == 1 and halts[0]["kv"]["reason"] == "CAPPED" and not st.closed and rc_b == 4 and not hk2.log
    qp = _set_new(td, "capb")
    specs = []
    its = set_order("main")
    # 7 discards per arm (5 items: 4+3 discards on two of them gives UNMEASURED/pending 3), 12 more attempts of kept items: 28 + 12 = 40
    for arm in ARMS:
        its_a = [i for i in its if i.arm == arm]
        for a in range(1, 5):
            specs.append((its_a[0].key, a, "DISCARDED", {}))          # item 0 of the arm: 4 discards, UNMEASURED
        for a in range(1, 4):
            specs.append((its_a[1].key, a, "DISCARDED", {}))          # item 1: 3 discards, still pending
        for it in its_a[2:]:
            specs.append((it.key, 1, "MEASURED", {}))                 # 3 kept
    _synthetic(qp, "capb", specs)
    stb = read_queue(qp)
    att = stb.n_attempts()
    row("CC-CAP", ok_a and att == 40 and stb.head() is not None and stb.halt_reason() == "CAPPED"
        and max(stb.group_discards().values()) == 7 and read_queue(_set_new(td, "capc")).halt_reason() is None,
        "arm cap: rc=%s n4=%s halts=%s again rc=%s; queue cap: attempts=%s arm max=%s halt=%s" % (
            rc, n4, [h["kv"]["reason"] for h in halts], rc_b, att, max(stb.group_discards().values()), stb.halt_reason()))

    # row RESUME: a START without END becomes END LOST once; a torn last line is ignored, reported and never joined to the next line
    qp = _set_new(td, "resume")
    q_append(qp, q_line("START", _T0 + 5, item="main-b0-a4", attempt=1, runid="pb-x"))
    with open(qp, "a") as f:
        f.write("END 2026-12-26T00:10:00Z item=main-b0-a4 attempt=1 outc")       # torn: no newline, no eol
    hk = _FakeHooks(lambda k, a: "MEASURED")
    rc_a, out_a = _set_drive("resume", hk, td, max_attempts=0)
    st1 = read_queue(qp)
    rc_b, out_b = _set_drive("resume", _FakeHooks(lambda k, a: "MEASURED"), td, max_attempts=0)
    st2 = read_queue(qp)
    lost1 = [e for e in st1.ends["main-b0-a4"] if e["kv"]["outcome"] == "LOST"]
    lost2 = [e for e in st2.ends["main-b0-a4"] if e["kv"]["outcome"] == "LOST"]
    hk3 = _FakeHooks(lambda k, a: "MEASURED")
    _set_drive("resume", hk3, td, max_attempts=1)
    row("CC-RESUME", len(lost1) == 1 and len(lost2) == 1 and "torn" in out_a and st1.torn is None and not st1.open_starts()
        and len(st1.discards("main-b0-a4")) == 1 and hk3.log == [(keys_main[1], 1)] and "D6" in lost1[0]["kv"]["rules"]
        and read_queue(qp).next_attempt(read_queue(qp).items[0]) == 2 and read_queue(qp).pending()[-1].key == "main-b0-a4",
        "LOST after first %d, after second %d; torn reported %s; next attempt %s" % (len(lost1), len(lost2), "torn" in out_a, hk3.log))

    # row LOSTGUEST: before the next START after a LOST (or DRIVER-ERROR / OPERATOR / check=1) END, the lost run's guest
    # is shown gone: alive -> one stop request, no START until gone; still alive after LOST_WAIT_S -> HALT LOST-ALIVE, no START;
    # gone -> START at once.  A MEASURED END needs no check.  The shell half (the bench-host script stopreq check on a real lock) is selftest.sh's.
    rid_l = "pb-main-b0-a4-20261226-000000-lostg"

    def lost_drive(sid, guests, end=None):
        qp = _set_new(td, sid)
        q_append(qp, q_line("START", _T0 + 5, item=keys_main[0], attempt=1, runid=rid_l))
        if end:
            q_append(qp, q_line("END", _T0 + 6, item=keys_main[0], attempt=1, outcome=end, runid=rid_l, box_s=0, early="none", rules="D6",
                                classes="none", timeout=0, started=fmt_utc(_T0 + 5), reasons="x"))
        hk = _FakeHooks(lambda k, a: "MEASURED", guests=guests)
        rc, out = _set_drive(sid, hk, td, max_attempts=1)
        return rc, hk, read_queue(qp), out
    rc_a, hk_a, st_a, _ = lost_drive("lga", {rid_l: ["alive", "alive", "gone"]})
    ok_a = rc_a == 0 and hk_a.ev == [("check", rid_l, "alive"), ("stop", rid_l), ("check", rid_l, "alive"), ("check", rid_l, "gone"),
                                     ("START", keys_main[1])] and hk_a.sleeps == [LOST_POLL_S, LOST_POLL_S]
    rc_b, hk_b, st_b, out_b = lost_drive("lgb", {rid_l: ["alive"]})
    halts_b = [r["kv"]["reason"] for r in st_b.recs if r["tag"] == "HALT"]
    ok_b = (rc_b == 4 and not hk_b.log and halts_b == ["LOST-ALIVE"] and [e for e in hk_b.ev if e[0] == "stop"] == [("stop", rid_l)]
            and sum(hk_b.sleeps) == LOST_WAIT_S and not [r for r in st_b.recs if r["tag"] == "START" and r["kv"]["runid"] != rid_l])
    hk_b2 = _FakeHooks(lambda k, a: "MEASURED", guests={rid_l: ["gone"]})       # the halt is not sticky: the next driver checks again
    rc_b2, _ = _set_drive("lgb", hk_b2, td, max_attempts=1)
    ok_b2 = rc_b2 == 0 and hk_b2.ev == [("check", rid_l, "gone"), ("START", keys_main[1])]
    rc_c, hk_c, _, _ = lost_drive("lgc", {rid_l: ["gone"]})
    ok_c = rc_c == 0 and hk_c.ev == [("check", rid_l, "gone"), ("START", keys_main[1])] and not hk_c.sleeps
    rc_d, hk_d, _, _ = lost_drive("lgd", {rid_l: [None]})
    ok_d = rc_d == 4 and not hk_d.log and not [e for e in hk_d.ev if e[0] == "stop"]
    rc_e, hk_e, _, _ = lost_drive("lge", {rid_l: ["alive", "gone"]}, end="DRIVER-ERROR")
    rc_f, hk_f, _, _ = lost_drive("lgf", {rid_l: ["alive"]}, end="MEASURED")
    ok_ef = rc_e == 0 and hk_e.ev[:2] == [("check", rid_l, "alive"), ("stop", rid_l)] and rc_f == 0 and hk_f.ev == [("START", keys_main[1])]
    ans = lambda live, end=True: "PUBBENCH-ALIVE job.pgid recorded 51\nPUBBENCH-ALIVE qemu.pid recorded 60\nPUBBENCH-ALIVE live %s\n%s" % (
        live, "PUBBENCH-ALIVE-END\n" if end else "")
    ok_p = (guest_state_of(0, ans("held")) == "alive" and guest_state_of(0, ans("free")) == "gone" and guest_state_of(0, ans("none")) == "gone"
            and guest_state_of(0, ans("free", False)) is None and guest_state_of(255, ans("free")) is None and guest_state_of(0, "") is None)
    row("CC-LOSTGUEST", ok_a and ok_b and ok_b2 and ok_c and ok_d and ok_ef and ok_p,
        "alive->gone %s %s; still alive rc=%s halts=%s starts=%s sleeps=%s; again gone %s; gone %s; no answer rc=%s; DRIVER-ERROR %s, MEASURED %s; parse %s" % (
            ok_a, hk_a.ev, rc_b, halts_b, hk_b.log, sum(hk_b.sleeps), ok_b2, ok_c, rc_d, hk_e.ev[:2], hk_f.ev, ok_p))

    # row ID: pins that differ end the attempt STOP-IDENTITY (not a discard, not re-queued) and halt the set; a pin not shown is no mismatch
    qp = _set_new(td, "ident")
    bad = dict(_PINS, bzimage_sha256="0" * 64)
    ids = {"n": 0}

    def s_id(k, a):
        ids["n"] += 1
        return ("MEASURED", {"pins": {"bzimage_sha256": "0" * 64}}) if ids["n"] == 3 else "MEASURED"
    hk = _FakeHooks(s_id)
    rc, out = _set_drive("ident", hk, td)
    st = read_queue(qp)
    third = keys_main[2]
    e3 = st.ends[third][0]["kv"]
    hk_again = _FakeHooks(lambda k, a: "MEASURED")
    rc_again, _ = _set_drive("ident", hk_again, td)
    qp2 = _set_new(td, "ident2")
    hk_np = _FakeHooks(lambda k, a: ("MEASURED", {"pins": {}}))
    rc_np, _ = _set_drive("ident2", hk_np, td, max_attempts=3)
    pf = os.path.join(td, "pins-bad.txt")
    msgs = []
    for name, content in (("missing", "".join("%s=%s\n" % kv for kv in _PINS.items() if kv[0] != "release")),
                          ("extra", "".join("%s=%s\n" % kv for kv in _PINS.items()) + "bogus=1\n"),
                          ("dirty", "".join("%s=%s\n" % kv for kv in dict(_PINS, harness_commit="e" * 40 + "-dirty").items()))):
        with open(pf, "w") as f:
            f.write(content)
        with contextlib.redirect_stdout(io.StringIO()) as b:
            rc_i = set_init("badpins" + name, "main", pf, logdir=td, now=_T0)
        msgs.append((rc_i, b.getvalue()))
    row("CC-ID", rc == 4 and len(hk.log) == 3 and e3["outcome"] == "STOP-IDENTITY" and not st.discards(third) and st.halt_reason() == "STOP-IDENTITY"
        and [h["kv"]["reason"] for h in st.recs if h["tag"] == "HALT"] == ["STOP-IDENTITY"] and rc_again == 4 and not hk_again.log
        and "bzimage_sha256" in e3.get("identity", "") and rc_np == 0 and all(read_queue(qp2).kept(k) for k in keys_main[:3])
        and all(m[0] == 2 for m in msgs) and "release" in msgs[0][1] and "bogus" in msgs[1][1] and "dirty" in msgs[2][1],
        "rc=%s attempts=%s e3=%s halt=%s again=%s/%s no-pin rc=%s; init refusals %s" % (
            rc, len(hk.log), e3.get("outcome"), st.halt_reason(), rc_again, hk_again.log, rc_np, [m[0] for m in msgs]))

    # row NEVER: a RESULT is kept (not a discard, not re-queued); DATA-FAIL or APP-LOST pauses until the next GO line
    qp = _set_new(td, "never")

    def s_nv(k, a):
        if k == keys_main[1]:
            return ("RESULT", {"classes": ["DATA-FAIL"]})
        if k == keys_main[0]:
            return ("RESULT", {"classes": ["oom"]})
        return "MEASURED"
    hk = _FakeHooks(s_nv)
    rc, out = _set_drive("never", hk, td)
    st = read_queue(qp)
    n_after_pause = len(hk.log)
    with contextlib.redirect_stdout(io.StringIO()):
        set_go("never", "D2", logdir=td, now=_T0 + 9000)
    hk2 = _FakeHooks(s_nv)
    rc2, _ = _set_drive("never", hk2, td)
    st2 = read_queue(qp)
    row("CC-NEVER", rc == 4 and st.halt_reason() == "PAUSED-DATAFAIL" and n_after_pause == 2 and st.kept(keys_main[0]) and not st.discards(keys_main[0])
        and rc2 == 0 and st2.closed and st2.n_attempts() == 20 and len(hk2.log) == 18 and not st2.pending(),
        "first run rc=%s attempts=%d halt=%s; after GO rc=%s attempts=%d" % (rc, n_after_pause, st.halt_reason(), rc2, st2.n_attempts()))

    # row GO: no GO line, no START; the second queue waits for the main queue's CLOSE; one queue file per SETID
    qp = _set_new(td, "nogo", go=False)
    hk = _FakeHooks(lambda k, a: "MEASURED")
    rc_g, out_g = _set_drive("nogo", hk, td)
    qa = _set_new(td, "after", cases="AB", after="mainq")
    rc_a, out_a = _set_drive("after", _FakeHooks(lambda k, a: "MEASURED"), td)
    qm = _set_new(td, "mainq")
    _synthetic(qm, "mainq", [])
    rc_a2, _ = _set_drive("after", _FakeHooks(lambda k, a: "MEASURED"), td)
    rc_m, _ = _set_drive("mainq", _FakeHooks(lambda k, a: "MEASURED"), td)
    hka = _FakeHooks(lambda k, a: "MEASURED")
    rc_a3, _ = _set_drive("after", hka, td, max_attempts=2)
    with contextlib.redirect_stdout(io.StringIO()) as bb:
        rc_dup = set_init("mainq", "main", os.path.join(td, "pins-mainq.txt"), logdir=td, now=_T0)
        rc_badid = set_init("Bad_Id", "main", os.path.join(td, "pins-mainq.txt"), logdir=td, now=_T0)
        rc_noafter = set_init("ab2", "AB", os.path.join(td, "pins-mainq.txt"), logdir=td, now=_T0)
    goline = [l for l in open(qm).read().split("\n") if l.startswith("GO ")]
    row("CC-GO", rc_g == 2 and not hk.log and "START" not in open(qp).read() and rc_a == 2 and rc_a2 == 2 and rc_m == 0 and rc_a3 == 0
        and len(hka.log) == 2 and rc_dup == 2 and rc_badid == 2 and rc_noafter == 2
        and len(goline) == 1 and re.fullmatch(r"GO \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ ref=D1", goline[0]),
        "nogo rc=%s; second queue before CLOSE rc=%s/%s; after CLOSE rc=%s starts=%s; dup/badid/noafter %s/%s/%s; GO=%s" % (
            rc_g, rc_a, rc_a2, rc_m, len(hka.log), rc_dup, rc_badid, rc_noafter, goline))

    # row CONFIG: a CLI/config error halts STOP-CONFIG before the loop (no recovery, no
    # gate, no START); an exception inside an attempt is a NOSTART (no attempt number) before the guest job started, check=1 once the
    # remote command went out, and a DRIVER-ERROR (D6, attempt used) only after the job started.
    class _CfgHooks(ProdHooks):          # ProdHooks' own config check; everything that would reach the remote bench host is replaced
        allow_any_window = True

        def __init__(self, *a, **k):
            ProdHooks.__init__(self, *a, **k)
            self.t, self.log, self.gates = _T0, [], 0

        def now(self):
            return self.t

        def sleep(self, s):
            self.t += s

        def gate(self):
            self.gates += 1
            return True

        def attempt(self, item, attempt, runid, st):
            self.log.append(item.key)
            return {"status": "MEASURED", "pins": {}}

        def guest_state(self, runid):
            return "gone"

        def stop_guest(self, runid):
            return 0

        def windows(self, sid, st):
            pass
    qm_c = _set_new(td, "cfgm")
    _set_drive("cfgm", _FakeHooks(lambda k, a: "MEASURED"), td)
    q_ab = _set_new(td, "cfgab", cases="AB", after="cfgm")
    q_append(q_ab, q_line("START", _T0 + 5, item=read_queue(q_ab).items[0].key, attempt=1, runid="pb-B-b2-a1-20261226-000000-cfgab"))
    h_ab = _CfgHooks("cfgab", logdir=td)
    rc_ab, out_ab = _set_drive("cfgab", h_ab, td, max_attempts=1)
    st_ab = read_queue(q_ab)
    h_ab2 = _CfgHooks("cfgab", logdir=td, stock_kbuild="pubbench-stock")
    rc_ab2, _ = _set_drive("cfgab", h_ab2, td, max_attempts=1)
    q_kv = _set_new(td, "cfgkv")
    old = os.environ.get("PUBBENCH_KSHA")
    os.environ["PUBBENCH_KSHA"] = "not-hex"
    try:
        h_kv = _CfgHooks("cfgkv", logdir=td)
        rc_kv, out_kv = _set_drive("cfgkv", h_kv, td, max_attempts=1)
    finally:
        if old is None:
            os.environ.pop("PUBBENCH_KSHA")
        else:
            os.environ["PUBBENCH_KSHA"] = old
    ok_cfg = (rc_ab == 4 and not h_ab.log and h_ab.gates == 0 and [r["kv"]["reason"] for r in st_ab.recs if r["tag"] == "HALT"] == ["STOP-CONFIG"]
              and "--stock-kbuild" in out_ab and len(st_ab.open_starts()) == 1 and rc_ab2 == 0 and len(h_ab2.log) == 1
              and rc_kv == 4 and not h_kv.log and "PUBBENCH_KSHA" in out_kv and read_queue(qm_c).closed)

    class _ExcHooks(_FakeHooks):         # the attempt raises; attempt_info says how far it got
        def __init__(self, info, **k):
            _FakeHooks.__init__(self, lambda k_, a: "MEASURED", **k)
            self.info = info

        def attempt(self, item, attempt, runid, st):
            self.log.append((item.key, attempt))
            raise RuntimeError("config error before the guest started")

        def attempt_info(self):
            return dict(self.info)
    q_x1 = _set_new(td, "exc1")
    h_x1 = _ExcHooks({})
    rc_x1, _ = _set_drive("exc1", h_x1, td, max_attempts=3)
    st_x1 = read_queue(q_x1)
    e_x1 = [e["kv"] for e in st_x1.ends[keys_main[0]]]
    q_x2 = _set_new(td, "exc2")
    h_x2 = _ExcHooks({"remote_sent": True})
    rc_x2, _ = _set_drive("exc2", h_x2, td, max_attempts=3)
    e_x2 = [e["kv"] for e in read_queue(q_x2).ends[keys_main[0]]]
    q_x3 = _set_new(td, "exc3")
    h_x3 = _ExcHooks({"remote_sent": True, "job_started": True})
    rc_x3, _ = _set_drive("exc3", h_x3, td, max_attempts=1)
    st_x3 = read_queue(q_x3)
    e_x3 = [e["kv"] for e in st_x3.ends[keys_main[0]]]
    ok_exc = (rc_x1 == 4 and [e["outcome"] for e in e_x1] == ["NOSTART"] * NOSTART_HALT and st_x1.n_attempts() == 0
              and all(e["attempt"] == "1" and "check" not in e for e in e_x1) and "before the guest job started" in e_x1[0]["reasons"]
              and [r["kv"]["reason"] for r in st_x1.recs if r["tag"] == "HALT"] == ["NOSTART"]
              and rc_x2 == 4 and all(e["outcome"] == "NOSTART" and e.get("check") == "1" for e in e_x2)
              and len([x for x in h_x2.ev if x[0] == "check"]) == NOSTART_HALT - 1
              and rc_x3 == 0 and [e["outcome"] for e in e_x3] == ["DRIVER-ERROR"] and e_x3[0]["rules"] == "D6"
              and "D6 (driver error: RuntimeError" in e_x3[0]["reasons"] and st_x3.n_attempts() == 1)
    row("CC-CONFIG", ok_cfg and ok_exc,
        "stock without --stock-kbuild: rc=%s starts=%s gates=%d halts=%s open START kept=%d; with it rc=%s; bad PUBBENCH_KSHA rc=%s; "
        "exception before the job: %s attempts=%d halt=%s; after the remote command: %s; after the job started: %s rules=%s attempts=%d" % (
            rc_ab, h_ab.log, h_ab.gates, [r["kv"]["reason"] for r in st_ab.recs if r["tag"] == "HALT"], len(st_ab.open_starts()), rc_ab2, rc_kv,
            [e["outcome"] for e in e_x1], st_x1.n_attempts(), rc_x1, [(e["outcome"], e.get("check")) for e in e_x2][:2],
            [e["outcome"] for e in e_x3], e_x3[0]["rules"] if e_x3 else "-", st_x3.n_attempts()))

    # row BLIND: the table and `set status` read the queue and write nothing; the order and the pending list do not depend on them
    qp = _set_new(td, "blind")
    hk = _FakeHooks(lambda k, a: "DISCARDED" if a < 2 and k.endswith("a4") else "MEASURED")
    _set_drive("blind", hk, td, max_attempts=12)
    before = open(qp, "rb").read()
    st = read_queue(qp)
    p1 = [i.key for i in st.pending()]
    tl = state_table(st) + state_lines(st)
    after = open(qp, "rb").read()
    row("CC-BLIND", before == after and p1 == [i.key for i in read_queue(qp).pending()] and any("information only" in l for l in tl)
        and any(l == TABLE_PARAGRAPH for l in tl) and any("discard imbalance" in l or "p=" in l for l in tl)
        and [i.key for i in set_order("main")] == keys_main,
        "queue file unchanged by the table and status: %s; pending %d" % (before == after, len(p1)))

    # row WIN: S_d(m) over the 3 newest UTC days; the second largest decides; a FAIL, MISS, a gap over 90 s or `up` going back ends a stretch
    day = lambda n: _T0 + n * 86400
    h = 3600
    txt = _pass_text([(day(0) + 23 * h, 5 * h), (day(1) + 23 * h, 1 * h), (day(2) + 23 * h, 6 * h)])
    s2 = window_s2(txt)
    txt2 = _pass_text([(day(0) + 20 * h, 8 * h),(day(1) + 22 * h, 2 * h), (day(2) + 22 * h, 2 * h)])
    s2b = window_s2(txt2)
    ok_a = s2[23 * 60] >= 7728 and abs(s2[23 * 60] - 5 * h) <= 120
    ok_b = s2b[23 * 60 + 30] < 7728 and abs(s2b[23 * 60 + 30] - 1800) <= 120
    t_gap = lambda g: "".join("T %s up %d dt 60.0 GATE PASS x\n" % (fmt_utc(_T0 + t), 100 + t) for t in (0, 60, 120, 120 + g, 180 + g))
    st90, _, _ = load_stretches(t_gap(90))
    st91, _, _ = load_stretches(t_gap(91))
    miss = "T %s up 100 dt 60.0 GATE PASS x\nT %s MISS no answer\nT %s up 220 dt 60.0 GATE PASS x\n" % (fmt_utc(_T0 + 60), fmt_utc(_T0 + 120), fmt_utc(_T0 + 180))
    stm, _, _ = load_stretches(miss)
    upb = "T %s up 500 dt 60.0 GATE PASS x\nT %s up 560 dt 60.0 GATE PASS x\nT %s up 20 dt 60.0 GATE PASS x\n" % (fmt_utc(_T0), fmt_utc(_T0 + 60), fmt_utc(_T0 + 120))
    stu, _, _ = load_stretches(upb)
    tx = t_gap(30)       # 5 lines, all PASS, one stretch
    stx, _, _ = load_stretches(tx, excl=[(_T0 + 100, _T0 + 150)])      # the lines at 120 and 150 are inside: left out, the gap splits the stretch
    row("CC-WIN", ok_a and ok_b and len(st90) == 1 and len(st91) == 2 and len(stm) == 2 and len(stu) == 2 and len(load_stretches(tx)[0]) == 1 and len(stx) == 2
        and window_s2("")[0] == 0,
        "5h/1h/6h at 23:00 s2=%s; 4.5h/0.5h/0.5h at 23:30 s2=%s; stretches gap90=%d gap91=%d miss=%d upback=%d excl=%d" % (
            s2[23 * 60], s2b[23 * 60 + 30], len(st90), len(st91), len(stm), len(stu), len(stx)))

    # row GATE: only the head starts (no skipping); outside its window the driver waits 300 s; a failed gate is no START and no attempt
    qp = _set_new(td, "gate")
    # every minute fits arm 1 (L 2221 s); only 12:20-12:40 fits arm 4 (L 11400 s); the clock starts at 12:00
    s2line = ",".join("20000" if 740 <= m <= 760 else "3000" for m in range(1440))
    q_append(qp, q_line("WINDOW", _T0, loadlog="x", s2=s2line))
    hk = _FakeHooks(lambda k, a: "MEASURED", t0=_T0 + 12 * 3600)
    rc, out = _set_drive("gate", hk, td, max_attempts=1)
    st = read_queue(qp)
    starts = [r["kv"]["item"] for r in st.recs if r["tag"] == "START"]
    q2 = _set_new(td, "gate2")
    hk2 = _FakeHooks(lambda k, a: "MEASURED", gates=[False, False, True], max_sleeps=50)
    rc2, out2 = _set_drive("gate2", hk2, td, max_attempts=1)
    st2 = read_queue(q2)
    row("CC-GATE", rc == 0 and hk.sleeps == [300, 300, 300, 300] and starts == [keys_main[0]] and hk.log == [(keys_main[0], 1)]
        and rc2 == 0 and hk2.sleeps[:2] == [GATE_FAIL_WAIT_S, GATE_FAIL_WAIT_S] == [240, 240] and hk2.log == [(keys_main[0], 1)] and st2.next_attempt(st2.items[1]) == 1
        and len([r for r in st2.recs if r["tag"] == "START"]) == 1,
        "window wait: sleeps=%s starts=%s; gate fail: sleeps=%s starts=%s" % (hk.sleeps, starts, hk2.sleeps[:2], hk2.log))

    # row GATELOG (amendment 5): every gate try is a numbered line of logs/set-<setid>-gate.log (never of the queue) that
    # survives a restart and is counted in status and the table; a failed try waits 240 s and uses no attempt; a gate error is a
    # failed try, not a crash; 24 h of failed tries in a row: HALT GATE-STARVED, no START.
    qg = _set_new(td, "glog")
    hg1 = _FakeHooks(lambda k, a: "MEASURED", gates=[False, False, False], max_sleeps=2)
    rc_g1, _ = _set_drive("glog", hg1, td)
    hg2 = _FakeHooks(lambda k, a: "MEASURED", gates=[True], t0=hg1.t + 60)
    rc_g2, _ = _set_drive("glog", hg2, td, max_attempts=1)
    tr = gate_tries(gate_log_path(qg))
    stg = read_queue(qg)
    with contextlib.redirect_stdout(io.StringIO()) as bs:
        cmd_set(argparse.Namespace(setcmd="status", setid="glog", logdir=td))
    ok_log = (rc_g1 == "STOP:too many sleeps" and rc_g2 == 0 and [g["try"] for g in tr] == ["1", "2", "3", "4"]
              and [g["result"] for g in tr] == ["FAIL", "FAIL", "FAIL", "PASS"] and hg1.sleeps == [240, 240, 240] and "GATE" not in open(qg).read()
              and stg.n_attempts() == 1 and hg2.log == [(keys_main[0], 1)] and "gate_tries=4 pass=1 fail=3" in bs.getvalue()
              and "  gate: gate_tries=4 pass=1 fail=3" in bs.getvalue())

    class _RaiseGate(_FakeHooks):
        def gate(self):
            if not self.sleeps:
                raise subprocess.TimeoutExpired(["hostgate.sh"], 900)
            return True
    qe = _set_new(td, "gerr")
    he = _RaiseGate(lambda k, a: "MEASURED")
    try:
        rc_e, _ = _set_drive("gerr", he, td, max_attempts=1)
    except Exception as e:      # the counter-case: a driver that lets the gate's error through crashed; a FAIL of the row
        rc_e = "raised %s" % type(e).__name__
    tre = gate_tries(gate_log_path(qe))
    ok_err = rc_e == 0 and he.sleeps == [240] and [g["result"] for g in tre] == ["FAIL", "PASS"] and "TimeoutExpired" in tre[0]["text"]
    qs = _set_new(td, "gstarve")
    hs = _FakeHooks(lambda k, a: "MEASURED", gates=[False] * 500, max_sleeps=450)
    rc_s, _ = _set_drive("gstarve", hs, td)
    sts = read_queue(qs)
    trs = gate_tries(gate_log_path(qs))
    ok_st = (rc_s == 4 and not hs.log and [r["kv"]["reason"] for r in sts.recs if r["tag"] == "HALT"] == ["GATE-STARVED"]
             and hs.sleeps == [240] * 360 and len(trs) == 361 and not [r for r in sts.recs if r["tag"] == "START"])
    mk = lambda ts: [{"t": _T0 + x, "result": r} for x, r in ts]
    ok_gap = (gate_streak_s(mk([(0, "FAIL"), (240, "FAIL")]), _T0 + 480) == 480 and gate_streak_s(mk([(0, "FAIL"), (7440, "FAIL")]), _T0 + 7680) == 240
              and gate_streak_s(mk([(0, "FAIL"), (240, "PASS")]), _T0 + 480) == 0 and gate_streak_s(mk([(0, "FAIL")]), _T0 + 7200) == 0)
    row("CC-GATELOG", ok_log and ok_err and ok_st and ok_gap,
        "restart: rc %s/%s tries %s %s sleeps %s attempts %d status %s; gate error: rc=%s sleeps=%s %s; starve: rc=%s sleeps=%d x %s tries=%d halts=%s; gap %s" % (
            rc_g1, rc_g2, [g["try"] for g in tr], "".join(g["result"][0] for g in tr), hg1.sleeps, stg.n_attempts(),
            "gate_tries=4 pass=1 fail=3" in bs.getvalue(), rc_e, he.sleeps, [g["result"] for g in tre], rc_s, len(hs.sleeps), sorted(set(hs.sleeps)),
            len(trs), [r["kv"]["reason"] for r in sts.recs if r["tag"] == "HALT"], ok_gap))

    # row TABLE: the three worked examples of 3.9 (n = all discards of the case, s = the arm's share of the case's box hours)
    def recs(a4_att, a4_disc, a4_h, oth_att, oth_disc, oth_h, a4_timeout=False):
        out = []
        for k in range(a4_att):
            d = k < a4_disc
            out.append({"group": ("main", 4), "outcome": "DISCARDED" if d else "MEASURED", "box_s": a4_h * 3600.0 / a4_att, "early": "none",
                        "rules": ["D3"] if d else [], "timeout": bool(a4_timeout and d), "d1med": "0.5", "maxio": "0.3", "started": "2026-12-26T05:00:00Z"})
        for k in range(oth_att):
            d = k < oth_disc
            out.append({"group": ("main", 1 + k % 3), "outcome": "DISCARDED" if d else "MEASURED", "box_s": oth_h * 3600.0 / oth_att, "early": "none",
                        "rules": ["D2"] if d else [], "timeout": False, "d1med": "0.4", "maxio": "0.2", "started": "2026-12-26T13:00:00Z"})
        return table_rows(out)
    g1, g2, g3 = recs(7, 2, 9.4, 16, 1, 13.2), recs(7, 6, 9.4, 16, 1, 9.4 * 0.524 / 0.476), recs(7, 7, 9.4, 16, 0, 13.2)
    g4 = recs(7, 2, 9.4, 16, 1, 13.2, a4_timeout=True)
    pp = lambda g: g[("main", 4)]
    tl = table_lines(g1)
    row("CC-TABLE", abs(binom_p(3, 2, 0.416) - 0.574) < 0.001 and abs(binom_p(7, 6, 0.476) - 0.059) < 0.001 and abs(binom_p(7, 7, 0.416) - 0.0022) < 0.0001
        and pp(g1)["n"] == 3 and abs(pp(g1)["s"] - 0.416) < 0.001 and abs(pp(g1)["p"] - 0.574) < 0.001 and not pp(g1)["flag"]
        and pp(g2)["n"] == 7 and abs(pp(g2)["s"] - 0.476) < 0.001 and abs(pp(g2)["p"] - 0.059) < 0.001 and not pp(g2)["flag"]
        and abs(pp(g3)["p"] - 0.0022) < 0.0001 and pp(g3)["flag"] and pp(g4)["flag"] and not pp(g1)["flag"]
        and tl[-1] == TABLE_PARAGRAPH and any("discard imbalance" in l for l in table_lines(g3))
        and not any("discard imbalance" in l for l in tl) and pp(g1)["attempts"] == 7 and pp(g1)["kept"] == 5 and pp(g1)["discards"] == 2,
        "ex1 n=%d s=%.3f p=%.3f flag=%s; ex2 n=%d p=%.3f; ex3 p=%.4f flag=%s; timeout flag=%s" % (
            pp(g1)["n"], pp(g1)["s"], pp(g1)["p"], pp(g1)["flag"], pp(g2)["n"], binom_p(7, 6, 0.476), pp(g3)["p"], pp(g3)["flag"], pp(g4)["flag"]))

    # row LOCK: a second driver on the same set exits 3 and names the holder; it neither recovers nor starts anything
    qp = _set_new(td, "lock")
    ev_in, ev_go = threading.Event(), threading.Event()

    def block(item, attempt):
        ev_in.set()
        ev_go.wait(20)
    hk1 = _FakeHooks(lambda k, a: "MEASURED", on_attempt=block)
    res = {}
    th = threading.Thread(target=lambda: res.update(r=_set_drive("lock", hk1, td, max_attempts=1)))
    th.start()
    got = ev_in.wait(20)
    hk2 = _FakeHooks(lambda k, a: (_ for _ in ()).throw(RuntimeError("second driver ran an attempt")))
    rc2, out2 = _set_drive("lock", hk2, td, max_attempts=1)
    open_before = len(read_queue(qp).open_starts())
    ev_go.set()
    th.join(30)
    st = read_queue(qp)
    row("CC-LOCK", got and rc2 == 3 and str(os.getpid()) in out2 and open_before == 1 and not hk2.log and res.get("r", (None,))[0] == 0
        and len(st.counted(keys_main[0])) == 1 and not [e for e in st.ends[keys_main[0]] if e["kv"]["outcome"] == "LOST"],
        "second driver rc=%s output=%r; open START while held=%s; first driver %s" % (rc2, out2.strip()[:100], open_before, res.get("r", (None,))[0]))


def selftest_minors(row, setup_fail):
    """the minor findings' rows (m1-m12 of the review)."""
    import shutil
    import tempfile
    base = os.path.expanduser("~/bench-root/.tmp-harness")
    os.makedirs(base, exist_ok=True)
    td = tempfile.mkdtemp(dir=base, prefix="queue-minor.")
    try:
        _selftest_minor_rows(row, td)
    finally:
        shutil.rmtree(td, ignore_errors=True)


def _selftest_minor_rows(row, td):
    keys = [i.key for i in set_order("main")]
    now0 = _T0 + 90000

    # row EXCL: a LOST attempt's interval ends at its LOST END, not at now, so later host-only load lines stay in W
    qp = _set_new(td, "excl")
    q_append(qp, q_line("START", _T0 + 10, item=keys[0], attempt=1, runid="pb-x"))
    recover(qp, _T0 + 100)
    ex = set_excl(read_queue(qp), now0)
    late = "".join("T %s up %d dt 60.0 GATE PASS x\n" % (fmt_utc(_T0 + 50000 + 60 * k), 50000 + 60 * k) for k in range(5))
    kept_late = load_stretches(late, ex)[0]
    row("CC-EXCL", ex == [(_T0 + 10, _T0 + 100)] and len(kept_late) == 1,
        "LOST START..END %s (now %d); later PASS lines kept: %d stretch(es)" % (ex, now0, len(kept_late)))

    # row WINREQ: `set init` needs --loadlog; a real driver refuses `WINDOW any=1` (no START, no gate); after `set windows`
    # it starts; every WINDOW line carries L per arm (amendment 5)
    with contextlib.redirect_stdout(io.StringIO()) as b:
        rc_cli = cmd_set(argparse.Namespace(setcmd="init", setid="winreqcli", cases="main", pins="", stock_bz=None, after=None,
                                            loadlog_opt=None, loadlog=None, logdir=td))
    qw = _set_new(td, "winreq")

    class _NoAny(_FakeHooks):
        allow_any_window = False
    h1 = _NoAny(lambda k, a: "MEASURED", gates=[True])
    rc_1, out_1 = _set_drive("winreq", h1, td, max_attempts=1)
    ll = os.path.join(td, "load.log")
    with open(ll, "w") as f:
        f.write(_pass_text([(_T0, 3 * 86400)]))
    with contextlib.redirect_stdout(io.StringIO()):
        rc_w = set_windows("winreq", ll, logdir=td, now=_T0 + 3 * 86400)
    h2 = _NoAny(lambda k, a: "MEASURED", t0=_T0 + 3 * 86400 + 600)
    rc_2, _ = _set_drive("winreq", h2, td, max_attempts=1)
    wins = [r["kv"] for r in read_queue(qw).recs if r["tag"] == "WINDOW"]
    ok_l = len(wins) == 2 and all("main/4:11400" in w.get("L", "") and "main/1:2221" in w.get("L", "") for w in wins)
    row("CC-WINREQ", rc_cli == 2 and "--loadlog" in b.getvalue() and not os.path.exists(queue_path("winreqcli", td)) and rc_1 == 2
        and not h1.log and h1.gates == [True] and "no start window" in out_1 and rc_w == 0 and rc_2 == 0 and h2.log == [(keys[0], 1)] and ok_l,
        "init without --loadlog rc=%s; any=1 rc=%s starts=%s; after set windows rc=%s starts=%s; L %s" % (
            rc_cli, rc_1, h1.log, rc_2, h2.log, [w.get("L") for w in wins]))

    # row TORN: a torn `GO ... ref=` cut to `ref=D4` stays unparsable after the next append (never a valid GO D4)
    qt = _set_new(td, "torn")
    with open(qt, "a") as f:
        f.write("GO %s ref=D4" % fmt_utc(_T0 + 50))
    q_append(qt, q_line("WINDOW", _T0 + 60, any=1, note="x"))
    stt = read_queue(qt)
    gos = [r["kv"]["ref"] for r in stt.recs if r["tag"] == "GO"]
    row("CC-TORN", gos == ["D1"] and any(j.endswith("ref=D4 torn=1") for j in stt.junk) and stt.torn is None
        and stt.window["kv"].get("note") == "x",
        "GO lines %s; junk %s" % (gos, stt.junk))

    # row OPSTOP: `set stop SETID --why` during an attempt: the open attempt's stop request, END OPERATOR "operator: <why>, <UTC>"
    # (a discard, re-queued), HALT OPERATOR; a restarted driver goes on (the request is taken once); before an attempt: HALT, no
    # START; a MEASURED attempt stays kept; a KeyboardInterrupt END carries its UTC
    asked = []
    stp = lambda r: asked.append(r) or 0
    with contextlib.redirect_stdout(io.StringIO()):
        rc_nowhy = set_stop("excl", "", logdir=td, stopper=stp)
    qo = _set_new(td, "ops")
    h_o = _FakeHooks(lambda k, a: "DISCARDED",
                     on_attempt=lambda it, a: set_stop("ops", "otherjob build needs the box", logdir=td, now=h_o.t, stopper=stp))
    rc_o, _ = _set_drive("ops", h_o, td)
    sto = read_queue(qo)
    e_o = sto.ends[keys[0]][0]["kv"] if sto.ends[keys[0]] else {}
    halts_o = [r["kv"] for r in sto.recs if r["tag"] == "HALT"]
    h_o2 = _FakeHooks(lambda k, a: "MEASURED")
    rc_o2, _ = _set_drive("ops", h_o2, td, max_attempts=1)
    ok_run = (rc_o == 4 and h_o.log == [(keys[0], 1)] and e_o.get("outcome") == "OPERATOR"
              and re.match(r"operator: otherjob build needs the box, \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", e_o.get("reasons", ""))
              and len(asked) == 1 and asked[0].startswith("pb-main-b0-a4-") and [h["reason"] for h in halts_o] == ["OPERATOR"]
              and halts_o[0].get("opstop") == "1" and rc_o2 == 0 and h_o2.log == [(keys[1], 1)] and len(sto.discards(keys[0])) == 1
              and sto.next_attempt(sto.items[0]) == 2)
    qb = _set_new(td, "opsb")
    with contextlib.redirect_stdout(io.StringIO()):
        set_stop("opsb", "owner", logdir=td, now=_T0 + 1, stopper=stp)
    h_b = _FakeHooks(lambda k, a: "MEASURED")
    rc_b, _ = _set_drive("opsb", h_b, td)
    stb = read_queue(qb)
    ok_before = rc_b == 4 and not h_b.log and not stb.open_starts() and [r["kv"]["reason"] for r in stb.recs if r["tag"] == "HALT"] == ["OPERATOR"]
    qm = _set_new(td, "opsm")
    h_m = _FakeHooks(lambda k, a: "MEASURED", on_attempt=lambda it, a: set_stop("opsm", "late", logdir=td, now=h_m.t, stopper=lambda r: 0))
    rc_m, _ = _set_drive("opsm", h_m, td)
    stm = read_queue(qm)
    ok_kept = rc_m == 4 and stm.kept(keys[0]) and len(h_m.log) == 1

    def _intr(it, a):
        raise KeyboardInterrupt
    qk = _set_new(td, "opsk")
    rc_k, _ = _set_drive("opsk", _FakeHooks(lambda k, a: "MEASURED", on_attempt=_intr), td)
    e_k = read_queue(qk).ends[keys[0]][0]["kv"]
    ok_k = rc_k == 130 and e_k["outcome"] == "OPERATOR" and re.search(r"KeyboardInterrupt\), \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$", e_k["reasons"])
    row("CC-OPSTOP", rc_nowhy == 2 and ok_run and ok_before and ok_kept and bool(ok_k),
        "no --why rc=%s; during the attempt rc=%s END %s %r asked=%s halts=%s; restart rc=%s starts=%s; before an attempt rc=%s starts=%s; "
        "MEASURED kept %s; interrupt %r" % (rc_nowhy, rc_o, e_o.get("outcome"), e_o.get("reasons", "")[:60], asked[:1], halts_o, rc_o2, h_o2.log,
                                             rc_b, h_b.log, ok_kept, e_k["reasons"][-40:]))

    # row PINS: the attempt runs with the SET line's pins (bzImage, EXPECT_KERNEL, provisioner, template; the stock item's own
    # build) and the remote bench host deadline of its gate PASS; an environment naming other pins is STOP-CONFIG; a NOSTART that shows a changed
    # pin halts STOP-IDENTITY at once; the pins file needs 40-hex commits; the gate runs in the attempt's lane tree
    pf = os.path.join(td, "pins-short.txt")
    with open(pf, "w") as f:
        f.write("".join("%s=%s\n" % kv for kv in dict(_PINS, harness_commit="e" * 12).items()))
    with contextlib.redirect_stdout(io.StringIO()) as b:
        rc_short = set_init("pinshort", "main", pf, logdir=td, now=_T0)
    qa = _set_new(td, "pinsab", cases="AB", after="excl")
    sta = read_queue(qa)
    ph = ProdHooks("pinsab", logdir=td, stock_kbuild="pubbench-stock")
    ph.gate_mono = 5 * 10 ** 12
    it_m = next(i for i in sta.items if not i.stock)
    it_s = next(i for i in sta.items if i.stock)
    am = ph.attempt_args(it_m, 1, "pb-A-b0-a1-20261226-000000-pinsab", sta)
    ph.gate_mono = None
    as_ = ph.attempt_args(it_s, 1, "pb-main-b0-a1-20261226-000000-pinsabstock", sta)
    em, es = am.kernel_env, as_.kernel_env
    rcmd = remote_command("pb-x", 1, "A", 0, SEED_DEFAULT, 10800, "", kernel_override(em))
    ok_env = (em == {"PUBBENCH_BZ_SHA": _PINS["bzimage_sha256"], "PUBBENCH_KSHA": "a" * 12, "PUBBENCH_PR_SHA": _PINS["provisioner_sha256"],
                     "PUBBENCH_TPL_SHA": _PINS["template_sha256"], "PUBBENCH_KBUILD": _KBUILD, "PUBBENCH_START_BY": str(5 * 10 ** 12 + 120 * 10 ** 9)}
              and es.get("PUBBENCH_KBUILD") == "pubbench-stock" and es.get("PUBBENCH_BZ_SHA") == _STOCK_BZ and "PUBBENCH_START_BY" not in es
              and "PUBBENCH_TPL_SHA=%s" % _PINS["template_sha256"] in rcmd and "PUBBENCH_START_BY=5120000000000" in rcmd
              and am.early_stop is True and am.csv_discarded.endswith("set-pinsab-discarded.csv"))
    old = {k: os.environ.get(k) for k in ("PUBBENCH_BZ_SHA",)}
    os.environ["PUBBENCH_BZ_SHA"] = "0" * 64
    try:
        errs = ph.config_errors(sta)
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    errs_ok = ph.config_errors(sta)
    qn = _set_new(td, "pinsnost")
    h_n = _FakeHooks(lambda k, a: ("NOSTART", {"pins": {"template_sha256": "0" * 64}}))
    rc_n, _ = _set_drive("pinsnost", h_n, td)
    stn = read_queue(qn)
    e_n = stn.ends[keys[0]][0]["kv"]
    pr = prod_res("DISCARDED", ["D6"], ["D6 (x)"], 40, None, {"job_started": False, "template_sha256": "0" * 64})
    calls = {}
    g_rc, g_gate = globals()["run_cmd"], globals()["gate"]
    globals()["run_cmd"] = lambda cmd, timeout=120, env=None: calls.update(cmd=cmd, env=env) or (0, "HOSTGATE PASS\n")
    globals()["gate"] = lambda w: {"mono": 77}
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            g_ok = ph.gate()
    finally:
        globals()["run_cmd"], globals()["gate"] = g_rc, g_gate
    row("CC-PINS", rc_short == 2 and "40-hex" in b.getvalue() and ok_env and any("PUBBENCH_BZ_SHA" in e for e in errs) and not errs_ok
        and rc_n == 4 and len(h_n.log) == 1 and e_n["outcome"] == "STOP-IDENTITY" and "template_sha256" in e_n.get("identity", "")
        and pr["status"] == "NOSTART" and pin_diff(sta.set, it_m, pr) == ["template_sha256"]
        and g_ok[0] is True and (calls.get("env") or {}).get("BENCH_LANE") == "pubbench" and ph.gate_mono == 77,
        "12-hex harness pin rc=%s; env %s stock %s; env pin error %s; NOSTART with a changed pin rc=%s attempts=%d %s %s; gate lane %s mono %s" % (
            rc_short, ok_env, {k: es.get(k, "")[:16] for k in ("PUBBENCH_KBUILD", "PUBBENCH_BZ_SHA")}, errs[:1], rc_n, len(h_n.log),
            e_n["outcome"], e_n.get("identity"), (calls.get("env") or {}).get("BENCH_LANE"), ph.gate_mono))

    # row STOPRETRY: the early stop's request is asked again until the remote bench host acknowledges (rc 0), beside the sampling loop; it
    # ends with the run
    seq = [None, 2, 0, 0]
    sr = StopRequester("pb-x", "pubbench", req=lambda r, l: seq.pop(0), retry_s=0.01, out=io.StringIO())
    sr._th.join(10)
    gate_ev, entered = threading.Event(), threading.Event()

    def _block(r, l):
        entered.set()
        gate_ev.wait(10)
        return 1
    sb = StopRequester("pb-y", "pubbench", req=_block, retry_s=0.01, out=io.StringIO())
    returned = entered.wait(10) and sb._th.is_alive()       # the constructor came back while the request was still running
    gate_ev.set()
    sb.close(10)
    row("CC-STOPRETRY", sr.acked and sr.tries == [None, 2, 0] and not sr._th.is_alive() and returned and not sb.acked and not sb._th.is_alive()
        and len(sb.tries) >= 1 and all(t == 1 for t in sb.tries),
        "tries %s acked %s; blocking request: constructor returned %s, after close tries=%d acked=%s" % (
            sr.tries, sr.acked, returned, len(sb.tries), sb.acked))

    # row EARLYD6: an early-stopped attempt is recorded with its rule; the D6 "never printed" its stop causes is not added;
    # a D6 with another reason stays; an unconfirmed stop rule keeps D6 and says so
    np = "D6 (%s)" % NEVER_PRINTED
    a1 = early_end_rules("D3@689.25", ["D3", "D6", "D7"], ["D3 (x)", np, "D7 (y)"])
    a2 = early_end_rules("D3@689.25", ["D3", "D6"], ["D3 (x)", "D6 (manifest incomplete: qemu_line; %s)" % NEVER_PRINTED])
    a3 = early_end_rules("D3@689.25", ["D6"], [np])
    a4 = early_end_rules(None, ["D6"], [np])
    r5 = attempt_res("DISCARDED", ["D6"], [np], 3900, "D2-remote@3875.00", {})
    row("CC-EARLYD6", a1 == (["D3", "D7"], ["D3 (x)", "D7 (y)"]) and a2[0] == ["D3", "D6"] and a3[0] == ["D6"] and "not confirmed" in a3[1][-1]
        and a4 == (["D6"], [np]) and r5["rules"] == ["D2"] and r5["reasons"] == ["D2 (remote-run.sh abort at 3875.00 s)"] and r5["status"] == "DISCARDED",
        "D3 stop %s; D6 with another reason %s; unconfirmed %s; no stop %s; D2-remote %s" % (a1[0], a2[0], a3, a4[0], r5["rules"]))

    # row RUNARGS: job_started from the driver log too; the early stop only with --early-stop in a plain run;
    # nothing after `PUBBENCH-JOB ended` feeds the monitor; set attempts send only kept rows to set-<setid>.csv
    js = (job_started_of("", "x\nPUBBENCH-JOB group 51 started\n"), job_started_of("", ""), job_started_of("say PUBBENCH-JOB group 5\n", ""))
    pa = parser().parse_args(["run", "4", "main", "0"])
    pb = parser().parse_args(["run", "4", "main", "0", "--early-stop"])
    mon, prog = EarlyStop(), {}
    hl = "PUBBENCH-HOSTCPU t_ns=1 cpu=1,2,3,4,5,6,7,8 qemu=1 hz=100"
    live_feed(mon, [hl, "PUBBENCH-JOB group 51", hl], prog)
    n_before = mon._nh
    live_feed(mon, ["PUBBENCH-JOB ended after 30 s rc 0", hl, hl], prog)
    ns = argparse.Namespace(csv_discarded="/x/set-s-discarded.csv")
    tg = [csv_target(ns, s_, "/x/set-s.csv") for s_ in ("MEASURED", "RESULT", "DISCARDED", "DISCARDED-HOST-IO")]
    eon = (early_stop_on(pa), early_stop_on(pb), early_stop_on(argparse.Namespace()), early_stop_on(argparse.Namespace(early_stop=True)))
    row("CC-RUNARGS", js == (True, False, False) and eon == (False, True, False, True) and prog.get("job_started") and prog.get("job_ended")
        and n_before == mon._nh and n_before >= 1 and tg == ["/x/set-s.csv", "/x/set-s.csv", "/x/set-s-discarded.csv", "/x/set-s-discarded.csv"]
        and csv_target(argparse.Namespace(), "DISCARDED", "/x/runs.csv") == "/x/runs.csv",
        "job_started %s; early stop on (run, run --early-stop, no flag, set attempt) %s; monitor lines before/after the end %d/%d; csv %s" % (
            js, eon, n_before, mon._nh, [os.path.basename(x) for x in tg]))


def selftest_guestcheck(row, setup_fail):
    """GUESTCHECK-TIME: _guest_gone's LOST_WAIT_S budget counts the checks' own time.  Scripted hooks
    whose clock moves by the sleeps and by a per-check cost: T-A 100 s checks, always alive -> 3 checks, 1 stop request, False, and a
    set halts LOST-ALIVE; T-B 0 s checks, always alive -> 11 checks (unchanged; a fix that stops after one check is too broad); T-C
    0 s checks, alive x3 then gone -> 4 checks, True, and the set's next START follows.  Each case first runs _guest_gone alone, then
    a set whose open START (a LOST attempt) makes set_run check that guest."""
    import shutil
    import tempfile
    base = os.path.expanduser("~/bench-root/.tmp-harness")
    os.makedirs(base, exist_ok=True)
    td = tempfile.mkdtemp(dir=base, prefix="pubbench-gct.")
    rid = "pb-main-b0-a4-20261226-000000-gct"
    try:
        why, pre = [], []
        for case, cost, answers, want_checks, want_gone, want_sleeps in (("T-A", 100, ["alive"], 3, False, 2),
                                                                         ("T-B", 0, ["alive"], 11, False, 10),
                                                                         ("T-C", 0, ["alive", "alive", "alive", "gone"], 4, True, 3)):
            hk = _FakeHooks(lambda k, a: "MEASURED", guests={rid: answers}, check_cost=cost)
            with contextlib.redirect_stdout(io.StringIO()):
                gone = _guest_gone(hk, "gct", rid)
            checks = [e for e in hk.ev if e[0] == "check"]
            stops = [e for e in hk.ev if e[0] == "stop"]
            print("GUESTCHECK-TIME %s: cost %d s: %d checks, %d stop requests, sleeps %s, gone %s, clock +%d s" % (
                case, cost, len(checks), len(stops), hk.sleeps, gone, hk.t - _T0))
            if not hk.sleeps or set(hk.sleeps) != {LOST_POLL_S}:      # precondition: the loop ran (sleeps of LOST_POLL_S)
                pre.append("%s: sleeps %s (want at least one, each %d s)" % (case, hk.sleeps, LOST_POLL_S))
            if not (len(checks) == want_checks and len(stops) == 1 and gone is want_gone and len(hk.sleeps) == want_sleeps):
                why.append("%s: %d checks %d stops %d sleeps gone=%s (want %d, 1, %d, %s)" % (
                    case, len(checks), len(stops), len(hk.sleeps), gone, want_checks, want_sleeps, want_gone))
            # the same guest after an open START (LOST) in a set
            sid = "gct" + case[-1].lower()
            qp = _set_new(td, sid)
            items = read_queue(qp).items
            q_append(qp, q_line("START", _T0 + 5, item=items[0].key, attempt=1, runid=rid))
            hs = _FakeHooks(lambda k, a: "MEASURED", guests={rid: answers}, check_cost=cost)
            rc, _ = _set_drive(sid, hs, td, max_attempts=1)
            st = read_queue(qp)
            halts = [r["kv"]["reason"] for r in st.recs if r["tag"] == "HALT"]
            n_ck = len([e for e in hs.ev if e[0] == "check"])
            starts = [e for e in hs.ev if e[0] == "START"]
            print("GUESTCHECK-TIME %s set: rc=%s halts %s, %d checks, starts %s" % (case, rc, halts, n_ck, starts))
            if want_gone:
                ok_s = rc == 0 and not halts and n_ck == want_checks and hs.ev[-1] == ("START", items[1].key) and starts == [("START", items[1].key)]
            else:
                ok_s = rc == 4 and halts == ["LOST-ALIVE"] and n_ck == want_checks and not starts
            if not ok_s:
                why.append("%s set: rc=%s halts=%s checks=%d starts=%s" % (case, rc, halts, n_ck, starts))
        if why:     # a FAIL a case measured outranks a precondition another case missed
            row("GUESTCHECK-TIME", False, "; ".join(why + ["SETUP: " + x for x in pre]))
        elif pre:
            setup_fail("GUESTCHECK-TIME", "; ".join(pre))
        else:
            row("GUESTCHECK-TIME", True)
    finally:
        shutil.rmtree(td, ignore_errors=True)


def selftest_prodhooks(row, setup_fail):
    """PRODHOOKS: the real ProdHooks against fixtures/stub-benchhost.sh (SH_BENCHHOST, LOGS and the
    queue dir set in-process to a scratch dir; no host is reached).  PH-1 set_env carries the SET line's kbuild and the pinned KSHA;
    PH-2 config_errors gives one error for each wrong KBUILD and none for the right one; PH-3 stop_guest is `stopreq RUNID` in the
    lane; PH-LANE with PUBBENCH_LANE=xlane, guest_state, probe and stop_guest each call the bench-host script with BENCH_LANE=xlane;
    PH-4 an attempt whose host gate fails is a NOSTART without check and sends no remote-run.sh; PH-5 a job the driver itself
    stops (timeout 1 s, slack 2 s) ends with check=1 and the next START waits for its `stopreq check`; PH-6 a job that ends by itself
    gives no check key."""
    global LOGS, SH_BENCHHOST, DRIVER_SLACK_S
    import shutil
    import tempfile
    base = os.path.expanduser("~/bench-root/.tmp-harness")
    os.makedirs(base, exist_ok=True)
    td = tempfile.mkdtemp(dir=base, prefix="pubbench-ph.")
    stub = os.path.join(HERE, "fixtures", "stub-benchhost.sh")
    saved = (LOGS, SH_BENCHHOST, DRIVER_SLACK_S)
    env_keys = [k for k, _ in KOVR] + ["PUBBENCH_STUB_DIR", "BENCH_LANE"]
    saved_env = {k: os.environ[k] for k in env_keys if k in os.environ}
    calls = os.path.join(td, "calls")

    def stub_files(**files):
        for f in ("hostgate.out", "hostgate.rc", "run.out", "run.sleep", "run.rc", "probe.out", "check.out", "stopreq.rc"):
            if os.path.exists(os.path.join(td, f)):
                os.unlink(os.path.join(td, f))
        for f, text in files.items():
            with open(os.path.join(td, f.replace("_", ".")), "w") as fh:
                fh.write(text)
        open(calls, "w").close()

    def call_lines():
        return open(calls).read().splitlines()

    class _PH(ProdHooks):        # ProdHooks itself; only the clock of set_run's own waits, the window and the arguments' knobs differ
        allow_any_window = True

        def __init__(self, *a, timeout=None, pre_gated=True, fake_after=None, **k):
            ProdHooks.__init__(self, *a, **k)
            self.t, self.ev, self.n = _T0, [], 0
            self.timeout, self.pre_gated, self.fake_after = timeout, pre_gated, fake_after

        def now(self):
            return self.t

        def sleep(self, s):
            self.t += s

        def windows(self, sid, st):
            pass

        def attempt_args(self, item, attempt, runid, st):
            a = ProdHooks.attempt_args(self, item, attempt, runid, st)
            a.timeout, a.pre_gated, a.max_wait = self.timeout, self.pre_gated, 0
            return a

        def attempt(self, item, attempt, runid, st):
            self.n += 1
            self.ev.append(("START", runid))
            if self.fake_after is not None and self.n > self.fake_after:      # PH-5's next START: seen, not run
                return {"status": "MEASURED", "pins": {}}
            res = ProdHooks.attempt(self, item, attempt, runid, st)
            # the scratch set's harness_commit stands in for this clone's (which is dirty during a mutant run): not compared here
            res["pins"] = dict(res.get("pins") or {}, harness_ctl=None)
            return res

    try:
        for k in env_keys:
            os.environ.pop(k, None)
        os.environ["PUBBENCH_STUB_DIR"] = td
        LOGS, SH_BENCHHOST, DRIVER_SLACK_S = td, stub, 2
        pub, perrs = read_public_pins()
        if perrs or not os.access(stub, os.R_OK):
            setup_fail("PRODHOOKS", "PUBLIC.pins %s; stub %s" % (perrs, stub))
            return
        nine = {k: (pub[k] if pub.get(k, PENDING) != PENDING else "d" * 64) for k in PIN_NAMES if k != "harness_commit"}
        nine["harness_commit"] = "f" * 40
        pf = os.path.join(td, "ninepins.txt")
        with open(pf, "w") as fh:
            fh.write("".join("%s=%s\n" % (k, nine[k]) for k in PIN_NAMES))

        def new_set(sid):
            with contextlib.redirect_stdout(io.StringIO()):
                rc = set_init(sid, "main", pf, logdir=td, now=_T0)       # kbuild: PUBLIC.pins' (R7)
                if rc == 0:
                    set_go(sid, "D1", logdir=td, now=_T0)
            return rc, queue_path(sid, td)
        why, pre = [], []
        rc0, qp = new_set("ph")
        st = read_queue(qp)
        if rc0 != 0 or not st.set:
            setup_fail("PRODHOOKS", "set init rc=%s" % rc0)
            return
        ns = next(i for i in st.items if not i.stock)
        # PH-1
        hk = ProdHooks("ph", logdir=td)
        env = hk.set_env(st, ns)
        print("PRODHOOKS PH-1: SET kbuild=%s; set_env %s" % (st.set.get("kbuild"), env))
        if not (env.get("PUBBENCH_KBUILD") == st.set.get("kbuild") == pub["kbuild"] and env.get("PUBBENCH_KSHA") == pub["kernel_commit"][:12]):
            why.append("PH-1 KBUILD=%s KSHA=%s (want %s, %s)" % (env.get("PUBBENCH_KBUILD"), env.get("PUBBENCH_KSHA"), pub["kbuild"],
                                                               pub["kernel_commit"][:12]))
        # PH-2
        class _NoKB(ProdHooks):
            def set_env(self, st_, item):
                e = ProdHooks.set_env(self, st_, item)
                e.pop("PUBBENCH_KBUILD", None)
                return e
        rc1, qp_nokb = new_set("phnokb")
        with open(qp_nokb) as fh:
            lines = fh.read().splitlines(True)
        tok = " kbuild=%s" % pub["kbuild"]
        if rc1 != 0 or not lines or not lines[0].startswith("SET") or lines[0].count(tok) != 1:
            setup_fail("PRODHOOKS", "PH-2: the second set's SET line has no %r" % tok)
            return
        lines[0] = lines[0].replace(tok, "")
        with open(qp_nokb, "w") as fh:
            fh.write("".join(lines))
        st_nokb = read_queue(qp_nokb)
        if not st_nokb.set or "kbuild" in st_nokb.set:
            setup_fail("PRODHOOKS", "PH-2: the SET line without kbuild= does not parse as one")
            return
        cases = []
        for name, h, s_, envv in (("unset", _NoKB("ph", logdir=td), st, None), ("pubbench-other", hk, st, "pubbench-other"),
                                  ("pubbench-kit", hk, st, "pubbench-kit"), ("no kbuild= in SET", hk, st_nokb, None),
                                  ("correct (none set)", hk, st, None), ("correct (set)", hk, st, pub["kbuild"])):
            if envv is None:
                os.environ.pop("PUBBENCH_KBUILD", None)
            else:
                os.environ["PUBBENCH_KBUILD"] = envv
            errs = h.config_errors(s_)
            os.environ.pop("PUBBENCH_KBUILD", None)
            print("PRODHOOKS PH-2 %s: %s" % (name, errs))
            cases.append((name, errs))
        want_n = [1, 1, 1, 1, 0, 0]
        kb_errs = [all("KBUILD" in e or "kbuild" in e for e in errs) for _, errs in cases]
        if [len(e) for _, e in cases] != want_n or not all(kb_errs):
            why.append("PH-2 errors %s (want %s, each about KBUILD)" % ([len(e) for _, e in cases], want_n))
        # PH-3
        rid3 = "pb-main-b0-a1-20261226-000000-ph"
        stub_files()
        rc3 = hk.stop_guest(rid3)
        c3 = call_lines()
        print("PRODHOOKS PH-3: rc=%s calls %s" % (rc3, c3))
        if not (rc3 == 0 and c3 == ["BENCH_LANE=pubbench stopreq %s" % rid3]):
            why.append("PH-3 rc=%s calls=%s" % (rc3, c3))
        # PH-LANE: every the bench-host script call of the hooks carries the lane: with PUBBENCH_LANE=xlane, guest_state's `stopreq
        # check`, the gate's `probe disk` and stop_guest's `stopreq` each run with BENCH_LANE=xlane
        stub_files()
        os.environ["PUBBENCH_LANE"] = "xlane"
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                gs = hk.guest_state(rid3)
            pr_ = probe(disk=True)
            rsl = hk.stop_guest(rid3)
        finally:
            os.environ.pop("PUBBENCH_LANE", None)
        cl = call_lines()
        print("PRODHOOKS PH-LANE: guest_state %s probe %s stop_guest %s; calls %s" % (gs, pr_ is not None, rsl, cl))
        if gs is None or pr_ is None or rsl != 0 or len(cl) != 3:
            pre.append("PH-LANE: the stub did not answer the three calls (guest_state %s, probe %s, stop_guest %s, %d calls)" % (
                gs, pr_ is not None, rsl, len(cl)))
        elif cl != ["BENCH_LANE=xlane stopreq check %s" % rid3, "BENCH_LANE=xlane probe disk", "BENCH_LANE=xlane stopreq %s" % rid3]:
            why.append("PH-LANE calls %s (want BENCH_LANE=xlane on each)" % cl)
        # PH-4: the attempt's own host gate (run_attempt -> gate: `probe disk`) fails -> GATE-TIMEOUT -> NOSTART
        stub_files(probe_out="HOST=benchhost 1000000000 1798243200000000000 99.00 33554432 8388608 0 0 200 100\n")
        h4 = _PH("ph", logdir=td, pre_gated=False)
        with contextlib.redirect_stdout(io.StringIO()) as b4:
            r4 = h4.attempt(ns, 1, "pb-main-b0-a1-20261226-000000-ph4", st)
        c4 = call_lines()
        print("PRODHOOKS PH-4: %s; calls %s" % (r4, c4))
        if not any(" probe disk" in c for c in c4):
            pre.append("PH-4: the host gate was not asked (no probe in calls)")
        elif not (r4.get("status") == "NOSTART" and "check" not in r4 and not [c for c in c4 if "remote-run.sh" in c]
                  and "GATE-TIMEOUT" in b4.getvalue()):
            why.append("PH-4 %s calls %s" % (r4, c4))
        # PH-5: through set_run: the first attempt's job outlives timeout + slack; the driver stops its own child
        stub_files(run_out="PUBBENCH-JOB group 4242\n", run_sleep="60\n")
        h5 = _PH("ph", logdir=td, timeout=1, fake_after=1)
        rc5, out5 = _set_drive("ph", h5, td, max_attempts=2)
        st5 = read_queue(qp)
        ends = [r["kv"] for r in st5.recs if r["tag"] == "END"]
        starts = [r["kv"]["runid"] for r in st5.recs if r["tag"] == "START"]
        c5 = call_lines()
        rid5 = starts[0] if starts else "-"
        mf5 = os.path.join(td, "pubbench-run-%s.json" % rid5)
        man5 = json.load(open(mf5)) if os.path.exists(mf5) else {}
        print("PRODHOOKS PH-5: set_run rc=%s; starts %s; ENDs %s" % (rc5, starts, [(e.get("outcome"), e.get("check")) for e in ends]))
        print("PRODHOOKS PH-5: manifest driver_rc=%s driver_stopped_child=%s; calls %s" % (man5.get("driver_rc"),
                                                                                       man5.get("driver_stopped_child"), c5))
        i_run = next((i for i, c in enumerate(c5) if " run " in c and "remote-run.sh %s " % rid5 in c), None)
        i_chk = next((i for i, c in enumerate(c5) if c.endswith("stopreq check %s" % rid5)), None)
        i_gate2 = next((i for i, c in enumerate(c5) if i_chk is not None and i > i_chk and "hostgate.sh" in c), None)
        if i_run is None or not (isinstance(man5.get("driver_rc"), int) and man5["driver_rc"] < 0):
            pre.append("PH-5: no remote-run.sh run in calls, or its process was not ended by a signal from the driver (driver_rc %s)"
                       % man5.get("driver_rc"))
        elif not (rc5 == 0 and len(starts) == 2 and ends and ends[0].get("check") == "1" and man5.get("driver_stopped_child") is True
                  and i_chk is not None and i_chk > i_run and i_gate2 is not None and len(h5.ev) == 2
                  and "PUBBENCH_KBUILD=%s " % pub["kbuild"] in c5[i_run]):
            why.append("PH-5 rc=%s starts=%d END check=%s stopped_child=%s check call at %s (run at %s, next gate %s)" % (
                rc5, len(starts), ends[0].get("check") if ends else "-", man5.get("driver_stopped_child"), i_chk, i_run, i_gate2))
        # PH-6: the job ends by itself
        stub_files(run_out="PUBBENCH-JOB group 4242\nPUBBENCH-JOB ended after 1 s\n")
        h6 = _PH("ph", logdir=td)
        rid6 = "pb-main-b0-a1-20261226-000000-ph6"
        with contextlib.redirect_stdout(io.StringIO()):
            r6 = h6.attempt(ns, 1, rid6, st)
        man6 = json.load(open(os.path.join(td, "pubbench-run-%s.json" % rid6)))
        c6 = call_lines()
        print("PRODHOOKS PH-6: %s; driver_rc=%s job_started=%s" % ({k: r6.get(k) for k in ("status", "check")}, man6.get("driver_rc"),
                                                                  man6.get("job_started")))
        if not ([c for c in c6 if "remote-run.sh %s " % rid6 in c] and man6.get("job_started") and man6.get("driver_rc") == 0):
            pre.append("PH-6: the stub's job did not run and end by itself (driver_rc %s)" % man6.get("driver_rc"))
        elif "check" in r6 or "driver_stopped_child" in man6:
            why.append("PH-6 check=%s driver_stopped_child=%s" % (r6.get("check"), man6.get("driver_stopped_child")))
        if why:     # a FAIL a sub-case measured outranks a precondition another one missed (MU3: STOP-CONFIG, PH-5 never runs)
            row("PRODHOOKS", False, "; ".join(why + ["SETUP: " + x for x in pre]))
        elif pre:
            setup_fail("PRODHOOKS", "; ".join(pre))
        else:
            row("PRODHOOKS", True)
    finally:
        LOGS, SH_BENCHHOST, DRIVER_SLACK_S = saved
        for k in env_keys:
            os.environ.pop(k, None)
        os.environ.update(saved_env)
        shutil.rmtree(td, ignore_errors=True)


def selftest_lest(row, setup_fail):
    """LEST: the L estimate of an item with no own runs and no pilot value is RUN_TIMEOUT[case] + DRIVER_SLACK_S, the
    driver's slack constant (not a literal 600): with DRIVER_SLACK_S patched to 2 (PRODHOOKS' test hook) it is RUN_TIMEOUT + 2;
    unpatched it is RUN_TIMEOUT + 600, as before.  A pilot item (main arm 1) keeps its PILOT_L value either way."""
    global DRIVER_SLACK_S
    import shutil
    import tempfile
    base = os.path.expanduser("~/bench-root/.tmp-harness")
    os.makedirs(base, exist_ok=True)
    td = tempfile.mkdtemp(dir=base, prefix="pubbench-lest.")
    saved = DRIVER_SLACK_S
    try:
        st = read_queue(_set_new(td, "lest"))
        it = next((i for i in st.items if not i.stock and not (i.case == "main" and i.arm in PILOT_L)), None)
        ip = next((i for i in st.items if not i.stock and i.case == "main" and i.arm in PILOT_L), None)
        if it is None or ip is None or any(st.counted(i.key) for i in st.items):
            setup_fail("LEST", "no fresh set with a non-pilot and a pilot item (%s, %s)" % (it, ip))
            return
        l_un, p_un = st.L(it), st.L(ip)
        DRIVER_SLACK_S = 2
        try:
            l_2, p_2 = st.L(it), st.L(ip)
        finally:
            DRIVER_SLACK_S = saved
        rt = RUN_TIMEOUT[it.case]
        print("LEST: %s RUN_TIMEOUT %d: L unpatched %s (slack %s), slack 2 -> %s; pilot %s: %s / %s" % (
            it.key, rt, l_un, saved, l_2, ip.key, p_un, p_2))
        row("LEST", l_un == rt + saved and l_2 == rt + 2 and p_un == p_2 == float(PILOT_L[ip.arm]),
            "L %s / %s (want %d / %d), pilot %s / %s, DRIVER_SLACK_S %s" % (l_un, l_2, rt + saved, rt + 2, p_un, p_2, saved))
    finally:
        DRIVER_SLACK_S = saved
        shutil.rmtree(td, ignore_errors=True)


def selftest_pin_content(row, setup_fail):
    """PIN-CONTENT: the initramfs is compared by its content.  The SET line is the first run's manifest (its archive sha256
    included); a second run with the same content line and another archive line shows no pin difference, a third with another content
    line is named initramfs_content_sha256, and a content line MISSING (run.sh: no .content-sha256 file) leaves the key out of the
    manifest, which is D6.  A pin_diff that compares the archive again names initramfs_sha256 on the second run (MU-1)."""
    sha = lambda c: c * 64

    def logs(arch, content):
        rem = "\n".join(["PUBBENCH-SHA bzImage " + sha("a"), "PUBBENCH-SHA cpte-provisioner " + sha("b"), "PUBBENCH-SHA template " + sha("c")])
        gst = "\n".join(["PUBBENCH-SHA initramfs " + arch, "PUBBENCH-SHA initramfs_content " + content, "PUBBENCH-SHA pubgen " + sha("e")])
        return manifest_of([rem + "\n", gst + "\n"], "f" * 40)
    (m1, _), (m2, _), (m3, _), (m4, miss4) = logs(sha("1"), sha("7")), logs(sha("2"), sha("7")), logs(sha("3"), sha("8")), logs(sha("4"), "MISSING")
    setkv = {k: m1.get(k) for k in ("bzimage_sha256", "provisioner_sha256", "template_sha256", "pubgen_sha256", "initramfs_content_sha256",
                                    "initramfs_sha256")}
    setkv["harness_commit"] = "f" * 40
    item = next(i for i in set_order("main") if not i.stock)
    r2, r3 = attempt_res("MEASURED", [], [], 100, None, m2), attempt_res("MEASURED", [], [], 100, None, m3)
    pre = [x for x, c in (("the first two runs' archives differ", m1.get("initramfs_sha256") != m2.get("initramfs_sha256")),
                          ("their content is one value", m1.get("initramfs_content_sha256") == m2.get("initramfs_content_sha256") == sha("7")),
                          ("the attempt shows both shas", r2["pins"].get("initramfs_sha256") == sha("2")
                           and r2["pins"].get("initramfs_content_sha256") == sha("7"))) if not c]
    if pre:
        setup_fail("PIN-CONTENT", "not: " + "; ".join(pre))
        return
    d2, d3 = pin_diff(setkv, item, r2), pin_diff(setkv, item, r3)
    print("PIN-CONTENT: same content, other archive -> %s; other content -> %s; MISSING -> missing %s" % (d2, d3, miss4))
    row("PIN-CONTENT", d2 == [] and d3 == ["initramfs_content_sha256"] and "initramfs_content_sha256" in miss4
        and "initramfs_content_sha256" not in m4 and "initramfs_content_sha256" in str(manifest_infra(miss4)),
        "same content %s (want []); other content %s (want [initramfs_content_sha256]); MISSING: missing %s" % (d2, d3, miss4))


def selftest_spillwerr(row, setup_fail):
    """SPILLWERR: RESPLIT8-EQUIV, counter-cases through the real path (guest line -> parse_guest -> manifest -> attempt_res ->
    end_kv -> a queue END line -> q_parse -> end_rec -> equiv_set_runs -> equiv_lines, the manifest's guest_log -> the console file, and
    a runs CSV -> load_runs -> compare).  The console is the source: a block-layer WRITE error line (the form SPILLWERR-CONSOLE saw
    with a real injected device error) -> `FAIL run r3 console: <line>`; a READ error line only -> ok with a `note: read error`; a
    missing or empty console -> UNKNOWN (never ok); a clean console with write_err 2, or an error line with write_err 0 -> `console/werr
    disagree` FAIL; clean with write_err 0 or no PUBBENCH-SPILL-WERR line -> ok; a stock-arm run is n/a; a DISCARDED cpte run is ignored.
    Mutants (selftest.sh): M1 counts a missing PUBBENCH-SPILL-WERR line as 0, M2 reads the discarded runs too, M3 counts a missing
    console as ok (the one form seen), M4 counts READ lines as write errors: each fails this row."""
    import shutil
    import tempfile
    global LOGS

    def end_rec_of(item, runid, outcome, werr):
        res = attempt_res(outcome, [], [], 100, None, {} if werr is None else {"spill_werr": werr})
        recs = q_parse(q_line("END", 1.0e9, **end_kv(item, 1, outcome, runid, res, "2026-12-27T00:00:00Z")) + "\n")[0]
        return end_rec(None, item, recs[0])

    clean = "[    0.000000] Linux version 7.4.0-rc3-gfixture00000\nPUBBENCH-SAMPLE n=1 t=1 phase=1 edge=p1.start vda_wr_ios=4\n"
    wline = "[   16.324023] I/O error, dev vda, sector 485640 op 0x1:(WRITE) flags 0x1000000 phys_seg 6 prio class 2"
    rline = "[   16.324023] I/O error, dev vda, sector 485640 op 0x0:(READ) flags 0x0 phys_seg 1 prio class 2"
    consoles = {"clean": clean, "write": clean + wline + "\n", "read": clean + rline + "\n", "empty": " \n",
                "split": clean + "PUBBENCH-SAMPLE n=4 t=41663524935 phase=5 edge=- cpu_user=173" + wline + "\n",
                "readwrite": clean + rline + "\n" + wline + "\n"}
    base = os.path.expanduser("~/bench-root/.tmp-harness")
    os.makedirs(base, exist_ok=True)
    td = tempfile.mkdtemp(dir=base, prefix="pubbench-spillwerr.")
    logs0 = LOGS
    bad = []

    def fixture(rid, kind):
        """The manifest and console log of run rid in the scratch logs dir.  kind: a consoles key, "missing" (the manifest names a log
        that is not there), "noname" (the manifest names none) or "nomanifest"."""
        for f in ("pubbench-run-%s.json" % rid, os.path.join("benchhost", "con-%s.log" % rid)):
            if os.path.exists(os.path.join(td, f)):
                os.remove(os.path.join(td, f))
        if kind == "nomanifest":
            return
        man = {} if kind == "noname" else {"guest_log": "con-%s.log" % rid}
        with open(os.path.join(td, "pubbench-run-%s.json" % rid), "w") as f:
            json.dump(man, f)
        if kind in consoles:
            with open(os.path.join(td, "benchhost", "con-%s.log" % rid), "w") as f:
                f.write(consoles[kind])

    def want(name, got, lines):
        if got != lines:
            bad.append("%s: got %s" % (name, got))

    try:
        LOGS = td
        os.makedirs(os.path.join(td, "benchhost"))
        a4 = lambda b: Item("main", b, 4)
        stock = Item("main", 0, 1, stock=True)
        out = lambda recs: equiv_lines(equiv_set_runs(recs))

        def mk(spec, outcome="MEASURED"):
            """END records of kept arm 4 runs r1.. from [(write_err or None, console kind)], their fixtures written."""
            recs = []
            for b, (w, kind) in enumerate(spec):
                fixture("r%d" % (b + 1), kind)
                recs.append(end_rec_of(a4(b), "r%d" % (b + 1), outcome, w))
            return recs
        OK3 = [EQUIV + "ok 3 kept cpte runs, no block-layer write error in the console logs"]
        want("clean x3, werr 0,0,0", out(mk([(0, "clean")] * 3)), OK3)
        want("clean x3, no werr line (a run made before the check)", out(mk([(None, "clean")] * 3)), OK3)
        want("write, no werr", out(mk([(None, "clean"), (None, "clean"), (None, "write")])),
             [EQUIV + "FAIL run r3 console: " + wline, EQUIV + "FAIL 1 of 3 kept cpte runs"])
        want("write, werr 2 (agree)", out(mk([(0, "clean"), (0, "clean"), (2, "write")])),
             [EQUIV + "FAIL run r3 console: " + wline, EQUIV + "FAIL 1 of 3 kept cpte runs"])
        want("write, werr 0 (disagree)", out(mk([(0, "write")])),
             [EQUIV + "FAIL run r1 console/werr disagree (console: " + wline + "; write_err 0)", EQUIV + "FAIL 1 of 1 kept cpte runs"])
        want("clean, werr 2 (disagree)", out(mk([(2, "clean")])),
             [EQUIV + "FAIL run r1 console/werr disagree (console has no block-layer write error; write_err 2)", EQUIV + "FAIL 1 of 1 kept cpte runs"])
        want("split line", out(mk([(None, "split")])), [EQUIV + "FAIL run r1 console: " + "PUBBENCH-SAMPLE n=4 t=41663524935 phase=5 edge=- cpu_user=173" + wline,
                                                       EQUIV + "FAIL 1 of 1 kept cpte runs"])
        want("read only", out(mk([(0, "read"), (None, "clean")])),
             [EQUIV + "note: read error run r1 console: " + rline, EQUIV + "ok 2 kept cpte runs, no block-layer write error in the console logs"])
        want("read and write", out(mk([(None, "readwrite")])),
             [EQUIV + "note: read error run r1 console: " + rline, EQUIV + "FAIL run r1 console: " + wline, EQUIV + "FAIL 1 of 1 kept cpte runs"])
        want("missing console", out(mk([(0, "clean"), (0, "clean"), (None, "missing")])),
             [EQUIV + "UNKNOWN run r3 (console log con-r3.log missing)", EQUIV + "UNKNOWN 1 of 3 kept cpte runs (console log missing or empty)"])
        want("missing console, werr 0", out(mk([(0, "missing")])),
             [EQUIV + "UNKNOWN run r1 (console log con-r1.log missing)", EQUIV + "UNKNOWN 1 of 1 kept cpte runs (console log missing or empty)"])
        want("empty console", out(mk([(0, "empty")])),
             [EQUIV + "UNKNOWN run r1 (console log con-r1.log empty)", EQUIV + "UNKNOWN 1 of 1 kept cpte runs (console log missing or empty)"])
        want("no manifest / no name", out(mk([(None, "nomanifest"), (None, "noname")])),
             [EQUIV + "UNKNOWN run r1 (no manifest)", EQUIV + "UNKNOWN run r2 (the manifest names no console log)",
              EQUIV + "UNKNOWN 2 of 2 kept cpte runs (console log missing or empty)"])
        want("missing console, werr 2", out(mk([(2, "missing"), (None, "clean")])),
             [EQUIV + "FAIL run r1 write_err 2 (console log con-r1.log missing)", EQUIV + "FAIL 1 of 2 kept cpte runs"])
        want("2,missing", out(mk([(2, "write"), (None, "missing")])),
             [EQUIV + "FAIL run r1 console: " + wline, EQUIV + "UNKNOWN run r2 (console log con-r2.log missing)", EQUIV + "FAIL 1 of 2 kept cpte runs"])
        fixture("rs", "missing")
        want("stock n/a", out(mk([(0, "clean")] * 3) + [end_rec_of(stock, "rs", "MEASURED", None)]),
             [EQUIV + "n/a 1 kept runs of arms without cpte (exempt)"] + OK3)
        fixture("rd", "write")
        fixture("re", "write")
        want("discarded", out(mk([(0, "clean")] * 3) + [end_rec_of(a4(7), "rd", "DISCARDED", 5), end_rec_of(a4(8), "re", "DISCARDED-HOST-IO", None)]), OK3)
        want("RESULT kept", out(mk([(None, "clean"), (3, "write")], "RESULT")),
             [EQUIV + "FAIL run r2 console: " + wline, EQUIV + "FAIL 1 of 2 kept cpte runs"])
        want("no run", out([]), [EQUIV + "n/a no kept cpte run"])
        # the guest line: read at the end, an integer or no reading
        gl = lambda t: parse_guest(t)["spill_werr"]
        gtext = "PUBBENCH-SPILL-WERR 2\nPUBBENCH-RESULT arm=4 case=main block=0\n"
        gp = (gl(gtext), gl("PUBBENCH-RESULT arm=4\n"), gl("PUBBENCH-SPILL-WERR x\n"), gl("PUBBENCH-SPILL-WERR -1\n"))
        if gp != (2, None, None, None):
            bad.append("parse_guest: %s" % (gp,))
        # the report of `compare`: kept rows only; a row with no manifest gives UNKNOWN
        path = os.path.join(td, "runs.csv")
        for rid, arm, status, w, kind in (("c1", 4, "MEASURED", 0, "clean"), ("c2", 4, "RESULT", "", "clean"), ("c3", 4, "MEASURED", 2, "clean"),
                                          ("c4", 4, "DISCARDED", 9, "write"), ("c5", 1, "MEASURED", "", "missing"), ("c7", 4, "MEASURED", "", "read")):
            fixture(rid, kind)
            csv_append(path, {"run_id": rid, "smoke": 0, "case": "main", "block": 0, "arm": arm, "status": status, "spill_werr": w})
        csv_append(path, {"run_id": "c6", "smoke": 0, "case": "main", "block": 0, "arm": 4, "status": "MEASURED"})
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cmd_compare(argparse.Namespace(csv=path))
        got = [l for l in buf.getvalue().splitlines() if l.startswith(EQUIV)]
        exp = [EQUIV + "n/a 1 kept runs of arms without cpte (exempt)",
               EQUIV + "FAIL run c3 console/werr disagree (console has no block-layer write error; write_err 2)",
               EQUIV + "note: read error run c7 console: " + rline, EQUIV + "UNKNOWN run c6 (no manifest)", EQUIV + "FAIL 1 of 5 kept cpte runs"]
        if rc != 0 or got != exp:
            bad.append("compare rc %s: got %s" % (rc, got))
        for name, spec in (("write found", [(None, "clean"), (None, "clean"), (None, "write")]), ("console missing", [(0, "clean"), (0, "clean"), (None, "missing")]),
                           ("clean", [(0, "clean")] * 3), ("clean, werr 2", [(2, "clean")]), ("read error only", [(0, "read")])):
            for l in out(mk(spec)):
                print("SPILLWERR: [%s] %s" % (name, l))
    finally:
        LOGS = logs0
        shutil.rmtree(td, ignore_errors=True)
    row("SPILLWERR", not bad, "; ".join(bad) if bad else "console WRITE line FAIL; READ line note; missing/empty console UNKNOWN; clean + write_err 2 and WRITE + write_err 0 disagree; "
        "clean ok; stock n/a; discarded ignored; guest parse; compare")


# ---- step 5: the fixture rows of V1-V5, the post parser and local-mode D1 (each limit at its edge) ----
def _bp_log(n=10, run=None, wait=None, sect=None, qio=None, mem=None, foreign=None, node_tot=4800,
            qpp=100, intr=None, gate="PUBBENCH-DISKGATE post bs=8192 n=1000 p50_us=100.0 "
            "p99_us=400.0 p999_us=900.0 PASS", hold="PUBBENCH-HOLD end t=1800000000 starts=0", extra=""):
    """A BENCH run log: HOSTV samples start, p1.start, n-1 ticks, p5.end, end (30 s apart, so n pairs in the interval).
    run/wait/sect/qio: per-pair deltas (vCPU run and wait ns, SSD sectors read+written, QEMU bytes read+written); mem: per
    sample MemAvailable (kB, n + 3 values); foreign: per pair the node's busy ticks beyond QEMU's own qpp (V6), node_tot: the node's
    ticks per pair; qpp: QEMU's ticks per pair; intr: per pair the node's irq+softirq ticks (None: the old four-field node record;
    the node's busy then holds them, as /proc/stat's does)."""
    run = run or [98000] * n
    wait = wait or [0] * n
    sect = sect or [0] * n
    qio = qio or [0] * n
    mem = mem or [40 * 1048576] * (n + 3)
    foreign = foreign or [0] * n
    tags = ["start", "p1.start"] + ["tick"] * (n - 1) + ["p5.end", "end"]
    lines = ["PUBBENCH-HOLD start t=1800000000 guest_slots=16 build_slots=4 ssd_locks=2 node=2"]
    r = w = sc = q = fc = ic = 0
    for k, tag in enumerate(tags):
        if 2 <= k <= n + 1:          # sample k closes pair k-2 of the interval
            r, w, sc, q, fc = r + run[k - 2], w + wait[k - 2], sc + sect[k - 2], q + qio[k - 2], fc + foreign[k - 2]
            ic += intr[k - 2] if intr else 0
        rd = sc // 2
        dsk = "sda:%d,0,%d,0,%d,0,%d,0,0,0,0,0,0,0,0,0,0" % (k, rd, k, sc - rd)
        lines.append("PUBBENCH-HOSTV t_ns=%d tag=%s pid=4242 vcpu=101:%d:%d,102:0:0 dsk=%s qio=%d:0 qcpu=%d hz=100 memavail_kb=%d "
                     "nodes=2:%d:0:%d%s" % (k * 30 * 10**9, tag, r, w, dsk, q, k * qpp, mem[k], k * qpp + fc + ic, k * node_tot,
                                            ":%d" % ic if intr else ""))
    lines += [gate, hold] if gate is not None else [hold]
    if hold is None:
        lines.remove(None)
    return extra + "\n".join(lines) + "\n"


def selftest_localport(row, setup_fail):
    """step 5 fixture rows: V1-V5 just valid and just invalid, the post parser, local-mode D1."""
    def judge(name, text, want):
        """want: [] (valid) or the exact rule list; returns '' or a mismatch text"""
        v = validity(text)
        got = [] if v["valid"] else v["rules"]
        return "" if got == want else "%s: rules %s, want %s (%s)" % (name, got, want, v["line"])
    base = _bp_log()
    v0 = validity(base)
    if not v0["valid"] or v0["info"].split()[2] != "interval=1..11" or "pairs=10" not in v0["info"]:
        setup_fail("BP-V1", "the base fixture is not a valid 10-pair interval: %s / %s" % (v0["line"], v0["info"]))
        return
    MiB = 1048576
    # V1: W = sum dwait / sum d(wait + run): 2.0 % valid, 2.1 % not; one sample at 10.0 % valid, at 10.1 % not (others 0 %)
    bad = [x for x in (
        judge("V1 total 2.0%", _bp_log(run=[98000] * 10, wait=[2000] * 10), []),
        judge("V1 total 2.1%", _bp_log(run=[97900] * 10, wait=[2100] * 10), ["V1"]),
        judge("V1 sample 10.0%", _bp_log(run=[90000] + [100000] * 9, wait=[10000] + [0] * 9), []),
        judge("V1 sample 10.1%", _bp_log(run=[89900] + [100000] * 9, wait=[10100] + [0] * 9), ["V1"])) if x]
    v = validity(_bp_log(run=[98000] * 10, wait=[2000] * 10))
    if not v["line"].startswith("PUBBENCH-VALID V1=2.000/2.000 "):
        bad.append("line %s" % v["line"])
    row("BP-V1", not bad, "; ".join(bad) or "2.0% valid, 2.1% invalid; one sample 10.0% valid, 10.1% invalid")
    # V2: F = d(sectors) x 512 - d(QEMU bytes), 30 s pairs.  QEMU's own 1 GiB per pair is subtracted in every case.
    g = 2 * MiB * 30 // 512            # 2 MiB/s over 30 s in sectors (122880)
    q = 1024 * MiB
    qs = q // 512
    bad = [x for x in (
        judge("V2 mean 2 MiB/s", _bp_log(sect=[g + qs] * 10, qio=[q] * 10), []),
        judge("V2 mean 2 MiB/s + 1 sector", _bp_log(sect=[g + qs + 1] + [g + qs] * 9, qio=[q] * 10), ["V2"]),
        judge("V2 sample 20 MiB/s", _bp_log(n=20, sect=[10 * g + qs] + [qs] * 19, qio=[q] * 20), []),
        judge("V2 sample 20 MiB/s + 1 sector", _bp_log(n=20, sect=[10 * g + qs + 1] + [qs] * 19, qio=[q] * 20), ["V2"])) if x]
    v = validity(_bp_log(sect=[g + qs] * 10, qio=[q] * 10))
    if " V2=2.000/2.000 " not in v["line"]:
        bad.append("line %s" % v["line"])
    row("BP-V2", not bad, "; ".join(bad) or "mean 2 MiB/s valid, +1 sector invalid; one sample 20 MiB/s valid, +1 sector invalid; QEMU bytes subtracted")
    # V3: the post gate's 8 KiB p99: 500 valid, 501 invalid
    gl = "PUBBENCH-DISKGATE post bs=8192 n=1000 p50_us=100.0 p99_us=%s p999_us=900.0 %s"
    bad = [x for x in (judge("V3 500", _bp_log(gate=gl % ("500", "PASS")), []),
                       judge("V3 501", _bp_log(gate=gl % ("501", "FAIL")), ["V3"])) if x]
    row("BP-V3", not bad, "; ".join(bad) or "p99 500 us valid, 501 us invalid")
    # V4: 0 of our jobs started valid, 1 invalid, no end record invalid
    bad = [x for x in (judge("V4 0", _bp_log(hold="PUBBENCH-HOLD end t=1800000900 starts=0"), []),
                       judge("V4 1", _bp_log(hold="PUBBENCH-HOLD end t=1800000900 starts=1"), ["V4"]),
                       judge("V4 none", _bp_log(hold=None), ["V4"])) if x]
    row("BP-V4", not bad, "; ".join(bad) or "starts=0 valid, starts=1 invalid, no end record invalid")
    # V5: MemAvailable 32 GB (33554432 kB) in every sample valid; 33554431 kB in one sample (the start one, before p1.start) not
    bad = [x for x in (judge("V5 32 GB", _bp_log(mem=[33554432] * 13), []),
                       judge("V5 32 GB - 1 kB at start", _bp_log(mem=[33554431] + [40 * MiB] * 12), ["V5"]),
                       judge("V5 32 GB - 1 kB at end", _bp_log(mem=[40 * MiB] * 12 + [33554431]), ["V5"])) if x]
    row("BP-V5", not bad, "; ".join(bad) or "33554432 kB valid, 33554431 kB in the start or the end sample invalid")
    # the post parser: PASS, FAIL, a garbled line (FAIL), a missing line (invalid); also two lines and a lying verdict
    cases = [("PASS", gl % ("400.0", "PASS"), [], "400.0"), ("FAIL", gl % ("600.0", "FAIL"), ["V3"], "600.0"),
             ("garbled", "PUBBENCH-DISKGATE post bs=8192 n=1000 p50_us=100.0 p99_us=4x0.0 p999_us=900.0 PASS", ["V3"], "garbled"),
             ("n=none", "PUBBENCH-DISKGATE post bs=8192 n=none p50_us=none p99_us=none p999_us=none FAIL", ["V3"], "garbled"),
             ("missing", None, ["V3"], "none"), ("PASS over p99 600", gl % ("600.0", "PASS"), ["V3"], "600.0"),
             ("two lines", gl % ("400.0", "PASS") + "\n" + gl % ("400.0", "PASS"), ["V3"], "2-lines")]
    bad = []
    for name, gline, want, v3 in cases:
        t = _bp_log(gate=gline)
        x = judge("DISKGATE " + name, t, want)
        if x or validity(t)["V3"] != v3:
            bad.append(x or "DISKGATE %s: V3=%s, want %s" % (name, validity(t)["V3"], v3))
    row("BP-DISKGATE", not bad, "; ".join(bad) or "PASS valid; FAIL, garbled, n=none, missing, a PASS over 500 us, two lines: invalid V3")
    # local-mode D1: host CPU outside QEMU median 10.5 cores (> 10) and V1-V5 valid: local keeps MEASURED, D1 info;
    # the same log on the remote bench host path is D1-DISCARDED.
    hl = ["PUBBENCH-HOSTCPU t_ns=0 cpu=0,0,0,0,0,0,0,0 qemu=0 hz=100"]
    for i in range(1, 13):
        hl.append("PUBBENCH-HOSTCPU t_ns=%d cpu=%d,0,0,0,0,0,0,0 qemu=0 hz=100" % (i * 10**10, i * 10500))
    text = _bp_log(extra="\n".join(hl) + "\n")
    d1v, d6, _ = d1_rule(hostcpu_intervals(text))
    if not d1v or d6:
        setup_fail("BP-D1LOCAL", "the fixture does not fire D1 (d1=%r d6=%r)" % (d1v, d6))
        return
    smp = _samples(loads=[25.0] * 10)
    k1, _, _, k0 = clock_k1_k3(smp)
    g = parse_guest(text)
    fired, classes = discard_rules(smp, g, 1, k1, 1.0, [D1_TAG + d1v], text, k0, "", None)
    sl, fl, il, vl = judge_status(fired, classes, True, text)
    s9, f9, _, _ = judge_status(fired, classes, False, text)
    bad = []
    if not vl or not vl["valid"]:
        bad.append("V1-V5 not valid: %s" % (vl and vl["line"]))
    if sl != "MEASURED" or any(x[0] == "D1" for x in fl) or not any(x[0] == "D1" for x in il):
        bad.append("local: status %s fired %s info %s (want MEASURED, D1 info only)" % (sl, fl, il))
    if s9 != "DISCARDED" or not any(x[0] == "D1" for x in f9):
        bad.append("BENCHHOST: status %s fired %s (want DISCARDED by D1)" % (s9, f9))
    vi = validity(_bp_log(run=[97900] * 10, wait=[2100] * 10, extra="\n".join(hl) + "\n"))
    si, fi, _, _ = judge_status(*discard_rules(smp, g, 1, k1, 1.0, [D1_TAG + d1v], text, k0, "", None)[:2], True,
                                _bp_log(run=[97900] * 10, wait=[2100] * 10, extra="\n".join(hl) + "\n"))
    if si != "DISCARDED-INVALID" or rule_text(fi[-1]) != "V: V1" or vi["valid"]:
        bad.append("local with V1 2.1%%: status %s reason %s (want DISCARDED-INVALID, V: V1)" % (si, fi and rule_text(fi[-1])))
    row("BP-D1LOCAL", not bad, "; ".join(bad) or "D1 fires (%s): local MEASURED with D1 info; BENCHHOST DISCARDED by D1; local + V1 2.1%%: "
        "DISCARDED-INVALID 'V: V1'" % d1v)


def _sd_log(stall_s=None, stamp_s=130, stop=True, split=False):
    """fixture: QEMU starts at 10 s (HOSTV start); PUBBENCH-every 5 s from 0 to 200 s.  Inside 70..130 s each
    5 s step adds 10 reads (50 ms), 20 writes (130 ms) and 600 ms of io_ticks; outside it 1 read (1000 ms), 1 write (1000 ms) and
    5000 ms of io_ticks, so a window one sample off prints other numbers."""
    f = [0] * 17
    lines = ["PUBBENCH-HOSTV t_ns=%d tag=start pid=4242 vcpu=none dsk=none qio=none qcpu=none hz=100 memavail_kb=1 nodes=none" % (10 * 10**9)]
    if stall_s is not None:
        lines.append("PUBBENCH-CONFIG seed=1 stall_s=%d sample_s=5" % stall_s)
    for k in range(41):
        t = 5 * k
        if k:
            if 70 < t <= 130:
                f[0] += 10; f[3] += 50; f[4] += 20; f[7] += 130; f[9] += 600
            else:
                f[0] += 1; f[3] += 1000; f[4] += 1; f[7] += 1000; f[9] += 5000
        lines.append("PUBBENCH-DSK5 t_ns=%d dsk=sda:%s" % (t * 10**9, ",".join(map(str, f))))
        if t == stamp_s and stop:
            if split:
                lines += ["PUBBENCH-STOP phase 3 reas[   12.000001] Out of memory", "PUBBENCH-DSK5 t_ns=%d dsk=sda:%s" % (t * 10**9 + 1, ",".join(map(str, f))),
                          "on stall held_before_bytes 5"]
            else:
                lines.append("PUBBENCH-STOP phase 3 reason stall held_before_bytes 5")
            if stamp_s is not None:
                lines.append("PUBBENCH-HOSTSTALL t_ns=%d phase=3" % (t * 10**9))
    return "\n".join(lines) + "\n"


# ---- the bench host set driver's rows, offline, the run stubbed ----


class _LsetFake(LsetHooks):
    """A scripted world for lset_run: script = {call number: status or (status, [reason texts])} (default MEASURED); busy = the node
    check's answers in order (default quiet); the clock moves by the sleeps and 3000 s per run; die_at = the call that raises _Stop
    right after its START line (the driver dies mid-run).  a script value may also be a whole attempt tuple (status, rules,
    reasons, box_s, early) as run_attempt returned it; hold = {call number: seconds} keeps that run's .live held so long after it
    ended (None: for ever); die_sleep = the sleep (1-based) that raises _Stop (the driver killed while it waits); csv = a path the
    run appends its row to, as run_attempt does, before it returns (or before it dies, with die_at)."""

    def __init__(self, script=None, busy=None, live=(), die_at=None, hold=None, die_sleep=None, csv=None):
        self.t, self.script, self.busy, self.live, self.die_at = _T0, script or {}, list(busy or []), set(live), die_at
        self.hold, self.die_sleep, self.csv, self.held = dict(hold or {}), die_sleep, csv, {}
        self.calls, self.sleeps, self.live_checks = [], [], []

    def now(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        if self.die_sleep == len(self.sleeps):
            raise _Stop("driver killed in its wait")
        self.t += s
        if len(self.sleeps) > 50:
            raise _Stop("too many sleeps")

    def node_busy(self):
        return self.busy.pop(0) if self.busy else []

    def live_held(self, runid):
        self.live_checks.append((runid, self.t))
        if runid in self.held:
            return self.held[runid] is None or self.t < self.held[runid]
        return runid in self.live

    def attempt(self, arm, block, runid, n, sid):
        self.calls.append((n, block, arm, runid))
        k = len(self.calls)
        if k > 60:
            raise _Stop("runaway: more than 60 runs")
        r = self.script.get(k, "MEASURED")
        if isinstance(r, tuple) and len(r) == 5:
            status, rules, reasons, box_s, early = r
        else:
            status, reasons = (r, []) if isinstance(r, str) else r
            rules, box_s, early = [x.split(":")[0] for x in reasons], 3000, None
        row = None
        if status in ("MEASURED", "RESULT") or status.startswith("DISCARDED"):
            row = {"run_id": runid, "arm": str(arm), "block": str(block), "status": status, "p5_s": "%d" % (1000 + k)}
            if self.csv:
                csv_append(self.csv, row)
        if self.die_at == k:
            raise _Stop("driver killed after the run started")
        self.t += 3000
        if k in self.hold:
            self.held[runid] = None if self.hold[k] is None else self.t + self.hold[k]
        return status, rules, reasons, box_s, early, row


def _lset_drive(td, sid, hk, seed=None, resume=False):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        try:
            rc = lset_run(sid, seed, resume, hk, logdir=td)
        except _Stop as e:
            rc = "STOP:%s" % e
    return rc, buf.getvalue()


def _lset_plan_lines(out):
    return [l for l in out.splitlines() if l.startswith("PUBBENCH-SETPLAN ")]


LSET_SEED_T = "0244879f"
LSET_ORDERS_T = [[2, 1, 3, 4], [1, 4, 2, 3], [2, 4, 1, 3], [1, 2, 4, 3], [1, 2, 4, 3]]       # random.Random(0x0244879f).sample x5
LSET_INVALID = ("DISCARDED-INVALID", ["V: V1"])


def selftest_benchset(row, setup_fail):
    import shutil
    import tempfile
    base = os.path.expanduser("~/bench-root/.tmp-harness")
    os.makedirs(base, exist_ok=True)
    td = tempfile.mkdtemp(dir=base, prefix="benchset.")
    try:
        _selftest_benchset_rows(row, td, shutil)
        _selftest_setfix_rows(row, td)
    finally:
        shutil.rmtree(td, ignore_errors=True)


def _selftest_benchset_rows(row, td, shutil):
    def full(sid, hk, seed=LSET_SEED_T):
        return _lset_drive(td, sid, hk, seed=seed)

    def arms_of(hk):
        return [(b, a) for _, b, a, _ in hk.calls]
    plain = [(b, a) for b, o in enumerate(LSET_ORDERS_T) for a in o]
    # T1: the plan of seed 0244879f: five orders printed before run 1, the same from --dry-run, read back unchanged by a resume
    bad = []
    hk = _LsetFake(die_at=3)
    rc, out1 = full("t1", hk)
    want = ["PUBBENCH-SETPLAN block=%d order=%s" % (b, ",".join(map(str, o))) for b, o in enumerate(LSET_ORDERS_T)]
    if _lset_plan_lines(out1) != want:
        bad.append("plan printed %s, want %s" % (_lset_plan_lines(out1), want))
    if out1.splitlines()[:5] != want:
        bad.append("the plan is not printed before run 1")
    f1 = open(lset_path("t1", td)).read()
    hk2 = _LsetFake()
    rc2, out2 = _lset_drive(td, "t1", hk2, resume=True)
    if _lset_plan_lines(out2) != want:
        bad.append("resume printed %s" % _lset_plan_lines(out2))
    plan_recs = lambda t: [l.split(" ", 2)[2] for l in t.splitlines() if l.startswith("PLAN ")]
    if plan_recs(open(lset_path("t1", td)).read()) != plan_recs(f1) or len(plan_recs(f1)) != 5:
        bad.append("the PLAN records changed on resume")
    if arms_of(hk) + arms_of(hk2) != plain[:3] + plain[2:]:       # the killed run (call 3) is voided and run again
        bad.append("arms run %s + %s, want the plan order" % (arms_of(hk), arms_of(hk2)))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rcd = lset_main(["--seed", LSET_SEED_T, "--dry-run"])
        rcb = lset_main(["--seed", "xyz"])
    if rcd != 0 or _lset_plan_lines(buf.getvalue()) != want or rcb != 2 or os.path.exists(lset_path("bench", td)):
        bad.append("dry-run rc=%s / bad seed rc=%s" % (rcd, rcb))
    row("BS-T1", not bad and rc == "STOP:driver killed after the run started" and rc2 == 0,
        "; ".join(bad) or "seed 0244879f: " + " | ".join(l.split(" ", 1)[1] for l in want) + "; resume read the same plan back, dry-run prints it")
    # T2: an invalid run in block 2 slot 1 (call 9) is repeated after slot 4 of block 2, before block 3
    hk = _LsetFake({9: LSET_INVALID})
    rc, out = full("t2", hk)
    exp = plain[:12] + [(2, LSET_ORDERS_T[2][0])] + plain[12:]
    row("BS-T2", rc == 0 and arms_of(hk) == exp and "PUBBENCH-SET-DONE runs=21 invalid=1" in out,
        "rc=%s; block 2 ran arms %s" % (rc, ",".join(str(a) for b, a in arms_of(hk) if b == 2)) if arms_of(hk) == exp else
        "rc=%s runs %s want %s; %s" % (rc, arms_of(hk), exp, out[-300:]))
    # T3: two in a row: slot 4 of block 0 invalid, its repeat invalid -> stop; slot 1 invalid and its repeat invalid are not in a row
    hk = _LsetFake({4: LSET_INVALID, 5: LSET_INVALID})
    rc, out = full("t3", hk)
    rcr, outr = _lset_drive(td, "t3", _LsetFake(), resume=True)
    hk_b = _LsetFake({1: LSET_INVALID, 5: LSET_INVALID})
    rc_b, out_b = full("t3b", hk_b)
    row("BS-T3", rc == 5 and len(hk.calls) == 5 and "PUBBENCH-SET-STOP reason=invalid_2_in_a_row" in out and rcr == 5
        and rc_b == 0 and len(hk_b.calls) == 22,
        "stopped after run 5 (rc=%s), a resume refuses (rc=%s); slot 1 invalid + repeat invalid (not adjacent): rc=%s after %d runs" % (
            rc, rcr, rc_b, len(hk_b.calls)))
    # T4: three invalid runs, none adjacent (calls 1, 6, 11; the repeats are valid): stop at the third
    hk = _LsetFake({1: LSET_INVALID, 6: LSET_INVALID, 11: LSET_INVALID})
    rc, out = full("t4", hk)
    row("BS-T4", rc == 5 and len(hk.calls) == 11 and "PUBBENCH-SET-STOP reason=invalid_3_in_total" in out,
        "rc=%s after %d runs; %s" % (rc, len(hk.calls), [l for l in out.splitlines() if "STOP" in l][-1:]))
    # T5: the driver dies after run 7 started; the resume voids it (not counted, not invalid) and runs slot 7 again; a held .live refuses
    hk = _LsetFake(die_at=7)
    rc, out = full("t5", hk)
    voided = hk.calls[-1][3]
    hk_live = _LsetFake(live=[voided])
    rc_l, out_l = _lset_drive(td, "t5", hk_live, resume=True)
    hk2 = _LsetFake()
    rc2, out2 = _lset_drive(td, "t5", hk2, resume=True)
    st = LsetState(open(lset_path("t5", td)).read())
    row("BS-T5", rc_l == 3 and not hk_live.calls and "PUBBENCH-SET-VOID runid=%s" % voided in out2 and rc2 == 0
        and arms_of(hk2)[0] == arms_of(hk)[-1] and hk2.calls[0][0] == 7 and len(st.runs) == 20 and st.invalid_count() == 0
        and st.voided == [voided] and "PUBBENCH-SET-DONE runs=20 invalid=0 voided=1" in out2,
        "voided %s; a held .live: rc=%s, no run; resume ran slot %d again (block %d arm %d); 20 runs, 0 invalid, 1 void" % (
            voided, rc_l, hk2.calls[0][0], hk2.calls[0][1], hk2.calls[0][2]))
    # T6: the node is busy before run 3: PAUSE, exit 6, state kept; the resume goes on from slot 3
    hk = _LsetFake(busy=[[], [], [(19, 37.0), (21, 12.0)]])
    rc, out = full("t6", hk)
    hk2 = _LsetFake()
    rc2, out2 = _lset_drive(td, "t6", hk2, resume=True)
    row("BS-T6", rc == 6 and len(hk.calls) == 2 and "PUBBENCH-SET-PAUSE reason=node busy_cpus=19:37,21:12" in out and rc2 == 0
        and hk2.calls[0][0] == 3 and arms_of(hk) + arms_of(hk2) == plain and "PUBBENCH-SET-VOID" not in out2,
        "rc=%s after 2 runs; resume rc=%s started at slot %d (block %d arm %d), %d runs in all" % (
            rc, rc2, hk2.calls[0][0], hk2.calls[0][1], hk2.calls[0][2], len(hk.calls) + len(hk2.calls)))
    # T7: SETUP-FAIL twice then ok: no run counted, 240 s waits, the same slot; three in a row: STOP reason=gate (resumable)
    hk = _LsetFake({1: "SETUP-FAIL", 2: "SETUP-FAIL"})
    rc, out = full("t7a", hk)
    st = LsetState(open(lset_path("t7a", td)).read())
    ok_a = (rc == 0 and hk.sleeps == [240, 240] and len(st.runs) == 20 and st.invalid_count() == 0
            and [c[1:3] for c in hk.calls[:3]] == [(0, 2)] * 3)
    hk = _LsetFake({1: "SETUP-FAIL", 2: "GATE-TIMEOUT", 3: "SETUP-FAIL"})
    rc, out = full("t7b", hk)
    rc2, out2 = _lset_drive(td, "t7b", _LsetFake(), resume=True)
    st2 = LsetState(open(lset_path("t7b", td)).read())
    row("BS-T7", ok_a and rc == 5 and len(hk.calls) == 3 and hk.sleeps == [240, 240] and "PUBBENCH-SET-STOP reason=gate" in out
        and rc2 == 0 and len(st2.runs) == 20,
        "2 SETUP-FAILs then ok: 20 runs, 0 invalid, waits %s; 3 in a row: rc=%s after %d tries, reason=gate; resume rc=%s, %d runs" % (
            [240, 240], rc, len(hk.calls), rc2, len(st2.runs)))
    # T8: V6 in one sample: 5.0 % valid, 5.1 % invalid; QEMU's own CPU is subtracted; no node record: invalid
    def v6(**kw):
        v = validity(_bp_log(node_tot=1000, **kw))
        return v
    r50, r51 = v6(foreign=[0, 0, 50, 0, 0, 0, 0, 0, 0, 0]), v6(foreign=[0, 0, 51, 0, 0, 0, 0, 0, 0, 0])
    r0 = v6()                       # QEMU's 100 ticks per pair are 10 % of the node's 1000: only the foreign part counts
    nonode = validity("\n".join(l for l in _bp_log().splitlines() if not l.startswith("PUBBENCH-HOLD start")) + "\n")
    bad = []
    if not r50["valid"] or " V6=0.500/5.000 " not in r50["line"]:
        bad.append("5.0%%: %s" % r50["line"])
    if r51["valid"] or r51["rules"] != ["V6"] or " V6=0.510/5.100 " not in r51["line"] or "invalid:V6" not in r51["line"]:
        bad.append("5.1%%: %s" % r51["line"])
    if not r0["valid"] or " V6=0.000/0.000 " not in r0["line"]:
        bad.append("QEMU subtracted: %s" % r0["line"])
    if nonode["valid"] or "V6" not in nonode["rules"]:
        bad.append("no node record: %s" % nonode["line"])
    row("BS-T8", not bad, "; ".join(bad) or "5.0%% valid (%s), 5.1%% invalid:V6, QEMU's own ticks subtracted, no node record invalid" % r50["line"].split(" V5=")[1].split(" valid")[0].split(" ", 1)[1])
    # T9 (amendment 5): the worked example: node 48000 ticks per pair, QEMU 5000, irq+softirq 2400; user+nice+system 6000 (foreign
    # 1000): 2.083 % valid, not the old rule's 7.083; 8000 (foreign 3000): 6.250 % invalid; an old four-field log keeps the old rule
    def v6i(fg, intr=[2400] * 10, **kw):
        return validity(_bp_log(node_tot=48000, qpp=5000, foreign=[fg] * 10, intr=intr, **kw))
    a_, b_, o_ = v6i(1000), v6i(3000), v6i(3400, intr=None)
    burst = [0, 0, 0, 5760, 0, 0, 0, 0, 0, 0]       # 12 % of the node in one pair
    g30 = validity(_bp_log(node_tot=48000, qpp=5000, foreign=burst, intr=[2400] * 10))
    g90 = validity("".join(l + "\n" for l in _bp_log(node_tot=48000, qpp=5000, foreign=burst, intr=[2400] * 10).splitlines()
                          if not any(l.startswith("PUBBENCH-HOSTV t_ns=%d " % (k * 30 * 10**9)) for k in (4, 5))))
    bad = []
    if not a_["valid"] or " V6=2.083/2.083 " not in a_["line"] or "7.083" in a_["line"] or " node_intr_pct=5.00/5.00 " not in a_["info"]:
        bad.append("1000 foreign: %s / %s" % (a_["line"], a_["info"]))
    if b_["valid"] or b_["rules"] != ["V6"] or " V6=6.250/6.250 " not in b_["line"]:
        bad.append("3000 foreign: %s" % b_["line"])
    if o_["valid"] or o_["rules"] != ["V6"] or " V6=7.083/7.083 " not in o_["line"] or " node_intr_pct=none " not in o_["info"]:
        bad.append("old format: %s / %s" % (o_["line"], o_["info"]))
    if g30["rules"] != ["V6"] or g90["valid"] or g90["rules"] != ["V6:gap"] or " V6=1.200/4.000 " not in g90["line"]:
        bad.append("gap: 30 s %s; 90 s %s" % (g30["line"], g90["line"]))
    row("BS-T9", not bad, "; ".join(bad) or "worked example: %s valid; 6.250 invalid:V6; old four-field log 7.083 invalid:V6 node_intr_pct=none; "
        "90 s pair invalid:V6:gap" % a_["line"].split(" V6=")[1].split(" valid")[0].split(" ")[0])


# ---- the rows of the four defects and the two minor ones (-), offline ----


def _bsf_attempt(td, runid, remote="", guest=None, set_node_check=False):
    """run_attempt itself in local mode against fixtures/stub-benchhost.sh (LOGS, SH_BENCHHOST and LOCAL set in-process; no host is
    reached, nothing runs): remote = the run's remote log (and the driver log), guest = its guest log text or None (QEMU's log
    never written).  -> (the 5-tuple, stdout, PUBBENCH_SET_NODECHECK as the host script saw it)."""
    global LOGS, SH_BENCHHOST, LOCAL
    stubd = os.path.join(td, "stub-" + runid)
    os.makedirs(stubd)
    wrap = os.path.join(td, "stub-host.sh")
    if not os.path.exists(wrap):
        with open(wrap, "w") as f:
            f.write("#!/bin/bash\nprintf '%%s %%s\\n' \"$1\" \"${PUBBENCH_SET_NODECHECK:-unset}\" >> \"$PUBBENCH_STUB_DIR/nodecheck.env\"\n"
                    "exec bash %s \"$@\"\n" % os.path.join(HERE, "fixtures", "stub-benchhost.sh"))
    with open(os.path.join(stubd, "run.out"), "w") as f:
        f.write(remote)
    with open(os.path.join(td, "pubbench-%s-remote.log" % runid), "w") as f:
        f.write(remote)
    if guest is not None:
        with open(os.path.join(td, "pubbench-%s-20261229-120000-AbCdEf12.log" % runid), "w") as f:
            f.write(guest)
    args = argparse.Namespace(arm="2", case="main", block="0", smoke=False, timeout=60, max_wait=0, arm_cmdline_extra="",
                              runid_suffix="", csv=os.path.join(td, "runs.csv"), print_remote=False, early_stop=False, gate_only=False,
                              runid=runid, set_id="f", attempt=1, progress={}, set_node_check=set_node_check, pre_gated=True)
    keys = [k for k, _ in KOVR] + ["PUBBENCH_STUB_DIR", "BENCH_LANE", "PUBBENCH_SLICE_NS", "PUBBENCH_AIO", "PUBBENCH_SET_NODECHECK"]
    saved, saved_env = (LOGS, SH_BENCHHOST, LOCAL), {k: os.environ[k] for k in keys if k in os.environ}
    buf = io.StringIO()
    try:
        for k in keys:
            os.environ.pop(k, None)
        os.environ["PUBBENCH_STUB_DIR"] = stubd
        LOGS, SH_BENCHHOST, LOCAL = td, wrap, True
        with contextlib.redirect_stdout(buf):
            res = run_attempt(args)
    finally:
        LOGS, SH_BENCHHOST, LOCAL = saved
        for k in keys:
            os.environ.pop(k, None)
        os.environ.update(saved_env)
    envf = os.path.join(stubd, "nodecheck.env")
    seen = [l.split()[1] for l in open(envf).read().splitlines() if l.split()[:1] == ["run"]] if os.path.exists(envf) else []
    return tuple(res), buf.getvalue(), seen[0] if len(seen) == 1 else seen or None


BSF_HOLD = "PUBBENCH-HOLD start t=1800000000 guest_slots=16 build_slots=4 ssd_locks=2 node=2\nPUBBENCH-NICE 0 best-effort/4\n"


def _bsf_remote(runid, *tail):
    return "HOST=local\nPUBBENCH-REMOTE run=%s arm=2 case=main block=0 seed=20261223 timeout=60 host=local\n%s" % (
        runid, "".join(x + "\n" for x in tail))


def _selftest_setfix_rows(row, td):
    def full(sid, hk, seed=LSET_SEED_T):
        return _lset_drive(td, sid, hk, seed=seed)

    def recs(sid, tag=None):
        r = lset_parse(open(lset_path(sid, td)).read())
        return [x for x in r if tag is None or x["tag"] == tag]
    plain = [(b, a) for b, o in enumerate(LSET_ORDERS_T) for a in o]

    def call(hk, i):        # hk.calls[i], or a row of Nones when the driver made fewer calls (the row then FAILs, never raises)
        return hk.calls[i] if -len(hk.calls) <= i < len(hk.calls) else (None, None, None, None)
    # ---- run_attempt itself (local mode, the host script stubbed): what a run that never started returns ----
    rid = lambda k: "pb-main-b0-a2-20261229-1200%02d-f" % k
    hold_busy = _bsf_attempt(td, rid(1), _bsf_remote(rid(1), "PUBBENCH-JOB group 77", "PUBBENCH-JOB ended after 3600 s (box-time only)",
                                                       "runsh: hostlimits: SETUP-FAIL bench-hold: guest slot 3 busy for 3600 s"))
    dd_fail = _bsf_attempt(td, rid(2), _bsf_remote(rid(2), "PUBBENCH-JOB group 78", "PUBBENCH-JOB ended after 40 s (box-time only)",
                                                     "runsh: run.sh: SETUP-FAIL  pubbench  (PUBBENCH: dd of the template into /x/disk.img failed)"))
    no_qemu = _bsf_attempt(td, rid(3), _bsf_remote(rid(3), "PUBBENCH-JOB group 79"),
                           BSF_HOLD + "SETUP-FAIL: PUBBENCH_AIO=native found 0 data-disk -drive values (want 1)\n")
    pin = _bsf_attempt(td, rid(4), _bsf_remote(rid(4), "PUBBENCH-SHA bzImage " + "0" * 64,
                                                 "PUBBENCH: SETUP-FAIL bzImage sha256 differs (want %s)" % ("f" * 64)))
    ident = _bsf_attempt(td, rid(5), _bsf_remote(rid(5), "PUBBENCH-STOP-IDENTITY start disk=/x/disk.img extents differ from the pin"))
    started = _bsf_attempt(td, rid(6), _bsf_remote(rid(6), "PUBBENCH-JOB group 80", "PUBBENCH-JOB ended after 900 s (box-time only)"),
                           _bp_log())
    nbusy = _bsf_attempt(td, rid(7), _bsf_remote(rid(7), "PUBBENCH-JOB group 81", "PUBBENCH-JOB ended after 61 s (box-time only)"),
                         BSF_HOLD + "PUBBENCH-NODE-BUSY node=2 window_s=60 busy_cpus=19:37,21:12\n"
                         "run.sh: SETUP-FAIL  pubbench  (PUBBENCH: node check before QEMU rc=1)\n", set_node_check=True)
    plain_run = _bsf_attempt(td, rid(8), _bsf_remote(rid(8), "runsh: hostlimits: SETUP-FAIL bench-hold: ssd home busy for 3600 s"))
    st_of = lambda x: x[0][0]
    # a refused run is NOTRUN (in the S4 streak), not DISCARDED-INVALID; a pin mismatch halts as STOP-IDENTITY
    bad = []
    for name, x in (("hold busy", hold_busy), ("dd failed", dd_fail), ("hold but no QEMU start", no_qemu)):
        if st_of(x) != "NOTRUN":
            bad.append("%s: %s %s" % (name, st_of(x), x[0][2]))
    if "bench-hold: guest slot 3 busy" not in "".join(hold_busy[0][2]) or "no guest log" not in "".join(hold_busy[0][2]):
        bad.append("hold busy: reason %s" % hold_busy[0][2])
    if "no QEMU start sample" not in "".join(no_qemu[0][2]):
        bad.append("no QEMU start: reason %s" % no_qemu[0][2])
    if st_of(pin) != "STOP-IDENTITY" or "sha256 differs" not in pin[0][2][0] or st_of(ident) != "STOP-IDENTITY":
        bad.append("pin %s / identity %s" % (pin[0][:3], ident[0][:3]))
    if st_of(started) in ("NOTRUN", "SETUP-FAIL", "STOP-IDENTITY") or not (st_of(started).startswith("DISCARDED") or st_of(started) in ("MEASURED", "RESULT")):
        bad.append("a started run (hold record and QEMU start) gave %s %s" % (started[0][0], started[0][2]))
    hk = _LsetFake({1: hold_busy[0], 2: dd_fail[0]})
    rc, out = full("f1a", hk)
    st = LsetState(open(lset_path("f1a", td)).read())
    kinds = [r["kv"]["kind"] for r in recs("f1a", "NOTRUN")]
    if not (rc == 0 and len(st.runs) == 20 and st.invalid_count() == 0 and hk.sleeps == [240, 240] and kinds == ["NOTRUN"] * 2
            and [c[1:3] for c in hk.calls[:3]] == [plain[0]] * 3):
        bad.append("two refusals then ok: rc=%s runs=%d invalid=%d sleeps=%s kinds=%s" % (rc, len(st.runs), st.invalid_count(), hk.sleeps, kinds))
    hk = _LsetFake({1: hold_busy[0], 2: "SETUP-FAIL", 3: no_qemu[0]})
    rc3, out3 = full("f1b", hk)
    if not (rc3 == 5 and len(hk.calls) == 3 and "PUBBENCH-SET-STOP reason=gate" in out3 and not recs("f1b", "END")):
        bad.append("three in a row: rc=%s calls=%d %s" % (rc3, len(hk.calls), out3[-200:]))
    hk = _LsetFake({1: pin[0]})
    rch, outh = full("f1c", hk)
    if not (rch == 4 and len(hk.calls) == 1 and "PUBBENCH-SET-HALT reason=STOP-IDENTITY" in outh and not recs("f1c", "END")):
        bad.append("pin mismatch: rc=%s %s" % (rch, outh[-200:]))
    if plain_run[0][0] != "NOTRUN" or "PUBBENCH-RESULT-RUN %s NOTRUN:" % rid(8) not in plain_run[1]:
        bad.append("plain run: %s" % (plain_run[0][:3],))
    row("F1", not bad, "; ".join(bad) or "run_attempt: hold busy / dd failed / hold record without QEMU start -> NOTRUN (%s), pin mismatch -> "
        "STOP-IDENTITY, a started run -> %s; set: 2 refusals then ok: rc=%s, 20 runs, 0 invalid, waits [240, 240]; refusal, SETUP-FAIL, "
        "refusal: rc=%s after 3 tries, reason=gate; pin mismatch: rc=%s HALT" % (hold_busy[0][2][0][:90], started[0][0], rc, rc3, rch))
    # run 1's .live stays held after its END: the next START waits (30 s checks), then HALT after 15 min; held 300 s: it goes on
    bad = []
    hk = _LsetFake(hold={1: None})
    rc, out = full("f2a", hk)
    r1 = call(hk, 0)[3]
    halts = recs("f2a", "HALT")
    if not (rc == 4 and len(hk.calls) == 1 and hk.sleeps == [30] * 30 and halts and halts[-1]["kv"].get("reason") == "previous-run-alive"
            and halts[-1]["kv"].get("runid") == r1 and len(recs("f2a", "START")) == 1
            and "PUBBENCH-SET-HALT reason=previous-run-alive runid=%s" % r1 in out):
        bad.append("held for ever: rc=%s calls=%d sleeps=%d x %s halts=%s" % (rc, len(hk.calls), len(hk.sleeps), sorted(set(hk.sleeps)),
                                                                             [h["kv"] for h in halts]))
    waited = hk.live_checks[-1][1] - hk.live_checks[0][1] if hk.live_checks else None
    hk2 = _LsetFake()
    rc2, out2 = _lset_drive(td, "f2a", hk2, resume=True)
    hk3 = _LsetFake(hold={1: 300})
    rc3, out3 = full("f2b", hk3)
    st3 = LsetState(open(lset_path("f2b", td)).read())
    if not (rc2 == 0 and call(hk2, 0)[0] == 2 and len(hk2.calls) == 19 and "PUBBENCH-SET-VOID" not in out2):
        bad.append("resume after the halt: rc=%s first n=%s" % (rc2, call(hk2, 0)[0] if hk2.calls else None))
    if not (rc3 == 0 and hk3.sleeps == [30] * 10 and len(st3.runs) == 20 and st3.invalid_count() == 0):
        bad.append("held 300 s: rc=%s sleeps=%s runs=%d" % (rc3, hk3.sleeps, len(st3.runs)))
    row("F2", not bad, "; ".join(bad) or "held .live after END: the next START waited %s s (%d checks, 30 s apart), then rc=%s HALT "
        "reason=previous-run-alive, no second START; resume after it rc=%s from slot 2; held 300 s: 10 waits, rc=%s, 20 runs" % (
            waited, len(hk.live_checks), rc, rc2, rc3))
    # the node turns busy while the run waits at the box gate and the hold: run.sh's check just before QEMU, then the set pauses
    bad = []
    if nbusy[0][0] != "SETUP-FAIL" or nbusy[0][2] != ["node busy node=2 window_s=60 busy_cpus=19:37,21:12"] or nbusy[2] != "1":
        bad.append("run_attempt: %s, PUBBENCH_SET_NODECHECK=%s" % (nbusy[0][:3], nbusy[2]))
    if hold_busy[2] != "unset":
        bad.append("a run without set_node_check passed PUBBENCH_SET_NODECHECK=%s" % hold_busy[2])
    hk = _LsetFake({3: nbusy[0]})
    rc, out = full("f3", hk)
    nr = recs("f3", "NOTRUN")
    pz = recs("f3", "PAUSE")
    r3 = call(hk, 2)[3]
    if not (rc == 6 and len(hk.calls) == 3 and [x["kv"]["kind"] for x in nr] == ["NODE-BUSY"] and pz and pz[-1]["kv"]["busy_cpus"] == "19:37,21:12"
            and "PUBBENCH-SET-PAUSE reason=node busy_cpus=19:37,21:12 just before QEMU of run n=3" in out
            and r3 not in [x["kv"]["runid"] for x in recs("f3", "END")]):
        bad.append("set: rc=%s calls=%d notrun=%s pause=%s" % (rc, len(hk.calls), [x["kv"] for x in nr], [x["kv"] for x in pz]))
    hk2 = _LsetFake()
    rc2, out2 = _lset_drive(td, "f3", hk2, resume=True)
    st = LsetState(open(lset_path("f3", td)).read())
    if not (rc2 == 0 and call(hk2, 0)[0] == 3 and call(hk2, 0)[1:3] == call(hk, 2)[1:3] and len(st.runs) == 20 and st.gate_streak == 0
            and [(x["block"], x["arm"]) for x in st.runs] == plain):
        bad.append("resume: rc=%s first %s runs=%d" % (rc2, call(hk2, 0) if hk2.calls else None, len(st.runs)))
    rs = open(os.path.join(HARNESS, "run.sh")).read()
    ix = [rs.find(x) for x in ('hl_take_timed "$HOLD_TIMED"', "\ncheck_resources\n", 'echo "PUBBENCH-HOLD start', 'pubbench.py" nodecheck',
                               "node check before QEMU rc=$BENCH_NC_RC)\" | tee -a \"$LOG\"; exit 2", '\nqemu_boot "$APPEND_EXTRA"')]
    guard = rs.rfind('if [ "${PUBBENCH_SET_NODECHECK:-0}" = 1 ]; then', 0, ix[3])
    rr = open(os.path.join(HERE, "remote-run.sh")).read()
    if -1 in ix or ix != sorted(ix) or guard < ix[2] or "PUBBENCH_SET_NODECHECK=${PUBBENCH_SET_NODECHECK:-0}" not in rr:
        bad.append("run.sh order (hold, gate, HOLD record, nodecheck, exit 2, qemu_boot) %s guard %d" % (ix, guard))
    global lset_node_window
    real_win = lset_node_window
    try:
        out_nc = []
        for ans in ([(19, 37.4), (21, 12.0)], []):
            lset_node_window = lambda node, w, a=ans: a
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                out_nc.append((cmd_nodecheck(argparse.Namespace(node=2, window_s=60)), buf.getvalue().strip()))
    finally:
        lset_node_window = real_win
    if out_nc != [(1, "PUBBENCH-NODE-BUSY node=2 window_s=60 busy_cpus=19:37,21:12"), (0, "PUBBENCH-NODE-QUIET node=2 window_s=60")]:
        bad.append("nodecheck: %s" % out_nc)
    row("F3", not bad, "; ".join(bad) or "run.sh's check after the hold and the gate, before qemu_boot (set mode only): run_attempt -> %s %s; "
        "set rc=%s after 3 tries (NOTRUN NODE-BUSY, PAUSE), no END for it; resume rc=%s ran slot 3 (block %d arm %d), 20 runs" % (
            nbusy[0][0], nbusy[0][2][0], rc, rc2, call(hk2, 0)[1], call(hk2, 0)[2]))
    # V6:gap.  Pair 3 has a 12 % foreign burst; with the samples of pairs 2 and 4 missing it lies in one 90 s pair (4 %)
    bad = []
    burst = _bp_log(node_tot=1000, foreign=[0, 0, 0, 120, 0, 0, 0, 0, 0, 0])
    drop = lambda text, ks: "".join(l + "\n" for l in text.splitlines() if not any(l.startswith("PUBBENCH-HOSTV t_ns=%d " % (k * 30 * 10**9)) for k in ks))
    v30, v90 = validity(burst), validity(drop(burst, (4, 5)))
    v_base, v45 = validity(_bp_log(node_tot=1000)), validity(_bp_log(node_tot=1000).replace("t_ns=120000000000 ", "t_ns=135000000000 "))
    v45p = validity(_bp_log(node_tot=1000).replace("t_ns=120000000000 ", "t_ns=135000000001 "))
    v60 = validity(drop(_bp_log(node_tot=1000), (4,)))
    if v30["rules"] != ["V6"]:
        bad.append("30 s pairs, 12%% burst: %s" % v30["line"])
    if v90["valid"] or v90["rules"] != ["V6:gap"] or " V6=1.200/4.000 " not in v90["line"]:
        bad.append("90 s pair: %s" % v90["line"])
    if not v_base["valid"] or not v45["valid"] or v45p["rules"] != ["V6:gap"] or v60["rules"] != ["V6:gap"]:
        bad.append("30 s %s; 45 s %s; 45 s + 1 ns %s; 60 s %s" % (v_base["line"], v45["line"], v45p["line"], v60["line"]))
    row("F4", not bad, "; ".join(bad) or "12%% burst in 30 s pairs: %s; the same in one 90 s pair: %s; 45 s valid, 45 s + 1 ns and 60 s "
        "invalid:V6:gap; 30 s pairs valid as before" % (v30["line"].split(" V6=")[1], v90["line"].split(" V6=")[1]))
    # the driver killed in the 240 s wait after 2 SETUP-FAILs; the resume's first try SETUP-FAIL: the third in a row, stop reason=gate
    bad = []
    hk = _LsetFake({1: "SETUP-FAIL", 2: "SETUP-FAIL"}, die_sleep=2)
    rc, out = full("f5", hk)
    hk2 = _LsetFake({1: "SETUP-FAIL"})
    rc2, out2 = _lset_drive(td, "f5", hk2, resume=True)
    if not (rc == "STOP:driver killed in its wait" and len(hk.calls) == 2 and rc2 == 5 and len(hk2.calls) == 1
            and "PUBBENCH-SET-STOP reason=gate" in out2 and "streak 3 of 3" in out2):
        bad.append("rc=%s calls=%d; resume rc=%s calls=%d %s" % (rc, len(hk.calls), rc2, len(hk2.calls), out2[-200:]))
    hk3 = _LsetFake({1: "SETUP-FAIL"})          # after a STOP reason=gate the resume starts a new streak
    rc3, out3 = _lset_drive(td, "f5", hk3, resume=True)
    st3 = LsetState(open(lset_path("f5", td)).read())
    if not (rc3 == 0 and hk3.sleeps == [240] and len(st3.runs) == 20):
        bad.append("resume after the gate stop: rc=%s sleeps=%s runs=%d" % (rc3, hk3.sleeps, len(st3.runs)))
    row("F5", not bad, "; ".join(bad) or "killed in the wait after 2 SETUP-FAILs (%s); resume: 1 SETUP-FAIL -> rc=%s reason=gate (streak 3 of 3); "
        "a resume after that gate stop starts a new streak: 1 SETUP-FAIL, wait 240 s, rc=%s, 20 runs" % (rc, rc2, rc3))
    # the driver dies after run 7 appended its row to the runs CSV: the set CSV (from END records) has no row for it
    bad = []
    rcsv = os.path.join(td, "f6-runs.csv")
    hk = _LsetFake(die_at=7, csv=rcsv)
    rc, out = full("f6", hk)
    voided = call(hk, -1)[3]
    hk2 = _LsetFake(csv=rcsv)
    rc2, out2 = _lset_drive(td, "f6", hk2, resume=True)
    scsv = lset_path("f6", td, "csv")
    with open(scsv, newline="") as f:
        srows = [r for r in csv.DictReader(f)]
    with open(rcsv, newline="") as f:
        rrows = [r for r in csv.DictReader(f)]
    st = LsetState(open(lset_path("f6", td)).read())
    ends = [r["kv"]["runid"] for r in recs("f6", "END")]
    if not (rc == "STOP:driver killed after the run started" and rc2 == 0 and voided in [r["run_id"] for r in rrows]
            and voided not in [r["run_id"] for r in srows] and [r["run_id"] for r in srows] == ends and len(srows) == 20
            and st.voided == [voided] and all(r == x["row"] for r, x in zip(srows, st.runs))
            and "csv=%s rows=20 " % scsv in out2 and os.path.basename(scsv) == "pubbench-bench-set-f6.csv"):
        bad.append("rc=%s/%s set csv %d rows (voided in it: %s), runs csv %d rows (voided in it: %s); %s" % (
            rc, rc2, len(srows), voided in [r["run_id"] for r in srows], len(rrows), voided in [r["run_id"] for r in rrows], out2[-250:]))
    row("F6", not bad, "; ".join(bad) or "voided %s after its CSV append: the runs CSV has %d rows (it among them), %s has %d, the END "
        "records' rows in order, not it; the DONE line reads the set CSV (rows=20)" % (voided, len(rrows), os.path.basename(scsv), len(srows)))
    _selftest_setfix_f7(row)


def _bsf_stat(per):
    """A /proc/stat text: cpu16..31 (node 2 here), 6000 ticks each (60 s at 100 Hz); per = {cpu: {field: ticks}}, the rest idle."""
    fields = ["user", "nice", "system", "idle", "iowait", "irq", "softirq", "steal", "guest", "guest_nice"]
    out = ["cpu  0 0 0 0 0 0 0 0 0 0"]
    for c in range(16, 32):
        v = dict(per.get(c, {}))
        v["idle"] = 6000 - sum(t for k, t in v.items() if k not in ("guest", "guest_nice"))
        out.append("cpu%d %s" % (c, " ".join(str(v.get(k, 0)) for k in fields)))
    return "\n".join(out) + "\n"


def _selftest_setfix_f7(row):
    """free iff node < 5 % busy (interrupts included) and every CPU < 5 % process time."""
    global lset_cpustat, lset_node_cpus
    zero = "".join("cpu%d 0 0 0 0 0 0 0 0 0 0\n" % c for c in range(16, 32))   # the window's first reading
    cases = [  # (what, per-CPU ticks over 60 s, want)
        ("CPU 16 at 7 % softirq + 0.9 % process, the rest idle", {16: {"softirq": 420, "user": 54}}, []),
        ("CPU 16 at 6 % user", {16: {"user": 360}}, [(16, 6.0)]),
        ("CPU 16 at 7 % irq + 8 % iowait", {16: {"irq": 420, "iowait": 480}}, []),
        ("CPU 17 at 5 % system", {17: {"system": 300}}, [(17, 5.0)]),
        ("CPU 18 at 3 % nice + 3 % steal", {18: {"nice": 180, "steal": 180}}, [(18, 6.0)]),
        ("CPU 19 at 3 % user that holds 3 % guest (process = user + guest, the operator's sum)", {19: {"user": 180, "guest": 180}},
         [(19, 6.0)]),
        ("every CPU at 4.5 % user + 1 % softirq (node 5.5 %)", {c: {"user": 270, "softirq": 60} for c in range(16, 32)},
         [("node", 5.5)]),
        ("every CPU at 4.5 % softirq (node 4.5 %)", {c: {"softirq": 270} for c in range(16, 32)}, []),
    ]
    bad = []
    for what, per, want in cases:
        got = [(c, round(p, 3)) for c, p in lset_node_busy(lset_cpustat(zero), lset_cpustat(_bsf_stat(per)), list(range(16, 32)))]
        if got != want:
            bad.append("%s: %s, want %s" % (what, got, want))
    # The wiring: lset_node_window (S5 and run.sh's nodecheck) reads the same rule
    real = (lset_cpustat, lset_node_cpus, time.sleep)
    seq = []
    try:
        for per, want in (({16: {"softirq": 420, "user": 54}}, []), ({16: {"user": 360}}, [(16, 6.0)])):
            texts = [zero, _bsf_stat(per)]
            lset_cpustat = lambda text=None, t=texts, rc=real[0]: rc(t.pop(0))
            lset_node_cpus = lambda node: list(range(16, 32))
            time.sleep = lambda s: seq.append(s)
            got = [(c, round(p, 3)) for c, p in lset_node_window(2, 60)]
            if got != want:
                bad.append("lset_node_window %s, want %s" % (got, want))
    finally:
        lset_cpustat, lset_node_cpus, time.sleep = real
    if seq != [60, 60]:
        bad.append("window sleeps %s" % seq)
    if lset_busy_text([("node", 5.5), (16, 6.0)]) != "node:6,16:6":
        bad.append("busy text %r" % lset_busy_text([("node", 5.5), (16, 6.0)]))
    row("F7", not bad, "; ".join(bad) or "amendment 4a: 7% softirq + 0.9% process on one CPU is free; 6% user, 5% system, 3+3% nice+steal, "
        "3% user holding 3% guest (6%) busy; irq/iowait free; node 5.5% with every CPU 4.5% process busy (node:6), 4.5% softirq "
        "everywhere free; lset_node_window wired")


def selftest_stalldisk(row, setup_fail):
    """BP-STALLDISK: the stall window's busy, await and ios from a known diskstats series."""
    want = ["PUBBENCH-STALLDISK t=60.0 busy=12.0 await_ms=6.00 ios=360 window_s=60.0"]
    cases = [("stall_s=60, stamp at 130 s: window 70..130 s", _sd_log(60), want),
             ("no config line: stall_s defaults to 60", _sd_log(), want),
             ("stall_s=30: window 100..160 s", _sd_log(30),
              ["PUBBENCH-STALLDISK t=90.0 busy=56.0 await_ms=68.12 ios=192 window_s=60.0"]),
             ("a STOP line split by kernel text, a DSK5 line between: still one stall, deinterleave keeps it",
              _sd_log(60, split=True), want),
             ("a guest stall without a host stamp", _sd_log(60, stamp_s=130).replace("PUBBENCH-HOSTSTALL", "PUBBENCH-XHOSTSTALL"),
              ["PUBBENCH-STALLDISK unmapped: 1 stall line(s) from the guest, 0 PUBBENCH-HOSTSTALL stamp(s)"]),
             ("no stall", _sd_log(60, stop=False), [])]
    bad = []
    for name, text, w in cases:
        got = stalldisk(text)
        if got != w:
            bad.append("%s: %s, want %s" % (name, got, w))
    g = parse_guest(_sd_log(60, split=True))
    if not g["stop"] or g["stop"]["reason"] != "stall":
        bad.append("split STOP line: parse_guest stop %r" % g["stop"])
    row("BP-STALLDISK", not bad, "; ".join(bad) or "%s; stall_s from the config line; split STOP line kept; no stamp: unmapped; "
        "no stall: no line" % want[0])


SELFTEST_ROWS = {"GUESTCHECK-TIME": selftest_guestcheck,     # the rows `selftest-data --row NAME` runs alone
                 "PRODHOOKS": selftest_prodhooks, "LEST": selftest_lest, "PIN-CONTENT": selftest_pin_content,
                 "SPILLWERR": selftest_spillwerr, "LOCALPORT": selftest_localport,
                 "BP-STALLDISK": selftest_stalldisk, "BENCHSET": selftest_benchset}


def cmd_selftest_data(args):
    ok = True

    def check(name, cond, detail=""):
        nonlocal ok
        print("SELFTEST %-58s %s %s" % (name, "PASS" if cond else "FAIL", detail))
        ok = ok and cond

    def row(name, cond, detail=""):
        nonlocal ok
        print("SELFTEST-ROW %s: %s %s" % (name, "PASS" if cond else "FAIL", ("(" + detail + ")") if detail else ""))
        ok = ok and bool(cond)

    def setup_fail(name, why):
        nonlocal ok
        print("SELFTEST-ROW %s: SETUP-FAIL (%s)" % (name, why))
        ok = False

    if args.row:        # one row alone (the mutant runs)
        SELFTEST_ROWS[args.row](row, setup_fail)
        print("PUBBENCH-SELFTEST-DATA-ROW %s: %s" % (args.row, "PASS" if ok else "FAIL"))
        return 0 if ok else 1
    # (a) the plan
    p1, p2 = make_plan(20261223), make_plan(20261223)
    check("plan identical on two calls (seed 20261223)", json.dumps(p1) == json.dumps(p2))
    check("plan differs for another seed", json.dumps(make_plan(20261224)["order"]) != json.dumps(p1["order"]))
    per = {}
    for e in p1["order"]:
        per.setdefault(e["case"], []).append(e["block"])
    check("5 blocks per case", all(sorted(per[c]) == list(range(5)) for c in CASES) and len(per) == 3, str({c: len(v) for c, v in per.items()}))
    check("each arm once per block", all(sorted(e["arms"]) == ARMS for e in p1["order"]))
    check("15 case-blocks in a seeded order (not the canonical order)",
          [(e["case"], e["block"]) for e in p1["order"]] != [(c, b) for c in CASES for b in range(5)] and len(p1["order"]) == 15)
    check("arm orders are not all the same", len({tuple(e["arms"]) for e in p1["order"]}) > 1)
    check("5 stock-control slots: arm 1, main, listed apart, full-set-only",
          len(p1["stock"]) == 5 and all(s["arm"] == 1 and s["case"] == "main" and s["full-set-only"] for s in p1["stock"])
          and not any("stock" in e for e in p1["order"]))
    check("s_b of main block 0 equals the C generator's 846323133671560150", p1["stock"][0]["s_b"] == 846323133671560150,
          str(p1["stock"][0]["s_b"]))
    check("s_b of main block 1 equals the C generator's 12030114813318856314", p1["stock"][1]["s_b"] == 12030114813318856314)
    print(plan_text(p1))
    # (b) the discard rules
    # D1': the host CPU outside QEMU, from PUBBENCH-HOSTCPU lines (10 s apart, 100 ticks/s)
    def hc(per_interval, qemu=None, nice_extra=None, n=None):
        """PUBBENCH-HOSTCPU text: interval i has `per_interval[i]` busy cores of others (user ticks) and qemu cores of QEMU's own."""
        lines, t, user, nic, qt = [], 0, 0, 0, 0
        q0 = qemu if qemu is not None else [0.0] * len(per_interval)
        lines.append("PUBBENCH-HOSTCPU t_ns=0 cpu=0,0,0,0,0,0,0,0 qemu=0 hz=100")
        for i, o in enumerate(per_interval):
            t += 10_000_000_000
            user += int(round(o * 1000))
            qticks = int(round(q0[i] * 1000))
            if nice_extra is None:
                nic += qticks              # QEMU runs at nice 19: its time is in the nice column
            qt += qticks
            lines.append("PUBBENCH-HOSTCPU t_ns=%d cpu=%d,%d,0,0,0,0,0,0 qemu=%d hz=100" % (t, user, nic, qt))
        return "\n".join(lines) + "\n"
    def d1(ivs_text):
        v, d6, _ = d1_rule(hostcpu_intervals(ivs_text))
        f, _, fi = _fires("D1", _samples(loads=[25.0] * 10), infra=([D1_TAG + v] if v else []) + ([d6] if d6 else []))
        return f, fi
    f, fi = d1(hc([0.3] * 12, qemu=[15.0] * 12))
    check("d1-own-io: QEMU alone at 15 cores (load1 25) is not D1 (old rule fired)", "D1" not in f and "D6" not in f, str(fi))
    f, fi = d1(hc([10.5] * 12))
    check("d1-median: median others 10.5 fires", "D1" in f, str(fi))
    f, fi = d1(hc([10.0] * 12))
    check("d1-median: median others 10.0 does not", "D1" not in f, str(f))
    f, fi = d1(hc([9.0] * 12 + [15.0] * 6 + [9.0] * 12))
    check("d1-window: 30 intervals at 9, six consecutive at 15 fire", "D1" in f, str(fi))
    f, fi = d1(hc([9.0] * 12 + [14.0] * 6 + [9.0] * 12))
    check("d1-window: six consecutive at 14.0 do not", "D1" not in f, str(fi))
    ivs = hostcpu_intervals(hc([0.3], qemu=[1.8]))
    check("d1-nice: QEMU 1800 nice ticks are subtracted: others 0.3 (user 300 ticks, qemu 1800 ticks)", len(ivs) == 1 and abs(ivs[0]["others"] - 0.3) < 1e-9
          and ivs[0]["qemu_ticks"] == 1800, str(ivs))
    f, fi = d1("")
    check("d1-missing: no HOSTCPU line is D6 'D1 source missing'", "D6" in f and "D1" not in f and "D1 source missing" in str(fi), str(fi))
    f, fi = d1("PUBBENCH-HOSTCPU t_ns=0 cpu=0,0,0,0,0,0,0,0 qemu=none hz=100\nPUBBENCH-HOSTCPU t_ns=10000000000 cpu=9,0,0,0,0,0,0,0 qemu=none hz=100\n")
    check("d1-missing: no QEMU pid in any line is D6 'D1 source missing'", "D6" in f and "D1 source missing" in str(fi), str(fi))
    f, _, fi = _fires("D2", _samples(mem=[14 * 1048576] * 4 + [int(5.9 * 1048576)] + [14 * 1048576] * 5))
    check("D2: MemAvailable 5.9 GB in one sample", "D2" in f, str(fi))
    f, _, fi = _fires("D2", _samples(mem=[6 * 1048576] * 10))
    check("D2: MemAvailable exactly 6 GB gives none", "D2" not in f, str(f))
    f, _, fi = _fires("D3", _samples(pswp=[1000] * 9 + [1000 + 16385]))
    check("D3: pswpout +16385 pages", "D3" in f, str(fi))
    f, _, fi = _fires("D3", _samples(pswp=[1000] * 9 + [1000 + 16384]))
    check("D3: pswpout +16384 pages gives none", "D3" not in f, str(f))
    # D4 (clock rule A2, amendment 2): K0 = max residual of the remote bench host monotonic clock on controller realtime's least-squares line <= 1.5 s;
    # K1 = that line's slope over >= 900 s; K3' = per-pair excess over 0.25 s + the mean RTT, printed and never judged
    def kclock(n=61, rtt=0.1, k1=1.0, short=False, noise=0.0, seed=7, u7mono=1.0, rtf=None):
        """n samples 30 s of true time apart (45 s with short).  the remote bench host monotonic advances by k1 x the true spacing (+- noise
        seconds, seeded); controller's monotonic clock advances by u7mono x the true spacing; controller's realtime is true time unless
        rtf(i, T) gives its reading (seconds from the first sample) at sample i, true time T; round trip rtt s on both controller
        clocks."""
        rnd = random.Random(seed)
        gap = 45 if short else 30
        out = []
        h = int(rtt * 1e9 / 2)
        for i in range(n):
            tt = i * gap
            u = tt if rtf is None else rtf(i, tt)
            rt, mo = 1_800_000_000_000_000_000 + int(u * 1e9), 7_000_000_000_000 + int(tt * u7mono * 1e9)
            out.append({"t_u0": rt - h, "t_u1": rt + h, "m_u0": mo - h, "m_u1": mo + h,
                        "mono": 5_000_000_000_000 + int(tt * k1 * 1e9 + rnd.uniform(-noise, noise) * 1e9),
                        "real": rt, "load1": 1.0, "memavail_kb": 14 * 1048576, "swapfree_kb": 1, "pswpin": 0, "pswpout": 1000})
        return out
    sm = kclock()
    for x in sm[30:]:
        x["real"] += 1_200_000_000     # the remote bench host's own realtime stepped 1.2 s: information only, never read
    f, _, fi = _fires("D4", sm)
    check("k3-real-step: a BENCHHOST realtime step of 1.2 s is no D4", "D4" not in f, str(fi))
    for nm, step, rtt in (("k3-mono-0.5", 0.5, 0.1), ("k3-mono-0.3", 0.3, 0.1), ("k3-mono-0.3-rtt0", 0.3, 0.0)):
        sm = kclock(rtt=rtt)
        for x in sm[30:]:
            x["mono"] += int(step * 1e9)
        f, _, fi = _fires("D4", sm)
        i_ = clock_info(sm)
        check("%s: a %.1f s step of the BENCHHOST monotonic, rtt %.1f s: no D4, K3' printed e = the step +- 0.02 (information)" % (nm, step, rtt),
              "D4" not in f and abs(i_["e"] - step) < 0.02 and i_["pair"] == 30, "e=%.4f bound=%.4f K0=%.4f %s" % (i_["e"], i_["bound"], i_["k0"], fi))
    # controller's monotonic clock runs 28.9 s per 30 s (about 3.8% slow), its realtime is true
    slow = 28.9 / 30
    sm = kclock(u7mono=slow)
    f, _, fi = _fires("D4", sm)
    i_ = clock_info(sm)
    check("k-u7mono-drift: ctl mono 28.9 s per 30 s, realtime true: b 1.0381 (information), K0 0.000, no D4",
          "D4" not in f and abs(i_["b"] - 1.0381) < 0.0002 and i_["k0"] < 0.001 and i_["e"] < 0.01,
          "b=%.5f K0=%.4f e=%.4f %s" % (i_["b"], i_["k0"], i_["e"], fi))
    # the real shape: controller mono at rate 1/1.0345, realtime = that rate plus a correction back to true time every 31 s of true time
    saw = lambda i, tt: tt / 1.0345 + 31 * (1 - 1 / 1.0345) * math.floor(tt / 31.0)
    sm = kclock(u7mono=1 / 1.0345, rtf=saw)
    f, _, fi = _fires("D4", sm)
    i_ = clock_info(sm)
    check("k-sawtooth: ctl mono 1/1.0345, realtime corrected every 31 s: b 1.0347 (information), K0 0.3-1.5, no D4; K3' e printed (1.0066)",
          "D4" not in f and abs(i_["b"] - 1.0347) < 0.0005 and 0.3 < i_["k0"] <= 1.5 and abs(i_["e"] - 1.0066) < 0.01,
          "b=%.5f K0=%.4f e=%.4f corrections=%d %s" % (i_["b"], i_["k0"], i_["e"], len(i_["corrections"]), fi))
    for nm, step, want, k0w, ew in (("k-9700-step-1.2", 1.2, False, 0.590, 1.17), ("k-9700-step-0.5", 0.5, False, 0.246, 0.49),
                                    ("k-9700-step-0.3", 0.3, False, 0.148, 0.29), ("k-9700-step-3.5", 3.5, True, 1.721, 3.4)):
        sm = kclock(u7mono=slow)
        for x in sm[30:]:
            x["mono"] += int(step * 1e9)
        f, _, fi = _fires("D4", sm)
        i_ = clock_info(sm)
        check("%s: k-u7mono-drift plus a %.1f s step of the BENCHHOST monotonic: %s (K0 %.3f; a step under about 3 s is not caught)" % (
                  nm, step, "D4 naming K0" if want else "none", k0w),
              ("D4" in f) == want and abs(i_["k0"] - k0w) < 0.005 and abs(i_["e"] - ew) < 0.1 and i_["pair"] == 30
              and (not want or "K0=" in str(fi)), "K0=%.4f e=%.4f bound=%.4f %s" % (i_["k0"], i_["e"], i_["bound"], fi))
    sm = kclock(u7mono=slow, rtf=lambda i, tt: tt + (1.05 if i >= 20 else 0.0))
    f, _, fi = _fires("D4", sm)
    i_ = clock_info(sm)
    check("k-u7-ntp-step: ctl realtime +1.05 s from sample 20 (mono 28.9/30): no D4, K0 0.572, one correction at pair 20 of 1.05 +- 0.05; K3' e printed 1.03",
          "D4" not in f and abs(i_["k0"] - 0.572) < 0.02 and len(i_["corrections"]) == 1 and i_["corrections"][0][1] == 20
          and abs(i_["corrections"][0][0] - 1.05) < 0.05 and abs(i_["e"] - 1.03) < 0.05,
          "K0=%.4f corrections=%s e=%.4f %s" % (i_["k0"], i_["corrections"], i_["e"], fi))
    for nm, step, want, k0want in (("k0-step5", 5.0, True, 2.459), ("k0-step2", 2.0, False, 0.984), ("k-u7-step-3.5", 3.5, True, 1.721)):
        sm = kclock(rtf=lambda i, tt, st=step: tt + (st if i >= 30 else 0.0))
        f, _, fi = _fires("D4", sm)
        i_ = clock_info(sm)
        check("%s: ctl realtime +%.1f s from sample 30, mono true: %s (K0 %.3f)" % (nm, step, "D4 naming K0" if want else "no D4", k0want),
              (("D4" in f) == want) and abs(i_["k0"] - k0want) < 0.02 and (not want or "K0=" in str(fi)),
              "K0=%.4f e=%.4f %s" % (i_["k0"], i_["e"], fi))
    fxs = json.load(open(os.path.join(HERE, "fixtures", "clock-a4-smoke.json")))
    f, _, fi = _fires("D4", fxs)
    i_ = clock_info(fxs)
    check("k-real-a4: the 13 samples of FIXES's arm-4 smoke: no D4, K0 0.734, K1 n/a, K3' e 1.0815 printed (information)",
          "D4" not in f and i_["kept"] == 13 and abs(i_["k0"] - 0.734) < 0.005 and i_["k1"] == "n/a" and abs(i_["e"] - 1.0815) < 0.005,
          "b=%.5f K0=%.4f e=%.4f bound=%.4f k1=%s corrections=%d %s" % (i_["b"], i_["k0"], i_["e"], i_["bound"], i_["k1"],
                                                                         len(i_["corrections"]), fi))
    cl_ = clock_line(clock_info(fxs))
    check("k-line: the clock line names clock_rule=A2, K0_s, u7_mono_rate and the corrections, K3' as (information), not 'step'",
          "clock_rule=A2 K0_s=0.7337 u7_mono_rate=1.03550 K1=n/a (span < 900 s)" in cl_ and "K3_bound_s=0.3328 (information)" in cl_
          and "ctl correction" in cl_ and "ctl step" not in cl_, cl_)
    dv_ok = dry_verdict(kclock(u7mono=slow), 0)
    dv_short = dry_verdict(fxs, 0)
    dv_bad = dry_verdict(kclock(u7mono=slow, rtf=lambda i, tt: tt + (5.0 if i >= 30 else 0.0)), 0)
    dv_old = dry_verdict([{k: v for k, v in x.items() if k not in ("m_u0", "m_u1")} for x in kclock()], 0)
    check("k-dry-verdict: a 61-sample 1800 s run names K0 K1 (not K3) and passes; 13 samples and old samples are setup failures; K0 5 s fails",
          dv_ok[0].startswith("PUBBENCH-CLOCKDRY verdict K0 PASS K1 PASS (") and "K3 PASS" not in dv_ok[0] and dv_ok[1].startswith("PUBBENCH-CLOCKDRY PASS")
          and "SETUP-FAIL" in dv_short[1] and "kept 13 < 50" in dv_short[1] and "SETUP-FAIL" in dv_old[1] and "without m_u0" in dv_old[1]
          and "K0 FAIL" in dv_bad[0] and dv_bad[1].startswith("PUBBENCH-CLOCKDRY FAIL K0="), str((dv_ok, dv_short[1], dv_old[1], dv_bad)))
    # cmd_clockdry applies the gate first: a gate that times out ends the dry run GATE-TIMEOUT before any clock probe starts
    class NoClockD:
        def __init__(self):
            raise AssertionError("ClockD started after a gate timeout")
    save_gate, save_cd = globals()["gate"], globals()["ClockD"]
    buf = io.StringIO()
    try:
        globals()["gate"], globals()["ClockD"] = (lambda m: None), NoClockD
        with contextlib.redirect_stdout(buf):
            rc_g = cmd_clockdry(argparse.Namespace(minutes=0.1))
        why = ""
    except AssertionError as ex:
        rc_g, why = -1, str(ex)
    finally:
        globals()["gate"], globals()["ClockD"] = save_gate, save_cd
    check("k-dry-gate: a gate over 60 min ends the dry run GATE-TIMEOUT (rc 3) before the clock probes start",
          rc_g == 3 and "GATE-TIMEOUT" in buf.getvalue(), "rc=%s %s %s" % (rc_g, why, buf.getvalue().strip()))
    pil = {}
    for pn, k0w in (("P1", 0.799), ("P2", 0.867), ("P3", 0.734), ("P4", 0.796), ("P3r", 0.956), ("P4r", 1.083)):
        pil[pn] = json.load(open(os.path.join(HERE, "fixtures", "clock-pilot-%s.json" % pn)))
        i_ = clock_info(pil[pn])
        bad_ = clock_verdict(i_["k1"], 1.0, i_["k0"])      # the fixtures hold the clock keys only: K2 stands at 1.0, no other rule is judged
        check("k-pilot-%s: the pilot run's real clock samples (%d kept): no D4, K0 %.3f +- 0.005 (80388ae6: D4)" % (pn, i_["kept"], k0w),
              not bad_ and abs(i_["k0"] - k0w) < 0.005 and i_["k1"] != "n/a" and 0.99 <= i_["k1"] <= 1.01,
              "K0=%.4f K1=%.5f K3'=%.4f/%.4f %s" % (i_["k0"], i_["k1"], i_["e"], i_["bound"], bad_))
    cl_p2 = clock_line(clock_info(pil["P2"]))
    check("k3-info: P2's clock line has K3_max_e_s=1.66 and (information); D4 never names K3 for any pilot run",
          "K3_max_e_s=1.66" in cl_p2 and "(information)" in cl_p2
          and not any("K3" in b for pn in pil for b in clock_verdict(clock_info(pil[pn])["k1"], 1.5, 9.9)) and not clock_verdict(1.0, 1.0, 0.1), cl_p2)
    sm = kclock(n=3, rtt=0.5, k1=1.012, short=True)
    f, _, fi = _fires("D4", sm)
    i_ = clock_info(sm)
    check("k1-short: 3 samples over 90 s, ratio 1.012: K1 n/a, no D4", "D4" not in f and i_["k1"] == "n/a" and i_["kept"] == 3,
          "k1=%s %s" % (i_["k1"], fi))
    sm = kclock(k1=1.011, noise=0.05)
    f, _, fi = _fires("D4", sm)
    check("k1-long: slope 1.011 with +-0.05 s noise over 1800 s is D4", "D4" in f and clock_info(sm)["k1"] > 1.01, str(fi))
    sm = kclock(k1=1.009, noise=0.05)
    f, _, fi = _fires("D4", sm)
    check("k1-long: slope 1.009 with the same noise gives none", "D4" not in f and 1.0085 < clock_info(sm)["k1"] < 1.0095, "%s %s" % (clock_info(sm)["k1"], fi))
    class FakeClockD:
        """ask_timed answers from a script of round trips (the real child and its ssh are not part of a host-only check)."""
        def __init__(self, rtts):
            self.rtts, self.n = list(rtts), 0
        def ask_timed(self, req):
            if req == "h":
                return "HOST=benchhost 1 2 3.0 100 100 0 0", 0, 0, 0, 0
            self.n += 1
            rtt = self.rtts.pop(0)
            return "CLK %d %d" % (1000 + self.n, 2000 + self.n), 5_000 * self.n, 5_000 * self.n + 7, 9_000_000 * self.n, 9_000_000 * self.n + int(rtt * 1e9)
    sm = slot_sample(FakeClockD([0.40, 0.09, 0.30, 0.20, 0.50]))
    check("k-minrtt: of five probes (0.40 0.09 0.30 0.20 0.50) the 0.09 s one is kept", sm is not None and sm["mono"] == 1002
          and abs(sample_rtt(sm) - 0.09) < 1e-9, str(sm))
    sm = _samples()
    sm[3]["m_u1"] += 900_000_000      # RTT 1.1 s: dropped before the K1/K3 math
    sm[3]["mono"] += 5_000_000_000    # and its 5 s jump would have failed K3 had it been kept
    f, _, fi = _fires("D4", sm)
    check("k-rtt-drop: a sample with RTT over 0.5 s is dropped, not judged", "D4" not in f and len(kept_samples(sm)) == 9, str(f))
    f, _, fi = _fires("D4", _samples(), k2=1.02)
    check("D4: K2 ratio 1.02", "D4" in f, str(fi))
    # D5 steal
    def gst(steal_pct):
        tot = 100000
        a = "PUBBENCH-SAMPLE n=1 t=1 phase=1 edge=p1.start cpu_user=0 cpu_nice=0 cpu_sys=0 cpu_idle=0 cpu_iowait=0 cpu_irq=0 cpu_softirq=0 cpu_steal=0"
        b = ("PUBBENCH-SAMPLE n=2 t=2 phase=5 edge=p5.end cpu_user=%d cpu_nice=0 cpu_sys=0 cpu_idle=0 cpu_iowait=0 cpu_irq=0 "
             "cpu_softirq=0 cpu_steal=%d" % (tot - tot * steal_pct // 100, tot * steal_pct // 100))
        return parse_guest(a + "\n" + b + "\n")
    f, _, fi = _fires("D5", _samples(), guest=gst(11))
    check("D5: steal 11% of guest CPU over phases 1-5", "D5" in f, str(fi))
    f, _, fi = _fires("D5", _samples(), guest=gst(9))
    check("D5: steal 9% gives none", "D5" not in f, str(f))
    f, _, fi = _fires("D6", _samples(), infra=["QEMU did not start"])
    check("D6: infrastructure reason", "D6" in f, str(fi))
    # (c) UNMEASURED
    check("slot discarded 4 times is UNMEASURED", slot_state(4) == "UNMEASURED", slot_state(4))
    check("slot discarded 3 times gets a 4th attempt", slot_state(3) == "attempt 4 of 4", slot_state(3))
    check("slot never discarded: attempt 1 of 4", slot_state(0) == "attempt 1 of 4")
    # (d) never-discard classes
    base_text = "PUBBENCH-SAMPLE n=0 t=1 phase=0 edge=B0\n"
    for name, txt, arm in (("DATA-FAIL", "PUBBENCH-DATA-FAIL app 3 page 77 version 1 class 2 byte 1234\n", 1),
                           ("oom line", "[ 10.1] Out of memory: Killed process 77 (pubgen)\n", 2),
                           ("stall stop", "PUBBENCH-STOP phase 3 reason stall held_before_bytes 123\n", 3),
                           ("oops", "[ 1.0] Oops: 0000 [#1] SMP\n", 4),
                           ("hung task", "[ 1.0] INFO: task kworker:1 blocked for more than 120 seconds.\n", 1),
                           ("arm-4 kernel SETUP-FAIL", "SETUP-FAIL: pubbench arm 4: no chunk attached at the fill's end\n", 4)):
        gg = parse_guest(base_text + txt)
        f, cl, fi = _fires("none", _samples(), guest=gg, arm=arm, text=base_text + txt, infra=["timeout: hit TIMEOUT before phase 5 with no cause"])
        check("never-discard: %s is a result, not D6" % name, "D6" not in f and len(cl) > 0, "classes=%s fired=%s" % (cl, f))
    gg = parse_guest(base_text)
    f, cl, fi = _fires("none", _samples(), guest=gg, text=base_text, infra=["timeout: hit TIMEOUT before phase 5 with no cause"])
    check("a timeout with no guest-side cause is D6", "D6" in f and not cl, str(fi))
    # a run that timed out in phase 5 is a result, a timeout before p4.end is still D6
    fx12 = os.path.join(HERE, "fixtures")

    def fxread(name):
        return open(os.path.join(fx12, name), errors="replace").read()
    p5g = open(os.path.join(fx12, "timeout-p5-guest.log")).read()
    p5r = open(os.path.join(fx12, "timeout-p5-remote.log")).read()

    def f12(gtext, rtext, arm=4):
        gg = parse_guest(gtext)
        f, cl, fi = _fires("none", _samples(), guest=gg, arm=arm, text=gtext, infra=log_infra(gtext, gg, rtext), rem=rtext)
        if "timeout-p5" in cl:
            gg["result"] = timeout_result(gg, "smoke", 0, 1)
        return f, cl, fi, run_status(fi, cl), gg

    f, cl, fi, st, gg = f12(p5g, p5r)
    r = row_of(gg, "fx", True)
    check("f12-p5: timeout in phase 5 is class timeout-p5, no D6, MEASURED", "timeout-p5" in cl and "D6" not in f and st == "MEASURED",
          "classes=%s fired=%s status=%s" % (cl, f, st))
    check("f12-p5: row (no STOP line) has M9_rankworst 1, M9 empty, M5a non-empty, stop=none/0 (the timeout is in the class, not in stop)",
          r["M9_rankworst"] == 1 and r["M9_s_per_GiB"] == "" and r["M5a_GiB"] != "" and r["stop"] == "none" and r["stop_phase"] == 0
          and r["arm"] == 4 and r["case"] == "smoke" and r["memtotal_kb"] == 456648,
          "M9_rankworst=%s M9=%r M5a=%r stop=%s/%s arm=%s memtotal=%s" % (r["M9_rankworst"], r["M9_s_per_GiB"], r["M5a_GiB"], r["stop"], r["stop_phase"], r["arm"], r["memtotal_kb"]))
    check("f12-p5: phase-5 and p1-5 columns empty, no missing= for a phase that did not end",
          all(r[k] == "" for k in ("M1_wr_GiB_p5", "M2_rd_GiB_p5", "M6_sys_s_p5", "M1_wr_GiB_p1_5_info", "M6_sys_s_p1_5_info", "M8_mem_some_s_p1_5_info", "M1_wr_GiB_p1_2", "M6_sys_s_p1_2", "M4_GiB"))
          and r["missing"] == "", "missing=%r" % r["missing"])
    # guard: the guest log cut before p4.end has no p4.end edge: D6
    cut = "\n".join(x for x in p5g.split("\n") if "p4.end" not in x and "p5.start" not in x) + "\n"
    f, cl, fi, st, gg = f12(cut, p5r)
    check("f12-p4: a timeout before p4.end with no cause is D6, no class", "D6" in f and "timeout-p5" not in cl and st == "DISCARDED"
          and any(NEVER_PRINTED in x[1] for x in fi), "classes=%s fired=%s" % (cl, fi))
    # guard: RC 0 and no driver timeout: not a timeout at all
    f, cl, fi, st, gg = f12(p5g, p5r.replace("PUBBENCH-QEMU-RC 124", "PUBBENCH-QEMU-RC 0"))
    check("f12-rc0: a guest log that stops after p4.end with QEMU-RC 0 is D6, not timeout-p5", "D6" in f and "timeout-p5" not in cl,
          "classes=%s fired=%s" % (cl, fi))
    # the driver's own timeout reason stands for RC 124
    gg = parse_guest(p5g)
    f2, cl2, _ = _fires("none", _samples(), guest=gg, arm=4, text=p5g, infra=[NEVER_PRINTED, "timeout: the run exceeded 7200 s (+600 s of slack) on the driver side"])
    check("f12-driver: the driver's own timeout: reason also makes timeout-p5", "timeout-p5" in cl2 and "D6" not in f2, "classes=%s fired=%s" % (cl2, f2))
    # D5 still judges it (timeout-p5 is not never-discard); the last sample ends the steal span
    first = next(s for s in parse_guest(p5g)["samples"] if s.get("edge") == "p1.start")
    st11 = ("PUBBENCH-SAMPLE n=9 t=9 phase=5 edge=- cpu_user=%d cpu_nice=0 cpu_sys=0 cpu_idle=0 cpu_iowait=0 cpu_irq=0 cpu_softirq=0 cpu_steal=%d\n"
            % (first["cpu_user"] + 89000, first["cpu_steal"] + 11000))
    f, cl, fi, st, gg = f12(p5g + st11, p5r)
    check("f12-d5: timeout-p5 with guest steal 11% is DISCARDED with D5", "timeout-p5" in cl and "D5" in f and st == "DISCARDED",
          "classes=%s fired=%s status=%s" % (cl, f, st))
    # (PA-2) a run cut in phase 5 keeps the guest's stop record: the real P1 (arm 4: oom in phase 3 with 19.75 GiB held, then 3 h of phase 5)
    p1g, p1r = fxread("pilot-p1-cut.log"), fxread("pilot-p1-remote.log")
    f, cl, fi, st, gg = f12(p1g, p1r)
    r = row_of(gg, "fx", False)
    check("p1-stop: P1 cut at the cap: stop=oom stop_phase=3, M3 10.3411, M4 19.7500 oom, class timeout-p5, M9 empty, M9_rankworst 1, rankworst_p1_2 0 (80388ae6: stop=timeout/5, M3 M4 empty)",
          "timeout-p5" in cl and r["stop"] == "oom" and r["stop_phase"] == 3 and r["M3_held_per_mem"] == "10.3411" and r["M4_GiB"] == "19.7500"
          and r["M4_stop_reason"] == "oom" and r["M9_s_per_GiB"] == "" and r["M9_rankworst"] == 1 and r["rankworst_p1_2"] == 0,
          "classes=%s stop=%s/%s M3=%r M4=%r M9rw=%s rw12=%s" % (cl, r["stop"], r["stop_phase"], r["M3_held_per_mem"], r["M4_GiB"], r["M9_rankworst"], r["rankworst_p1_2"]))
    check("p1-stop-nostopline: the same cut without its STOP line is stop=none/0, M3 and M4 empty, still M9_rankworst 1",
          (lambda rr: rr["stop"] == "none" and rr["stop_phase"] == 0 and rr["M3_held_per_mem"] == "" and rr["M4_GiB"] == "" and rr["M9_rankworst"] == 1)(
              row_of(f12("\n".join(x for x in p1g.split("\n") if not x.startswith("PUBBENCH-STOP")), p1r)[4], "fx", False)), "")
    nt = []
    for nm in ("pilot-p2-cut.log", "pilot-p3-cut.log", "pilot-p4-cut.log", "f2-real-oom.log", "stop-garbled.log"):
        nt.append((nm, row_of(parse_guest(fxread(nm)), "fx", False)["M9_rankworst"]))
    check("p1-nontimeout: every non-timeout fixture row has M9_rankworst 0", all(v == 0 for _, v in nt), str(nt))
    # PA-5: the partial phase 5 of a run cut at the cap (the VERIFY lines before the cut)
    rp = row_of(gg, "fx", False)      # gg: the P1 cut of p1-stop
    check("p5-partial-p1: P1 cut: M9_partial_s 7088.6, GiB 15.5000, s/GiB 457.33, M9 empty, M9_rankworst 1 (80388ae6: no such columns)",
          rp["M9_partial_s_info"] == "7088.6" and rp["M9_partial_GiB_info"] == "15.5000" and rp["M9_partial_s_per_GiB_info"] == "457.33"
          and rp["M9_s_per_GiB"] == "" and rp["M9_rankworst"] == 1,
          "s=%r GiB=%r s/GiB=%r M9=%r rw=%s" % (rp["M9_partial_s_info"], rp["M9_partial_GiB_info"], rp["M9_partial_s_per_GiB_info"], rp["M9_s_per_GiB"], rp["M9_rankworst"]))
    rq = row_of(parse_guest(fxread("pilot-p2-cut.log")), "fx", False)
    check("p5-partial-guard: P2 cut (phase 5 complete): the three partial columns are empty and M9 320.9170",
          rq["M9_partial_s_info"] == "" and rq["M9_partial_GiB_info"] == "" and rq["M9_partial_s_per_GiB_info"] == "" and rq["M9_s_per_GiB"] == "320.9170",
          "partial=%r/%r/%r M9=%r" % (rq["M9_partial_s_info"], rq["M9_partial_GiB_info"], rq["M9_partial_s_per_GiB_info"], rq["M9_s_per_GiB"]))
    ci = [ln for ln in cmp_lines([dict(rp, case="main", arm=4, smoke=0, block=0)]) if "m=M9_partial" in ln]
    check("p5-partial-label: compare prints the partial value with its label and without a verdict",
          len(ci) == 1 and 'label="partial, cut at the cap"' in ci[0] and "s_per_GiB=457.33" in ci[0] and "verdict" not in ci[0], str(ci))
    # rejudge: the P1 cut judged offline under amendment 2 is a PILOT row that compare never keeps
    def fxman(tag):
        smp = [dict(x, memavail_kb=20 * 1048576, pswpout=0, load1=0.0) for x in json.load(open(os.path.join(fx12, "clock-pilot-%s.json" % tag)))]
        man = {k: "x" for k in MANIFEST_REQUIRED}
        man.update({"run_id": "fx-rejudge-" + tag, "arm": 4, "case": "main", "block": 0, "s_b": 1, "smoke": False, "host_samples": smp,
                    "swap_bytes": 1, "discards": []})
        return man
    rj = rejudge_core(fxman("P1"), fxread("pilot-p1-cut.log"), fxread("pilot-p1-remote.log"),
                      ["PUBBENCH-CLK a 0 1000000000", "PUBBENCH-CLK b 1000000000 2000000000"])      # K2 1.0
    rr = rj["row"] or {}
    check("rejudge-p1: the P1 cut is judged offline: K0 0.7994 (A2), no D4, class timeout-p5, stop oom/3, M4 19.7500, partial 457.33; status PILOT-*, not in CMP_STATUS",
          rj["k0"] is not None and abs(rj["k0"] - 0.7994) < 0.005 and not any(x[0] == "D4" for x in rj["fired"]) and "timeout-p5" in rj["classes"]
          and rr.get("stop") == "oom" and rr.get("stop_phase") == 3 and rr.get("M4_GiB") == "19.7500" and rr.get("M9_partial_s_per_GiB_info") == "457.33"
          and rj["status"].startswith(PILOT_PREFIX) and rr.get("status") == rj["status"] and rj["status"] not in CMP_STATUS
          and rr.get("status") not in CMP_STATUS,
          "K0=%s fired=%s classes=%s status=%s row status=%s" % (rj["k0"], rj["fired"], rj["classes"], rj["status"], rr.get("status")))
    check("rejudge-rules-line: the amendment line names amendment 2, the date and that pilot runs are not results",
          RULES_LINE.startswith("PUBBENCH-RULES amendment 2 (2026-12-24, after the pilot)") and RULES_LINE.endswith("Pilot runs are not results."), RULES_LINE[:80])
    check("f12-default: run timeouts main 10800, A 10800, B 7200, smoke 7200; --timeout wins",
          [default_timeout(c) for c in ("main", "A", "B", "smoke")] == [10800, 10800, 7200, 7200] and default_timeout("main", 1200) == 1200
          and parser().parse_args(["run", "4", "main", "0"]).timeout is None and parser().parse_args(["run", "4", "main", "0", "--timeout", "1200"]).timeout == 1200,
          str([default_timeout(c) for c in ("main", "A", "B", "smoke")]))
    # compare: the rule over a runs CSV
    def cmpf(name):
        rows, left = load_runs(os.path.join(HERE, "fixtures", name))
        return [dict(re.findall(r"(\w+)=(.*?)(?= \w+=|$)", ln)) for ln in cmp_lines(rows) if ln.startswith("PUBBENCH-CMP")], len(rows), left

    def cmpf_info(name):
        rows, _ = load_runs(os.path.join(HERE, "fixtures", name))
        return [ln for ln in cmp_lines(rows) if ln.startswith("PUBBENCH-INFO")]

    def cmv(lines, case, m, x, group=None):
        # a missing line is a FAIL of the row that asks (verdict "absent"), not an exception that ends the whole run
        return next((d for d in lines if d["case"] == case and d["m"] == m and d["a4_vs"] == str(x) and d.get("group") == group),
                    {"verdict": "absent", "note": "no PUBBENCH-CMP line for this case, measure, arm and group", "med4": "", "medX": ""})

    M1c, M7c = "M1_wr_GiB_p1_2", "M7_p2_p50_ms"
    L, nrows, _ = cmpf("cmp-win.csv")
    d = cmv(L, "main", M1c, 2)
    check("cmp-win: arm 4 1.00-1.20 against arm 2 1.40-1.70 over two header blocks is a win, 5/5",
          d["verdict"] == "win" and d["med4"] == "1.1000" and d["medX"] == "1.5500" and d["sign"] == "5/5" and d["n4"] == "5" and nrows == 10, str(d))
    d = cmv(cmpf("cmp-overlap.csv")[0], "main", M1c, 2)
    check("cmp-overlap: one arm-2 value inside arm 4's range is none (W1), sign 4/5", d["verdict"] == "none" and d["sign"] == "4/5", str(d))
    d = cmv(cmpf("cmp-w2.csv")[0], "main", M1c, 2)
    check("cmp-w2: ranges apart but medians 3.4% apart (< 5%) is none (W2)", d["verdict"] == "none" and d["sign"] == "5/5", str(d))
    d = cmv(cmpf("cmp-rw.csv")[0], "main", M7c, 1)
    check("cmp-rw: arm 1 rank-worst in every block against numeric arm 4 is a win", d["verdict"] == "win" and d["medX"] == "RW" and d["sign"] == "5/5", str(d))
    d = cmv(cmpf("cmp-rw-both.csv")[0], "main", M7c, 1)
    check("cmp-rw-both: one arm-4 run also rank-worst is none (not better than RW)", d["verdict"] == "none", str(d))
    d = cmv(cmpf("cmp-cap.csv")[0], "main", "M4_GiB", 2, "kill")
    check("cmp-cap: M4 at the cap in both arms is none, 'both at the cap' (inside group=kill)", d["verdict"] == "none" and "both at the cap" in d["note"], str(d))
    d = cmv(cmpf("cmp-m5-zero.csv")[0], "main", "M5b_GiB", 2)
    check("cmp-m5-zero: M5b 0.05-0.06 against 0.0000 (under 0.0625 GiB) is none", d["verdict"] == "none", str(d))
    d = cmv(cmpf("cmp-insufficient.csv")[0], "main", "M8_mem_some_s_p1_2", 1)
    check("cmp-insufficient: 4 arm-4 timing runs give 'insufficient runs'", d["verdict"] == "insufficient runs" and d["n4"] == "4", str(d))
    L, nrows, left = cmpf("cmp-smoke.csv")
    d, d3 = cmv(L, "main", M1c, 2), cmv(L, "main", M1c, 3)
    check("cmp-smoke: smoke and DISCARDED rows are left out (n 5/5, 2 left out); DATA-FAIL arm 3 is none with its run id",
          d["n4"] == "5" and d["nX"] == "5" and d["verdict"] == "win" and left == 2 and d3["verdict"] == "none" and "DATA-FAIL in run pb-main-b1-a3-datafail" in d3["note"],
          "%s %s left=%d" % (d, d3, left))
    L = cmpf("cmp-expect.csv")[0]
    got = [(cmv(L, "A", M1c, 2)["verdict"], cmv(L, "A", M1c, 2).get("expect")), (cmv(L, "A", M7c, 2)["verdict"], cmv(L, "A", M7c, 2).get("expect")),
           (cmv(L, "B", "M6_sys_s_p1_2", 1)["verdict"], cmv(L, "B", "M6_sys_s_p1_2", 1).get("expect")),
           (cmv(L, "B", "M8_mem_some_s_p1_2", 1)["verdict"], cmv(L, "B", "M8_mem_some_s_p1_2", 1).get("expect")),
           (cmv(L, "B", "M5b_GiB", 1)["verdict"], cmv(L, "B", "M5b_GiB", 1).get("expect"))]
    check("cmp-expect: case A against arm 2: M1 loss 'met', M7 win 'not met'; case B M6 loss and M8 none 'met', M5b win 'not met'",
          got == [("loss", "lose vs arm 2 (sec 4.4 amended) met"), ("win", "lose vs arm 2 (sec 4.4 amended) not met"), ("loss", "lose or tie met"), ("none", "lose or tie met"),
                  ("win", "lose or tie not met")], str(got))
    # the rule's columns cover phases 1-2; totals and per-GiB values are information
    cfg7 = "PUBBENCH-CONFIG arm=4 case=main memtotal_kb=2000000 memavail_kb=1900000 app_mb=256 fill_x=2.00"
    edges7 = [_smp("p1.start", vda_wr_sec=0, apps_started=0), _smp("p2.end", vda_wr_sec=2097152, apps_started=16),
              _smp("p3.start", vda_wr_sec=2097152, apps_started=16), _smp("p3.end", vda_wr_sec=14680064, apps_started=40),
              _smp("p5.start", vda_wr_sec=14680064), _smp("p5.end", vda_wr_sec=14680064 + 4194304),
              "PUBBENCH-P5 bytes 1073741824 pages 262144 ns 1000000000"]
    r = _fx_row([cfg7] + edges7 + [_res(4)])
    check("f7-columns: p1_2 1.0000, added_GiB_p3 6.0000, per GiB added 1.0000, verified 2.0000; totals are _info",
          r["M1_wr_GiB_p1_2"] == "1.0000" and r["added_GiB_p3"] == "6.0000" and r["M1_wr_per_GiB_added_p3_info"] == "1.0000"
          and r["M1_wr_per_GiB_verified_p5_info"] == "2.0000" and r["M1_wr_GiB_p1_5_info"] == "9.0000" and r["rankworst_p1_2"] == 0
          and "M1_wr_GiB_p1_5" not in r and "app_mb" not in r["missing"] and "apps_started" not in r["missing"],
          "p1_2=%s added=%s per=%s ver=%s info=%s missing=%r" % (r["M1_wr_GiB_p1_2"], r["added_GiB_p3"], r["M1_wr_per_GiB_added_p3_info"],
                                                               r["M1_wr_per_GiB_verified_p5_info"], r["M1_wr_GiB_p1_5_info"], r["missing"]))
    r = _fx_row([cfg7] + edges7 + [_res(4, stop="oom", stop_phase=1)])
    cols12 = ["M1_wr_GiB_p1_2", "M2_rd_GiB_p1_2", "M6_sys_s_p1_2", "M8_mem_some_s_p1_2", "M8_mem_full_s_p1_2", "M8_io_full_s_p1_2"]
    check("f7-rw: an oom stop in phase 1 is rankworst_p1_2 1 and every _p1_2 column is empty", r["rankworst_p1_2"] == 1 and all(r[c] == "" for c in cols12),
          str({c: r[c] for c in cols12}))
    r = _fx_row([cfg7] + edges7 + [_res(4, stop="cap", stop_phase=3)])
    check("f7-cap: a cap stop in phase 3 is rankworst_p1_2 0 and the _p1_2 columns are kept", r["rankworst_p1_2"] == 0 and r["M1_wr_GiB_p1_2"] == "1.0000", str(r["rankworst_p1_2"]))
    L = cmpf("cmp-f7.csv")[0]
    d = cmv(L, "main", "M1_wr_GiB_p1_2", 2)
    check("f7-early-stop: arm 2 stopping in phase 3 (p1_5 total 3.0-3.4 against 9.0-9.4) loses on p1_2 1.40-1.70 against 1.00-1.20: win, no p1_5 verdict",
          d["verdict"] == "win" and not any("p1_5" in x["m"] for x in L if x.get("verdict")), str(d))
    inf = [x for x in cmpf_info("cmp-f7.csv") if "case=main m=M1_wr_GiB_p1_5_info" in x]
    check("f7-early-stop: the p1_5 total is a PUBBENCH-INFO line with its median and range, no verdict",
          len(inf) == 2 and any("arm=2 n=5 med=3.2000 range=3.0000..3.4000" in x for x in inf) and not any("verdict" in x for x in inf), str(inf))
    d = cmv(L, "B", "M1_wr_GiB_p1_2", 3)
    check("f7-rw (compare): arm 3 killed in phase 1 counts RW, arm 4 numeric wins", d["verdict"] == "win" and d["medX"] == "RW", str(d))
    # ratios of arm 4 to each other arm, paired by block; the expectation of case A is against arm 2
    rows6, _ = load_runs(os.path.join(HERE, "fixtures", "cmp-f6.csv"))
    add_ratios(rows6)
    r4 = next(r for r in rows6 if r["case"] == "main" and r["block"] == 0 and r["arm"] == 4)
    r2 = next(r for r in rows6 if r["case"] == "main" and r["block"] == 0 and r["arm"] == 2)
    c = "M7_p2_p50_ms"
    check("f6-ratio: block 0 arm 4 12.0 over arm 2 10.0 = 1.2000, over arm 3 15.0 = 0.8000, over rank-worst arm 1 empty; arms 1-3 carry none",
          r4.get("ratio_a4_a2_" + c) == "1.2000" and r4.get("ratio_a4_a3_" + c) == "0.8000" and r4.get("ratio_a4_a1_" + c) == ""
          and "ratio_" + c not in r4 and not any(k.startswith("ratio_") for k in r2),
          "%s %s %s" % (r4.get("ratio_a4_a2_" + c), r4.get("ratio_a4_a3_" + c), r4.get("ratio_a4_a1_" + c)))
    L = cmpf("cmp-f6.csv")[0]
    d = cmv(L, "main", c, 1)
    check("f6-arm1-rw: arm 1 killed in phase 1 in all 5 blocks: M7_p2_p50_ms against arm 1 is a win, note 'arm 1 killed in phase 1: rank-worst 5/5'",
          d["verdict"] == "win" and d["note"] == "arm 1 killed in phase 1: rank-worst 5/5" and d["sign"] == "5/5", str(d))
    d = cmv(L, "A", c, 2)
    check("f6-caseA: case A arm 4 12.0-12.4 against arm 2 10.0-10.4 is a loss, 'expect=lose vs arm 2 (sec 4.4 amended) met'",
          d["verdict"] == "loss" and d.get("expect") == "lose vs arm 2 (sec 4.4 amended) met" and d["ratio_med"] == "1.1961", str(d))
    check("f6-caseA-arm3 (guard): case A lines against arm 1 and arm 3 carry no expect=",
          "expect" not in cmv(L, "A", c, 3) and "expect" not in cmv(L, "A", c, 1) and "expect" not in cmv(L, "main", c, 2), str(cmv(L, "A", c, 3)))
    # a PUBBENCH line split by kernel printk lines on the serial console (an OOM report at a phase edge)
    raw = ("PUBBENCH-SAMPLE [    3.766077] [    192]   0   192 sh\n"
           "n=2 t=3400559831[    3.766079] [    193] tee\n"
           " phase=1 edge=p1[    3.766081] [    194] pubgen\n"
           ".end cpu_user=5 cpu_steal=7 vda_wr_sec=9\n"
           "[    3.766090] Out of memory: Killed process 5 (pubgen)\n"
           "PUBBENCH-STOP phase 1 reason oom held_before_bytes 67\n")
    gg = parse_guest(raw)
    smp = gg["samples"][0] if gg["samples"] else {}
    check("a SAMPLE line split by kernel lines is joined", smp.get("edge") == "p1.end" and smp.get("cpu_steal") == 7
          and smp.get("vda_wr_sec") == 9 and gg["stop"] and gg["stop"]["reason"] == "oom", str(smp))
    # (e0) amendment 2, PA-4: the stop record is the STOP line when it parses, else the RESULT line
    gtxt = fxread("stop-garbled.log")
    gg = parse_guest(gtxt)
    r = row_of(gg, "fx", False)
    check("stop-garbled-p3: a kernel line without [ts] inside the STOP line: record (3, oom, 7247757312) from RESULT, M3 3.6652 (80388ae6: stop None, M3 empty)",
          gg["stop"] is None and stop_record(gg) == (3, "oom", 7247757312) and r["M3_held_per_mem"] == "3.6652",
          "stop=%s record=%s M3=%r" % (gg["stop"], stop_record(gg), r["M3_held_per_mem"]))
    try:
        gg7 = parse_guest(gtxt.replace("inactive_anon:2\n", "inactive_anon:2 extra\n"))
        err7 = ""
    except (ValueError, IndexError) as ex:
        gg7, err7 = None, repr(ex)
    check("stop-garbled-7w: the same with a seventh word: no exception, the same record", gg7 is not None and stop_record(gg7) == (3, "oom", 7247757312)
          and gg7["stop"] is None, "err=%s" % err7)
    g3 = parse_guest(fxread("pilot-p3-cut.log"))
    r = row_of(g3, "fx", False)
    check("stop-p3-real: P3's real garbled lines are rejoined by deinterleave: record (1, oom, 2952790016), M4 2.7500, M3 empty",
          stop_record(g3) == (1, "oom", 2952790016) and g3["stop"] is not None and r["M4_GiB"] == "2.7500" and r["M3_held_per_mem"] == "",
          "record=%s M4=%r M3=%r" % (stop_record(g3), r["M4_GiB"], r["M3_held_per_mem"]))
    # (PA-3) M4 for a stall: the GiB held before the stalled step, with its reason; compare ranks it only inside its own group
    for nm, fxn, want in (("m4-stall-p2", "pilot-p2-cut.log", "5.0000"), ("m4-stall-p4", "pilot-p4-cut.log", "4.0000")):
        gs = parse_guest(fxread(fxn))
        r = row_of(gs, "fx", False)
        check("%s: %s: M4 %s with M4_stop_reason stall (80388ae6: empty)" % (nm, fxn, want), r["M4_GiB"] == want and r["M4_stop_reason"] == "stall"
              and r["stop"] == "stall" and "stop_record" not in r["missing"], "M4=%r reason=%r missing=%r" % (r["M4_GiB"], r["M4_stop_reason"], r["missing"]))
    gs = parse_guest("\n".join(x for x in fxread("pilot-p2-cut.log").split("\n") if not x.startswith("PUBBENCH-STOP")))
    r = row_of(gs, "fx", False)
    check("m4-stall-nostop: a stall known from RESULT only (m4_bytes=-1) has M4 empty and missing names stop_record",
          r["M4_GiB"] == "" and r["stop"] == "stall" and "stop_record" in r["missing"].split(","), "M4=%r missing=%r" % (r["M4_GiB"], r["missing"]))
    Lg = cmpf("cmp-m4-groups.csv")[0]
    d_k2, d_s2, d_k3, d_s3 = cmv(Lg, "main", "M4_GiB", 2, "kill"), cmv(Lg, "main", "M4_GiB", 2, "stall"), cmv(Lg, "main", "M4_GiB", 3, "kill"), cmv(Lg, "main", "M4_GiB", 3, "stall")
    check("cmp-m4-groups: arm 4 oom 19.75 against arm 2 stall 4.00: no win in either group (80388ae6: win); against arm 3 oom 6.0-6.4: win in group=kill",
          d_k2["verdict"] == "none" and "no kill stop in arm 2" in d_k2["note"] and d_s2["verdict"] == "none" and "no stall stop in arm 4" in d_s2["note"]
          and d_k3["verdict"] == "win" and d_k3["med4"] == "19.7500" and d_k3["medX"] == "6.2000" and d_s3["verdict"] == "none"
          and sum(1 for x in Lg if x["m"] == "M4_GiB") == 6 and not any(x["m"] == "M4_GiB" and "group" not in x for x in Lg),
          "%s | %s | %s | %s" % (d_k2, d_s2, d_k3, d_s3))
    # (e) M5b of arm 4 is CpteSpill, and a missing source key leaves the column empty (never 0)
    r = _fx_row([_smp("B0"), _smp("p4.end", mi_CpteSpill=44214), _res(4)])
    # csv_append: a changed column set starts a new header block
    cp = os.path.join(os.path.expanduser("~/bench-root/.tmp-harness"), ".pubbench-csv-selftest-%d.csv" % os.getpid())
    try:
        csv_append(cp, {"run_id": "a", "x": "1"})
        csv_append(cp, {"run_id": "b", "x": "2"})
        csv_append(cp, {"run_id": "c", "x": "3", "y": "4"})
        with open(cp) as f:
            lines = f.read().split("\n")[:-1]
    finally:
        if os.path.exists(cp):
            os.remove(cp)
    check("csv-append: new header only when the columns change",
          lines == ["run_id,x", "a,1", "b,2", "run_id,x,y", "c,3,4"], str(lines))
    check("f1-cptespill: arm 4 M5b = mi_CpteSpill x 1024", r["M5b_GiB"] == "0.0422", "M5b=%r" % r["M5b_GiB"])
    r = _fx_row([_smp("B0"), _smp("p4.end", vm_swpout_zero=0, vm_swpin_zero=0), _res(2)])
    check("f1-missing-key: arm 2 p4.end without swapfile_used_kb", r["M5b_GiB"] == "" and "swapfile_used_kb" in r["missing"].split(","),
          "M5b=%r missing=%r" % (r["M5b_GiB"], r["missing"]))
    r = _fx_row([_smp("B0"), _smp("p1.end", held_kb=4000000, swapfile_used_kb=400000, vm_swpout_zero=0, vm_swpin_zero=0),
                 _smp("p4.end", swapfile_used_kb=400000, vm_swpout_zero=0, vm_swpin_zero=0), _res(3)])
    check("f1-missing-key: arm 3 without zswap_stored_pages (M3r and M5b empty)",
          r["M3r_density"] == "" and r["M5b_GiB"] == "" and "zswap_stored_pages" in r["missing"].split(","),
          "M3r=%r M5b=%r missing=%r" % (r["M3r_density"], r["M5b_GiB"], r["missing"]))
    # (f) an app lost to a signal is APP-LOST; a real OOM kill stays an OOM stop with its M4
    fx = os.path.join(HERE, "fixtures", "f2-real-oom.log")
    txt = open(fx).read()
    gg = parse_guest(txt)
    cl = classify(txt, gg, 1)
    r = row_of(gg, "fx", True)
    check("f2-real-oom: signal 9 with oom_kill 1 is an OOM stop (not APP-LOST), M4 0.6250",
          "oom" in cl and "APP-LOST" not in cl and r["M4_GiB"] == "0.6250" and r["stop"] == "oom", "classes=%s M4=%s" % (cl, r["M4_GiB"]))
    txt2 = txt.replace("PUBBENCH-KILLED app 9", "PUBBENCH-APP-LOST app 9 pid 99 signal 7 oom_rise 0 phase 1\nPUBBENCH-KILLED app 9")
    check("f2: a PUBBENCH-APP-LOST line makes the class APP-LOST", "APP-LOST" in classify(txt2, parse_guest(txt2), 1))
    txt3 = txt.replace("apps_lost=0", "apps_lost=1").replace("stop=oom stop_phase=1", "stop=applost stop_phase=1").replace("m4_bytes=671088640", "m4_bytes=-1")
    txt3 = txt3.replace("PUBBENCH-STOP phase 1 reason oom", "PUBBENCH-STOP phase 1 reason applost")      # the guest prints STOP and RESULT from the same state
    gg3 = parse_guest(txt3)
    check("f2: RESULT apps_lost=1 makes the class APP-LOST, M4 empty", "APP-LOST" in classify(txt3, gg3, 1) and row_of(gg3, "fx", True)["M4_GiB"] == "",
          str(classify(txt3, gg3, 1)))
    # (g) a never-discard class is a RESULT whatever D1-D5 say; oom and stall stay discardable
    d5 = gst(11)
    for name, txt in (("DATA-FAIL", "PUBBENCH-DATA-FAIL app 3 page 77 version 1 class 2 byte 1234\n"),
                      ("APP-LOST", "PUBBENCH-APP-LOST app 3 pid 99 signal 7 oom_rise 0 phase 2\n"),
                      ("oops", "[ 1.0] Oops: 0000 [#1] SMP\n"), ("panic", "[ 1.0] Kernel panic - not syncing: x\n"),
                      ("hung task", "[ 1.0] INFO: task kworker:1 blocked for more than 120 seconds.\n"),
                      ("lockup", "[ 1.0] watchdog: BUG: soft lockup - CPU#1 stuck for 26s!\n")):
        f, cl, fi = _fires("D5", _samples(), guest=d5, text=txt)
        st = run_status(fi, cl)
        check("f3-%s-d5: steal 11%% plus %s is a RESULT, D5 still listed" % (name.lower(), name), "D5" in f and st == "RESULT", "status=%s fired=%s classes=%s" % (st, f, cl))
    for name, txt in (("oom", "[ 10.1] Out of memory: Killed process 77 (pubgen)\n"), ("stall", "PUBBENCH-STOP phase 3 reason stall held_before_bytes 123\n")):
        gg = parse_guest(txt + "PUBBENCH-SAMPLE n=1 t=1 phase=1 edge=p1.start cpu_user=0 cpu_nice=0 cpu_sys=0 cpu_idle=0 cpu_iowait=0 cpu_irq=0 cpu_softirq=0 cpu_steal=0\n"
                         "PUBBENCH-SAMPLE n=2 t=2 phase=5 edge=p5.end cpu_user=89000 cpu_nice=0 cpu_sys=0 cpu_idle=0 cpu_iowait=0 cpu_irq=0 cpu_softirq=0 cpu_steal=11000\n")
        f, cl, fi = _fires("D5", _samples(), guest=gg, text=txt)
        st = run_status(fi, cl)
        check("f3-%s-d5: steal 11%% plus a %s stop stays DISCARDED" % (name, name), "D5" in f and st == "DISCARDED" and name in cl, "status=%s fired=%s classes=%s" % (st, f, cl))
    check("f3: no class, nothing fired is MEASURED", run_status([], []) == "MEASURED")
    # (h) M5a is measured from the FS-BASE line (before the swapfile), not from the B0 sample
    for name, base, want in (("f5-swapfile", "PUBBENCH-FS-BASE path=/data f_blocks=4084447 f_bfree=4083929 f_bavail=3900000 bsize=4096", "12.7500"),
                             ("f5-no-base", None, "")):
        ls = ([base] if base else []) + [_smp("B0", fs_blocks=4084447, fs_bfree=4083929, fs_bsize=4096),
              _smp("p4.end", fs_blocks=4084447, fs_bfree=741592, fs_bsize=4096), _res(2)]
        rw = _fx_row(ls)
        check("%s: M5a %s" % (name, want or "empty"), rw["M5a_GiB"] == want and (("fs_base" in rw["missing"].split(",")) == (not base)),
              "M5a=%r missing=%r" % (rw["M5a_GiB"], rw["missing"]))
    # (i) zero pages are counted alike in arms 2 and 3 (a swap slot, no data on disk)
    z0 = dict(vm_swpout_zero=0, vm_swpin_zero=0)
    b0z = _smp("B0", **z0)
    r = _fx_row([b0z, _smp("p1.end", held_kb=4000000, swapfile_used_kb=400000, zswap_stored_pages=50000,
                           vm_swpout_zero=25000, vm_swpin_zero=0), _res(3, memtotal_kb=2000000)])
    check("f9-arm3: used 400000 - zswap 50000 pages - zero 25000 pages: M3r 1.9500 (old 1.9000)",
          r["M3r_density"] == "1.9500" and r["M3r_hi_info"] == "1.9500" and r["zero_kb_p1_end"] == 100000,
          "M3r=%r hi=%r zero_kb=%r" % (r["M3r_density"], r["M3r_hi_info"], r["zero_kb_p1_end"]))
    r = _fx_row([b0z, _smp("p1.end", held_kb=4000000, swapfile_used_kb=300000, vm_swpout_zero=25000, vm_swpin_zero=0),
                 _smp("p4.end", swapfile_used_kb=300000, vm_swpout_zero=25000, vm_swpin_zero=0), _res(2, memtotal_kb=2000000)])
    check("f9-arm2: M3r uses 200000 kB, the high end 300000 kB (M3r and M5b)",
          r["M3r_density"] == "%.4f" % ((4000000 - 200000) / 2000000.0) and r["M3r_hi_info"] == "%.4f" % ((4000000 - 300000) / 2000000.0)
          and r["M5b_GiB"] == "%.4f" % (200000 * 1024 / float(GIB)) and r["M5b_hi_info"] == "%.4f" % (300000 * 1024 / float(GIB)),
          "M3r=%r hi=%r M5b=%r hi=%r" % (r["M3r_density"], r["M3r_hi_info"], r["M5b_GiB"], r["M5b_hi_info"]))
    r = _fx_row([b0z, _smp("p1.end", held_kb=4000000, swapfile_used_kb=300000, vm_swpout_zero=25000, vm_swpin_zero=20000),
                 _res(2, memtotal_kb=2000000)])
    check("f9-arm2: swpin_zero is netted off (zero 5000 pages = 20000 kB)", r["zero_kb_p1_end"] == 20000, "zero_kb=%r" % r["zero_kb_p1_end"])
    r = _fx_row([b0z, _smp("p1.end", held_kb=4000000, swapfile_used_kb=300000, zswap_stored_pages=100000, vm_swpout_zero=125000,
                           vm_swpin_zero=0), _res(3, memtotal_kb=2000000)])
    check("f9-arm3: on disk clamps at 0", r["M3r_density"] == "2.0000", "M3r=%r" % r["M3r_density"])
    r = _fx_row([_smp("B0"), _smp("p1.end", held_kb=4000000, swapfile_used_kb=300000), _res(2, memtotal_kb=2000000)])
    check("f9: arm 2 without the zero keys: columns empty, missing names them",
          r["M3r_density"] == "" and r["M3r_hi_info"] == "" and "vm_swpout_zero" in r["missing"].split(","), "M3r=%r missing=%r" % (r["M3r_density"], r["missing"]))
    r = _fx_row([b0z, _smp("p1.end", held_kb=4000000, vm_swpout_zero=25000, vm_swpin_zero=0, cpte_disk_entries=100000),
                 _smp("p4.end", mi_CpteSpill=44214, vm_swpout_zero=25000, vm_swpin_zero=0), _res(4, memtotal_kb=2000000)])
    check("f9-arm1-arm4: arm 4 ignores zero pages (M3r from cpte_disk_entries, M5b from CpteSpill)",
          r["M3r_density"] == "%.4f" % ((4000000 * 1024.0 - 100000 * 4096) / (2000000 * 1024.0)) and r["M5b_GiB"] == "0.0422" and r["zero_kb_p1_end"] == "",
          "M3r=%r M5b=%r" % (r["M3r_density"], r["M5b_GiB"]))
    r = _fx_row([b0z, _smp("p1.end", held_kb=4000000, vm_swpout_zero=25000, vm_swpin_zero=0), _smp("p4.end", vm_swpout_zero=25000, vm_swpin_zero=0),
                 _res(1, memtotal_kb=2000000)])
    check("f9-arm1-arm4: arm 1 has 0 on disk", r["M3r_density"] == "2.0000" and r["M5b_GiB"] == "0.0000", "M3r=%r M5b=%r" % (r["M3r_density"], r["M5b_GiB"]))
    # (j) a run stopped in phase 1 or 2 has no comparable phase-2 switch statistics (rank-worst)
    def sw(n, ph, ms):
        return ["PUBBENCH-SWITCH %d %d %d %d" % (ph, i, i % 8, int(ms * 1e6)) for i in range(n)]
    lines = sw(149, 2, 10) + ["PUBBENCH-STOP phase 2 reason stall held_before_bytes 1", _res(2, stop="stall", stop_phase=2, case="main")]
    g = parse_guest("\n".join(lines) + "\n")
    r = row_of(g, "fx", False)
    pool = p99_pool([("main", 2, g)])
    check("f8-stall-p2: 149 switches then a phase-2 stall: M7_p2 empty, rankworst 1, none pooled",
          r["M7_p2_p50_ms"] == "" and r["M7_p2_p95_ms"] == "" and r["M7_p2_max_ms"] == "" and r["M7_p2_rankworst"] == 1
          and r["p99_info_p2_ms"] == "" and len(pool[("main", 2)]) == 0,
          "p50=%r rankworst=%r p99=%r pooled=%d" % (r["M7_p2_p50_ms"], r["M7_p2_rankworst"], r["p99_info_p2_ms"], len(pool[("main", 2)])))
    lines = sw(200, 2, 10) + ["PUBBENCH-STOP phase 3 reason oom held_before_bytes 1", _res(2, stop="oom", stop_phase=3, case="main")]
    g = parse_guest("\n".join(lines) + "\n")
    r = row_of(g, "fx", False)
    pool = p99_pool([("main", 2, g)])
    check("f8-oom-p3: 200 phase-2 switches, an oom in phase 3: kept, rankworst 0",
          r["M7_p2_p50_ms"] == "10.0000" and r["M7_p2_rankworst"] == 0 and r["p99_info_p2_ms"] == "10.0000" and len(pool[("main", 2)]) == 200,
          "p50=%r rankworst=%r pooled=%d" % (r["M7_p2_p50_ms"], r["M7_p2_rankworst"], len(pool[("main", 2)])))
    # (k) the provisioner's user time, not utime + stime, joins arm 4's M6
    for arm, want in ((4, "13.0000"), (2, "10.0000")):
        r = _fx_row([_smp("p1.start", cpu_sys=1000, cpu_irq=0, cpu_softirq=0, prov_uticks=0, prov_ticks=0),
                     _smp("p5.end", cpu_sys=2000, cpu_irq=0, cpu_softirq=0, prov_uticks=300, prov_ticks=500), _res(arm)])
        check("f10-prov: arm %d M6_sys_s_p1_5_info %s (old 10.00; adding prov_ticks gives 15.00)" % (arm, want), r["M6_sys_s_p1_5_info"] == want,
              "M6=%r missing=%r" % (r["M6_sys_s_p1_5_info"], r["missing"]))
    r = _fx_row([_smp("p1.start", cpu_sys=1000, cpu_irq=0, cpu_softirq=0), _smp("p5.end", cpu_sys=2000, cpu_irq=0, cpu_softirq=0), _res(4)])
    check("f10-prov: arm 4 without prov_uticks: M6 empty, missing names it", r["M6_sys_s_p1_5_info"] == "" and "prov_uticks" in r["missing"].split(","),
          "M6=%r missing=%r" % (r["M6_sys_s_p1_5_info"], r["missing"]))
    # (l) the manifest is copied from the logs; a missing key is D6
    sha = lambda c: c * 64
    rem = "\n".join(["PUBBENCH-REMOTE run=x", "PUBBENCH-SHA bzImage " + sha("a"), "PUBBENCH-SHA cpte-provisioner " + sha("b"),
                     "PUBBENCH-SHA template " + sha("c"), "PUBBENCH-VER host_kernel 6.6.87.2-microsoft-standard-WSL2",
                     "PUBBENCH-VER host_thp madvise", "PUBBENCH-VER host_thp_defrag madvise", "PUBBENCH-VER host_io_sched none",
                     "PUBBENCH-VER harness_sha 0123abc"]) + "\n"
    gst_ = "\n".join(["PUBBENCH-VER qemu QEMU emulator version 10.1.0", "PUBBENCH-VER gcc gcc (GCC) 15.1", "PUBBENCH-VER busybox BusyBox v1.37.0",
                      "PUBBENCH-SHA initramfs " + sha("d"), "PUBBENCH-SHA initramfs_content " + sha("f"), "PUBBENCH-QEMU qemu-system-x86_64 -enable-kvm -m 2048",
                      "PUBBENCH-SWAP-BYTES 13690208256", "PUBBENCH-SHA pubgen " + sha("e")]) + "\n"
    mf, miss = manifest_of([rem, gst_], "fedcba9")
    check("r2-manifest: a full remote+guest log pair has every required key", not miss and mf["template_mkfs"] == TEMPLATE_MKFS
          and mf["harness_sha_benchhost"] == "0123abc" and mf["swap_bytes"] == 13690208256, "missing=%s" % miss)
    mf, miss = manifest_of([rem.replace("PUBBENCH-SHA template " + sha("c") + "\n", ""), gst_], "fedcba9")
    f, _, fi = _fires("D6", _samples(), infra=manifest_infra(miss))
    check("r2-manifest: no template SHA gives D6 naming template_sha256", miss == ["template_sha256"] and "D6" in f
          and "template_sha256" in str(fi), "missing=%s fired=%s" % (miss, fi))
    # (m) (trial): the kernel and lane override leaves today's remote command alone when unset
    today = "harness/pubbench/remote-run.sh pb-x 4 main 0 20261223 10800"
    got = remote_command("pb-x", 4, "main", 0, 20261223, 10800, "", kernel_override({}))
    check("metatrial-remote: no override variable gives today's command", got == today, repr(got))
    ov = kernel_override({"PUBBENCH_KSHA": "0123456789ab", "PUBBENCH_LANE": "metatrial", "PUBBENCH_BZ_SHA": "a" * 64,
                          "PUBBENCH_KBUILD": "pubbench-metatrial", "PUBBENCH_SEED": "1"})
    want = "PUBBENCH_LANE=metatrial PUBBENCH_KBUILD=pubbench-metatrial PUBBENCH_BZ_SHA=%s PUBBENCH_KSHA=0123456789ab %s" % ("a" * 64, today)
    got = remote_command("pb-x", 4, "main", 0, 20261223, 10800, "", ov)
    check("metatrial-remote: the four variables go in front of remote-run.sh", got == want, repr(got))
    nbad = 0
    for k, v in (("PUBBENCH_LANE", "pub-bench"), ("PUBBENCH_LANE", ""), ("PUBBENCH_KBUILD", "x;rm"), ("PUBBENCH_KBUILD", "a/b"),
                 ("PUBBENCH_BZ_SHA", "a" * 63), ("PUBBENCH_BZ_SHA", "A" * 64), ("PUBBENCH_KSHA", "0123456789AB"), ("PUBBENCH_KSHA", "0123456789a")):
        try:
            kernel_override({k: v})
        except ValueError:
            nbad += 1
    check("metatrial-remote: each of 8 bad values is refused", nbad == 8, "refused=%d" % nbad)
    # (n) killroom.  P1's real guest log: 7 kills, each with room (A and B); the no-room fixture: 1 kill, none;
    # F 600 -> 400 MiB with 40 free segments: none (A needs both samples; a check of F(k-1) alone would say A)
    p1 = os.path.join(LOGS, "benchhost", "pubbench-pb-main-b0-a4-20261224-044009-20261223-204043-HPBaXUWY.log")
    if os.path.exists(p1):
        kills, n, lines = killroom_lines(open(p1, errors="replace").read())
        print("\n".join(lines))
        check("metatrial-killroom: P1's guest log gives 7 kills, each room=AB", n == 7 and len(kills) == 7
              and all(k["room"] == "AB" for k in kills), "kills=%d oom_kill_lines=%d rooms=%s" % (len(kills), n, ",".join(k["room"] for k in kills)))
    else:
        check("metatrial-killroom: P1's guest log gives 7 kills, each room=AB", False, "no file %s" % p1)
    kills, n, lines = killroom_lines(open(os.path.join(HERE, "fixtures", "killroom-none.log")).read())
    print("\n".join(lines))
    check("metatrial-killroom: killroom-none.log gives 1 kill, room=none", n == 1 and len(kills) == 1 and kills[0]["room"] == "none"
          and kills[0]["F_prev"] == 300 << 20 and kills[0]["F_next"] == 100 << 20, "kills=%r" % kills)
    fsk = dict(fs_blocks=4194304, fs_bsize=4096, cpte_free_segs=40)
    third = "\n".join([_smp("-", vm_oom_kill=0, fs_bavail=677888, **fsk), _smp("-", vm_oom_kill=0, fs_bavail=677888, **fsk),
                       "[  100.000000] oom-kill:constraint=CONSTRAINT_NONE,global_oom,task=pubgen,pid=9,uid=0",
                       _smp("-", vm_oom_kill=1, fs_bavail=626688, **fsk)]) + "\n"
    kills, n, lines = killroom_lines(third)
    print("\n".join(lines))
    check("metatrial-killroom: F 600 -> 400 MiB, 40 segments gives room=none", n == 1 and len(kills) == 1 and kills[0]["room"] == "none"
          and kills[0]["F_prev"] == 600 << 20 and kills[0]["F_next"] == 400 << 20, "kills=%r" % kills)
    # D7: the remote bench host's own disk.  The synthetic cases are lines 61-76 of the real remote log of run CHILDCG main a4
    cl = C_LINES_61_76.splitlines()
    d7t = lambda lines: d7_rule("\n".join(lines) + "\n")["text"]
    wins = lambda lines: d7_rule("\n".join(lines) + "\n")["windows"]
    check("d7-s1: lines 62-64 (2 qualifying intervals) give no window", wins(cl[1:4]) == [] and " max_run=2 " in d7t(cl[1:4]), d7t(cl[1:4]))
    check("d7-s2: lines 62-65 (3 qualifying intervals) give one window and fire", len(wins(cl[1:5])) == 1 and d7_rule("\n".join(cl[1:5]) + "\n")["fire"],
          d7t(cl[1:5]))
    def qshift(lines, add):
        out = []
        for i, l in enumerate(lines):
            m = re.search(r"qemu=(\d+)", l)
            out.append(l[:m.start(1)] + str(int(m.group(1)) + add * i) + l[m.end(1):] if i else l)
        return out
    check("d7-s3: QEMU at +0.5 cores (500 ticks per 10 s line) in every interval gives no window (q about 0.53)", wins(qshift(cl, 500)) == [], d7t(qshift(cl, 500)))
    gap = list(cl)
    gap[7] = re.sub(r"qemu=\d+", "qemu=none", gap[7])          # line 68 of the log (cl[0] is line 61)
    wg = wins(gap)
    check("d7-s4: a qemu=none line in the middle splits the window: 5 and 6 intervals, none across", [w[1] - w[0] + 1 for w in wg] == [5, 6], d7t(gap))
    # the real remote logs (the logs/benchhost copies); a missing file is a SETUP-FAIL, never a PASS
    def real(name, tail="-remote.log"):
        pth = os.path.join(LOGS, "benchhost", "pubbench-pb-main-b0-a4-" + name + tail)
        if not os.path.exists(pth):
            print("SELFTEST d7-real: SETUP-FAIL %s is missing" % pth)
            return None
        return open(pth, errors="replace").read()
    Cn = "20261225-055712-childcg"
    rc_, rp_, rm_ = real(Cn), real("20261224-044009"), real("20261224-134909-metatrial")
    ok = ok and None not in (rc_, rp_, rm_)
    if rp_ is not None:
        t = d7_rule(rp_)["text"]
        check("d7-P: the iowait 2.557-core interval has QEMU at 0.17 cores: no window, max_iowait 2.56", t.startswith("windows=0 max_run=0 max_iowait=2.56 first_fire_s=none W=none"), t)
    if rm_ is not None:
        t = d7_rule(rm_)["text"]
        check("d7-M: max iowait 2.17, no window", t.startswith("windows=0 max_run=0 max_iowait=2.17 first_fire_s=none W=none"), t)
    cguest = cclk = None
    if rc_ is not None:
        cclk = open(os.path.join(LOGS, "benchhost", "pubbench-pb-main-b0-a4-" + Cn + "-20261224-215728-dRMyzClG.clk")).read().splitlines() \
            if os.path.exists(os.path.join(LOGS, "benchhost", "pubbench-pb-main-b0-a4-" + Cn + "-20261224-215728-dRMyzClG.clk")) else None
        cguest = real(Cn, "-20261224-215728-dRMyzClG.log")
        if cclk is None or cguest is None:
            print("SELFTEST d7-C: SETUP-FAIL the guest log or .clk of the C run is missing")
            ok = False
        else:
            d = d7_rule(rc_, cguest, cclk)
            want = ("windows=3 max_run=13 max_iowait=6.82 first_fire_s=495.13 W=465.05-595.35/13,695.55-745.65/5,755.67-866.15/11 stall=host dsk=n/a")
            check("d7-C: the CHILDCG stall run fires: 3 windows, first at 495.13 s, the stall is the host's", d["text"] == want, d["text"])
            g = parse_guest(cguest)
            f, cls, fi = _fires("D7", _samples(), guest=g, arm=4, text=cguest, rem=rc_, d7=d)
            check("d7-C: status DISCARDED-HOST-IO, classes stall,host-stall", run_status(fi, cls) == "DISCARDED-HOST-IO" and cls == ["stall", "host-stall"] and "D7" in f,
                  "%s %s %s" % (run_status(fi, cls), cls, f))
    # the stall label: C's remote log with a 4-line guest text; the stop's bracket decides, not the D7 run
    if rc_ is not None:
        def lab(t1, t2):
            gt = ("PUBBENCH-CLK B0 9880606038 1641769586368817\nPUBBENCH-SAMPLE n=1 t=%d phase=3 edge=-\n"
                  "PUBBENCH-STOP phase 3 reason stall held_before_bytes 1\nPUBBENCH-SAMPLE n=2 t=%d phase=3 edge=-\n" % (t1, t2))
            d = d7_rule(rc_, gt)
            f, cls, fi = _fires("D7", _samples(), guest=parse_guest(gt), arm=4, text=gt, rem=rc_, d7=d)
            return d, cls, f
        d, cls, f = lab(309880606038, 339880606038)
        check("d7-s5: a stall bracketed at 300-330 s (io 2.2-2.4, no window) is not-host: D7 fires, class stall only",
              d["fire"] and d["stall"] == "not-host" and cls == ["stall"] and "D7" in f, "%s %s" % (d["text"][-40:], cls))
        d, cls, f = lab(524857912831, 554893342749)
        check("d7-s5b: the same stall at 514.98-545.01 s lies inside window 1: host-stall", d["stall"] == "host" and cls == ["stall", "host-stall"], "%s %s" % (d["stall"], cls))
        gt = "PUBBENCH-SAMPLE n=1 t=1 phase=3 edge=-\nPUBBENCH-STOP phase 3 reason stall held_before_bytes 1\nPUBBENCH-SAMPLE n=2 t=2 phase=3 edge=-\n"
        check("d7-unmapped: no B0 line gives stall=unmapped and no label", d7_rule(rc_, gt)["stall"] == "unmapped")
        gt = "PUBBENCH-CLK B0 9880606038 1641769586368817\nPUBBENCH-STOP phase 3 reason stall held_before_bytes 1\nPUBBENCH-SAMPLE n=2 t=524857912831 phase=3 edge=-\n"
        check("d7-unmapped: no sample before the STOP line gives stall=unmapped", d7_rule(rc_, gt)["stall"] == "unmapped")
        check("d7-none: a run without a stall stop has stall=none", d7_rule(rc_, "PUBBENCH-CLK B0 9880606038 1641769586368817\n")["stall"] == "none")
    # the dsk field: information only; old lines parse as before, new lines give the window's disk deltas
    dsk_lines = []
    for i, l in enumerate(cl[1:5]):
        f = [0, 0, 1000 * i, 0, 0, 0, 2000 * i, 0, 3, 500 * i, 0]
        dsk_lines.append(l + " dsk=sdz:" + ",".join(str(x) for x in f))
    check("dsk: lines with dsk=sdz:... give the same hostcpu_intervals as lines without", hostcpu_intervals("\n".join(cl) + "\n")
          == hostcpu_intervals("\n".join(l + " dsk=sdz:1,2,3,4,5,6,7,8,9,10,11" for l in cl) + "\n"))
    t = d7_rule("\n".join(dsk_lines) + "\n")["text"]
    check("dsk: the window prints rd_sec+3000,wr_sec+6000 and util 5.0% (1500 ms of io_ticks in 30.08 s)", t.endswith("dsk=sdz:rd_sec+3000,wr_sec+6000,util5.0%"), t)
    check("dsk: dsk=none lines print dsk=n/a", d7_rule("\n".join(l + " dsk=none" for l in cl[1:5]) + "\n")["text"].endswith("dsk=n/a"))
    check("dsk: 15- and 17-field lines parse the same four values", d7_rule("\n".join(l + " dsk=sdz:" + ",".join(["0", "0", str(1000 * i), "0", "0", "0", str(2000 * i), "0", "0", str(500 * i)] + ["0"] * 7)
                                                                              for i, l in enumerate(cl[1:5])) + "\n")["text"].endswith("rd_sec+3000,wr_sec+6000,util5.0%"))
    selftest_early(row, setup_fail)
    selftest_replay(row, setup_fail)
    selftest_d2remote(row, setup_fail)
    selftest_set(row, setup_fail)
    selftest_minors(row, setup_fail)
    selftest_guestcheck(row, setup_fail)
    selftest_prodhooks(row, setup_fail)
    selftest_lest(row, setup_fail)
    selftest_pin_content(row, setup_fail)
    selftest_spillwerr(row, setup_fail)
    selftest_localport(row, setup_fail)
    selftest_stalldisk(row, setup_fail)
    selftest_benchset(row, setup_fail)
    print("PUBBENCH-SELFTEST-DATA: %s" % ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


def parser():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)
    a = sp.add_parser("plan")
    a.add_argument("--seed", type=int, default=int(os.environ.get("PUBBENCH_SEED", SEED_DEFAULT)))
    a.add_argument("--json", action="store_true")
    a = sp.add_parser("run")
    a.add_argument("arm")
    a.add_argument("case")
    a.add_argument("block")
    a.add_argument("--smoke", action="store_true")
    a.add_argument("--timeout", type=int, default=None, help="seconds; default by case: main/A 10800, B/smoke 7200")
    a.add_argument("--max-wait", type=int, default=60, help="minutes the gate may keep the run waiting")
    a.add_argument("--arm-cmdline-extra", default="")
    a.add_argument("--runid-suffix", default="")
    a.add_argument("--csv", default="")
    a.add_argument("--print-remote", action="store_true", help="METATRIAL: print the remote command and stop (no gate, no ssh)")
    a.add_argument("--early-stop", action="store_true", help="the amendment-5 early stop in a plain run (`set run` always has it)")
    a.add_argument("--gate-only", action="store_true", help="local mode: boot, run the pre disk gate, power off; "
                   "result GATE-ONLY, never an attempt")
    a = sp.add_parser("probe", help="the slice probe (local mode): a gate-only boot, then three parts (busy, bursts, io) of 600 s in four blocks "
                      "A B B A; the host switches the vCPU slice (A = default, B = PUBBENCH_SLICE_NS) and judges W.  Never an attempt")
    a.add_argument("--probe-part-s", type=int, default=600, help="seconds per part (a multiple of 4, at least 8; default 600; a shorter probe is a smoke)")
    a.add_argument("--timeout", type=int, default=None, help="seconds; default 3 x part + 900")
    a.add_argument("--max-wait", type=int, default=60, help="minutes the gate may keep the run waiting")
    a.add_argument("--runid-suffix", default="probe")
    a.add_argument("--print-remote", action="store_true")
    a = sp.add_parser("probe-judge", help="the judge of a probe's log (PUBBENCH-PROBE lines, PUBBENCH-PROBE-VERDICT GO|NOGO)")
    a.add_argument("log")
    a.add_argument("--probe-part-s", type=int, default=None, help="override the log's PUBBENCH-PROBE-CONF part_s (< 600: 1 interval per block)")
    a = sp.add_parser("killroom")
    a.add_argument("guestlog")
    a = sp.add_parser("clockdry")
    a.add_argument("minutes", type=float)
    a = sp.add_parser("extract")
    a.add_argument("--p99", default="")
    a.add_argument("logs", nargs="+")
    a = sp.add_parser("compare")
    a.add_argument("csv")
    a = sp.add_parser("rejudge")
    a.add_argument("--out", default="", help="the CSV the rows go to (default logs/pubamend-rejudge.csv; never pubbench-runs.csv)")
    a.add_argument("runids", nargs="+")
    a = sp.add_parser("replay")
    a.add_argument("runids", nargs="+")
    a = sp.add_parser("set", help="the resumable set driver (init, go, run, windows, status, stop)")
    a.add_argument("setcmd", choices=["init", "go", "run", "windows", "status", "stop"])
    a.add_argument("setid")
    a.add_argument("loadlog", nargs="?", default=None, help="windows: the load log")
    a.add_argument("--cases", default="main", choices=["main", "AB"])
    a.add_argument("--pins", default="")
    a.add_argument("--stock-bz", default=None)
    a.add_argument("--after", default=None, help="init AB: the main queue's SETID (this queue starts after its CLOSE)")
    a.add_argument("--loadlog", dest="loadlog_opt", default=None)
    a.add_argument("--ref", default="")
    a.add_argument("--max-attempts", type=int, default=None)
    a.add_argument("--stock-kbuild", default=None)
    a.add_argument("--kbuild", default=None, help="init: the build dir of the set's bzImage on the BENCHHOST (default PUBLIC.pins kbuild)")
    a.add_argument("--why", default="", help="stop: the host reason of the OPERATOR-STOP (amendment 5), printed and recorded with its UTC")
    a = sp.add_parser("pins", help="print the nine-pin file of `set init --pins` from PUBLIC.pins (--check: validate PUBLIC.pins)")
    a.add_argument("--pins", default="", help="the pin file (default harness/pubbench/PUBLIC.pins)")
    a.add_argument("--check", action="store_true")
    a = sp.add_parser("pincheck", help="does a boot log show the pinned release and KUnit counters")
    a.add_argument("--pins", default="", help="the pin file (default harness/pubbench/PUBLIC.pins)")
    a.add_argument("logs", nargs="+")
    a = sp.add_parser("validity", help="V1-V6 of a BENCH run log: the PUBBENCH-VALID line; exit 0 valid, 1 invalid")
    a.add_argument("log")
    a = sp.add_parser("stalldisk", help="the host SSD over the 60 s from each stall's start (PUBBENCH-STALLDISK)")
    a.add_argument("log")
    a = sp.add_parser("l1", help="live row L1: F of the idle window (host dd) and of the guest's read window")
    a.add_argument("log")
    a.add_argument("dd")
    a = sp.add_parser("nodecheck", help="the bench node's CPUs over a window (run.sh, set mode, just before QEMU); "
                      "exit 0 quiet, 1 busy (PUBBENCH-NODE-BUSY), 2 error")
    a.add_argument("node", type=int)
    a.add_argument("window_s", type=int)
    a = sp.add_parser("selftest-data")
    a.add_argument("--row", choices=sorted(SELFTEST_ROWS), help="run only this row")
    return ap


def main():
    if LOCAL and sys.argv[1:2] == ["set"]:
        # in local mode `set` is the bench host set driver (own arguments); the remote bench host's `set` parses and runs as before
        return lset_main(sys.argv[2:])
    args = parser().parse_args()
    if PUBBENCH_HOST not in ("benchhost", "local"):
        print("PUBBENCH refused: PUBBENCH_HOST=%s: want local or benchhost (unset = benchhost)" % PUBBENCH_HOST)
        return 2
    if args.cmd == "plan":
        p = make_plan(args.seed)
        print(json.dumps(p, indent=1) if args.json else plan_text(p))
        return 0
    return {"run": cmd_run, "clockdry": cmd_clockdry, "extract": cmd_extract, "compare": cmd_compare, "rejudge": cmd_rejudge, "selftest-data": cmd_selftest_data,
            "killroom": cmd_killroom, "replay": cmd_replay, "set": cmd_set, "pins": cmd_pins, "pincheck": cmd_pincheck,
            "validity": cmd_validity, "probe": cmd_probe, "probe-judge": cmd_probe_judge, "l1": cmd_l1, "stalldisk": cmd_stalldisk,
            "nodecheck": cmd_nodecheck}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
