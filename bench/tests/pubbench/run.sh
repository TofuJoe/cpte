#!/bin/sh
# SPDX-License-Identifier: GPL-2.0
# PUBBENCH guest script (pubbench-DESIGN.md sections 1-5), busybox sh.  Boot parameters, from /proc/cmdline:
#   pub_arm=1..4   pub_case=main|A|B|smoke   pub_seed=<master seed>   pub_block=<n>   pub_mem=<guest MiB>
#   optional (smoke tuning, not used by the real cases): pub_appmb=N pub_phases=1,5 pub_idle=S
#   optional (CHILDCG counter-cases): pub_cgtest=leave|root (unset: the apps join the memcg /pubbench)
# The arm's kernel command line (cpte=, zswap.*) comes with them (section 2.2).
#
# Phase 0 here: mount /data (the 16 GiB ext4 template copy), log the settings, the arm's set-up exactly as section 2.2,
# the inertness checks of section 1 (arms 1-3) or arm 4's cpte-enable checks and provisioner, then `pubgen drive`
# (B0, phases 1-5, printing PUBBENCH-* lines), then the end-of-run checks.  Every precondition miss prints
# "SETUP-FAIL: pubbench <what>" and exits 1 (the host judge turns that into SETUP-FAIL).
set -u

log() { echo "[pubbench] $*"; }
setup_fail() { echo "SETUP-FAIL: pubbench $*"; exit 1; }
fail() { log "FAIL: $*"; exit 1; }

cmdline=$(cat /proc/cmdline)
param() { for w in $cmdline; do case $w in "$1="*) echo "${w#*=}"; return 0 ;; esac; done; return 1; }

ARM=$(param pub_arm) || setup_fail "no pub_arm= on the command line"
CASE=$(param pub_case) || setup_fail "no pub_case= on the command line"
SEED=$(param pub_seed) || setup_fail "no pub_seed= on the command line"
BLOCK=$(param pub_block) || setup_fail "no pub_block= on the command line"
MEM_MB=$(param pub_mem) || setup_fail "no pub_mem= on the command line"
case $ARM in 1|2|3|4) ;; *) setup_fail "pub_arm=$ARM: want 1-4" ;; esac
case $CASE in main|A|B|smoke) ;; *) setup_fail "pub_case=$CASE: want main, A, B or smoke" ;; esac
APPMB=$(param pub_appmb) || { [ "$CASE" = smoke ] && APPMB=64 || APPMB=256; }
PHASES=$(param pub_phases) || PHASES=
IDLE=$(param pub_idle) || IDLE=
log "arm $ARM case $CASE seed $SEED block $BLOCK guest ${MEM_MB} MiB appmb $APPMB"
log "kernel $(uname -r)"
log "cmdline: $cmdline"

mount -t debugfs debugfs /sys/kernel/debug 2>/dev/null || true
mkdir -p /data
mount -t ext4 /dev/vda /data || setup_fail "cannot mount /dev/vda (the data disk) at /data"
log "mounts: $(grep ' /data ' /proc/mounts)"

# ---- settings, read back and logged (section 2.1): all kernel defaults, the same in every arm ----
for f in /proc/sys/vm/swappiness /proc/sys/vm/page-cluster /proc/sys/vm/watermark_scale_factor /proc/sys/vm/min_free_kbytes \
         /sys/kernel/mm/lru_gen/enabled /sys/kernel/mm/lru_gen/min_ttl_ms /sys/kernel/mm/transparent_hugepage/enabled \
         /sys/kernel/mm/ksm/run /proc/sys/kernel/numa_balancing /proc/sys/vm/overcommit_memory /proc/sys/vm/panic_on_oom; do
    [ -r "$f" ] && log "setting $f = $(cat "$f")" || log "setting $f = (absent)"
done
log "MemTotal $(grep MemTotal /proc/meminfo)"
lru=$(cat /sys/kernel/mm/lru_gen/enabled 2>/dev/null || echo none)
[ "$lru" = 0x0007 ] || setup_fail "lru_gen enabled reads $lru, want 0x0007"
log "thp: $(cat /sys/kernel/mm/transparent_hugepage/enabled 2>/dev/null)"

# ---- section 1: cpte=off is inert in arms 1-3 ----
cpte_en=$(cat /sys/kernel/mm/cpte/enabled 2>/dev/null || echo absent)
if [ "$ARM" != 4 ]; then
    bad=
    case " $cmdline " in *" cpte=off "*) ;; *) bad="$bad; cpte=off is not on the command line" ;; esac
    [ "$cpte_en" = 0 ] || bad="$bad; /sys/kernel/mm/cpte/enabled reads $cpte_en (want 0)"
    [ ! -e /sys/kernel/mm/cpte/spill ] || bad="$bad; /sys/kernel/mm/cpte/spill exists"
    [ ! -e /dev/cpte-ctl ] || bad="$bad; /dev/cpte-ctl exists"
    [ ! -e /sys/kernel/debug/cpte/stats ] || bad="$bad; debugfs cpte/stats exists"
    case " $cmdline " in *" zswap.enabled=1 "*) [ "$ARM" = 3 ] || bad="$bad; zswap is on in arm $ARM" ;; esac
    [ -z "$bad" ] || setup_fail "inertness: ${bad#; }"
    log "inertness (before the run): cpte=off, enabled reads $cpte_en, no spill dir, no /dev/cpte-ctl, no debugfs cpte/stats"
