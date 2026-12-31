#!/bin/bash
# SPDX-License-Identifier: GPL-2.0
# hostgate.sh: the pre-start gate of a PUBBENCH main run.  Run it by hand on the remote bench host before the run:
#   the bench-host script run 'bench/pubbench/hostgate.sh'
# It reads /proc/stat (cpu line), /proc/loadavg, /proc/meminfo (MemAvailable) and /proc/vmstat (pswpout) at A, sleeps 60 s, reads
# them at B, and judges (busy = user+nice+system+irq+softirq+steal, D1's set; hz = getconf CLK_TCK):
#   iowait cores = d iowait / (60 x hz)  < 1.0      other cores = d busy / (60 x hz)  < 1.0   (no guest of ours runs then)
#   max(load1 A, load1 B) < 4.0      min(MemAvailable A, B) > 12582912 kB (12 GiB; D2's 6 GiB is an abort level, not a start level)
#   d pswpout == 0
# One line:  HOSTGATE PASS|FAIL iowait=<x.xx> other=<x.xx> load1=<x.xx> memavail_kb=<n> pswpout_delta=<n> window_s=60[ fail=<names>]
# with names from iowait,other,load1,memavail,pswpout.  Exit 0 PASS, 1 FAIL, 2 a file could not be read.
# hostgate.sh --replay FILE: A and B come from FILE (blocks `=== A` and `=== B`, each with the four source lines as /proc prints
# them; a `hz <n>` and a `secs <n>` line anywhere) and nothing sleeps.  It reads nothing else: no process list, no other tenant's
# directory, no lock probing.
set -u

snap() {        # the four source lines of one reading
    local c l m s
    c=$(head -n1 /proc/stat 2>/dev/null) && l=$(cat /proc/loadavg 2>/dev/null) &&
        m=$(grep '^MemAvailable:' /proc/meminfo 2>/dev/null) && s=$(grep '^pswpout ' /proc/vmstat 2>/dev/null) || return 1
    [ -n "$c" ] && [ -n "$l" ] && [ -n "$m" ] && [ -n "$s" ] || return 1
    printf '%s\n%s\n%s\n%s\n' "$c" "$l" "$m" "$s"
}

judge() {       # stdin: the replay text; prints the HOSTGATE line, exits 0 / 1 / 2
    awk '
    /^hz /     { hz = $2 }
    /^secs /   { secs = $2 }
    /^=== A/   { b = "A"; next }
    /^=== B/   { b = "B"; next }
    b == ""    { next }
    /^cpu /    { if (NF >= 9) { io[b] = $6; busy[b] = $2 + $3 + $4 + $7 + $8 + $9; c[b] = 1 } }
    /^[0-9]+\.[0-9]+ [0-9]+\.[0-9]+ [0-9]+\.[0-9]+ / { l1[b] = $1 + 0; l[b] = 1 }
    /^MemAvailable:/ { m[b] = $2 + 0; mm[b] = 1 }
    /^pswpout /      { p[b] = $2 + 0; pp[b] = 1 }
    END {
        for (k = 1; k <= 2; k++) {
            x = (k == 1) ? "A" : "B"
            if (!c[x] || !l[x] || !mm[x] || !pp[x]) { printf "HOSTGATE ERROR block %s lacks one of cpu, loadavg, MemAvailable, pswpout\n", x; exit 2 }
        }
        if (hz + 0 <= 0 || secs + 0 <= 0) { print "HOSTGATE ERROR no hz or secs line"; exit 2 }
        ioc = (io["B"] - io["A"]) / (secs * hz)
        oth = (busy["B"] - busy["A"]) / (secs * hz)
        ld = (l1["A"] > l1["B"]) ? l1["A"] : l1["B"]
        mem = (m["A"] < m["B"]) ? m["A"] : m["B"]
        dp = p["B"] - p["A"]
        f = ""
        if (!(ioc < 1.0)) f = f ",iowait"
        if (!(oth < 1.0)) f = f ",other"
        if (!(ld < 4.0)) f = f ",load1"
        if (!(mem > 12582912)) f = f ",memavail"
        if (dp != 0) f = f ",pswpout"
        printf "HOSTGATE %s iowait=%.2f other=%.2f load1=%.2f memavail_kb=%d pswpout_delta=%d window_s=%d%s\n", (f == "") ? "PASS" : "FAIL", ioc, oth, ld, mem, dp, secs, (f == "") ? "" : " fail=" substr(f, 2)
        exit (f == "") ? 0 : 1
    }'
}

if [ "${1:-}" = --replay ]; then
    [ -r "${2:-}" ] || { echo "HOSTGATE ERROR cannot read replay file ${2:-}"; exit 2; }
    judge < "$2"
    exit $?
fi
[ $# -eq 0 ] || { echo "usage: hostgate.sh | hostgate.sh --replay FILE"; exit 2; }

hz=$(getconf CLK_TCK) || { echo "HOSTGATE ERROR getconf CLK_TCK failed"; exit 2; }
a=$(snap) || { echo "HOSTGATE ERROR cannot read /proc (reading A)"; exit 2; }
sleep 60
b=$(snap) || { echo "HOSTGATE ERROR cannot read /proc (reading B)"; exit 2; }
printf 'hz %s\nsecs 60\n=== A\n%s\n=== B\n%s\n' "$hz" "$a" "$b" | judge
exit $?
