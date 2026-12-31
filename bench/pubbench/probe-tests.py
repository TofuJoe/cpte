#!/usr/bin/python3 -I
# SPDX-License-Identifier: GPL-2.0
"""probe-tests.py t1 | t2 | gen   (; python3 -I probe-tests.py ...)

t1   the slice logic on a plain process of this script: a child `sleep 30` gets sched_runtime 100000 / 0 / 99999999999 through
     benchfilt.py's own functions (sched_set, sched_get, apply_slice), then the stop path: a fake read-back that differs, and an
     EPERM, must give PUBBENCH-STOP-SLICE.  No QEMU.  The child ends by itself (the script waits for it).
t2   `pubbench.py probe-judge` on the fixtures probe-go.log, probe-nogo-maxw.log, probe-nogo-ratio.log (fixtures/), against W
     values worked out by hand below; the straddling interval and the gaps between parts must be excluded.  A fourth input (a part
     without its blocks) must be a SETUP-FAIL.
gen  (re)write the fixtures.

Fixture layout (gen): 2 vCPU threads 101 and 102, parts busy / bursts / io of 600 s starting at 1000 s / 1700 s / 2400 s (fixture
clock), blocks of 150 s (A B B A), HOSTV samples every 30 s from each part's start, so 5 intervals per block of 30 s.  An interval
is 60 s of thread time (2 vCPUs x 30 s): dwait + drun = 60e9 ns, dslices = 3000.  So W of an interval = dwait / 60e9.
  The busy part's boundary sample at 1150 s (block A/B) is missing: one interval, 1120..1180 s, straddles the boundary (dwait
  60e9 of 120e9 = 50 %: counted anywhere, it would show).  The gaps (1600..1700 s, 2300..2400 s, before 1000 s and after 3000 s) hold
  intervals of 50 % wait too; none may be counted.  Per interval dwait of a (part, cond), in 1e9 ns:
    go:          A 3.0 (5 %) in busy and bursts, 4.2 (7 %) in io;  B 0.3 (0.5 %) in busy and bursts, 0.6 (1 %) in io
    nogo-maxw:   go, but one B interval of bursts (the first of block 2) has 3.06 (5.1 %)
    nogo-ratio:  A 0.9 (1.5 %) everywhere, B 0.6 (1 %) everywhere
"""
import importlib.util
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
FIX = os.path.join(HERE, "fixtures")
S = {"busy": 1000, "bursts": 1700, "io": 2400}
G = 10 ** 9


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------- fixtures