fi

# ---- the disk baseline, before any swapfile or chunk (section 4, phase 0) ----
/test/pubgen statfs /data > /tmp/statfs.txt || setup_fail "statfs /data failed"
sed 's/^PUBBENCH-STATFS /PUBBENCH-FS-BASE /' /tmp/statfs.txt
SWAP_BYTES=$(sed -n 's/.*swap_bytes=\([0-9]*\).*/\1/p' /tmp/statfs.txt)
SWAP_MIB=$(sed -n 's/.*swap_mib=\([0-9]*\).*/\1/p' /tmp/statfs.txt)
log "SWAP_BYTES $SWAP_BYTES ($SWAP_MIB MiB) by A1.1's formula"
echo "PUBBENCH-SWAP-BYTES $SWAP_BYTES"
# the driver binary this guest runs (the initramfs links no sha256sum: call the applet by name)
echo "PUBBENCH-SHA pubgen $(/bin/busybox sha256sum /test/pubgen | cut -d' ' -f1)"

ZRAM_MIB=$MEM_MB
[ "$ZRAM_MIB" -le 8192 ] || ZRAM_MIB=8192

setup_zram() {	# $1 algorithm to set ("" keeps the kernel default), $2 the bracketed name expected
    [ -d /sys/block/zram0 ] || setup_fail "no /sys/block/zram0"
    [ -z "$1" ] || echo "$1" > /sys/block/zram0/comp_algorithm || setup_fail "zram comp_algorithm $1 refused"
    alg=$(cat /sys/block/zram0/comp_algorithm)
    log "zram comp_algorithm: $alg"
    case "$alg" in *"[$2]"*) ;; *) setup_fail "zram algorithm reads '$alg', want [$2]" ;; esac
    echo "${ZRAM_MIB}M" > /sys/block/zram0/disksize || setup_fail "zram disksize ${ZRAM_MIB}M refused"
    mkswap /dev/zram0 > /dev/null || setup_fail "mkswap /dev/zram0 failed"
    swapon -p 100 /dev/zram0 || setup_fail "swapon -p 100 /dev/zram0 failed"
    log "zram0 ${ZRAM_MIB} MiB $2 on at priority 100"
}

setup_swapfile() {
    /test/pubgen fallocate /data/swapfile "$SWAP_BYTES" || setup_fail "fallocate /data/swapfile $SWAP_BYTES failed"
    chmod 600 /data/swapfile
    mkswap /data/swapfile > /dev/null || setup_fail "mkswap /data/swapfile failed"
    swapon -p 10 /data/swapfile || setup_fail "swapon -p 10 /data/swapfile failed"
    log "/data/swapfile $SWAP_BYTES bytes on at priority 10"
}

PROV_PID=0
case $ARM in
1)  setup_zram "" lzo-rle ;;
2)  setup_zram zstd zstd; setup_swapfile ;;
3)  setup_swapfile
    zp=/sys/module/zswap/parameters
    for p in enabled compressor shrinker_enabled max_pool_percent accept_threshold_percent; do
        log "zswap $p = $(cat $zp/$p 2>/dev/null || echo absent)"
    done
    [ "$(cat $zp/enabled)" = Y ] || setup_fail "zswap enabled reads $(cat $zp/enabled), want Y"
    [ "$(cat $zp/compressor)" = zstd ] || setup_fail "zswap compressor reads $(cat $zp/compressor), want zstd"
    [ "$(cat $zp/shrinker_enabled)" = Y ] || setup_fail "zswap shrinker_enabled reads $(cat $zp/shrinker_enabled), want Y"
    ;;
