#!/bin/bash
# SPDX-License-Identifier: GPL-2.0
# remote-run.sh RUNID ARM CASE BLOCK SEED TIMEOUT      (runs on the remote bench host, started by `the bench-host script run`, cwd <checkout>)
# remote-run.sh mkimage                                 make the 16 GiB ext4 template (R4)
# remote-run.sh hostdisk PATH                           print the PUBBENCH-VER host_disk line for the disk under PATH
# remote-run.sh hostcpu PIDFILE DISK                    print one PUBBENCH-HOSTCPU line (PIDFILE may name no process; DISK may be none)
# remote-run.sh watchtest LOGDIR RUNID SECONDS          test entry (selftest.sh, row WATCH): `sleep SECONDS` is the job, the real watch loop runs
# Exit codes: 0 the job ended, 2 setup failure, 4 repeat start, 5 D2 abort (MemAvailable), 6 EARLY stop request.
#
# One PUBBENCH guest.  Writes logs/pubbench-RUNID*.log/.clk/-remote.log on the remote bench host; pubbench.py fetches them with
# `the bench-host script logs`.  Env: PUBBENCH_CMDLINE_EXTRA (words replacing the arm's same-named kernel parameters; the R6-INERT
# counter-case boots arm 1 with cpte=on), SMOKE_MEM (MiB, smoke only).
# (trial, not for merge): PUBBENCH_LANE (letters/digits; default pubbench: the lane tree <kernel-tree>, and
# the checkout this script runs from is <checkout>), PUBBENCH_KBUILD ([A-Za-z0-9-]+: the build dir of the bzImage),
# PUBBENCH_BZ_SHA (64 hex), PUBBENCH_KSHA (12 hex, EXPECT_KERNEL).  their defaults come from PUBLIC.pins next to this
# script (kbuild, bzimage_sha256, kernel_commit's first 12 hex); an env value overrides; a PENDING pin with no override is a
# SETUP-FAIL before anything of the run.  `remote-run.sh pins` prints the values a run would use.
# PUBBENCH_PR_SHA and PUBBENCH_TPL_SHA (64 hex; default PUBLIC.pins provisioner_sha256 and template_sha256): `set run` passes the
# SET line's provisioner and template pins, so a set with other pins checks those.  PUBBENCH_START_BY (decimal ns of
# this host's CLOCK_MONOTONIC): amendment 5, "the attempt starts within 120 s of the PASS"; a later start (the bench-host script's LIMITS wait, an ssh
# retry) is a SETUP-FAIL before QEMU (exit 2: the set driver's NOSTART, nothing runs).  Both clocks are this host's.
#
# What it does, in order: (1) the lock dir (the bench-host script's ssh retry can re-run the command after a dropped connection; a
# second start of the same RUNID refuses), (2) sha256 of the kit's bzImage and provisioner against the design's, (3) a
# stage dir with the test files and the provisioner, (4) run.sh PUBBENCH=1 in its own session and group, bounded by
# `timeout --foreground`, (5) a 10 s watch that stops the group when MemAvailable falls under 6 GiB (D2: another project must not lose
# memory to the benchmark; exit 5) or when the driver asked for an early stop by creating $LOGS/pubbench-$RUNID.stopreq
# (`the bench-host script stopreq`; a host-side rule is certain; exit 6), (6) cleanup of this script's own files by exact name.
# The group is stopped only by the pid this script recorded for its own setsid job.
# from (1) on, this script holds an flock on $LOGS/pubbench-$RUNID.live (fd 8, inherited by the guest job), so
# `the bench-host script stopreq check RUNID` can tell from outside the sandbox whether the run still lives (hold_live below).
set -u

