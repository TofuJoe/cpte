#!/bin/sh
# SPDX-License-Identifier: GPL-2.0
# G (the bench host, PUBBENCH_HOST=local only): the disk gate around the workload's guest script.  remote-run.sh stages this
# file as /test/run.sh and bench/tests/pubbench/run.sh, unchanged, as /test/pubbench-run.sh, with /test/latb (latb.c,
# static); the remote bench host stage is untouched (its initramfs content stays the PUBLIC.pins one).  busybox sh.
#   pre:
#     8 KiB randread 20 s QD1 O_DIRECT on /dev/vda (raw, read-only): p50 <= 300 us, p99 <= 500 us, p99.9 <= 5000 us;
#     64 KiB randread 20 s on /dev/vda: INFO;
#     64 KiB QD1 O_DIRECT sequential write of a new 1 GiB file in /data (vda mounted as ext4 here; raw vda holds the template
#     and is never written): >= 120 MiB/s.  The file is then deleted and /data unmounted cleanly (umount, then sync); the
#     main script mounts /dev/vda at /data again (checked below: its mount line must be there, and /data must be unmounted).
#     Any limit missed: "SETUP-FAIL: pubbench disk gate pre: ..." and the run ends before set-up; it is not an attempt.
#   then: the main script (B0, phases 1-5 and its end-of-run checks); its exit code is this script's.
#   post: 8 KiB and 64 KiB randread on /dev/vda after it, so after phase 5; the 8 KiB line PASS iff p99 <= 500 us (V3 of
#     pubbench.py validity).  No write after phase 5 (the disk may be full).
# Lines: PUBBENCH-pre|post bs=8192 n=<n> p50_us=<us> p99_us=<us> p999_us=<us> PASS|FAIL
#        PUBBENCH-pre|post bs=65536 n=.. p50_us=.. p99_us=.. p999_us=.. INFO                 (never judged)
#        PUBBENCH-pre bs=65536 write MiBps=<MiB/s> PASS|FAIL
#        PUBBENCH--TIME pre|post s=<seconds>
# latb output that is not exactly one well-formed LATB line gives n=none ... FAIL (INFO for the 64 KiB read) or MiBps=none FAIL.
# `sh bench-run.sh judge pre|post r8192|r65536|w65536` reads latb's output on stdin and prints the one line (selftest rows).
# Gate-only boot (pubbench.py run --gate-only: pub_gateonly=1 on the command line): the pre gate, then
# "PUBBENCH-GATE-ONLY end pre=PASS|FAIL" and power off; the workload's script never runs, so it is never a run.
# probe boot (pubbench.py probe: pub_gateonly=1 pub_probe=<P>): after the gate line, three parts of P s each, every one
# announced by `PUBBENCH-CLK probe.<part>.start <guest ns>` (the host's benchfilt.py switches the slice in four blocks A B B A from
# that line) and ended by `...end`:  busy (one spin loop on vCPU 0), bursts (1 ms of spin every 100 ms on vCPU 0), io (latb 8 KiB
# random read QD1 on /dev/vda in rounds).  Then `PUBBENCH-PROBE end gate=<PASS|FAIL>`; the gate verdict is recorded, not judged.
set -u
DEV=/dev/vda
GATE_S=20
WRITE_S=60
WRITE_MIB=1024
WFILE=/data/pubbench-diskgate-write.bin