def hostv(t_s, tag, cum):
    v = ",".join("%d:%d:%d:%d" % (tid, run // 2, wait // 2, sl // 2) for tid in (101, 102) for run, wait, sl in [cum])
    return ("PUBBENCH-HOSTV t_ns=%d tag=%s pid=4242 vcpu=%s dsk=sda:1,0,8,0,0,0,0,0,0,0,0 qio=0:0 qcpu=0 hz=100 "
            "memavail_kb=100000000 nodes=2:0:0:1" % (round(t_s * G), tag, v))


def fixture(dw_of):
    """dw_of(part, cond, k) -> dwait ns of the interval k (0..19) of the part; returns the log text"""
    lines = ["PUBBENCH-PROBE-CONF part_s=600 block_s=150 slice_ns=100000"]
    cum = [0, 0, 0]
    t = 940

    def step(t_new, tag, dw, dt=30):
        nonlocal t
        n = dt // 30
        cum[1] += dw
        cum[0] += 60 * G * n - dw
        cum[2] += 3000 * n
        lines.append(hostv(t_new, tag, cum))
        t = t_new

    lines.append(hostv(940, "start", cum))
    step(970, "tick", 30 * G)                      # before the first part: 50 %
    step(1000, "tick", 30 * G)
    for part in ("busy", "bursts", "io"):
        s0 = S[part]
        for k, c in enumerate("ABBA"):
            lines.append("PUBBENCH-PROBE-BLOCK t_ns=%d part=%s cond=%s" % ((s0 + 150 * k) * G, part, c))
        k = 0
        while k < 20:
            if part == "busy" and k == 4:           # the boundary sample at 1150 s is missing: 1120..1180 s straddles it
                step(s0 + 180, "tick", 60 * G, dt=60)
                k = 6
                continue
            step(s0 + 30 * (k + 1), "probe" if (k + 1) % 5 == 0 and k < 19 else "tick", dw_of(part, "ABBA"[k // 5], k))
            k += 1
        # the boundary samples are tagged probe, the last one is the part end
        lines.append("PUBBENCH-PROBE-PART-END t_ns=%d part=%s" % ((s0 + 600) * G, part))
        step(s0 + 630, "tick", 30 * G)
        step(s0 + 660, "tick", 30 * G)
        step(s0 + 700, "tick", 30 * G)          # the next part's start (busy -> bursts -> io), or the last gap interval
    lines.append(hostv(t + 30, "end", cum))
    return "\n".join(lines) + "\n"


def dw_go(part, c, k):
    return int(round(({"A": 3.0, "B": 0.3}[c] if part != "io" else {"A": 4.2, "B": 0.6}[c]) * G))


def dw_maxw(part, c, k):
    return int(round(3.06 * G)) if (part == "bursts" and c == "B" and k == 5) else dw_go(part, c, k)


def dw_ratio(part, c, k):
    return int(round({"A": 0.9, "B": 0.6}[c] * G))


FIXTURES = {"probe-go.log": dw_go, "probe-nogo-maxw.log": dw_maxw, "probe-nogo-ratio.log": dw_ratio}


def gen():
    os.makedirs(FIX, exist_ok=True)
    for name, f in FIXTURES.items():
        open(os.path.join(FIX, name), "w").write(fixture(f))
        print("wrote", os.path.join(FIX, name))


# ---------------------------------------------------------------- T1

def t1():
    bf = load("benchfilt", os.path.join(HERE, "benchfilt.py"))
    child = subprocess.Popen(["sleep", "30"])
    tid = child.pid
    ok = True

    def check(name, cond, info):
        nonlocal ok
        ok &= bool(cond)
        print("T1 %s: %s (%s)" % (name, "ok" if cond else "FAIL", info))

    nice0 = bf.sched_get(tid)[1]
    default = bf.sched_get(tid)[2]
    defaults = {}
    res, bad = bf.apply_slice([(tid, "CPU 0/KVM")], 100000, defaults)
    check("set 100000", bad is None and res == [(tid, "CPU 0/KVM", 100000)] and bf.sched_get(tid)[1] == nice0,
          "read back %s, nice %d kept, default slice before the set %d ns" % (res[0][2] if res else None, bf.sched_get(tid)[1], default))
    res, bad = bf.apply_slice([(tid, "CPU 0/KVM")], 0, defaults)
    check("set 0", bad is None and res[0][2] == default,
          "the kernel reads the default slice back, not 0: %d ns (= the %d ns before the first set); apply_slice wants exactly that" % (res[0][2], default))
    try:
        bf.sched_set(tid, 99999999999)
        got = bf.sched_get(tid)[2]
        check("set 99999999999", got == bf.SLICE_MAX_NS, "no error: clamped, reads back %d ns (= SLICE_MAX_NS %d)" % (got, bf.SLICE_MAX_NS))
    except OSError as e:
        check("set 99999999999", True, "EINVAL-like error: %s" % e)
    try:
        bf.sched_set(tid, 50000)
        got = bf.sched_get(tid)[2]
        check("set 50000", got == bf.SLICE_MIN_NS, "no error: clamped up, reads back %d ns (= SLICE_MIN_NS)" % got)
    except OSError as e:
        check("set 50000", True, "error: %s" % e)
    bf.sched_set(tid, 0)
    # the stop path: a read-back that differs, an error from the kernel
    fake_get = lambda t: (0, nice0, 7777)
    res, bad = bf.apply_slice([(tid, "CPU 0/KVM")], 100000, {tid: default}, getter=fake_get, setter=lambda t, ns: None)
    check("stop on mismatch", bad == "PUBBENCH-STOP-SLICE tid=%d want=100000 got=7777" % tid, bad)

    def eperm(t, ns):
        raise PermissionError(1, "Operation not permitted")
    res, bad = bf.apply_slice([(tid, "CPU 0/KVM")], 100000, {tid: default}, setter=eperm)
    check("stop on EPERM", bad == "PUBBENCH-STOP-SLICE tid=%d want=100000 got=EPERM" % tid, bad)
    check("line", bf.slice_line([(5, "CPU 0/KVM", 100000), (6, "IO iot0", 100000)]) ==
          "PUBBENCH-SLICE 5:CPU_0/KVM:100000 6:IO_iot0:100000", bf.slice_line([(5, "CPU 0/KVM", 100000), (6, "IO iot0", 100000)]))
    child.wait()            # it ends by itself after 30 s
    print("T1 %s" % ("ok" if ok else "FAIL"))
    return 0 if ok else 1


# ---------------------------------------------------------------- T2

def line(part, cond, w, mx, wpw, n):
    return "PUBBENCH-PROBE part=%s cond=%s W=%s maxW=%s wait_per_wakeup_us=%s samples=%d" % (part, cond, w, mx, wpw, n)


EXCL = ("PUBBENCH-PROBE-EXCL part=busy t0_ns=1120000000000 t1_ns=1180000000000 "
        "why=straddles the boundary at 1150000000000")
# hand-computed (see the header): A busy/bursts 9 and 10 intervals, B the same (the busy straddler takes 1 from A's and 1 from B's)
EXPECT = {
    "probe-go.log": ("GO", [
        line("busy", "A", "5.000%", "5.000%", "1000.0", 9), line("busy", "B", "0.500%", "0.500%", "100.0", 9),
        line("bursts", "A", "5.000%", "5.000%", "1000.0", 10), line("bursts", "B", "0.500%", "0.500%", "100.0", 10),
        line("io", "A", "7.000%", "7.000%", "1400.0", 10), line("io", "B", "1.000%", "1.000%", "200.0", 10), EXCL,
        # A: (9 x 3.0 + 10 x 3.0 + 10 x 4.2) / (29 x 60) = 99 / 1740;  B: (9 x 0.3 + 10 x 0.3 + 10 x 0.6) / 1740 = 11.7 / 1740
        "PUBBENCH-PROBE-TOTAL A W=5.690% maxW=7.000%", "PUBBENCH-PROBE-TOTAL B W=0.672% maxW=1.000%",
        "PUBBENCH-PROBE-VERDICT GO B W 0.672% <= 1%; B maxW 1.000% <= 5%; A W 5.690% >= 2 x B W 0.672%"]),
    "probe-nogo-maxw.log": ("NOGO", [
        line("busy", "A", "5.000%", "5.000%", "1000.0", 9), line("busy", "B", "0.500%", "0.500%", "100.0", 9),
        line("bursts", "A", "5.000%", "5.000%", "1000.0", 10),
        # bursts B: 9 x 0.3 + 3.06 = 5.76 over 10 x 60 = 0.960 %; 5.76e9 / 30000 slices = 192000 ns
        line("bursts", "B", "0.960%", "5.100%", "192.0", 10),
        line("io", "A", "7.000%", "7.000%", "1400.0", 10), line("io", "B", "1.000%", "1.000%", "200.0", 10), EXCL,
        # B: (2.7 + 5.76 + 6.0) / 1740 = 14.46 / 1740 = 0.831 % (<= 1 %); its worst interval 5.1 % > 5 %: the only reason
        "PUBBENCH-PROBE-TOTAL A W=5.690% maxW=7.000%", "PUBBENCH-PROBE-TOTAL B W=0.831% maxW=5.100%",
        "PUBBENCH-PROBE-VERDICT NOGO B maxW 5.100% > 5%"]),
    "probe-nogo-ratio.log": ("NOGO", [
        line("busy", "A", "1.500%", "1.500%", "300.0", 9), line("busy", "B", "1.000%", "1.000%", "200.0", 9),
        line("bursts", "A", "1.500%", "1.500%", "300.0", 10), line("bursts", "B", "1.000%", "1.000%", "200.0", 10),
        line("io", "A", "1.500%", "1.500%", "300.0", 10), line("io", "B", "1.000%", "1.000%", "200.0", 10), EXCL,
        # A 1.5 % = 1.5 x B's 1.0 % (B's W is exactly 1 %: valid when equal); 1.5 < 2 x 1.0
        "PUBBENCH-PROBE-TOTAL A W=1.500% maxW=1.500%", "PUBBENCH-PROBE-TOTAL B W=1.000% maxW=1.000%",
        "PUBBENCH-PROBE-VERDICT NOGO A W 1.500% < 2 x B W 1.000%"]),
}


def t2():
    pb = load("pubbench", os.path.join(HERE, "pubbench.py"))
    ok = True
    for name, (verdict, want) in EXPECT.items():
        text = open(os.path.join(FIX, name)).read()
        got, v = pb.probe_judge(text)
        good = v == verdict and got == want
        ok &= good
        print("T2 %s: %s (verdict %s, want %s)" % (name, "ok" if good else "FAIL", v, verdict))
        for l in got:
            print("    " + l)
        if not good:
            for a, b in zip(got, want):
                if a != b:
                    print("    FIRST DIFF\n      got  %s\n      want %s" % (a, b))
                    break
            if len(got) != len(want):
                print("    line counts: got %d want %d" % (len(got), len(want)))
    # the straddling interval, if it were counted: show what the judge would have said (1120..1180 s in block A's 0..150 s range)
    # a part without its blocks: SETUP-FAIL
    text = open(os.path.join(FIX, "probe-go.log")).read()
    cut = "\n".join(l for l in text.splitlines() if "part=io" not in l or "PROBE-BLOCK" not in l) + "\n"
    got, v = pb.probe_judge(cut)
    good = v == "SETUP-FAIL" and got[-1].startswith("PUBBENCH-PROBE-VERDICT SETUP-FAIL part io: 0 blocks")
    ok &= good
    print("T2 setup-fail: %s (%s)" % ("ok" if good else "FAIL", got[-1]))
    print("T2 %s" % ("ok" if ok else "FAIL"))
    return 0 if ok else 1


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    sys.exit({"t1": t1, "t2": t2, "gen": gen}.get(cmd, lambda: print(__doc__) or 2)())