ROOT=$HOME/bench-root
# the public kernel's and the artefacts' values live only in PUBLIC.pins (R3); pin_of KEY prints its value (empty if
# the file or the key is missing)
PINS=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/PUBLIC.pins
# PUBBENCH_HOST=local (pubbench.py through local-host.sh on the bench host) reads BENCH.pins instead, and adds R1 (the in-place
# NOCOW disk and its extent pin), R3 (bench_node, QEMU at the caller's niceness), R4 (the BENCH hold, HOLD_TIMED=bench), G (the
# guest's disk gate: bench-run.sh, latb) and the 32 GB D2 watch.  Unset or the remote bench host: the remote bench host path, unchanged.
BENCH_LOCAL=""
case ${PUBBENCH_HOST:-benchhost} in
benchhost) ;;
local) BENCH_LOCAL=1; PINS=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/BENCH.pins ;;
*) echo "PUBBENCH: SETUP-FAIL PUBBENCH_HOST=$PUBBENCH_HOST: want local or benchhost"; exit 2 ;;
esac
pin_of() { sed -n "s/^$1=//p" "$PINS" 2>/dev/null | head -1; }
KC=$(pin_of kernel_commit)
BZ_SHA=${PUBBENCH_BZ_SHA:-$(pin_of bzimage_sha256)}
KBUILD=${PUBBENCH_KBUILD:-$(pin_of kbuild)}
KSHA=${PUBBENCH_KSHA:-${KC:0:12}}
LANE=${PUBBENCH_LANE:-pubbench}
PR_SHA=${PUBBENCH_PR_SHA:-$(pin_of provisioner_sha256)}
TEMPLATE=$ROOT/images/pubbench-ext4-16g.img
# the template's sha256 (made once by `mkimage`, checked on every run: a run on another disk image is not a run)
TPL_SHA=${PUBBENCH_TPL_SHA:-$(pin_of template_sha256)}
START_BY=${PUBBENCH_START_BY:-}
# pins_used: a SETUP-FAIL (exit 2) for each default taken from PUBLIC.pins that is PENDING or missing (no env override)
pins_used() {
    local p n v
    for p in "bzimage_sha256:${PUBBENCH_BZ_SHA:-}" "kbuild:${PUBBENCH_KBUILD:-}" "kernel_commit:${PUBBENCH_KSHA:-}" \
             "provisioner_sha256:${PUBBENCH_PR_SHA:-}" "template_sha256:${PUBBENCH_TPL_SHA:-}"; do
        n=${p%%:*}
        [ -z "${p#*:}" ] || continue
        v=$(pin_of "$n")
        [ "$v" != PENDING ] || { echo "PUBBENCH: SETUP-FAIL pin $n PENDING"; exit 2; }
        [ -n "$v" ] || { echo "PUBBENCH: SETUP-FAIL pin $n missing in $PINS"; exit 2; }
    done
    [ -n "$BENCH_LOCAL" ] || return 0
    # the local run's own pins (no env override)
    for n in kernel_source provisioner_src bench_node disk_extents_sha256 qemu_sha256; do
        v=$(pin_of "$n")
        [ "$v" != PENDING ] || { echo "PUBBENCH: SETUP-FAIL pin $n PENDING"; exit 2; }
        [ -n "$v" ] || { echo "PUBBENCH: SETUP-FAIL pin $n missing in $PINS"; exit 2; }
    done
}

if [ "${1:-}" = pins ]; then          # remote-run.sh pins   (the values a run would use, after the env overrides)
    echo "PUBBENCH-PINS kbuild=$KBUILD bz_sha=$BZ_SHA ksha=$KSHA pr_sha=$PR_SHA tpl_sha=$TPL_SHA"
    [ -z "$BENCH_LOCAL" ] || echo "PUBBENCH-PINS-LOCAL pins=$PINS kernel_source=$(pin_of kernel_source) provisioner_src=$(pin_of provisioner_src) bench_node=$(pin_of bench_node) disk_extents_sha256=$(pin_of disk_extents_sha256) qemu_sha256=$(pin_of qemu_sha256) disk=${PUBBENCH_DISK:-$ROOT/bench-disk/disk.img}"
    exit 0
fi
D2_KB=$((6 * 1048576))
if [ -n "$BENCH_LOCAL" ]; then
    # /V5: the D2 watch stops the run when MemAvailable < 32 GB, MEM_FREE_MIN_KB of this host's file (the host rules)
    D2_KB=$(sed -n 's/^MEM_FREE_MIN_KB=\([0-9][0-9]*\)$/\1/p' "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/hosts/$(hostname -s).conf" 2>/dev/null | head -1)
    [ -n "$D2_KB" ] || { echo "PUBBENCH: SETUP-FAIL no MEM_FREE_MIN_KB in harness/hosts/$(hostname -s).conf"; exit 2; }
fi

# check_sha FILE WANT NAME: print PUBBENCH-SHA NAME <sha256 of FILE>; a different sha is SETUP-FAIL (exit 2).  nice 19:
# the template is 16 GiB and this runs before the boot, on every run.
check_sha() {
    local got
    got=$(nice -n 19 sha256sum "$1" 2>/dev/null | cut -d' ' -f1)
    echo "PUBBENCH-SHA $3 ${got:-unreadable}"
    [ "$got" = "$2" ] || { echo "PUBBENCH: SETUP-FAIL $3 sha256 differs (want $2)"; exit 2; }
}