4)  # the kit's cpte-enable checks (kits/kit-bench/cpte-enable (a), (b), (c)), then the provisioner
    bad=
    case " $cmdline " in *" cpte=on "*) ;; *) bad="$bad; cpte=on is not on the command line" ;; esac
    [ "$cpte_en" = 1 ] || bad="$bad; /sys/kernel/mm/cpte/enabled reads $cpte_en (want 1)"
    case "$lru" in 0x[0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][13579bBdDfF]) ;; *) bad="$bad; lru_gen is off ($lru)" ;; esac
    awk '$3 == "cpte_ctab_enabled" {f = 1} END {exit !f}' /proc/kallsyms || bad="$bad; cpte_ctab_enabled not in kallsyms"
    ! awk '$3 == "cpte_inject_debugfs" {f = 1} END {exit !f}' /proc/kallsyms || bad="$bad; CONFIG_CPTE_INJECT build"
    for f in /sys/kernel/mm/cpte/spill/want /sys/kernel/mm/cpte/spill/chunks; do
        [ -r "$f" ] || bad="$bad; $f is not readable"
    done
    [ -z "$bad" ] || setup_fail "arm 4 cpte-enable checks: ${bad#; }"
    log "arm 4: cpte=on, enabled reads 1, lru_gen $lru, no inject symbol, spill/want and spill/chunks readable"
    [ -x /test/cpte-provisioner ] || setup_fail "arm 4: /test/cpte-provisioner is missing"
    mkdir -p /data/cpte
    # OOMScoreAdjust -1000 as the unit sets it; its log goes to tmpfs, not to the measured disk
    ( echo -1000 > /proc/self/oom_score_adj; exec /test/cpte-provisioner --dir /data/cpte ) > /tmp/provisioner.log 2>&1 &
    PROV_PID=$!
    sleep 3
    [ -d "/proc/$PROV_PID" ] || setup_fail "arm 4: the provisioner is not alive after 3 s: $(tail -3 /tmp/provisioner.log | tr '\n' ' ')"
    log "provisioner pid $PROV_PID oom_score_adj $(cat /proc/$PROV_PID/oom_score_adj) comm $(cat /proc/$PROV_PID/comm)"
    log "spill/want: $(cat /sys/kernel/mm/cpte/spill/want)"
    ;;
esac
log "swaps:"; cat /proc/swaps
log "zswap enabled param: $(cat /sys/module/zswap/parameters/enabled 2>/dev/null || echo absent)"
if [ "$ARM" != 3 ]; then
    [ "$(cat /sys/module/zswap/parameters/enabled 2>/dev/null)" = N ] || setup_fail "zswap enabled reads $(cat /sys/module/zswap/parameters/enabled 2>/dev/null), want N in arm $ARM"
fi
# swapon priorities, read back from /proc/swaps
case $ARM in
1)  awk '$1 == "/dev/zram0" && $5 == 100 {f = 1} END {exit !f}' /proc/swaps || setup_fail "swaps: zram0 not at priority 100" ;;
2)  awk '$1 == "/dev/zram0" && $5 == 100 {a = 1} $1 == "/data/swapfile" && $5 == 10 {b = 1} END {exit !(a && b)}' /proc/swaps || setup_fail "swaps: want zram0 at 100 and /data/swapfile at 10" ;;
3)  awk '$1 == "/data/swapfile" && $5 == 10 {f = 1} END {exit !f}' /proc/swaps || setup_fail "swaps: /data/swapfile not at priority 10" ;;
4)  [ "$(sed 1d /proc/swaps | wc -l)" = 0 ] || setup_fail "swaps: arm 4 has a swap device" ;;
esac
# ---- CHILDCG (amendment 3): every arm's apps run in one child memcg /pubbench with no limits; the driver, this shell and
# the provisioner stay in the root.  pub_cgtest= (unset: child) is the counter-case switch: leave = the memcg exists and is
# wanted but nobody joins it; root = the old placement, declared (want /, no join, no cg_dir) ----
CGMODE=$(param pub_cgtest) || CGMODE=child
case $CGMODE in child|leave|root) ;; *) setup_fail "cgroup: pub_cgtest=$CGMODE: want leave, root or nothing" ;; esac
log "cgroup mode $CGMODE"
CGR=/sys/fs/cgroup
CG=$CGR/pubbench
awk '$2 == "/sys/fs/cgroup" && $3 == "cgroup2" {f = 1} END {exit !f}' /proc/mounts \
    || mount -t cgroup2 none $CGR || setup_fail "cgroup: cannot mount cgroup2 at $CGR"
echo +memory > $CGR/cgroup.subtree_control || setup_fail "cgroup: +memory refused by $CGR/cgroup.subtree_control"
mkdir $CG || setup_fail "cgroup: mkdir $CG failed"
cgv() { if [ -r "$CG/$1" ]; then cat "$CG/$1"; else echo absent; fi; }
cgmax=$(cgv memory.max); cghigh=$(cgv memory.high); cglow=$(cgv memory.low); cgmin=$(cgv memory.min)
cgoom=$(cgv memory.oom.group)
echo "PUBBENCH-CGROUP path=/pubbench max=$cgmax high=$cghigh low=$cglow min=$cgmin oom_group=$cgoom swap_max=$(cgv memory.swap.max) zswap_max=$(cgv memory.zswap.max) zswap_writeback=$(cgv memory.zswap.writeback)"
[ "$cgmax" = max ] && [ "$cghigh" = max ] && [ "$cglow" = 0 ] && [ "$cgmin" = 0 ] && [ "$cgoom" = 0 ] \
    || setup_fail "cgroup: $CG knobs max=$cgmax high=$cghigh low=$cglow min=$cgmin oom_group=$cgoom, want max max 0 0 0"
