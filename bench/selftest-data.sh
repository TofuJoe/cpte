#!/bin/sh
# SPDX-License-Identifier: GPL-2.0
# selftest-data.sh: the host-only checks of the benchmark that run from a clean checkout.
# No guest, no kernel build, no network.  Run from anywhere:  sh bench/selftest-data.sh
#
# The driver (pubbench/pubbench.py) finds its logs and scratch space under $HOME/bench-root, so this
# script runs it with a scratch HOME and removes that HOME at the end.  That makes the result independent
# of the machine it runs on.
#
# What a clean checkout can check:
#   1. pins --check --pins BENCH.pins        the pin file of the benchmark set is well formed (the kernel tree pin is skipped: no tree here)
#   2. selftest-data --row GUESTCHECK-TIME  the guest clock check
#      selftest-data --row LEST             the learning-estimate rows
#      selftest-data --row PIN-CONTENT      the content pin
#      selftest-data --row SPILLWERR        the kernel-equivalence check, against console fixtures
#      selftest-data --row LOCALPORT        the local-host rules (V1-V5, the disk gate, D1 in local mode), against fixtures
#      selftest-data --row BP-STALLDISK     the disk reading of a stall window, against fixtures
#   3. pubgen-selftest                      the page generator's bands, determinism and mismatch checks
#                                           (needs liblz4 and libzstd with headers; reported SKIP without them)
#
# What it cannot check: plain `pubbench.py selftest-data` also needs the rows BENCHSET and PRODHOOKS (they read files of the
# project's harness that are not in this tree), the recorded runs of the original bench host and a kernel checkout, and
# bench/pubbench/selftest.sh needs the project's working directory.  Run those on a host that has them.
#
# Prints "PUBREPO-SELFTEST: PASS" or "PUBREPO-SELFTEST: FAIL <n>".
here=$(cd "$(dirname "$0")" && pwd)
scratch=$(mktemp -d "${TMPDIR:-/tmp}/pubbench-selftest.XXXXXX") || exit 2
trap 'rm -rf "$scratch"' EXIT
mkdir -p "$scratch/home/bench-root/logs" "$scratch/home/bench-root/.tmp-harness"
fail=0

drv() {
	HOME="$scratch/home" python3 -I "$here/pubbench/pubbench.py" "$@"
}

if drv pins --check --pins "$here/pubbench/BENCH.pins"; then
	echo "PUBREPO-ROW pins-check: PASS"
else
	echo "PUBREPO-ROW pins-check: FAIL"
	fail=$((fail + 1))
fi
for r in GUESTCHECK-TIME LEST PIN-CONTENT SPILLWERR LOCALPORT BP-STALLDISK; do
	if drv selftest-data --row "$r"; then
		echo "PUBREPO-ROW $r: PASS"
	else
		echo "PUBREPO-ROW $r: FAIL"
		fail=$((fail + 1))
	fi
done

if gcc -std=c11 -Wall -Wextra -Werror -O2 -o "$scratch/pubgen-selftest" "$here/pubbench/pubgen-selftest.c" \
	-llz4 -lzstd 2>"$scratch/cc.log"; then
	if "$scratch/pubgen-selftest"; then
		echo "PUBREPO-ROW pubgen-selftest: PASS"
	else
		echo "PUBREPO-ROW pubgen-selftest: FAIL"
		fail=$((fail + 1))
	fi
else
	echo "PUBREPO-ROW pubgen-selftest: SKIP (no compiler or no liblz4/libzstd headers: $(head -n1 "$scratch/cc.log"))"
fi

if [ "$fail" = 0 ]; then
	echo "PUBREPO-SELFTEST: PASS"
else
	echo "PUBREPO-SELFTEST: FAIL $fail"
	exit 1
fi