if [ "${1:-}" = checksha ]; then      # remote-run.sh checksha FILE WANT [NAME]   (selftest.sh)
    check_sha "${2:?usage: remote-run.sh checksha FILE WANT [NAME]}" "${3:?}" "${4:-file}"
    exit 0
fi

# one line of the host's CPU counters and QEMU's own CPU ticks; pubbench.py derives the CPU the rest of the
# host used (its D1) and the iowait of D7.  Comma-separated /proc/stat fields user,nice,system,idle,iowait,irq,softirq,steal;
# qemu=none while QEMU has not started or has gone.  dsk=<name>:<every numeric field of that disk's /proc/diskstats
# line> (11, 15 or 17 by kernel; information, no rule), dsk=none without a disk or a line.
HOSTCPU_PY='import os, sys, time
t = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
f = open("/proc/stat").readline().split()[1:9]
q = "none"
try:
    pid = int(open(sys.argv[1]).read().split()[0])
    st = open("/proc/%d/stat" % pid).read()
    w = st[st.rindex(")") + 2:].split()
    q = str(int(w[11]) + int(w[12]))
except (OSError, ValueError, IndexError):
    pass
d = "none"
try:
    for l in open("/proc/diskstats"):
        w = l.split()
        if len(sys.argv) > 2 and len(w) >= 14 and w[2] == sys.argv[2]:
            d = sys.argv[2] + ":" + ",".join(str(int(x)) for x in w[3:])
            break
except (OSError, ValueError):
    pass
print("PUBBENCH-HOSTCPU t_ns=%d cpu=%s qemu=%s hz=%d dsk=%s" % (t, ",".join(f), q, os.sysconf("SC_CLK_TCK"), d))'
HOSTDISK=none
hostcpu() { python3 -c "$HOSTCPU_PY" "${QPF:-/nonexistent}" "$HOSTDISK" 2>&1; }

# watch_loop: the 10 s watch of the guest job group $PG (uses LOGS RUNID D2_KB STOPREQ; sets t0 and abort).  D2: MemAvailable under
# D2_KB stops the group (abort=D2).  the driver's stop request file stops it too (abort=EARLY), after the D2 check.  The
# group is stopped only by the pid recorded for this script's own setsid job.
STOPREQ=""
watch_loop() {
    t0=$SECONDS; abort=""
    hostcpu
    while [ -d "/proc/$PG" ]; do
        for _ in 1 2 3 4 5 6 7 8 9 10; do [ -d "/proc/$PG" ] || break; sleep 1; done
        m=$(grep MemAvailable /proc/meminfo | tr -s ' ' | cut -d' ' -f2)
        if [ "${m:-0}" -lt "$D2_KB" ]; then
            echo "PUBBENCH-ABORT D2 MemAvailable ${m} kB < $D2_KB kB at $((SECONDS - t0)) s: stopping the guest job group $PG"
            abort=D2
            kill -- "-$PG"
            sleep 5
            break
        fi
        if [ -n "$STOPREQ" ] && [ -e "$STOPREQ" ]; then
            echo "PUBBENCH-ABORT EARLY request at $((SECONDS - t0)) s: stopping the guest job group $PG"
            abort=EARLY
            kill -- "-$PG"
            sleep 5
            break
        fi
        hostcpu
    done
}
# hold_live FILE: an exclusive flock on FILE through fd 8, taken once and never released by hand.  fd 8 is
# inherited by everything this script starts after it (the guest job, so run.sh and QEMU), and the lock lives as long as one
# of them holds it: the kernel drops it when the last one ends, also on SIGKILL or a reboot.  `the bench-host script stopreq check` reads
# it from outside the sandbox, where the recorded job.pgid / qemu.pid (PIDs of agent-sandbox.sh's PID namespace) name other
# processes.  FILE is left in place (an absent FILE means no run of that id got this far).
hold_live() {
    exec 8>> "$1" || { echo "PUBBENCH: SETUP-FAIL cannot open the live lock $1"; exit 2; }
    flock -xn 8 || { echo "PUBBENCH: SETUP-FAIL the live lock $1 is held by another process"; exit 2; }
}
# watch_exit: exit with the code of the abort cause (D2 5, EARLY 6, none 0)
watch_exit() { case ${abort:-} in D2) exit 5 ;; EARLY) exit 6 ;; esac; exit 0; }

