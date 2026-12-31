#!/bin/bash
# SPDX-License-Identifier: GPL-2.0
# step 5: the live rows on the bench host (PUBBENCH_HOST=local), at nice 19 ionice -c3 (QEMU keeps the caller's niceness, R3).
# Run each as its own setsid job.  Each prints SELFTEST-ROW <row>: PASS|FAIL|SETUP-FAIL (...).
#   benchlive.sh L1   an idle guest (the arm 1 smoke's boot with pub_l1=IDLE_S: tests/pubbench/bench-run.sh idles, then reads 1 GiB
#                     from vda, then ends as a SETUP-FAIL, not a run) while this job writes 1 GiB (dd oflag=direct, random data, a
#                     NOCOW directory: btrfs neither compresses nor caches it) to a file on /home.  pubbench.py l1 judges the HOSTV
#                     samples at the marks: the idle window's F >= 0.9 GiB; the read window's F <= 5 % of QEMU's bytes.
#   benchlive.sh L2   a `cp --reflink=never` copy of disk.img (same directory, so NOCOW too) given as the disk (PUBBENCH_DISK) must
#                     stop STOP-IDENTITY before QEMU: the run's result line says STOP-IDENTITY, remote-run.sh's line names the copy
#                     and the extent sha, and run.sh never started (no -runsh.log).  The copy is deleted by its exact name.
# Each run's records go to logs/<round>-L1.csv / -L2.csv (--csv), never into the bench host smoke CSV.
set -u
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../.." && pwd)
LOGS=$ROOT/logs
R=${BENCH_ROUND:-benchlive}
PY="python3 -I $HERE/pubbench.py"
DISK=$ROOT/bench-disk/disk.img
PIN=$(sed -n 's/^disk_extents_sha256=\([0-9a-f]\{64\}\)$/\1/p' "$HERE/BENCH.pins")
IDLE_S=${BENCHLIVE_IDLE_S:-120}
export PUBBENCH_HOST=local
mono() { python3 -I -c 'import time; print(time.monotonic_ns())'; }
row() { echo "SELFTEST-ROW $1: $2"; }

# the run's id from its driver output ("PUBBENCH-RUN <id> ...")
runid_of() { sed -n 's/^PUBBENCH-RUN \(pb-[^ ]*\) arm=.*/\1/p' "$1" | head -1; }

l1() {
    local dir=$ROOT/.tmp-harness/localport-l1 f out=$LOGS/$R-L1-run.log rec=$LOGS/$R-L1-dd.txt pid rid glog="" i t0 t1 rc nb
    [ -n "$PIN" ] || { row L1 "SETUP-FAIL (no disk_extents_sha256 pin in BENCH.pins)"; return 1; }
    "$HERE/benchdisk.sh" check "$DISK" "$PIN" l1-pre || { row L1 "SETUP-FAIL (disk.img does not match its pin)"; return 1; }
    mkdir -p "$dir" && chattr +C "$dir" && lsattr -d "$dir" | cut -d' ' -f1 | grep -q C \
        || { row L1 "SETUP-FAIL (cannot make the NOCOW directory $dir)"; return 1; }
    f=$dir/l1-write.bin
    [ ! -e "$f" ] || { row L1 "SETUP-FAIL ($f exists already)"; return 1; }
    : > "$rec"
    nice -n 19 ionice -c3 $PY run 1 smoke 0 --smoke --arm-cmdline-extra "pub_l1=$IDLE_S" --runid-suffix l1 --timeout 1200 \
        --csv "$LOGS/$R-L1.csv" > "$out" 2>&1 < /dev/null &
    pid=$!
    echo "L1: driver pid $pid, log $out"
    # wait (at most 1500 s, while the driver lives) for the guest's idle mark in its run log
    for i in $(seq 1 1500); do
        rid=$(runid_of "$out")
        if [ -n "$rid" ] && [ -z "$glog" ]; then
            glog=$(ls "$LOGS"/pubbench-"$rid"-[0-9]*.log 2> /dev/null | head -1)
        fi
        [ -n "$glog" ] && grep -q '^PUBBENCH-HOSTV .* tag=l1.idle.start ' "$glog" && break
        kill -0 $pid 2> /dev/null || break
        sleep 1
    done
    if [ -z "$glog" ] || ! grep -q '^PUBBENCH-HOSTV .* tag=l1.idle.start ' "$glog"; then
        wait $pid
        row L1 "SETUP-FAIL (the guest never reached its idle mark: run ${rid:-none}, log ${glog:-none}; $(tail -3 "$out" | tr '\n' '|' | cut -c1-300))"
        return 1
    fi
    sleep 3
    t0=$(mono)
    timeout --foreground 100 nice -n 19 ionice -c3 dd if=/dev/urandom of="$f" bs=1M count=1024 oflag=direct conv=fsync status=none
    rc=$?
    t1=$(mono)
    nb=$(stat -c %s "$f" 2> /dev/null || echo 0)
    rm -f "$f"
    echo "L1-DD t0_ns=$t0 t1_ns=$t1 bytes=$nb rc=$rc" | tee "$rec"
    wait $pid
    echo "L1: driver ended rc=$?; guest log $glog"
    grep -E '^PUBBENCH-HOSTV .* tag=l1\.|^PUBBENCH-L1-MARK|^\[l1\]|^PUBBENCH-NICE |^PUBBENCH-HOLD ' "$glog" | cut -c1-400
    local v rcv
    v=$($PY l1 "$glog" "$rec"); rcv=$?
    echo "$v"
    case $rcv in
    0) row L1 "PASS ($(echo "$v" | grep -v '^PUBBENCH-L1 ok$' | sed 's/^PUBBENCH-L1 //' | tr '\n' ';'))" ;;
    1) row L1 "FAIL ($(echo "$v" | sed 's/^PUBBENCH-L1 //' | tr '\n' ';'))"; return 1 ;;
    *) row L1 "SETUP-FAIL ($(echo "$v" | sed 's/^PUBBENCH-L1 //' | tr '\n' ';'))"; return 1 ;;
    esac
}

