#!/bin/bash
# SPDX-License-Identifier: GPL-2.0
# spillwerr-console.sh MODE TAG      (row SPILLWERR-CONSOLE; one boot of the benchmark guest, arm 4, smoke case)
#   MODE inject   a device write error through QEMU blkdebug while the fill's spill is running; reports whether the guest console
#                 carries a block-layer I/O error line
#   MODE control  the same boot with the same blkdebug wrapper and no injection
# Question: does a failed cpte spill write on the benchmark's virtio disk leave an "I/O error, dev vda, sector N op 0x1:(WRITE)" line
# in the console log the benchmark keeps?  RESPLIT8-EQUIV reads the console logs for it, so the answer has to be seen once.
#
# Nothing of the benchmark's own path is changed.  run.sh runs with PUBBENCH=1, so the QEMU line, the kernel command line
# (console=ttyS0 panic=-1 oops=panic cpte=on zswap.enabled=0 pub_arm=4 ...: no quiet, no loglevel) and the guest script are the
# benchmark's.  Two things differ, both outside the guest and run.sh: a qemu-system-x86_64 wrapper first in PATH rewrites the
# data drive's file= to blkdebug:<rule file>:<image> (every other drive option, cache=none,aio=threads,discard=unmap, stays) and adds a
# -monitor unix socket; spillwerr-console.py ctl then arms the rule through that monitor once the console shows phase 5.
# The rule file (state machine): the first WRITE ZEROES request (the monitor's, to bytes of the disk nothing uses and that are
# zero) moves state 1 -> 2; in state 2 the next write request fails once with EIO.
#
# Env: B12_BUILD (build dir name under <workdir>/build, default hrepin-laptop-sb: bzImage sha 6acbc873..., the pinned one),
# B12_TREE (a tree with the kernel commit, for the uapi header; default linux-pubsplit5-b), B12_TPL (the ext4 data-disk image,
# copied sparse per run; no default), B12_TIMEOUT (default 900).
set -u

MODE=${1:?usage: spillwerr-console.sh inject|control TAG}
TAG=${2:?usage: spillwerr-console.sh inject|control TAG}
case $MODE in inject|control) ;; *) echo "spillwerr-console: bad MODE"; exit 2 ;; esac
case $TAG in *[!A-Za-z0-9]*|'') echo "spillwerr-console: bad TAG"; exit 2 ;; esac
ROOT=$HOME/bench-root
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
HARNESS=$(cd "$HERE/.." && pwd)
PINS=$HERE/PUBLIC.pins
pin_of() { sed -n "s/^$1=//p" "$PINS" | head -1; }
KBUILD=${B12_BUILD:-hrepin-laptop-sb}
TREE=${B12_TREE:-$ROOT/linux-pubsplit5-b}
TPL=${B12_TPL:?B12_TPL: the data-disk image}
TMO=${B12_TIMEOUT:-900}
KC=$(pin_of kernel_commit); KSHA=${KC:0:12}
BZ=$ROOT/build/$KBUILD/arch/x86/boot/bzImage
[ -f "$BZ" ] || { echo "spillwerr-console: SETUP-FAIL no bzImage $BZ"; exit 2; }
[ "$(sha256sum "$BZ" | cut -d' ' -f1)" = "$(pin_of bzimage_sha256)" ] || { echo "spillwerr-console: SETUP-FAIL the bzImage is not the pinned one"; exit 2; }
PR=$ROOT/kits/kit-bench/cpte-provisioner
[ "$(sha256sum "$PR" | cut -d' ' -f1)" = "$(pin_of provisioner_sha256)" ] || { echo "spillwerr-console: SETUP-FAIL the provisioner is not the pinned one"; exit 2; }
[ -f "$TPL" ] || { echo "spillwerr-console: SETUP-FAIL no data-disk image $TPL"; exit 2; }
QREAL=$(command -v qemu-system-x86_64) || { echo "spillwerr-console: SETUP-FAIL no qemu-system-x86_64"; exit 2; }
echo "SPILLWERR-CONSOLE-KERNEL bzImage $BZ sha256 $(pin_of bzimage_sha256) kernel_commit $KC config_sha256 $(pin_of config_sha256) (pins)"