if [ "${1:-}" = watchtest ]; then     # remote-run.sh watchtest LOGDIR RUNID SECONDS
    LOGS=${2:?usage: remote-run.sh watchtest LOGDIR RUNID SECONDS}; RUNID=${3:?}; SECS=${4:?}
    case $RUNID in *[!A-Za-z0-9._-]*|'') echo "PUBBENCH: bad run id"; exit 2 ;; esac
    case $SECS in ''|*[!0-9]*) echo "PUBBENCH: bad seconds"; exit 2 ;; esac
    [ -d "$LOGS" ] || { echo "PUBBENCH: no log dir $LOGS"; exit 2; }
    PIDS=$LOGS/pubbench.pids; JOB=$LOGS/pubbench-$RUNID-job.pgid; QPF=$LOGS/pubbench-$RUNID-qemu.pid
    STOPREQ=$LOGS/pubbench-$RUNID.stopreq; D2_KB=0; HOSTDISK=none
    hold_live "$LOGS/pubbench-$RUNID.live"
    rm -f "$JOB"
    setsid -f bash -c "echo \$\$ > '$JOB'; echo \$\$ >> '$PIDS'; exec sleep $SECS" > /dev/null 2>&1 < /dev/null
    for _ in $(seq 1 50); do [ -s "$JOB" ] && break; sleep 0.1; done
    PG=$(cat "$JOB" 2>/dev/null)
    [ -n "$PG" ] || { echo "PUBBENCH: SETUP-FAIL the test job did not start"; exit 2; }
    echo "PUBBENCH-JOB group $PG"
    watch_loop
    echo "PUBBENCH-JOB ended after $((SECONDS - t0)) s (box-time only)${abort:+ ABORT=$abort}"
    rm -f "$JOB" "$STOPREQ"
    watch_exit
fi

# host_disk_of PATH: the whole disk under PATH, no assumed name.  st_dev -> /sys/dev/block/MAJ:MIN; when that entry is missing
# (btrfs, overlay: an anonymous device) the df source -> /sys/class/block/NAME; a partition becomes its parent disk.
# Sets HD_NAME (or none), HD_DEV, HD_VIA (sysdev|df|none), HD_SRC.
host_disk_of() {
    local p=$1 d x
    HD_NAME=none; HD_VIA=none
    HD_DEV=$(stat -c '%Hd:%Ld' "$p" 2>/dev/null)
    HD_SRC=$(df --output=source "$p" 2>/dev/null | tail -1)
    x=""
    if [ -e "/sys/dev/block/$HD_DEV" ]; then
        x=$(readlink -f "/sys/dev/block/$HD_DEV"); HD_VIA=sysdev
    elif [ "${HD_SRC#/dev/}" != "$HD_SRC" ] && [ -e "/sys/class/block/${HD_SRC#/dev/}" ]; then
        x=$(readlink -f "/sys/class/block/${HD_SRC#/dev/}"); HD_VIA=df
    fi
    [ -n "$x" ] || return 0
    [ -e "$x/partition" ] && x=$(readlink -f "$x/..")
    d=$(basename "$x")
    [ -e "/sys/class/block/$d" ] && HD_NAME=$d || HD_VIA=none
}
host_disk_line() { host_disk_of "$1"; echo "PUBBENCH-VER host_disk $HD_NAME (path $1 dev ${HD_DEV:-none} via $HD_VIA source ${HD_SRC:-none})"; }

if [ "${1:-}" = hostdisk ]; then      # remote-run.sh hostdisk PATH   (selftest.sh, R-HOSTDISK)
    host_disk_line "${2:?usage: remote-run.sh hostdisk PATH}"
    exit 0
fi
if [ "${1:-}" = hostcpu ]; then       # remote-run.sh hostcpu PIDFILE DISK
    QPF=${2:?usage: remote-run.sh hostcpu PIDFILE DISK}; HOSTDISK=${3:-none}
    hostcpu
    exit 0
fi

if [ "${1:-}" = mkimage ]; then
    # R4: the data disk template.  A missing tool is SETUP-FAIL (no install).
    mk=$(command -v mkfs.ext4 || ls /sbin/mkfs.ext4 /usr/sbin/mkfs.ext4 2>/dev/null | head -1)
    [ -n "$mk" ] || { echo "PUBBENCH: SETUP-FAIL mkfs.ext4 is not installed on this host (no package installed)"; exit 2; }
    mkdir -p "$ROOT/images"
    if [ -e "$TEMPLATE" ]; then echo "PUBBENCH: $TEMPLATE exists already; not touched"; ls -ls "$TEMPLATE"; exit 0; fi
    truncate -s 16G "$TEMPLATE" || exit 1
    "$mk" -F -q -E lazy_itable_init=0,lazy_journal_init=0 "$TEMPLATE" || { echo "PUBBENCH: mkfs.ext4 failed"; exit 1; }
    echo "PUBBENCH-TEMPLATE $TEMPLATE"; ls -ls "$TEMPLATE"
    sha256sum "$TEMPLATE" | cut -c1-16 | sed 's/^/template sha256 prefix: /'
    exit 0