# judge PHASE KIND < latb output: one PUBBENCH-line
judge() {
    awk -v ph="$1" -v kind="$2" '
        BEGIN {
            num = "^[0-9]+(\\.[0-9]+)?$"
            mode = (kind == "w65536") ? "seqwrite1" : "randread"; bs = (kind == "r8192") ? 8192 : 65536
        }
        $1 == "LATB" {
            n = substr($4, 3); p50 = substr($6, 5); p99 = substr($7, 5); p999 = substr($8, 6); mb = substr($11, 7)
            if (NF == 11 && $2 == mode && $3 == "bs=" bs && $10 == "us" && $4 ~ /^n=/ && $6 ~ /^p50=/ && $7 ~ /^p99=/ &&
                $8 ~ /^p999=/ && $11 ~ /^MiBps=/ && n ~ /^[0-9]+$/ && n + 0 >= 1 && p50 ~ num && p99 ~ num && p999 ~ num && mb ~ num) {
                k++; N = n; P50 = p50; P99 = p99; P999 = p999; MB = mb
            } else bad = 1
        }
        END {
            good = (k == 1 && !bad)
            if (kind == "w65536") {
                if (good) printf "PUBBENCH-DISKGATE %s bs=65536 write MiBps=%s %s\n", ph, MB, (MB + 0 >= 120) ? "PASS" : "FAIL"
                else printf "PUBBENCH-DISKGATE %s bs=65536 write MiBps=none FAIL\n", ph
                exit
            }
            if (!good) {
                printf "PUBBENCH-DISKGATE %s bs=%s n=none p50_us=none p99_us=none p999_us=none %s\n", ph, bs, (bs == 8192) ? "FAIL" : "INFO"
                exit
            }
            if (bs != 8192) v = "INFO"
            else if (ph == "pre") v = (P50 + 0 <= 300 && P99 + 0 <= 500 && P999 + 0 <= 5000) ? "PASS" : "FAIL"
            else v = (P99 + 0 <= 500) ? "PASS" : "FAIL"
            printf "PUBBENCH-DISKGATE %s bs=%s n=%s p50_us=%s p99_us=%s p999_us=%s %s\n", ph, bs, N, P50, P99, P999, v
        }'
}

if [ "${1:-}" = judge ]; then
    case "${2:-}:${3:-}" in pre:r8192|pre:r65536|pre:w65536|post:r8192|post:r65536) ;; *) echo "usage: $0 judge pre|post r8192|r65536|w65536" >&2; exit 2 ;; esac
    judge "$2" "$3"
    exit 0
fi

GFAIL=
# probe PHASE KIND CMD...: runs latb, prints its output with a prefix and the judged line; a line not ending in PASS/INFO goes to GFAIL
probe() {
    ph=$1; kind=$2; shift 2
    out=$("$@" 2>&1)
    echo "$out" | sed 's/^/[diskgate] latb: /'
    line=$(echo "$out" | judge "$ph" "$kind")
    echo "$line"
    case "$line" in *" PASS"|*" INFO") ;; *) GFAIL="$GFAIL; ${line#PUBBENCH-DISKGATE }" ;; esac
}

now() { cut -d' ' -f1 /proc/uptime; }

# gate_write: mount, write the 1 GiB file, delete it, umount, sync.  Any step that fails is a FAIL of the write limit.
gate_write() {
    mkdir -p /data
    if ! mount -t ext4 /dev/vda /data; then
        echo "PUBBENCH-DISKGATE pre bs=65536 write MiBps=none FAIL"; GFAIL="$GFAIL; write gate: cannot mount /dev/vda at /data"; return
    fi
    if : > "$WFILE"; then
        probe pre w65536 /test/latb "$WFILE" seqwrite1 65536 "$WRITE_S" "$WRITE_MIB"
        sz=$(stat -c %s "$WFILE" 2>/dev/null || echo none)
        echo "[diskgate] write file size $sz bytes (want $((WRITE_MIB * 1048576)))"
        [ "$sz" = $((WRITE_MIB * 1048576)) ] || GFAIL="$GFAIL; write gate: the file holds $sz bytes, not $WRITE_MIB MiB"
    else
        echo "PUBBENCH-DISKGATE pre bs=65536 write MiBps=none FAIL"; GFAIL="$GFAIL; write gate: cannot create $WFILE"
    fi
    rm -f "$WFILE" || GFAIL="$GFAIL; write gate: cannot delete $WFILE"
    umount /data || GFAIL="$GFAIL; write gate: umount /data failed"
    sync
    ! grep -q ' /data ' /proc/mounts || GFAIL="$GFAIL; write gate: /data is still mounted"
}

[ -x /test/latb ] || { echo "SETUP-FAIL: pubbench disk gate: /test/latb is missing"; exit 1; }
[ -b "$DEV" ] || { echo "SETUP-FAIL: pubbench disk gate: no block device $DEV"; exit 1; }
grep -q '^mount -t ext4 /dev/vda /data ' /test/pubbench-run.sh \
    || { echo "SETUP-FAIL: pubbench disk gate: /test/pubbench-run.sh has no 'mount -t ext4 /dev/vda /data' line (the write gate unmounts /data)"; exit 1; }
