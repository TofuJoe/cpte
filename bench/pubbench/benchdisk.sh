#!/bin/bash
# SPDX-License-Identifier: GPL-2.0
# benchdisk.sh: the bench host data disk (PUBBENCH_HOST=local).  The disk is one preallocated NOCOW file of 16 GiB on
# the /home SSD (default <workdir>/bench-disk/disk.img), written in place before each run with the ext4 template; its
# extent list is its identity.
#   benchdisk.sh extents FILE           the canonical extent list of FILE, one line "<logical> <physical> <length>" per extent
#        (filefrag -v, in the file system's blocks, flags left out: a written and a still-unwritten extent are the same
#        extent), then "PUBBENCH-DISK-EXTENTS n=<extents> sha256=<sha256 of those lines>".  The sha is the BENCH.pins pin
#        disk_extents_sha256.
#   benchdisk.sh check FILE PIN PHASE   PHASE pre|post|start: PUBBENCH-DISK-EXTENTS PHASE ... ok when the sha equals PIN, else
#        "PUBBENCH-STOP-IDENTITY PHASE disk=FILE ..." and exit 3.  A symlink, a non-regular file, a file without the C
#        (NOCOW) attribute or an unreadable extent list is STOP-IDENTITY too.  A run stops there, before QEMU.
#   benchdisk.sh make FILE              mkdir the empty parent with chattr +C, then fallocate -l 16G FILE; refuses if the
#        parent dir or FILE exists.  Prints lsattr of both.
# filefrag and lsattr run at nice 19.
set -u
SIZE=$((16 << 30))

canon() {	# FILE -> the canonical lines on stdout; exit 1 when filefrag fails or lists no extent
    nice -n 19 filefrag -v "$1" 2>&1 | python3 -I -c '
import re, sys
n = 0
pat = re.compile(r"^\s*\d+:\s+(\d+)\.\.\s*\d+:\s+(\d+)\.\.\s*\d+:\s+(\d+):")
for line in sys.stdin:
    m = pat.match(line)
    if m:
        print("%s %s %s" % m.groups())
        n += 1
sys.exit(0 if n else 1)'
    local rc=("${PIPESTATUS[@]}")
    [ "${rc[0]}" = 0 ] && [ "${rc[1]}" = 0 ]
}

stop() {	# PHASE FILE WHY
    echo "PUBBENCH-STOP-IDENTITY $1 disk=$2 $3"
    exit 3
}

case ${1:-} in
extents)
    f=${2:?usage: benchdisk.sh extents FILE}
    lines=$(canon "$f") || { echo "benchdisk: no extent list for $f"; exit 1; }
    printf '%s\n' "$lines"
    echo "PUBBENCH-DISK-EXTENTS n=$(printf '%s\n' "$lines" | wc -l) sha256=$(printf '%s\n' "$lines" | sha256sum | cut -d' ' -f1)" ;;
check)
    f=${2:?usage: benchdisk.sh check FILE PIN PHASE}; pin=${3:-}; ph=${4:?usage: benchdisk.sh check FILE PIN PHASE}
    [[ $pin =~ ^[0-9a-f]{64}$ ]] || stop "$ph" "$f" "pin='$pin' (want 64 hex)"
    [ ! -L "$f" ] || stop "$ph" "$f" "is a symlink"
    [ -f "$f" ] || stop "$ph" "$f" "is not a regular file"
    sz=$(stat -c %s "$f")
    [ "$sz" = "$SIZE" ] || stop "$ph" "$f" "size $sz, want $SIZE"
    a=$(nice -n 19 lsattr -- "$f" 2>/dev/null | cut -d' ' -f1)
    case "$a" in *C*) ;; *) stop "$ph" "$f" "attributes '${a:-unreadable}' lack C (NOCOW)" ;; esac
    lines=$(canon "$f") || stop "$ph" "$f" "extent list unreadable (filefrag)"
    n=$(printf '%s\n' "$lines" | wc -l)
    got=$(printf '%s\n' "$lines" | sha256sum | cut -d' ' -f1)
    [ "$got" = "$pin" ] || stop "$ph" "$f" "extents_sha256=$got n=$n pin=$pin"
    echo "PUBBENCH-DISK-EXTENTS $ph disk=$f n=$n sha256=$got pin ok" ;;
make)
    f=${2:?usage: benchdisk.sh make FILE}; d=$(dirname "$f")
    [ ! -e "$d" ] || { echo "benchdisk: $d exists; not touched"; exit 2; }
    mkdir "$d" && chattr +C "$d" || exit 1
    fallocate -l "$SIZE" "$f" || exit 1
    lsattr -d "$d"; lsattr "$f"; ls -ls "$f" ;;
*)
    echo "usage: benchdisk.sh extents FILE | check FILE PIN PHASE | make FILE" >&2; exit 2 ;;
esac