fi

RUNID=${1:?usage: remote-run.sh RUNID ARM CASE BLOCK SEED TIMEOUT}
ARM=${2:?}; CASE=${3:?}; BLOCK=${4:?}; SEED=${5:?}; TMO=${6:?}
pins_used      # a PENDING pin stops the run before the lock, a copy or a sha check
case $RUNID in *[!A-Za-z0-9._-]*|'') echo "PUBBENCH: bad run id"; exit 2 ;; esac
case $ARM in 1|2|3|4) ;; *) echo "PUBBENCH: bad arm"; exit 2 ;; esac
case $CASE in main|A|B|smoke) ;; *) echo "PUBBENCH: bad case"; exit 2 ;; esac
[[ $LANE =~ ^[A-Za-z0-9]+$ ]] || { echo "PUBBENCH: bad PUBBENCH_LANE"; exit 2; }
[[ $KBUILD =~ ^[A-Za-z0-9-]+$ ]] || { echo "PUBBENCH: bad PUBBENCH_KBUILD"; exit 2; }
[[ $BZ_SHA =~ ^[0-9a-f]{64}$ ]] || { echo "PUBBENCH: bad PUBBENCH_BZ_SHA"; exit 2; }
[[ $KSHA =~ ^[0-9a-f]{12}$ ]] || { echo "PUBBENCH: bad PUBBENCH_KSHA"; exit 2; }
[[ $PR_SHA =~ ^[0-9a-f]{64}$ ]] || { echo "PUBBENCH: bad PUBBENCH_PR_SHA"; exit 2; }
[[ $TPL_SHA =~ ^[0-9a-f]{64}$ ]] || { echo "PUBBENCH: bad PUBBENCH_TPL_SHA"; exit 2; }
[[ -z $START_BY || $START_BY =~ ^[0-9]{1,19}$ ]] || { echo "PUBBENCH: bad PUBBENCH_START_BY"; exit 2; }
LOGS=$ROOT/logs
REM=$LOGS/pubbench-$RUNID-remote.log
LOCK=$ROOT/.locks/pubbench-$RUNID.lock
PIDS=$LOGS/pubbench.pids
STOPREQ=$LOGS/pubbench-$RUNID.stopreq      # created by `the bench-host script stopreq`, watched by watch_loop, removed at cleanup
# another lane's job groups go to its own file, never into the pubbench lane's
[ "$LANE" = pubbench ] || PIDS=$LOGS/pubbench-$LANE.pids
mkdir -p "$ROOT/.locks" "$LOGS"
mkdir "$LOCK" 2>/dev/null || { echo "PUBBENCH: lock $LOCK exists: this is a repeat start of run $RUNID (an ssh retry); refusing"; exit 4; }
hold_live "$LOGS/pubbench-$RUNID.live"      # from here to the end of this script and of its guest job
STAGE=$ROOT/.tmp-harness/pubbench-stage-$RUNID
SCRATCH=$ROOT/.tmp-harness/pubbench-scratch-$RUNID
cleanup() {
    local f
    for f in "$STAGE/run.sh" "$STAGE/pubgen.c" "$STAGE/pubgen-gen.h" "$STAGE/cpte-provisioner" "$STAGE/pubbench-run.sh" "$STAGE/latb.c"; do rm -f "$f"; done
    rmdir "$STAGE" 2>/dev/null
    rmdir "$SCRATCH" 2>/dev/null || echo "PUBBENCH: scratch $SCRATCH left: $(ls -A "$SCRATCH" 2>&1 | tr '\n' ' ')"
    rmdir "$LOCK" 2>/dev/null
    rm -f "$STOPREQ"
}
trap cleanup EXIT
exec > >(tee -a "$REM") 2>&1
echo "PUBBENCH-REMOTE run=$RUNID arm=$ARM case=$CASE block=$BLOCK seed=$SEED timeout=$TMO host=${BENCH_LOCAL:+local}${BENCH_LOCAL:-benchhost} $(date -u +%FT%TZ)"
if [ -n "$START_BY" ]; then       # before anything of the run starts
    NOW_NS=$(python3 -c 'import time; print(time.clock_gettime_ns(time.CLOCK_MONOTONIC))')
    echo "PUBBENCH-START-BY now=$NOW_NS by=$START_BY"
    [[ $NOW_NS =~ ^[0-9]+$ ]] && (( NOW_NS <= START_BY )) || {
        echo "PUBBENCH: SETUP-FAIL start window: this run starts after the gate PASS + 120 s (A5.3; now $NOW_NS > $START_BY ns)"; exit 2; }