l2() {
    local copy=$ROOT/bench-disk/disk-l2copy.img out=$LOGS/$R-L2-run.log rid sha rc res why=""
    [ -n "$PIN" ] || { row L2 "SETUP-FAIL (no disk_extents_sha256 pin in BENCH.pins)"; return 1; }
    "$HERE/benchdisk.sh" check "$DISK" "$PIN" l2-pre || { row L2 "SETUP-FAIL (disk.img itself does not match its pin)"; return 1; }
    [ ! -e "$copy" ] || { row L2 "SETUP-FAIL ($copy exists already; not overwritten)"; return 1; }
    trap 'rm -f "'"$copy"'"' EXIT
    nice -n 19 ionice -c3 cp --reflink=never "$DISK" "$copy" || { row L2 "SETUP-FAIL (cp --reflink=never failed)"; return 1; }
    [ "$(stat -c %s "$copy")" = "$(stat -c %s "$DISK")" ] || { row L2 "SETUP-FAIL (the copy's size differs)"; return 1; }
    lsattr "$copy"
    sha=$("$HERE/benchdisk.sh" extents "$copy" | sed -n 's/^PUBBENCH-DISK-EXTENTS n=\([0-9]*\) sha256=\([0-9a-f]*\)$/n=\1 sha256=\2/p')
    echo "L2: the copy's extents $sha (pin $PIN)"
    case $sha in *"sha256=$PIN") row L2 "SETUP-FAIL (the copy has the pinned extent list: no identity to test)"; return 1 ;; "") row L2 "SETUP-FAIL (no extent list of the copy)"; return 1 ;; esac
    PUBBENCH_DISK=$copy nice -n 19 ionice -c3 $PY run 1 smoke 0 --smoke --runid-suffix l2 --timeout 900 --csv "$LOGS/$R-L2.csv" > "$out" 2>&1 < /dev/null
    rc=$?
    rid=$(runid_of "$out")
    res=$(grep "^PUBBENCH-RESULT-RUN $rid " "$out")
    echo "L2: driver rc=$rc run $rid"
    echo "$res"
    grep -h 'PUBBENCH-STOP-IDENTITY\|PUBBENCH-DISK-EXTENTS' "$LOGS/pubbench-$rid-remote.log" 2> /dev/null
    case $res in *" STOP-IDENTITY: "*"PUBBENCH-STOP-IDENTITY start disk=$copy "*"(not an attempt)") ;; *) why="$why result line '$res';" ;; esac
    grep -q "^PUBBENCH-STOP-IDENTITY start disk=$copy .*sha256=" "$LOGS/pubbench-$rid-remote.log" 2> /dev/null || why="$why no extent-sha STOP-IDENTITY line in the remote log;"
    [ ! -e "$LOGS/pubbench-$rid-runsh.log" ] || why="$why run.sh started (logs/pubbench-$rid-runsh.log exists);"
    ls "$LOGS"/pubbench-"$rid"-[0-9]*.log > /dev/null 2>&1 && why="$why a guest log exists;"
    rm -f "$copy"
    trap - EXIT
    [ ! -e "$copy" ] || why="$why the copy is still there;"
    [ -z "$why" ] && row L2 "PASS (${res#PUBBENCH-RESULT-RUN }; no run.sh, no guest log; copy deleted)" || { row L2 "FAIL ($why)"; return 1; }
}

case ${1:-} in
L1) l1 ;;
L2) l2 ;;
*) echo "usage: $0 L1|L2" >&2; exit 2 ;;
esac
