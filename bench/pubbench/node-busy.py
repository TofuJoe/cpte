#!/usr/bin/python3 -I
# SPDX-License-Identifier: GPL-2.0
"""node-busy.py [MINUTES [PERIOD_S]]   (the choice of bench_node)

Samples each NUMA node's busy share: its CPUs' non-idle /proc/stat ticks (user nice system irq softirq steal; idle and
iowait are idle) over MINUTES (default 10) at PERIOD_S (default 30) s.  Host-wide counters only (/proc/stat and
/sys/devices/system/node): no process of anyone is looked at.  Prints one NODEBUSY-SAMPLE line per sample and node, then
the table (mean, min, max busy share per node over the samples) and `NODEBUSY-PROPOSE node=<n>`: the node with the least
mean busy share (ties: the lower number).  It proposes; the operator pins bench_node in BENCH.pins.  Never run it during a run."""
import os
import sys
import time

NODE_DIR = "/sys/devices/system/node"


def cpulist(text):
    out = []
    for part in text.strip().split(","):
        if not part:
            continue
        a, _, b = part.partition("-")
        out.extend(range(int(a), int(b or a) + 1))
    return out


CPUTEXT = {}        # node -> its cpulist as the kernel prints it (the table's cpus column)


def nodes():
    res = {}
    for d in sorted(os.listdir(NODE_DIR)):
        if d.startswith("node") and d[4:].isdigit():
            with open(os.path.join(NODE_DIR, d, "cpulist")) as f:
                t = f.read().strip()
                res[int(d[4:])] = cpulist(t)
                CPUTEXT[int(d[4:])] = t
    return res


def stat():
    """cpuN -> (busy, total) ticks; busy = total - idle - iowait over the first eight fields (guest time is inside user)."""
    res = {}
    with open("/proc/stat") as f:
        for line in f:
            w = line.split()
            if w and w[0].startswith("cpu") and w[0][3:].isdigit():
                v = [int(x) for x in w[1:9]]
                t = sum(v)
                res[int(w[0][3:])] = (t - v[3] - v[4], t)
    return res


def node_share(a, b, cpus):
    db = sum(b[c][0] - a[c][0] for c in cpus if c in a and c in b)
    dt = sum(b[c][1] - a[c][1] for c in cpus if c in a and c in b)
    return 100.0 * db / dt if dt > 0 else 0.0


def main():
    minutes = float(sys.argv[1]) if len(sys.argv) > 1 else 10.0
    period = float(sys.argv[2]) if len(sys.argv) > 2 else 30.0
    nd = nodes()
    n = max(1, int(round(minutes * 60 / period)))
    print("NODEBUSY-START %s nodes=%d samples=%d period_s=%g" % (time.strftime("%FT%TZ", time.gmtime()), len(nd), n, period), flush=True)
    shares = {k: [] for k in nd}
    a = stat()
    for i in range(1, n + 1):
        time.sleep(period)
        b = stat()
        for k, cpus in nd.items():
            s = node_share(a, b, cpus)
            shares[k].append(s)
            print("NODEBUSY-SAMPLE i=%d node=%d busy_pct=%.2f" % (i, k, s), flush=True)
        a = b
    print("NODEBUSY-TABLE node cpus mean_busy_pct min_busy_pct max_busy_pct samples")
    for k in sorted(nd):
        v = shares[k]
        print("NODEBUSY-ROW %d %s %.2f %.2f %.2f %d" % (k, CPUTEXT.get(k) or "-",
                                                     sum(v) / len(v), min(v), max(v), len(v)))
    best = min(sorted(nd), key=lambda k: sum(shares[k]) / len(shares[k]))
    print("NODEBUSY-PROPOSE node=%d mean_busy_pct=%.2f %s" % (best, sum(shares[best]) / len(shares[best]),
                                                             time.strftime("%FT%TZ", time.gmtime())), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