fi

BZ=$ROOT/build/$KBUILD/arch/x86/boot/bzImage
PR=$ROOT/pubbench-bin/cpte-provisioner
# the local run's provisioner is the pinned provisioner_src under <workdir>
[ -z "$BENCH_LOCAL" ] || PR=$ROOT/$(pin_of provisioner_src)
check_sha "$BZ" "$BZ_SHA" bzImage
check_sha "$PR" "$PR_SHA" cpte-provisioner
if [ -n "$BENCH_LOCAL" ]; then
    # the data disk's identity before anything of the run (L2: a copy stops here, before the hold and QEMU);
    # run.sh checks it again around its in-place write.  qemu_sha256: the binary QEMU runs from.
    BENCH_DISK=${PUBBENCH_DISK:-$ROOT/bench-disk/disk.img}
    BENCH_PIN=$(pin_of disk_extents_sha256)
    "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/benchdisk.sh" check "$BENCH_DISK" "$BENCH_PIN" start || exit 2
    QB=$(readlink -f "$(command -v qemu-system-x86_64)")
    check_sha "${QB:-/nonexistent}" "$(pin_of qemu_sha256)" qemu
    BENCH_NODE=$(pin_of bench_node)
    [[ $BENCH_NODE =~ ^[0-9]+$ ]] || { echo "PUBBENCH: SETUP-FAIL bench_node=$BENCH_NODE: want a node number"; exit 2; }
    # the data disk's QEMU I/O mode (run.sh); threads is the default, the operator chooses
    BENCH_AIO=${PUBBENCH_AIO:-threads}
    case $BENCH_AIO in threads|native) ;; *) echo "PUBBENCH: SETUP-FAIL PUBBENCH_AIO=$BENCH_AIO: want threads or native"; exit 2 ;; esac
    echo "PUBBENCH-VER aio $BENCH_AIO gate_only=${PUBBENCH_GATE_ONLY:-0}"
    # PUBBENCH_SLICE_NS (a custom EEVDF slice on QEMU's vCPU and iothread threads, 0 = the default slice) and
    # PUBBENCH_PROBE_S (a probe boot, P s per part, with --gate-only); benchfilt.py does the work
    BENCH_SLICE=${PUBBENCH_SLICE_NS:-0}
    [[ $BENCH_SLICE =~ ^[0-9]+$ ]] && { [ "$BENCH_SLICE" = 0 ] || { (( BENCH_SLICE >= 100000 && BENCH_SLICE <= 100000000 )); }; } \
        || { echo "PUBBENCH: SETUP-FAIL PUBBENCH_SLICE_NS=$BENCH_SLICE: want 0 or 100000..100000000 ns"; exit 2; }
    BENCH_PROBE=${PUBBENCH_PROBE_S:-}
    [ -z "$BENCH_PROBE" ] || { [[ $BENCH_PROBE =~ ^[0-9]+$ ]] && (( BENCH_PROBE >= 8 && BENCH_PROBE % 4 == 0 )) && [ "${PUBBENCH_GATE_ONLY:-}" = 1 ]; } \
        || { echo "PUBBENCH: SETUP-FAIL PUBBENCH_PROBE_S=$BENCH_PROBE: want a multiple of 4 s, at least 8, with a gate-only boot"; exit 2; }
    echo "PUBBENCH-VER vcpu_slice_ns $BENCH_SLICE probe_s ${BENCH_PROBE:-0}"