W=$ROOT/.tmp-harness/b12log-$TAG
STAGE=$W/stage
SHIM=$W/shim
SOCK=$W/mon.sock
CFG=$W/blkdebug.cfg
CTL=$ROOT/logs/b12log-$TAG-ctl.log
LOGNAME_=b12log-$TAG
mkdir "$W" || { echo "spillwerr-console: $W exists (a run of this TAG)"; exit 2; }
mkdir "$STAGE" "$SHIM" "$W/scratch"
cleanup() {
    local f
    for f in "$STAGE/run.sh" "$STAGE/pubgen.c" "$STAGE/pubgen-gen.h" "$STAGE/cpte-provisioner" "$SHIM/qemu-system-x86_64" "$CFG" "$SOCK" "$W/qemu.pid"; do
        rm -f "$f"
    done
    rmdir "$STAGE" "$SHIM" "$W/scratch" "$W" 2>/dev/null || echo "spillwerr-console: left in $W: $(ls -A "$W" 2>&1 | tr '\n' ' ')"
}
trap cleanup EXIT
cp "$HARNESS/tests/pubbench/run.sh" "$HARNESS/tests/pubbench/pubgen.c" "$HARNESS/tests/pubbench/pubgen-gen.h" "$STAGE/" || exit 2
cp "$PR" "$STAGE/cpte-provisioner" && chmod 755 "$STAGE/cpte-provisioner" "$STAGE/run.sh" || exit 2

# the rule: state 1 -> 2 on the first write-zeroes request; then the next write fails once with EIO
cat > "$CFG" <<'EOF'
[set-state]
event = "pwritev_zero"
state = "1"
new_state = "2"

[inject-error]
event = "pwritev"
state = "2"
iotype = "write"
errno = "5"
once = "on"
EOF
# the QEMU wrapper: only the invocation with a -drive is changed
cat > "$SHIM/qemu-system-x86_64" <<EOF
#!/bin/bash
args=(); drv=0
for a in "\$@"; do
    case \$a in
    file=*,format=raw,if=virtio,*) a="file=blkdebug:$CFG:\${a#file=}"; drv=1 ;;
    esac
    args+=("\$a")
done
[ \$drv = 1 ] && args+=(-monitor unix:$SOCK,server,nowait) && echo "SPILLWERR-CONSOLE-QEMU \${args[*]}" >> $CTL
exec $QREAL "\${args[@]}"
EOF
chmod 755 "$SHIM/qemu-system-x86_64"

# the benchmark's arm 4 smoke command line (remote-run.sh: ARMCL + pub_*; the smoke case's EXTRA)
APPEND="cpte=on zswap.enabled=0 pub_arm=4 pub_case=smoke pub_seed=20261223 pub_block=0 pub_mem=512 pub_appmb=64 pub_phases=1,5"
OFF=$((16 * 1024 * 1048576 - 1048576))     # 1 MiB before the end of the 16 GiB image: no file of a fresh ext4 reaches it in this run
: > "$CTL"
python3 -I "$HERE/spillwerr-console.py" ctl "$MODE" "$ROOT/logs/$LOGNAME_-2*.log" "$SOCK" "$OFF" "$CTL" "$((TMO + 60))" &
CPID=$!
env PUBBENCH=1 PUBBENCH_PIDFILE="$W/qemu.pid" LOG_NAME=$LOGNAME_ EXPECT_KERNEL=$KSHA LINUX_TREE="$TREE" INITRD_DIR="$W/scratch" \
    SPILL_IMG="$TPL" TIMEOUT=$TMO APPEND_EXTRA="$APPEND" PATH="$SHIM:$PATH" "$HARNESS/run.sh" "$KBUILD" "$STAGE" 512 2
rc=$?
echo "SPILLWERR-CONSOLE-RUNSH rc $rc"
wait "$CPID"
echo "SPILLWERR-CONSOLE-CTL rc $?"
LOGF=$(ls -t "$ROOT"/logs/$LOGNAME_-2*.log 2>/dev/null | head -1)
[ -n "$LOGF" ] || { echo "spillwerr-console: no console log"; exit 2; }
echo "SPILLWERR-CONSOLE-LOG $LOGF"
python3 -I "$HERE/spillwerr-console.py" report "$MODE" "$LOGF" "$CTL"
exit $?
