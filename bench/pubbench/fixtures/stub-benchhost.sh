#!/bin/bash
# SPDX-License-Identifier: GPL-2.0
# stub-benchhost.sh: a stand-in for the bench-host script in the PRODHOOKS row.  The row points pubbench.py's
# SH_BENCHHOST here in-process; production code has no knob for it.  It reaches no host.  Each call appends one line
# "BENCH_LANE=<lane> <argv>" to $PUBBENCH_STUB_DIR/calls and answers from files in that directory:
#   run <command naming hostgate.sh>    prints hostgate.out (default "HOSTGATE PASS"), exits with hostgate.rc (default 0)
#   run <command naming remote-run.sh>  prints run.out; then, if run.sleep exists, becomes `sleep <run.sleep>` (so the process the
#                                       driver stops is this one, nothing is left behind), else exits with run.rc (default 0)
#   probe [disk]                        prints probe.out (default: a sample within the host gate's limits)
#   stopreq check RUNID                 prints check.out (default: the run's live lock free), exit 0
#   stopreq RUNID                       exits with stopreq.rc (default 0)
#   clockd                              answers each request with a line that is no sample (the run has no clock samples) until
#                                       `q` or EOF; logs: exit 0 (no log comes back)
set -u
D=${PUBBENCH_STUB_DIR:?the PRODHOOKS row sets PUBBENCH_STUB_DIR}
printf 'BENCH_LANE=%s %s\n' "${BENCH_LANE:-}" "$*" >> "$D/calls"
ans() { if [ -f "$D/$1" ]; then cat "$D/$1"; else printf '%s\n' "$2"; fi; }
rc_of() { if [ -f "$D/$1" ]; then cat "$D/$1"; else echo 0; fi; }
case ${1:-} in
run)
	case ${2:-} in
	*hostgate.sh*) ans hostgate.out "HOSTGATE PASS"; exit "$(rc_of hostgate.rc)" ;;
	*remote-run.sh*)
		[ -f "$D/run.out" ] && cat "$D/run.out"
		[ -f "$D/run.sleep" ] && exec sleep "$(cat "$D/run.sleep")"
		exit "$(rc_of run.rc)" ;;
	*) exit 2 ;;
	esac ;;
probe) ans probe.out "HOST=benchhost 1000000000 1798243200000000000 0.50 33554432 8388608 0 0 200 100" ;;
stopreq)
	if [ "${2:-}" = check ]; then
		ans check.out $'PUBBENCH-ALIVE live free\nPUBBENCH-ALIVE-END'
	else
		exit "$(rc_of stopreq.rc)"
	fi ;;
clockd) while read -r req; do [ "$req" = q ] && exit 0; echo "STUB-NO-CLOCK $req"; done ;;
logs) exit 0 ;;
*) exit 2 ;;
esac