fi
[ -f "$TEMPLATE" ] || { echo "PUBBENCH: SETUP-FAIL no data-disk template $TEMPLATE (remote-run.sh mkimage first)"; exit 2; }
check_sha "$TEMPLATE" "$TPL_SHA" template
# the host's versions and settings: the manifest copies these lines
HSRC=$(df --output=source "$ROOT/images" 2>/dev/null | tail -1)
HDEV=${HSRC#/dev/}
if [ "$HDEV" != "$HSRC" ] && [ -e "/sys/class/block/$HDEV" ]; then
    [ -e "/sys/class/block/$HDEV/partition" ] && HDEV=$(basename "$(readlink -f "/sys/class/block/$HDEV/..")")
    IOS=$(sed -n 's/.*\[\(.*\)\].*/\1/p' "/sys/class/block/$HDEV/queue/scheduler" 2>/dev/null)
fi
mkdir -p "$SCRATCH"      # the guest's data disk lives under it (INITRD_DIR): host_disk is the disk under this directory
host_disk_line "$SCRATCH"
HOSTDISK=$HD_NAME
if [ -n "$BENCH_LOCAL" ]; then
    # the SSD under the BENCH disk (the bench host: btrfs on LUKS, so df source -> dm-N -> its slave partition -> the
    # whole disk); its /proc/diskstats line is the one PUBBENCH-HOSTV and the HOSTCPU lines read.  Not found is SETUP-FAIL.
    x=$(readlink -f "$(df --output=source "$BENCH_DISK" 2>/dev/null | tail -1)")
    x=${x#/dev/}
    while [ -n "$x" ] && [ -d "/sys/class/block/$x/slaves" ] && [ "$(ls "/sys/class/block/$x/slaves" | wc -l)" = 1 ]; do
        x=$(ls "/sys/class/block/$x/slaves")
    done
    [ -n "$x" ] && [ -e "/sys/class/block/$x/partition" ] && x=$(basename "$(readlink -f "/sys/class/block/$x/..")")
    [ -n "$x" ] && [ -e "/sys/class/block/$x" ] && [ ! -e "/sys/class/block/$x/partition" ] \
        || { echo "PUBBENCH: SETUP-FAIL no single whole disk under $BENCH_DISK (got '${x:-none}')"; exit 2; }
    HOSTDISK=$x
    echo "PUBBENCH-VER bench_disk $BENCH_DISK ssd $HOSTDISK pin $BENCH_PIN node $BENCH_NODE"
fi
echo "PUBBENCH-VER host_kernel $(uname -r)"
echo "PUBBENCH-VER host_thp $(sed -n 's/.*\[\(.*\)\].*/\1/p' /sys/kernel/mm/transparent_hugepage/enabled 2>/dev/null)"
echo "PUBBENCH-VER host_thp_defrag $(sed -n 's/.*\[\(.*\)\].*/\1/p' /sys/kernel/mm/transparent_hugepage/defrag 2>/dev/null)"
echo "PUBBENCH-VER host_io_sched ${IOS:-unknown (images on $HSRC)}"
# the harness's own commit on this host; -dirty if its work tree differs (the script's own checkout: <checkout>)
HREPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
HS=$(git -C "$HREPO" rev-parse HEAD 2>/dev/null)
[ -z "$(git -C "$HREPO" status --porcelain 2>/dev/null)" ] || HS="${HS}-dirty"
echo "PUBBENCH-VER harness_sha ${HS:-unknown}"
LX=$ROOT/linux-pm-$LANE
[ -z "$BENCH_LOCAL" ] || LX=$ROOT/$(pin_of kernel_source)      # the pinned tree on this host (no sync)
[ -d "$LX" ] || { echo "PUBBENCH: SETUP-FAIL no lane tree $LX (benchhost.sh sync first)"; exit 2; }

TD=$(cd "$(dirname "${BASH_SOURCE[0]}")/../tests/pubbench" && pwd) || exit 2
mkdir -p "$STAGE" "$SCRATCH"
cp "$TD/run.sh" "$TD/pubgen.c" "$TD/pubgen-gen.h" "$STAGE/" && cp "$PR" "$STAGE/cpte-provisioner" && chmod 755 "$STAGE/cpte-provisioner" "$STAGE/run.sh" || exit 2
if [ -n "$BENCH_LOCAL" ]; then
    # G: /test/run.sh is the disk-gate wrapper; it runs the workload's guest script, unchanged, as /test/pubbench-run.sh
    mv "$STAGE/run.sh" "$STAGE/pubbench-run.sh" && cp "$TD/bench-run.sh" "$STAGE/run.sh" && cp "$TD/latb.c" "$STAGE/latb.c" \
        && chmod 755 "$STAGE/run.sh" "$STAGE/pubbench-run.sh" || exit 2
fi

# the guest's configuration (DESIGN 2.2 / 4): 2 GiB and 2 vCPUs; the smoke is 512 MiB, 64 MiB apps, phases 1 and 5 only
MEM=2048; CPUS=2; EXTRA=""
if [ "$CASE" = smoke ]; then
    MEM=${SMOKE_MEM:-512}; EXTRA="pub_appmb=64 pub_phases=1,5"
fi
case $ARM in
1|2) ARMCL="cpte=off zswap.enabled=0" ;;
3)   ARMCL="cpte=off zswap.enabled=1 zswap.compressor=zstd zswap.shrinker_enabled=1" ;;
4)   ARMCL="cpte=on zswap.enabled=0" ;;
esac
# PUBBENCH_CMDLINE_EXTRA: its parameters replace the arm's parameters of the same name (a duplicate would leave the
# winner to the kernel's parse order)
if [ -n "${PUBBENCH_CMDLINE_EXTRA:-}" ]; then
    new=""
    for w in $ARMCL; do
        drop=0
        for x in $PUBBENCH_CMDLINE_EXTRA; do [ "${w%%=*}" = "${x%%=*}" ] && drop=1; done
        [ $drop = 0 ] && new="$new $w"
    done
    ARMCL="${new# } $PUBBENCH_CMDLINE_EXTRA"
