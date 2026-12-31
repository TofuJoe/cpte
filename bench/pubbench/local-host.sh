#!/bin/bash
# SPDX-License-Identifier: GPL-2.0
# local-host.sh: local host mode (PUBBENCH_HOST=local).  The run's host is this host (the bench host): the same subcommands
# as the bench-host script, with no ssh, no sync and no copy.  pubbench.py calls this script in place of the bench-host script when
# PUBBENCH_HOST=local; the remote bench host path does not use it.
#   local-host.sh run '<command>'     run the command in this clone (cwd = the clone's top), at the caller's niceness and
#        I/O class (no nice/ionice of its own: a BENCH run's QEMU runs at the operator's nice 0, R3; the harness takes care of
#        its own children).  Prints HOST=local first, like the bench-host script's HOST=<name>.
#   local-host.sh logs <prefix>       the logs are already in <workdir>/logs: lists logs/<prefix>*, copies nothing
#   local-host.sh probe [disk]        HOST=local mono_ns real_ns load1 memavail_kB swapfree_kB pswpin pswpout (with `disk`:
#        the free GiB of /home's file system appended, and 0 for the remote bench host's /mnt/c field)
#   local-host.sh clockd              the bench-host script clockd protocol, answered here (c -> CLK, h/hd -> the probe line, q/EOF end)
#   local-host.sh stopreq RUNID       create <workdir>/logs/pubbench-<RUNID>.stopreq (remote-run.sh's watch reads it)
#   local-host.sh stopreq check RUNID the PUBBENCH-ALIVE lines of the bench-host script stopreq check, read here
# RUNID must match RUNID_RE (as the bench-host script), else exit 2.
set -euo pipefail
TOP=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
LOGS=$HOME/bench-root/logs
RUNID_RE='^pb-(main|A|B)-b[0-9]+-a[0-9]+-[0-9]{8}-[0-9]{6}(-smoke)?(-[A-Za-z0-9]+)?$'
HOSTLINE_PY='import os, sys, time
def kv(f, k):
    for l in open(f):
        if l.startswith(k + " ") or l.startswith(k + ":"):
            return l.split()[1]
def line(m, t, disk):
    ex = ""
    if disk:
        s = os.statvfs(os.path.expanduser("~"))
        ex = " %d 0" % (s.f_bavail * s.f_frsize // 2**30)
    return " ".join(["HOST=local", str(m), str(t), open("/proc/loadavg").read().split()[0], kv("/proc/meminfo", "MemAvailable"),
                     kv("/proc/meminfo", "SwapFree"), kv("/proc/vmstat", "pswpin"), kv("/proc/vmstat", "pswpout")]) + ex
'
case ${1:-} in
run)
	[ $# = 2 ] || { echo "usage: $0 run '<command>'" >&2; exit 2; }
	cd "$TOP"
	export HOST=local PUBBENCH_HOST=local TMPDIR=$HOME/bench-root/.tmp-harness
	mkdir -p "$TMPDIR"
	echo HOST=local
	exec bash -c "$2" ;;
logs)
	[ $# = 2 ] || { echo "usage: $0 logs <prefix>" >&2; exit 2; }
	case $2 in ''|*/*|*..*) echo "bad prefix" >&2; exit 2 ;; esac
	ls "$LOGS/$2"* 2>/dev/null || true ;;
probe)
	[ $# -le 2 ] || { echo "usage: $0 probe [disk]" >&2; exit 2; }
	python3 -I -c "import time
m = time.clock_gettime_ns(time.CLOCK_MONOTONIC); t = time.time_ns()
$HOSTLINE_PY
print(line(m, t, '${2:-}' == 'disk'))" ;;
clockd)
	[ $# = 1 ] || { echo "usage: $0 clockd" >&2; exit 2; }
	exec python3 -I -u -c "$HOSTLINE_PY
while True:
    c = sys.stdin.readline()
    if not c or c.strip() == 'q':
        break
    c = c.strip()
    m = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
    t = time.time_ns()
    if c == 'c':
        print('CLK', m, t, flush=True)
    elif c in ('h', 'hd'):
        print(line(m, t, c == 'hd'), flush=True)
    else:
        print('ERR', c, flush=True)" ;;
stopreq)
	if [ "${2:-}" = check ]; then
		[ $# = 3 ] || { echo "usage: $0 stopreq check RUNID" >&2; exit 2; }
		[[ $3 =~ $RUNID_RE ]] || { echo "local-host.sh stopreq check: bad run id '$3'" >&2; exit 2; }
		cd "$LOGS" || exit 3
		f=pubbench-$3
		for k in job.pgid qemu.pid; do n=none; [ -e "$f-$k" ] && { read -r n < "$f-$k" || n=unreadable; }; echo "PUBBENCH-ALIVE $k recorded ${n:-empty}"; done
		if [ ! -e "$f.live" ]; then echo "PUBBENCH-ALIVE live none"; elif ( exec 8< "$f.live" && flock -xn 8 ); then echo "PUBBENCH-ALIVE live free"; else echo "PUBBENCH-ALIVE live held"; fi
		echo PUBBENCH-ALIVE-END
		exit 0
	fi
	[ $# = 2 ] || { echo "usage: $0 stopreq RUNID" >&2; exit 2; }
	[[ $2 =~ $RUNID_RE ]] || { echo "local-host.sh stopreq: bad run id '$2'" >&2; exit 2; }
	touch "$LOGS/pubbench-$2.stopreq" ;;
*) echo "usage: $0 run|logs|probe|clockd|stopreq ..." >&2; exit 2 ;;
esac