# The L1 live row (selftest.sh benchlive L1) boots with pub_l1=S: the guest idles S s (the host writes 1 GiB meanwhile), then
# reads 1 GiB from vda (O_DIRECT), each window between two PUBBENCH-L1-MARK lines (benchfilt.py samples at each), and ends as a
# SETUP-FAIL (not a run).  Without pub_l1= on the command line this block does nothing.
L1=$(for w in $(cat /proc/cmdline); do case $w in pub_l1=*) echo "${w#pub_l1=}" ;; esac; done)
GONLY=$(for w in $(cat /proc/cmdline); do case $w in pub_gateonly=1) echo 1 ;; esac; done)
PROBE=$(for w in $(cat /proc/cmdline); do case $w in pub_probe=*) echo "${w#pub_probe=}" ;; esac; done)
if [ -n "$L1" ]; then
    echo "PUBBENCH-L1-MARK idle.start"
    sleep "$L1"
    echo "PUBBENCH-L1-MARK idle.end"
    sleep 2
    echo "PUBBENCH-L1-MARK read.start"
    dd if="$DEV" of=/dev/null bs=1M count=1024 iflag=direct 2>&1 | sed 's/^/[l1] dd: /'
    echo "PUBBENCH-L1-MARK read.end"
    sleep 2
    echo "SETUP-FAIL: pubbench L1 live row boot (pub_l1=$L1, not a run)"
    exit 1
fi
# probe_run P: the three parts of P s each (busy, bursts, io), see the header
probe_run() {
    ps=$1
    for part in busy bursts io; do
        echo "PUBBENCH-CLK probe.$part.start $(awk '{ printf "%.0f", $1 * 1000000000 }' /proc/uptime)"
        case $part in
        busy) /test/latb - busy 0 "$ps" ;;
        bursts) /test/latb - burst 0 "$ps" ;;
        io)
            end=$(awk -v p="$ps" '{ printf "%.2f", $1 + p }' /proc/uptime)
            while :; do
                r=$(awk -v e="$end" '{ r = e - $1; printf "%.2f", (r > 20) ? 20 : r }' /proc/uptime)
                [ "$(awk -v r="$r" 'BEGIN { print (r > 0.05) }')" = 1 ] || break
                /test/latb "$DEV" randread 8192 "$r" | sed 's/^/[probe] io: /'
            done ;;
        esac
        echo "PUBBENCH-CLK probe.$part.end $(awk '{ printf "%.0f", $1 * 1000000000 }' /proc/uptime)"
        sleep 2
    done
    echo "PUBBENCH-PROBE end gate=$([ -z "$GFAIL" ] && echo PASS || echo FAIL)"
}
t0=$(now)
probe pre r8192 /test/latb "$DEV" randread 8192 "$GATE_S"
probe pre r65536 /test/latb "$DEV" randread 65536 "$GATE_S"
gate_write
echo "PUBBENCH-DISKGATE-TIME pre s=$(awk -v a="$t0" -v b="$(now)" 'BEGIN { printf "%.1f", b - a }')"
if [ -n "$GONLY" ]; then
    echo "PUBBENCH-GATE-ONLY end pre=$([ -z "$GFAIL" ] && echo PASS || echo "FAIL: ${GFAIL#; }")"
    [ -n "$PROBE" ] && probe_run "$PROBE"
    exit 0
fi
[ -z "$GFAIL" ] || { echo "SETUP-FAIL: pubbench disk gate pre: ${GFAIL#; }"; exit 1; }
sh /test/pubbench-run.sh
rc=$?
t0=$(now)
GFAIL=
probe post r8192 /test/latb "$DEV" randread 8192 "$GATE_S"
probe post r65536 /test/latb "$DEV" randread 65536 "$GATE_S"
echo "PUBBENCH-DISKGATE-TIME post s=$(awk -v a="$t0" -v b="$(now)" 'BEGIN { printf "%.1f", b - a }')"
exit $rc