fi
# a gate-only boot (pubbench.py run --gate-only, local mode): the guest runs the pre gate and powers off
if [ -n "$BENCH_LOCAL" ] && [ "${PUBBENCH_GATE_ONLY:-}" = 1 ]; then
    EXTRA="${EXTRA:+$EXTRA }pub_gateonly=1"
    [ -z "${BENCH_PROBE:-}" ] || EXTRA="$EXTRA pub_probe=$BENCH_PROBE"
fi
APPEND="$ARMCL pub_arm=$ARM pub_case=$CASE pub_seed=$SEED pub_block=$BLOCK pub_mem=$MEM${EXTRA:+ $EXTRA}"
echo "PUBBENCH-CMDLINE $APPEND"

# the guest job: its own session and group, recorded; this script stops only that group
pre=$(grep MemAvailable /proc/meminfo | tr -s ' ' | cut -d' ' -f2)
echo "PUBBENCH-HOST MemAvailable_kB $pre load1 $(cut -d' ' -f1 /proc/loadavg)"
JOB=$LOGS/pubbench-$RUNID-job.pgid
QPF=$LOGS/pubbench-$RUNID-qemu.pid      # QEMU's own pidfile (run.sh's -pidfile): the HOSTCPU lines read QEMU's CPU from it
rm -f "$JOB" "$QPF"
HARNESS=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
BENCH_ENV=""
[ -z "$BENCH_LOCAL" ] || BENCH_ENV="HOLD_TIMED=bench PUBBENCH_DISK='$BENCH_DISK' PUBBENCH_DISK_PIN=$BENCH_PIN PUBBENCH_BENCH_NODE=$BENCH_NODE PUBBENCH_SSD=$HOSTDISK PUBBENCH_AIO=$BENCH_AIO PUBBENCH_SLICE_NS=$BENCH_SLICE PUBBENCH_VCPUS=$CPUS PUBBENCH_PROBE_S=${BENCH_PROBE:-0} PUBBENCH_SET_NODECHECK=${PUBBENCH_SET_NODECHECK:-0}"
setsid -f bash -c "echo \$\$ > '$JOB'; echo \$\$ >> '$PIDS'; exec env PUBBENCH=1 $BENCH_ENV PUBBENCH_PIDFILE='$QPF' LOG_NAME=pubbench-$RUNID EXPECT_KERNEL=$KSHA \
    LINUX_TREE='$LX' INITRD_DIR='$SCRATCH' SPILL_IMG='$TEMPLATE' TIMEOUT=$TMO APPEND_EXTRA='$APPEND' \
    '$HARNESS/run.sh' '$KBUILD' '$STAGE' $MEM $CPUS" > "$LOGS/pubbench-$RUNID-runsh.log" 2>&1 < /dev/null
for _ in $(seq 1 50); do [ -s "$JOB" ] && break; sleep 0.1; done
PG=$(cat "$JOB" 2>/dev/null)
[ -n "$PG" ] || { echo "PUBBENCH: SETUP-FAIL the guest job did not start (D6)"; exit 2; }
echo "PUBBENCH-JOB group $PG"
watch_loop
# the job has ended (or was stopped); its run.sh log is in the remote log tail
echo "PUBBENCH-JOB ended after $((SECONDS - t0)) s (box-time only)${abort:+ ABORT=$abort}"
sed -n 's/^/runsh: /p' "$LOGS/pubbench-$RUNID-runsh.log" | tail -25
rm -f "$JOB" "$QPF"
watch_exit