# the probe pair: a process left in the root must be caught by cgcheck, one that joined must pass.  If either answer is
# wrong the check of every app below cannot be trusted.  wait names the two pids: a bare wait would also wait for the provisioner.
sleep 5 &
cgp1=$!
/test/pubgen cgcheck $cgp1 /pubbench; cgr1=$?
sh -c "echo 0 > $CG/cgroup.procs && exec sleep 5" &
cgp2=$!
sleep 1
/test/pubgen cgcheck $cgp2 /pubbench; cgr2=$?
wait $cgp1 $cgp2
[ "$cgr1" = 1 ] && cgc1=1 || cgc1=0
[ "$cgr2" = 0 ] && cgc2=1 || cgc2=0
echo "PUBBENCH-CG-PROBE root caught=$cgc1"
echo "PUBBENCH-CG-PROBE child ok=$cgc2"
[ "$cgc1" = 1 ] || setup_fail "cgroup: probe root wrong (cgcheck of a process left in the root returned $cgr1, want 1)"
[ "$cgc2" = 1 ] || setup_fail "cgroup: probe child wrong (cgcheck of a process that joined $CG returned $cgr2, want 0)"
echo "PUBBENCH-SETUP-DONE arm=$ARM case=$CASE swap_bytes=$SWAP_BYTES zram_mib=$ZRAM_MIB prov_pid=$PROV_PID"

# ---- the driver: B0, phases 1-5 ----
DARGS="arm=$ARM case=$CASE seed=$SEED block=$BLOCK app_mb=$APPMB prov_pid=$PROV_PID self=/test/pubgen"
[ -z "$PHASES" ] || DARGS="$DARGS phases=$PHASES"
[ -z "$IDLE" ] || DARGS="$DARGS idle_s=$IDLE"
case $CGMODE in
child) DARGS="$DARGS cg_join=$CG/cgroup.procs cg_want=/pubbench cg_dir=$CG" ;;
leave) DARGS="$DARGS cg_want=/pubbench" ;;
root)  DARGS="$DARGS cg_want=/" ;;
esac
sh -c "/test/pubgen drive $DARGS; echo \$? > /tmp/drive.rc" | tee /tmp/drive.out
drc=$(cat /tmp/drive.rc 2>/dev/null || echo none)
log "pubgen drive exit code $drc"
[ "$drc" != 4 ] || setup_fail "cgroup: an app or the driver is in the wrong memcg (see the PUBBENCH-CG lines)"
grep -h 'PUBBENCH-RESULT' /tmp/drive.out > /dev/null || setup_fail "the driver printed no PUBBENCH-RESULT line (exit $drc)"
[ "$drc" != 3 ] || fail "DATA-FAIL: pubgen reported a data mismatch (see the PUBBENCH-DATA-FAIL line)"
[ "$drc" = 0 ] || fail "pubgen drive exit code $drc"

# ---- end-of-run checks ----
if [ "$ARM" != 4 ]; then
    bad=
    for k in Cpte Cpted CpteSpill CpteSpillFile; do
        v=$(sed -n "s/^$k:[ ]*\([0-9]*\) kB.*/\1/p" /proc/meminfo)
        [ -z "$v" ] || [ "$v" = 0 ] || bad="$bad; meminfo $k reads $v kB"
    done
    v=$(sed -n 's/^cpte_disk_refault \([0-9]*\)/\1/p' /proc/vmstat)
    [ -z "$v" ] || [ "$v" = 0 ] || bad="$bad; vmstat cpte_disk_refault reads $v"
    [ -z "$bad" ] || setup_fail "inertness at the run's end: ${bad#; }"
    log "inertness (run's end): Cpte, Cpted, CpteSpill, CpteSpillFile 0 kB, cpte_disk_refault 0"
else
    [ -d "/proc/$PROV_PID" ] || setup_fail "arm 4: the provisioner is not alive at the run's end"
    ch=$(sed -n 's/.*edge=p1.end .* cpte_chunks=\([0-9]*\).*/\1/p' /tmp/drive.out | head -1)
    log "arm 4 at the fill's end: cpte_chunks=${ch:-none}; provisioner alive"
    [ -n "$ch" ] && [ "$ch" -ge 1 ] || setup_fail "arm 4: no chunk attached at the fill's end (cpte_chunks=${ch:-none}): the disk tier did not run"
fi
log "provisioner log tail: $(tail -3 /tmp/provisioner.log 2>/dev/null | tr '\n' ' ')"
log "done"
exit 0
