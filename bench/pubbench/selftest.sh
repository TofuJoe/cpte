#!/bin/bash
# SPDX-License-Identifier: GPL-2.0
# selftest.sh: PUBBENCH's host-only checks (R2; no ssh, no kernel, no guest).  Run on controller:
#   bench/pubbench/selftest.sh
# (a) the plan, (b) the discard counter-cases, (c) UNMEASURED, (d) never-discard, all in `pubbench.py selftest-data`;
# (j) shell rows (row WATCH, row STOPREQ; `selftest.sh pq` runs only these), (e) extract: a tiny host run of the guest driver (every phase, 8 MiB apps) is turned into a fixture log with the
# disk and statfs keys added (they have no source on controller), and `pubbench.py extract` must give one CSV row per run
# with every measure column and the pooled-p99 file apart; (f) harness/run.sh touched only inside PUBBENCH blocks.
# Every line a mutant run prints starts with `MUTANT <id> (must FAIL): `; the last row (no-unmarked-fail) fails the run
# if its output has any `SELFTEST-ROW <name>: FAIL` line without that marker, so a PASS never sits over an unexplained FAIL row.
# Scratch files live in <workdir>/.tmp-bench/pubbench-selftest.XXXX and are removed by exact name.
set -u
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
HARNESS=$(dirname "$HERE")
PY="python3 -I $HERE/pubbench.py"
S=$(mktemp -d -p "$HOME/bench-root/.tmp-harness" pubbench-selftest.XXXXXX) || exit 1
cleanup() {
    local f
    for f in pubgen drive-main.log drive-smoke.log fix-main.log fix-smoke.log extract.csv p99.csv gen-selftest hdr.txt tpl-mini.img tpl-a.txt tpl-b.txt cg-row.log cg-ok.log pubgen-m1 pubgen-m1.c hg-iowait.txt hg-other.txt hg-load1.txt hg-memavail.txt hg-pswpout.txt tpl-pins.txt pubbench-sw-m1.py pubbench-sw-m2.py sw-row.out all.out; do rm -f "$S/$f"; done
    pq_cleanup
    hp_cleanup
    rmdir "$S" || echo "selftest.sh: $S left: $(ls -A "$S" | tr '\n' ' ')"
}
# pq_cleanup: the scratch files of queue_rows, by exact name
pq_cleanup() {
    local f
    for f in w1.log w1.rc pubbench.pids pubbench-pb-main-b0-a4-20261226-000000-cctest.stopreq pubbench-pb-main-b0-a4-20261226-000000-cctest-job.pgid \
             w2.log w2.rc pubbench-pb-main-b0-a4-20261226-000001-cctest.stopreq pubbench-pb-main-b0-a4-20261226-000001-cctest-job.pgid \
             stub/ssh ssh-called sr.out pubbench-pb-main-b0-a4-20261226-000000-cctest.live pubbench-pb-main-b0-a4-20261226-000001-cctest.live \
             stub2/ssh ssh-cmds lg.out w3.log w3.rc h4.pg; do rm -f "$S/pq/$f"; done
    for f in pubbench-pb-main-b0-a4-20261226-000003-cclost.live pubbench-pb-main-b0-a4-20261226-000003-cclost-job.pgid \
             pubbench-pb-main-b0-a4-20261226-000003-cclost.stopreq pubbench-pb-main-b0-a4-20261226-000004-cclost.live \
             pubbench-pb-main-b0-a4-20261226-000004-cclost.stopreq pubbench.pids; do rm -f "$S/pq/home/bench-root/logs/$f"; done
    local H=$S/pq/sb/bench-root r
    for r in pb-main-b0-a1-20261226-000005-ccsb pb-main-b0-a1-20261226-000006-ccsb pb-main-b0-a1-20261226-000007-ccsb; do
        rm -f "$H/logs/pubbench-$r-remote.log" "$H/logs/pubbench-$r.live"
    done
    rm -f "$H/build/sbk/arch/x86/boot/bzImage" "$H/pubbench-bin/cpte-provisioner" "$H/images/pubbench-ext4-16g.img" "$S/pq/sb1.out" "$S/pq/sb2.out" "$S/pq/sb3.out"
    rmdir "$H/build/sbk/arch/x86/boot" "$H/build/sbk/arch/x86" "$H/build/sbk/arch" "$H/build/sbk" "$H/build" "$H/pubbench-bin" "$H/images" \
          "$H/logs" "$H/.locks" "$H" "$S/pq/sb" 2>/dev/null
    rmdir "$S/pq/home/bench-root/logs" "$S/pq/home/bench-root" "$S/pq/home" "$S/pq/stub2" "$S/pq/stub" "$S/pq" 2>/dev/null
}
# startby_rows: row STARTBY-SH, remote-run.sh's own refusals before QEMU, run under a scratch HOME (fake kit files,
# no run.sh is reached): a PUBBENCH_START_BY in the past is a SETUP-FAIL before any sha check; one in the future goes on, and the
# PUBBENCH_PR_SHA / PUBBENCH_TPL_SHA overrides are the values checked (the fake provisioner passes by its override, the template
# fails against its override); a malformed PUBBENCH_START_BY is refused.
startby_rows() {
    local P=$S/pq H=$S/pq/sb/bench-root ra=pb-main-b0-a1-20261226-000005-ccsb rb=pb-main-b0-a1-20261226-000006-ccsb rc_a rc_b rc_c
    local rcc=pb-main-b0-a1-20261226-000007-ccsb bzs prs now fut
    mkdir -p "$H/build/sbk/arch/x86/boot" "$H/pubbench-bin" "$H/images" || { setup_fail CC-STARTBY-SH "no scratch dir"; return; }
    echo bz > "$H/build/sbk/arch/x86/boot/bzImage"; echo pr > "$H/pubbench-bin/cpte-provisioner"; echo tpl > "$H/images/pubbench-ext4-16g.img"
    bzs=$(sha256sum "$H/build/sbk/arch/x86/boot/bzImage" | cut -d' ' -f1); prs=$(sha256sum "$H/pubbench-bin/cpte-provisioner" | cut -d' ' -f1)
    sbrun() { HOME="$S/pq/sb" PUBBENCH_KBUILD=sbk PUBBENCH_BZ_SHA=$bzs PUBBENCH_PR_SHA=$prs PUBBENCH_TPL_SHA=$(printf '0%.0s' $(seq 64)) \
              timeout --foreground 60 bash "$HERE/remote-run.sh" "$@" 1 main 0 20261223 60 < /dev/null; }
    # through `| cat`: cat ends only when remote-run.sh's tee child has closed the pipe, so the greps see all of its output
    PUBBENCH_START_BY=1 sbrun $ra 2>&1 | cat > "$P/sb1.out"; rc_a=${PIPESTATUS[0]}
    now=$(python3 -c 'import time; print(time.clock_gettime_ns(time.CLOCK_MONOTONIC))'); fut=$((now + 600000000000))
    PUBBENCH_START_BY=$fut sbrun $rb 2>&1 | cat > "$P/sb2.out"; rc_b=${PIPESTATUS[0]}
    PUBBENCH_START_BY=12x sbrun $rcc 2>&1 | cat > "$P/sb3.out"; rc_c=${PIPESTATUS[0]}
    cat "$P/sb1.out" "$P/sb2.out" "$P/sb3.out"
    if [ $rc_a = 2 ] && grep -q '^PUBBENCH: SETUP-FAIL start window' "$P/sb1.out" && ! grep -q '^PUBBENCH-SHA' "$P/sb1.out" \
       && [ $rc_b = 2 ] && ! grep -q 'start window' "$P/sb2.out" && grep -qx "PUBBENCH-SHA cpte-provisioner $prs" "$P/sb2.out" \
       && ! grep -q 'SETUP-FAIL cpte-provisioner' "$P/sb2.out" && grep -q "^PUBBENCH: SETUP-FAIL template sha256 differs (want 0\{64\})" "$P/sb2.out" \
       && [ $rc_c = 2 ] && grep -q 'bad PUBBENCH_START_BY' "$P/sb3.out"; then ok CC-STARTBY-SH
    else bad CC-STARTBY-SH "past rc=$rc_a future rc=$rc_b malformed rc=$rc_c"; fi
}
# lostguest_rows: row LOSTGUEST-SH, `the bench-host script stopreq check` and `stopreq` against a stub ssh that runs the remote
# command under a scratch HOME (no the remote bench host): no files -> gone; remote-run.sh's watch loop holding its live lock -> alive, a stop
# request -> gone; a holder that ignores the request -> still alive (the driver's HALT case); ProdHooks.guest_state reads it.
lostguest_rows() {
    local P=$S/pq r3=pb-main-b0-a4-20261226-000003-cclost r4=pb-main-b0-a4-20261226-000004-cclost L s0 s1 s2 s3 s4 py pg4 i
    L=$P/home/bench-root/logs
    mkdir -p "$P/stub2" "$L" || { setup_fail CC-LOSTGUEST-SH "no scratch dir"; return; }
    printf '#!/bin/bash\nprintf "%%s\\n" "${@: -1}" >> "%s/ssh-cmds"\nHOME="%s/home" exec bash -c "${@: -1}"\n' "$P" "$P" > "$P/stub2/ssh"
    chmod 755 "$P/stub2/ssh"
    chk() { PATH="$P/stub2:$PATH" bash "$HARNESS/benchhost.sh" stopreq check "$1" 2>&1 | sed -n 's/^PUBBENCH-ALIVE live //p'; }
    py=$(PATH="$P/stub2:$PATH" python3 -I -B -c 'import sys; sys.path.insert(0, sys.argv[1]); import pubbench as p; print(p.ProdHooks("x").guest_state(sys.argv[2]))' "$HERE" $r3 2>&1 | tail -1)
    s0=$(chk $r3)
    setsid -f bash -c "echo \$\$ >> '$pidsfile'; timeout --foreground 150 bash '$HERE/remote-run.sh' watchtest '$L' '$r3' 120 > '$P/w3.log' 2>&1; echo \$? > '$P/w3.rc'" < /dev/null > /dev/null 2>&1
    for i in $(seq 1 50); do [ -s "$L/pubbench-$r3-job.pgid" ] && break; sleep 0.1; done
    s1=$(chk $r3)
    local py1
    py1=$(PATH="$P/stub2:$PATH" python3 -I -B -c 'import sys; sys.path.insert(0, sys.argv[1]); import pubbench as p; print(p.ProdHooks("x").guest_state(sys.argv[2]))' "$HERE" $r3 2>&1 | tail -1)
    PATH="$P/stub2:$PATH" bash "$HARNESS/benchhost.sh" stopreq $r3 > "$P/lg.out" 2>&1
    for i in $(seq 1 40); do [ -s "$P/w3.rc" ] && break; sleep 1; done
    s2=$(chk $r3)
    # a holder of r4's live lock that never reads a stop request: its own session; its group goes to $pidsfile and to h4.pg
    setsid -f bash -c "echo \$\$ >> '$pidsfile'; echo \$\$ > '$P/h4.pg'; exec 8>> '$L/pubbench-$r4.live'; flock -xn 8 && exec timeout --foreground 60 sleep 60" < /dev/null > /dev/null 2>&1
    for i in $(seq 1 50); do [ -s "$P/h4.pg" ] && break; sleep 0.1; done
    sleep 1
    s3=$(chk $r4)
    PATH="$P/stub2:$PATH" bash "$HARNESS/benchhost.sh" stopreq $r4 >> "$P/lg.out" 2>&1
    sleep 12
    s4=$(chk $r4)
    pg4=$(cat "$P/h4.pg" 2>/dev/null)
    case $pg4 in ''|*[!0-9]*) ;; *) kill -- "-$pg4" 2>/dev/null ;; esac      # the group this function started (h4.pg)
    cat "$P/w3.log"
    echo "lostguest: none=$s0 prod=$py watch=$s1 prod=$py1 after-stopreq=$s2 rc=$(cat "$P/w3.rc" 2>/dev/null) ignoring-holder=$s3 after-stopreq=$s4"
    if [ "$s0" = none ] && [ "$py" = gone ] && [ "$s1" = held ] && [ "$py1" = alive ] && [ "$s2" = free ] && [ "$(cat "$P/w3.rc" 2>/dev/null)" = 6 ] \
       && [ "$s3" = held ] && [ "$s4" = held ] && grep -q "pubbench-$r3.stopreq" "$P/ssh-cmds"; then ok CC-LOSTGUEST-SH
    else bad CC-LOSTGUEST-SH "none=$s0 prod=$py watch=$s1 prod=$py1 after-stopreq=$s2 ignoring-holder=$s3/$s4"; fi
}
# ---- (R3, R4): the one pin file PUBLIC.pins.  Rows PIN-FILE, PIN-REPIN, PIN-STALE, PIN-COUNTERS; scratch under $S/hp. ----
HP=$S/hp
# fold_pins: FOLD_KC / FOLD_KT, the re-pin target of the rows (PIN-REPIN RP-b, PIN-FILE WT-1/WT-3, PIN-STALE PS-FOLD):
# the parent of PUBLIC.pins' kernel_commit in <workdir>/<kernel_source> and that parent's tree, read at run time, so a re-pin
# edits PUBLIC.pins only.  No tree, no such commit or no parent: return 1 with FOLD_WHY (the row's SETUP-FAIL, never a PASS).
fold_pins() {
    local src kc
    src=$(pin_get "$HERE/PUBLIC.pins" kernel_source); kc=$(pin_get "$HERE/PUBLIC.pins" kernel_commit)
    FOLD_KC=; FOLD_KT=
    if [ -z "$src" ] || [ ! -d "$HOME/bench-root/$src" ]; then FOLD_WHY="no tree ~/bench-root/$src (kernel_source)"; return 1; fi
    FOLD_KC=$(git -C "$HOME/bench-root/$src" rev-parse -q --verify "$kc^{commit}^" 2>/dev/null)
    [ -n "$FOLD_KC" ] && FOLD_KT=$(git -C "$HOME/bench-root/$src" rev-parse -q --verify "$FOLD_KC^{tree}" 2>/dev/null)
    if ! [[ $FOLD_KC =~ ^[0-9a-f]{40}$ && $FOLD_KT =~ ^[0-9a-f]{40}$ ]]; then
        FOLD_WHY="no parent of kernel_commit '$kc' in ~/bench-root/$src (got '$FOLD_KC' tree '$FOLD_KT')"; FOLD_KC=; FOLD_KT=; return 1
    fi
    echo "fold target (kernel_commit^ in $src): $FOLD_KC tree $FOLD_KT"
}
NOPIN_ENV=(env -u PUBBENCH_KBUILD -u PUBBENCH_BZ_SHA -u PUBBENCH_KSHA -u PUBBENCH_PR_SHA -u PUBBENCH_PR_SRC -u PUBBENCH_TPL_SHA -u PUBBENCH_START_BY -u PUBBENCH_LANE)
hp_cleanup() {
    local f d
    for f in pf/check.out pf/nine.out pf/nine.err pf/r9.out pf/r9.err pf/v.out pf/v-release.pins pf/v-commit39.pins pf/v-kit.pins \
             pf/pend.pins pf/v-wt1.pins pf/wt1.out pf/wt1.err pf/v-wt3.txt pf/wt/pubbench.py pf/wt/PUBLIC.pins \
             pf/q/set-wt0.queue pf/q/set-wt2.queue pf/q/set-wt3.queue \
             pf/v-unknown.pins pf/v-dup.pins pf/v-kunit.pins pf/repo/harness/pubbench/pubbench.py pf/repo/harness/pubbench/PUBLIC.pins \
             rp/a.out rp/b.out rp/c.out rp/d.out rp/put1.out rp/put2.out rp/calls rp/bz.img rp/py.out rp/chk.out rp/stub/ssh rp/stub/rsync \
             rp/harness/benchhost.sh rp/harness/pubbench/pubbench.py rp/harness/pubbench/remote-run.sh rp/harness/pubbench/PUBLIC.pins \
             rp/q/set-rpb.queue rp/q/ninepins.txt rp/home/bench-root/kits/kit-bench/cpte-provisioner rp/home/bench-root/kits/x/prov \
             ps/head.out ps/work.out ps/remote-run.sh ps/cc.out ps/fold.pins ps/fold.out \
             pc/pins pc/out pc/P1.log pc/P2.log pc/P3.log pc/P4.log pc/P5.log pc/P6.log pc/P7.log pc/P8.log; do rm -f "$HP/$f"; done
    [ -d "$HP/pf/repo/.git" ] && rm -rf -- "$HP/pf/repo/.git"      # the scratch git repo of PIN-FILE (made by `git init` there)
    [ -d "$HP/ps/fold" ] && rm -rf -- "$HP/ps/fold"      # PS-FOLD's copy of the harness (made by tar there)
    for d in pf/repo/harness/pubbench pf/repo/harness pf/repo pf/wt pf/q pf rp/stub rp/harness/pubbench rp/harness rp/q \
             rp/home/bench-root/kits/kit-bench rp/home/bench-root/kits/x rp/home/bench-root/kits rp/home/bench-root rp/home rp ps pc; do
        rmdir "$HP/$d" 2>/dev/null
    done
    rmdir "$HP" 2>/dev/null
}
pin_get() { sed -n "s/^$2=//p" "$1" | head -1; }        # pin_get FILE KEY
# pin_set FILE KEY=VALUE...: replace those keys' values in FILE (each key must be there)
pin_set() {
    python3 -I - "$@" <<'PYEOF'
import sys
f, kv = sys.argv[1], dict(a.split("=", 1) for a in sys.argv[2:])
out = []
for l in open(f).read().splitlines():
    k = l.split("=", 1)[0]
    out.append("%s=%s" % (k, kv.pop(k)) if "=" in l and k in kv else l)
if kv:
    sys.exit("pin_set: no key %s in %s" % (",".join(kv), f))
open(f, "w").write("\n".join(out) + "\n")
PYEOF
}
# pins_line FILE: the PUBBENCH-PINS line remote-run.sh must print with no env override, built from FILE's values
pins_line() { local kc; kc=$(pin_get "$1" kernel_commit); echo "PUBBENCH-PINS kbuild=$(pin_get "$1" kbuild) bz_sha=$(pin_get "$1" bzimage_sha256) ksha=${kc:0:12} pr_sha=$(pin_get "$1" provisioner_sha256) tpl_sha=$(pin_get "$1" template_sha256)"; }

# PIN-FILE: the real file passes `pins --check`; `pins` refuses PENDING values, naming each (N1: on a scratch copy with three shas
# PENDING, whatever the real file holds); a copy with PENDING filled in, in a clean scratch git repo, gives the nine-pin text read_pins
# accepts, with the copy's values; six broken variants are refused (rc 2).  with the fold target FOLD_KC / FOLD_KT:
# WT-1 that copy with kernel_tree := FOLD_KT (a real tree, the wrong one) -> the repo's `pins` rc 2 naming kernel_tree; WT-2 the same
# file as PUBLIC.pins of `set init` -> refused naming kernel_tree; WT-3 the nine-pin text with kernel_commit := FOLD_KC (release
# adjusted) -> `set init --pins` against the repo's PUBLIC.pins refused naming kernel_commit and release (WT-0, the text unchanged,
# is accepted).  A variant whose setup did not hold is a SETUP-FAIL (N2), not a FAIL.
pin_file_row() {
    local P=$HP/pf rc1 rc2 r9 why="" pre="" k n rc rel o0 o2 o3 o1 rcw1
    fold_pins || { setup_fail PIN-FILE "the fold target: $FOLD_WHY"; return; }
    mkdir -p "$P/repo/harness/pubbench" "$P/wt" "$P/q" || { setup_fail PIN-FILE "no scratch dir"; return; }
    $PY pins --check > "$P/check.out" 2>&1; rc1=$?
    cp "$HERE/PUBLIC.pins" "$P/pend.pins"
    pin_set "$P/pend.pins" bzimage_sha256=PENDING config_sha256=PENDING initramfs_content_sha256=PENDING
    $PY pins --pins "$P/pend.pins" > "$P/nine.out" 2> "$P/nine.err"; rc2=$?
    cat "$P/check.out" "$P/nine.err"
    [ $rc1 = 0 ] && [ "$(tail -1 "$P/check.out")" = "PINS-CHECK $HERE/PUBLIC.pins: PASS" ] || why="$why pins --check rc=$rc1;"
    if [ "$(grep -c -E '^(bzimage_sha256|config_sha256|initramfs_content_sha256)=PENDING$' "$P/pend.pins")" != 3 ]; then pre="$pre the PENDING copy has not 3 PENDING shas;"
    else
        [ $rc2 = 2 ] && grep -qx "PUBBENCH-PINS refused: PENDING bzimage_sha256 config_sha256 initramfs_content_sha256" "$P/nine.err" && [ ! -s "$P/nine.out" ] \
            || why="$why pins rc=$rc2 (want 2 naming PENDING bzimage_sha256 config_sha256 initramfs_content_sha256);"
    fi
    sed "s/=PENDING\$/=$(printf 'd%.0s' $(seq 64))/" "$HERE/PUBLIC.pins" > "$P/repo/harness/pubbench/PUBLIC.pins"
    cp "$HERE/pubbench.py" "$P/repo/harness/pubbench/pubbench.py"
    if ! { git -C "$P/repo" init -q && git -C "$P/repo" add harness &&
           git -C "$P/repo" -c user.name=pubbench-selftest -c user.email=selftest@localhost -c commit.gpgsign=false commit -q -m scratch; }; then
        setup_fail PIN-FILE "the scratch git repo"; return
    fi
    python3 -I -B "$P/repo/harness/pubbench/pubbench.py" pins > "$P/r9.out" 2> "$P/r9.err"; r9=$?
    cat "$P/r9.out" "$P/r9.err"
    n=$(python3 -I -B - "$HERE" "$P/r9.out" "$P/repo/harness/pubbench/PUBLIC.pins" "$(git -C "$P/repo" rev-parse HEAD)" <<'PYEOF'
import sys
sys.path.insert(0, sys.argv[1])
import pubbench as p
nine, err = p.read_pins(sys.argv[2])
pub, perr = p.read_public_pins(sys.argv[3])
bad = [k for k in p.PIN_NAMES if not nine or (nine[k] != (sys.argv[4] if k == "harness_commit" else pub.get(k)))]
print("ok" if nine and not err and not perr and not bad else "read_pins %s %s; differs %s" % (err, perr, bad))
PYEOF
)
    [ $r9 = 0 ] && [ "$n" = ok ] || why="$why scratch repo pins rc=$r9 $n;"
    python3 -I - "$HERE/PUBLIC.pins" "$P" <<'PYEOF' > "$P/v.out"
import sys
L = open(sys.argv[1]).read().splitlines()
def sub(key, f):
    n = sum(1 for l in L if l.startswith(key + "="))
    return [key + "=" + f(l[len(key) + 1:]) if l.startswith(key + "=") else l for l in L], n
first = next(l for l in L if l.strip() and not l.startswith("#"))
kk = "kunit_cpte_spill" if any(l.startswith("kunit_cpte_spill=") for l in L) else next(l.split("=")[0] for l in L if l.startswith("kunit_"))
v = {"release": sub("release", lambda x: x[:-1] + ("e" if x[-1] != "e" else "f")),
     "commit39": sub("kernel_commit", lambda x: x[:-1]), "kit": sub("kbuild", lambda x: "pubbench-kit"),
     "unknown": (L + ["foo=1"], 1), "dup": (L + [first], 1), "kunit": sub(kk, lambda x: x.split("/")[0])}
for name, (lines, n) in v.items():
    open("%s/v-%s.pins" % (sys.argv[2], name), "w").write("\n".join(lines) + "\n")
    print(name, n)
PYEOF
    for k in release:'release ' commit39:'kernel_commit ' kit:'kbuild ' unknown:'unknown key foo' dup:'duplicate key' kunit:'is not <suite pass>/<Totals pass>'; do
        n=${k%%:*}
        if cmp -s "$P/v-$n.pins" "$HERE/PUBLIC.pins" || ! grep -qx "$n 1" "$P/v.out"; then pre="$pre variant $n: no change;"; continue; fi
        out=$($PY pins --check --pins "$P/v-$n.pins" 2>&1); rc=$?
        echo "$out" | grep 'error' | sed "s/^/v-$n: /"
        [ $rc = 2 ] && echo "$out" | grep -q "PINS-CHECK error: .*${k#*:}" || why="$why variant $n rc=$rc;"
    done
    # WT-1: the repo's `pins` (a clean clone: the tree is its only fault) on its PUBLIC.pins with kernel_tree := FOLD_KT
    cp "$P/repo/harness/pubbench/PUBLIC.pins" "$P/v-wt1.pins"
    pin_set "$P/v-wt1.pins" kernel_tree=$FOLD_KT
    python3 -I -B "$P/repo/harness/pubbench/pubbench.py" pins --pins "$P/v-wt1.pins" > "$P/wt1.out" 2> "$P/wt1.err"; rcw1=$?
    sed 's/^/WT-1: /' "$P/wt1.err" "$P/wt1.out"
    if [ "$(diff "$P/repo/harness/pubbench/PUBLIC.pins" "$P/v-wt1.pins" | grep -c '^>')" != 1 ] || [ "$FOLD_KT" = "$(pin_get "$HERE/PUBLIC.pins" kernel_tree)" ] || [ $r9 != 0 ]; then
        pre="$pre WT-1: no one-line kernel_tree change, or the repo's own pins rc=$r9;"
    else
        [ $rcw1 = 2 ] && grep -q '^PUBBENCH-PINS refused: .*kernel_tree' "$P/wt1.err" && [ ! -s "$P/wt1.out" ] || why="$why WT-1 pins rc=$rcw1 (want 2 naming kernel_tree);"
    fi
    # si DIR PINSFILE SID: set_init of DIR's pubbench.py (so its PUBLIC.pins), queue in $P/q; prints rc= and the output on one line
    si() {
        python3 -I -B - "$1" "$2" "$3" "$P/q" <<'PYEOF'
import contextlib, io, sys
sys.path.insert(0, sys.argv[1])
import pubbench as p
b = io.StringIO()
with contextlib.redirect_stdout(b):
    rc = p.set_init(sys.argv[3], "main", sys.argv[2], logdir=sys.argv[4], now=1798243200)
print("rc=%s %s" % (rc, b.getvalue().strip().replace("\n", " | ")))
PYEOF
    }
    o0=$(si "$P/repo/harness/pubbench" "$P/r9.out" wt0); echo "WT-0: $o0"
    # WT-2: the WT-1 file as the PUBLIC.pins of a copy of pubbench.py, the repo's nine-pin text
    cp "$HERE/pubbench.py" "$P/wt/pubbench.py"; cp "$P/v-wt1.pins" "$P/wt/PUBLIC.pins"
    o2=$(si "$P/wt" "$P/r9.out" wt2); echo "WT-2: $o2"
    # WT-3: the nine-pin text with kernel_commit := FOLD_KC and its release, against the repo's PUBLIC.pins
    rel=$(pin_get "$P/r9.out" release)
    cp "$P/r9.out" "$P/v-wt3.txt"
    pin_set "$P/v-wt3.txt" kernel_commit=$FOLD_KC release=${rel%-g*}-g${FOLD_KC:0:12}
    o3=$(si "$P/repo/harness/pubbench" "$P/v-wt3.txt" wt3); echo "WT-3: $o3"
    if [ $r9 != 0 ] || [ "${o0%% *}" != rc=0 ]; then pre="$pre WT-0: set init of the repo's own nine-pin text: $o0;"
    else
        [ "${o2%% *}" = rc=2 ] && case $o2 in *kernel_tree*) true ;; *) false ;; esac \
            || why="$why WT-2 set init [$o2] (want rc=2 naming kernel_tree);"
        if [ "$(diff "$P/r9.out" "$P/v-wt3.txt" | grep -c '^>')" != 2 ]; then pre="$pre WT-3: not two changed lines;"
        else
            [ "${o3%% *}" = rc=2 ] && case $o3 in *"kernel_commit $FOLD_KC"*"release ${rel%-g*}-g${FOLD_KC:0:12}"*) true ;; *) false ;; esac \
                || why="$why WT-3 set init --pins [$o3] (want rc=2 naming kernel_commit and release);"
        fi
    fi
    if [ -n "$why" ]; then bad PIN-FILE "$why${pre:+ SETUP:$pre}"
    elif [ -n "$pre" ]; then setup_fail PIN-FILE "$pre"
    else ok PIN-FILE; fi
}

# PIN-REPIN: a scratch copy of the readers (the bench-host script, pubbench.py, remote-run.sh, PUBLIC.pins) in which only PUBLIC.pins changes shows
# the new values in every reader (RP-a as is, RP-b the fold); RP-c: a stale literal line in the copy's remote-run.sh must be seen
# as a mismatch; RP-d: a PENDING bzImage pin stops `remote-run.sh RUNID ...` (scratch HOME) before its lock, copy or check.
pin_repin_row() {
    local P=$HP/rp C=$HP/rp why="" got want kc bzs prs n0 n1 rc out stale
    fold_pins || { setup_fail PIN-REPIN "the fold target: $FOLD_WHY"; return; }
    mkdir -p "$P/harness/pubbench" "$P/stub" "$P/q" "$P/home/bench-root/kits/kit-bench" "$P/home/bench-root/kits/x" \
        || { setup_fail PIN-REPIN "no scratch dir"; return; }
    cp "$HARNESS/benchhost.sh" "$C/harness/benchhost.sh"
    cp "$HERE/pubbench.py" "$HERE/remote-run.sh" "$HERE/PUBLIC.pins" "$C/harness/pubbench/"
    rr() { "${NOPIN_ENV[@]}" bash "$C/harness/pubbench/remote-run.sh" pins 2>&1; }
    # RP-a: the copy as is
    got=$(rr); want=$(pins_line "$HERE/PUBLIC.pins"); echo "RP-a: $got"
    [ "$got" = "$want" ] || why="$why RP-a got [$got] want [$want];"
    # RP-b: the fold.  the bench-host script put sends the pins' build name: first with sha pins of real scratch files (a stub ssh and rsync record
    # what would go out), then with bzimage 64 x b, which no file has, so put must refuse naming that sha before any ssh.
    # RP-put: the copy's provisioner_src is kits/x/prov, not the kit's path; put must hash and send that file.  A file of
    # the same content at the old kit path is the decoy: a put that still reads the kit path passes the sha and sends the decoy.
    printf '#!/bin/bash\nprintf "%%s\\n" "${@: -1}" >> "%s/calls"\n' "$P" > "$P/stub/ssh"
    printf '#!/bin/bash\nprintf "rsync %%s\\n" "$*" >> "%s/calls"\n' "$P" > "$P/stub/rsync"
    chmod 755 "$P/stub/ssh" "$P/stub/rsync"; : > "$P/calls"
    echo bz > "$P/bz.img"; echo pr > "$P/home/bench-root/kits/x/prov"; echo pr > "$P/home/bench-root/kits/kit-bench/cpte-provisioner"
    bzs=$(sha256sum "$P/bz.img" | cut -d' ' -f1); prs=$(sha256sum "$P/home/bench-root/kits/x/prov" | cut -d' ' -f1)
    pin_set "$C/harness/pubbench/PUBLIC.pins" kernel_commit=$FOLD_KC kernel_tree=$FOLD_KT release=7.4.0-rc3-g${FOLD_KC:0:12} \
        kbuild=pubbench-fold bzimage_sha256=$bzs provisioner_sha256=$prs provisioner_src=kits/x/prov || { setup_fail PIN-REPIN "pin_set"; return; }
    putrun() { "${NOPIN_ENV[@]}" -u BENCH_LANE HOME="$P/home" PATH="$P/stub:$PATH" PUBBENCH_BZ="$P/bz.img" timeout --foreground 60 bash "$C/harness/benchhost.sh" put; }
    putrun > "$P/put2.out" 2>&1; rc=$?
    cat "$P/put2.out" "$P/calls"
    [ $rc = 0 ] && grep -qx 'mkdir -p ~/bench-root/build/pubbench-fold/arch/x86/boot ~/bench-root/pubbench-bin' "$P/calls" \
        && grep -q "^rsync .* $P/bz.img user@bench-host:bench-root/build/pubbench-fold/arch/x86/boot/bzImage\$" "$P/calls" \
        && grep -q "sha256 (ctl): $bzs bzImage, $prs cpte-provisioner\$" "$P/put2.out" || why="$why RP-b put rc=$rc (want 0, build/pubbench-fold, the pinned shas);"
    grep -q "^rsync .* $P/home/bench-root/kits/x/prov user@bench-host:bench-root/pubbench-bin/cpte-provisioner\$" "$P/calls" \
        && ! grep -q 'kit-bench' "$P/calls" && echo "RP-put: the provisioner sent is provisioner_src kits/x/prov" \
        || why="$why RP-put: put did not send ~/bench-root/kits/x/prov (provisioner_src) alone;"
    pin_set "$C/harness/pubbench/PUBLIC.pins" bzimage_sha256=$(printf 'b%.0s' $(seq 64)) provisioner_sha256=$(printf 'c%.0s' $(seq 64))
    cmp -s "$C/harness/pubbench/PUBLIC.pins" "$HERE/PUBLIC.pins" && { setup_fail PIN-REPIN "the copy's PUBLIC.pins equals the real one"; return; }
    n0=$(wc -l < "$P/calls"); putrun > "$P/put1.out" 2>&1; rc=$?; n1=$(wc -l < "$P/calls")
    cat "$P/put1.out"
    [ $rc = 1 ] && [ "$n0" = "$n1" ] && grep -q "SETUP-FAIL bzImage sha256 differs (want $(printf 'b%.0s' $(seq 64)) for build/pubbench-fold)" "$P/put1.out" \
        || why="$why RP-b put with bz 64xb rc=$rc ssh-calls $n0->$n1;"
    got=$(rr); echo "RP-b: $got"
    want="PUBBENCH-PINS kbuild=pubbench-fold bz_sha=$(printf 'b%.0s' $(seq 64)) ksha=${FOLD_KC:0:12} pr_sha=$(printf 'c%.0s' $(seq 64)) tpl_sha=$(pin_get "$HERE/PUBLIC.pins" template_sha256)"
    [ "$got" = "$want" ] && [ "$got" = "$(pins_line "$C/harness/pubbench/PUBLIC.pins")" ] || why="$why RP-b pins [$got];"
    got=$("${NOPIN_ENV[@]}" python3 -I -B - "$C/harness/pubbench" "$P/q" <<'PYEOF' 2>&1 | tail -1
import contextlib, io, os, sys
sys.path.insert(0, sys.argv[1])
import pubbench as p
pub, errs = p.read_public_pins()
nine = {k: (pub[k] if pub.get(k, p.PENDING) != p.PENDING else "d" * 64) for k in p.PIN_NAMES if k != "harness_commit"}
nine["harness_commit"] = "f" * 40
pf = os.path.join(sys.argv[2], "ninepins.txt")
open(pf, "w").write("".join("%s=%s\n" % (k, nine[k]) for k in p.PIN_NAMES))
with contextlib.redirect_stdout(io.StringIO()):
    rc = p.set_init("rpb", "main", pf, logdir=sys.argv[2], now=1798243200)
st = p.read_queue(p.queue_path("rpb", sys.argv[2]))
env = p.ProdHooks("rpb", logdir=sys.argv[2]).set_env(st, next(i for i in st.items if not i.stock))
print("errs=%d init=%s PUBBENCH_KSHA=%s PUBBENCH_KBUILD=%s" % (len(errs), rc, env.get("PUBBENCH_KSHA"), env.get("PUBBENCH_KBUILD")))
PYEOF
)
    echo "RP-b set_env: $got"
    [ "$got" = "errs=0 init=0 PUBBENCH_KSHA=${FOLD_KC:0:12} PUBBENCH_KBUILD=pubbench-fold" ] || why="$why RP-b set_env [$got];"
    python3 -I -B "$C/harness/pubbench/pubbench.py" pins --check > "$P/chk.out" 2>&1; rc=$?
    cat "$P/chk.out"
    [ $rc = 0 ] && [ "$(tail -1 "$P/chk.out")" = "PINS-CHECK $C/harness/pubbench/PUBLIC.pins: PASS" ] || why="$why RP-b pins --check rc=$rc;"
    # RP-c: one stale line after the KSHA default (the real pin's 12 hex, an old value for the fold) must make the comparison fail
    kc=$(pin_get "$HERE/PUBLIC.pins" kernel_commit); stale=${kc:0:12}
    sed "/^KSHA=\${PUBBENCH_KSHA:-\${KC:0:12}}\$/a KSHA=\${PUBBENCH_KSHA:-$stale}" "$HERE/remote-run.sh" > "$C/harness/pubbench/remote-run.sh"
    if [ "$(diff "$HERE/remote-run.sh" "$C/harness/pubbench/remote-run.sh" | grep -c '^>')" != 1 ]; then why="$why RP-c: SETUP (the stale line was not added);"
    else
        got=$(rr); echo "RP-c: $got"
        [ "$got" != "$(pins_line "$C/harness/pubbench/PUBLIC.pins")" ] && echo "RP-c: the stale line is detected (ksha differs from the pin)" \
            || why="$why RP-c not detected [$got];"
    fi
    cp "$HERE/remote-run.sh" "$C/harness/pubbench/remote-run.sh"
    # RP-d: bzimage PENDING, no override: exit 2 at once under a scratch HOME (no PUBBENCH-JOB, nothing made under it)
    pin_set "$C/harness/pubbench/PUBLIC.pins" bzimage_sha256=PENDING
    "${NOPIN_ENV[@]}" HOME="$P/home" timeout --foreground 60 bash "$C/harness/pubbench/remote-run.sh" pb-main-b0-a1-20261226-000000-hportrpd 4 main 0 1 60 > "$P/d.out" 2>&1 < /dev/null; rc=$?
    cat "$P/d.out"
    [ $rc = 2 ] && grep -qx 'PUBBENCH: SETUP-FAIL pin bzimage_sha256 PENDING' "$P/d.out" && ! grep -q 'PUBBENCH-JOB' "$P/d.out" \
        && [ ! -e "$P/home/bench-root/build" ] && [ ! -e "$P/home/bench-root/.locks" ] && [ ! -e "$P/home/bench-root/logs" ] \
        || why="$why RP-d rc=$rc;"
    [ -z "$why" ] && ok PIN-REPIN || bad PIN-REPIN "$why"
}

# PIN-STALE: no value of PUBLIC.pins (64/40 hex, first 12) and neither old kit value outside PUBLIC.pins, fixtures/ and rows-*.txt, in
# HEAD and in the work tree; the counter-case: the same pattern finds one stale line injected into a copy of remote-run.sh.
# PS-FOLD: a scratch copy of the harness (the work tree's tracked files the grep reads) with only its PUBLIC.pins re-pinned
# to the fold target FOLD_KC / FOLD_KT: the pattern built from that file finds nothing in the copy (no other file names the target).
STALE_PATHS=(-- harness ':!harness/pubbench/PUBLIC.pins' ':!harness/pubbench/fixtures' ':!harness/rows-*.txt')
# stale_re FILE: the PIN-STALE pattern of a pin file; sets STALE_RE and STALE_NV (the number of 40/64-hex pin values in it)
stale_re() {
    local k v
    STALE_RE="9d99f8e1""9314|b145fc15""468c"      # the old kit's bzImage sha and kernel: split so this file does not hold them
    STALE_NV=0
    for k in $(sed -n 's/^\([a-z0-9_]*\)=\([0-9a-f]\{40\}\|[0-9a-f]\{64\}\)$/\1/p' "$1"); do
        v=$(pin_get "$1" "$k"); STALE_RE="$STALE_RE|${v:0:12}"; STALE_NV=$((STALE_NV + 1))
    done
}
pin_stale_row() {
    local P=$HP/ps R re k nv rc_h rc_w rc_f n fre
    R=$(dirname "$HARNESS")
    mkdir -p "$P" || { setup_fail PIN-STALE "no scratch dir"; return; }
    stale_re "$HERE/PUBLIC.pins"; re=$STALE_RE; nv=$STALE_NV
    echo "PIN-STALE pattern ($nv pin values): $re"
    git -C "$R" grep -n -E "$re" HEAD "${STALE_PATHS[@]}" > "$P/head.out"; rc_h=$?
    git -C "$R" grep -n -E "$re" "${STALE_PATHS[@]}" > "$P/work.out"; rc_w=$?
    cat "$P/head.out" "$P/work.out"
    k=$(pin_get "$HERE/PUBLIC.pins" kernel_commit)
    sed "/^KSHA=/a KSHA=\${PUBBENCH_KSHA:-${k:0:12}}" "$HERE/remote-run.sh" > "$P/remote-run.sh"
    grep -n -E "$re" "$P/remote-run.sh" > "$P/cc.out"; n=$(wc -l < "$P/cc.out")
    cat "$P/cc.out"
    # PS-FOLD
    fold_pins || { setup_fail PIN-STALE "PS-FOLD: the fold target: $FOLD_WHY"; return; }
    mkdir -p "$P/fold" || { setup_fail PIN-STALE "PS-FOLD: no scratch dir"; return; }
    git -C "$R" ls-files -z "${STALE_PATHS[@]}" | tar -C "$R" --null -T - -cf - | tar -C "$P/fold" -xf -
    cp "$HERE/PUBLIC.pins" "$P/fold.pins"
    pin_set "$P/fold.pins" kernel_commit=$FOLD_KC kernel_tree=$FOLD_KT release=7.4.0-rc3-g${FOLD_KC:0:12}
    stale_re "$P/fold.pins"; fre=$STALE_RE
    if [ ! -f "$P/fold/harness/pubbench/selftest.sh" ] || [ "$(diff "$HERE/PUBLIC.pins" "$P/fold.pins" | grep -c '^>')" != 3 ] \
       || [[ "|$fre|" != *"|${FOLD_KC:0:12}|"* ]] || [[ "|$fre|" != *"|${FOLD_KT:0:12}|"* ]]; then
        setup_fail PIN-STALE "PS-FOLD: the copy or its re-pinned PUBLIC.pins (3 lines changed, the pattern naming ${FOLD_KC:0:12} and ${FOLD_KT:0:12}) was not made"
        return
    fi
    grep -rn -E "$fre" "$P/fold" > "$P/fold.out"; rc_f=$?
    echo "PS-FOLD pattern: $fre"; sed "s|^$P/fold/||" "$P/fold.out"
    if [ "$nv" -lt 1 ]; then setup_fail PIN-STALE "no 40/64-hex value in PUBLIC.pins"
    elif [ $rc_h = 1 ] && [ ! -s "$P/head.out" ] && [ $rc_w = 1 ] && [ ! -s "$P/work.out" ] && [ "$n" = 1 ] && grep -q "KSHA=\${PUBBENCH_KSHA:-${k:0:12}}" "$P/cc.out" \
         && [ $rc_f = 1 ] && [ ! -s "$P/fold.out" ]; then
        ok PIN-STALE
    else bad PIN-STALE "HEAD rc=$rc_h work tree rc=$rc_w (want 1, empty); counter-case lines $n (want 1); PS-FOLD grep rc=$rc_f lines $(wc -l < "$P/fold.out") (want 1, 0)"; fi
}

# PIN-COUNTERS: pincheck on fixtures/pincheck-pub25.log (the boot log's banner and KTAP lines) and seven variants.  The pins are the
# values, i.e. PUBLIC.pins as first committed (git history; a later re-pin does not change the row).
pin_counters_row() {
    local P=$HP/pc FX=$FXD/pincheck-pub25.log c0 why="" v want key d out rc
    mkdir -p "$P" || { setup_fail PIN-COUNTERS "no scratch dir"; return; }
    c0=$(git -C "$HARNESS" log --diff-filter=A --format=%H -- pubbench/PUBLIC.pins | tail -1)
    if [ -z "$c0" ] || ! git -C "$HARNESS" show "$c0:harness/pubbench/PUBLIC.pins" > "$P/pins" 2>/dev/null; then
        setup_fail PIN-COUNTERS "no committed PUBLIC.pins in this clone's history"; return
    fi
    # a key added to PUBLIC_KEYS after that commit (provisioner_src) is taken from PUBLIC.pins, and a key renamed since
    # (initramfs_sha256 -> initramfs_content_sha256) is dropped: pincheck reads release and kunit_*
    local added
    added=$(python3 -I -B - "$HERE" "$P/pins" <<'PYEOF'
import sys
sys.path.insert(0, sys.argv[1])
import pubbench as p
lines = open(sys.argv[2]).read().splitlines()
key = lambda l: l.split("=", 1)[0]
known = lambda l: "=" not in l or l.startswith("#") or key(l) in p.PUBLIC_KEYS or p.KUNIT_KEY_RE.fullmatch(key(l))
old = {key(l) for l in lines if "=" in l and not l.startswith("#")}
cur, _ = p.read_public_pins()
add = [k for k in p.PUBLIC_KEYS if k not in old and k in cur]
drop = [key(l) for l in lines if not known(l)]
open(sys.argv[2], "w").write("".join(l + "\n" for l in lines if known(l)) + "".join("%s=%s\n" % (k, cur[k]) for k in add))
print((" ".join(add) or "none") + "; dropped: " + (" ".join(drop) or "none"))
PYEOF
)
    echo "PIN-COUNTERS pins: PUBLIC.pins of ${c0:0:12} (keys added later, from PUBLIC.pins: $added)"
    cp "$FX" "$P/P1.log"
    sed -E 's/(Linux version [^ ]*-g)[0-9a-f]{12} /\1d102b4976cfc /' "$FX" > "$P/P2.log"
    sed 's/^\(\[[ .0-9]*\] # cpte_spill: \)pass:39 fail:0 skip:0 total:39\(\r\?\)$/\1pass:38 fail:1 skip:0 total:39\2/' "$FX" > "$P/P3.log"
    sed 's/^\(\[[ .0-9]*\] # Totals: \)pass:97 fail:0 skip:0 total:97\(\r\?\)$/\1pass:98 fail:0 skip:0 total:98\2/' "$FX" > "$P/P4.log"
    sed '/^\[[ .0-9]*\] # zsmalloc_slot: pass:/d' "$FX" > "$P/P5.log"
    { cat "$FX"; echo '[  140.000000]     not ok 4 cpte_extra_case'; } > "$P/P6.log"
    { cat "$FX"; echo '[  140.000000] # extra_suite: pass:1 fail:0 skip:0 total:1'; echo '[  140.000001] # Totals: pass:1 fail:0 skip:0 total:1'; } > "$P/P7.log"
    sed 's/\[ *[0-9]*\.[0-9]*\]/[    9.000000]/g' "$FX" > "$P/P8.log"
    # preconditions: each variant changed exactly what it says (diff line counts; the fixture's lines end in CR LF, as on the serial log)
    for v in P2:2 P3:2 P4:2 P5:1 P6:1 P7:2 P8:$((2 * $(grep -c '\[ *[0-9]*\.[0-9]*\]' "$FX"))); do
        d=$(diff "$FX" "$P/${v%%:*}.log" | grep -c '^[<>]')
        [ "$d" = "${v#*:}" ] || { setup_fail PIN-COUNTERS "variant ${v%%:*} changed $d diff lines, want ${v#*:}"; return; }
    done
    for v in P1:PASS: P2:FAIL:release P3:FAIL:'cpte_spill: pass:38' P4:FAIL:'cpte_spill Totals: pass:98' P5:FAIL:suites P6:FAIL:'not ok' \
             P7:FAIL:suites P8:PASS:; do
        key=${v%%:*}; want=${v#*:}; want=${want%%:*}; d=${v#*:*:}
        out=$($PY pincheck --pins "$P/pins" "$P/$key.log"); rc=$?
        echo "CC-$key: ${out#PINCHECK $P/}"
        case $want in
        PASS) [ $rc = 0 ] && [ "$out" = "PINCHECK $P/$key.log: PASS" ] || why="$why CC-$key rc=$rc (want PASS);" ;;
        FAIL) [ $rc = 1 ] && case $out in "PINCHECK $P/$key.log: FAIL "*"$d"*) true ;; *) false ;; esac || why="$why CC-$key rc=$rc (want FAIL naming '$d');" ;;
        esac
    done
    [ -z "$why" ] && ok PIN-COUNTERS || bad PIN-COUNTERS "$why"
}
pinport_rows() { pin_file_row; pin_repin_row; pin_stale_row; pin_counters_row; }

# the guest gate's judge (tests/pubbench/bench-run.sh judge, busybox sh and awk as in
# the guest) at each limit's edge: pre 8 KiB p50 300 / 301, p99 500 / 500.1, p99.9 5000 / 5000.1 us; post 8 KiB p99 500 / 500.1 (p50 and
# p99.9 not judged after phase 5); the pre 64 KiB write 120.0 / 119.9 MiB/s; 64 KiB read INFO; garbled latb output, an I/O error and two
# LATB lines FAIL.
bp_gate_row() {
    local bb="" b w out why="" L='LATB randread bs=8192 n=1000 mean=100.0 p50=%s p99=%s p999=%s max=9000.0 us MiBps=50.0'
    local W='LATB seqwrite1 bs=65536 n=16384 mean=300.0 p50=300.0 p99=400.0 p999=500.0 max=900.0 us MiBps=%s'
    for b in /usr/sbin/busybox /usr/bin/busybox; do [ -x "$b" ] && { bb=$b; break; }; done
    [ -n "$bb" ] || { setup_fail BP-GATE "no busybox on this host (the guest's shell)"; return; }
    [ -r "$HARNESS/tests/pubbench/bench-run.sh" ] || { setup_fail BP-GATE "no tests/pubbench/bench-run.sh"; return; }
    # want PH KIND INPUT EXPECTED-LINE
    want() {
        out=$(printf '%s\n' "$3" | "$bb" sh "$HARNESS/tests/pubbench/bench-run.sh" judge "$1" "$2")
        echo "BP-GATE $1 $2: $out"
        [ "$out" = "$4" ] || why="$why [$1 $2 '$3' gave '$out', want '$4']"
    }
    want pre r8192 "$(printf "$L" 300 500.0 5000.0)" "PUBBENCH-DISKGATE pre bs=8192 n=1000 p50_us=300 p99_us=500.0 p999_us=5000.0 PASS"
    want pre r8192 "$(printf "$L" 301 100.0 100.0)" "PUBBENCH-DISKGATE pre bs=8192 n=1000 p50_us=301 p99_us=100.0 p999_us=100.0 FAIL"
    want pre r8192 "$(printf "$L" 100.0 500.1 600.0)" "PUBBENCH-DISKGATE pre bs=8192 n=1000 p50_us=100.0 p99_us=500.1 p999_us=600.0 FAIL"
    want pre r8192 "$(printf "$L" 100.0 400.0 5000.1)" "PUBBENCH-DISKGATE pre bs=8192 n=1000 p50_us=100.0 p99_us=400.0 p999_us=5000.1 FAIL"
    want post r8192 "$(printf "$L" 300.0 500.0 9000.0)" "PUBBENCH-DISKGATE post bs=8192 n=1000 p50_us=300.0 p99_us=500.0 p999_us=9000.0 PASS"
    want post r8192 "$(printf "$L" 100.0 500.1 600.0)" "PUBBENCH-DISKGATE post bs=8192 n=1000 p50_us=100.0 p99_us=500.1 p999_us=600.0 FAIL"
    want pre w65536 "$(printf "$W" 120.0)" "PUBBENCH-DISKGATE pre bs=65536 write MiBps=120.0 PASS"
    want pre w65536 "$(printf "$W" 119.9)" "PUBBENCH-DISKGATE pre bs=65536 write MiBps=119.9 FAIL"
    want pre w65536 "io: Input/output error" "PUBBENCH-DISKGATE pre bs=65536 write MiBps=none FAIL"
    want pre r65536 "LATB randread bs=65536 n=300 mean=900.0 p50=900.0 p99=9000.0 p999=9900.0 max=9999.0 us MiBps=60.0" \
        "PUBBENCH-DISKGATE pre bs=65536 n=300 p50_us=900.0 p99_us=9000.0 p999_us=9900.0 INFO"
    want pre r8192 "LATB randread bs=8192 n=1000 mean=1.0 p50=1.0 p99=x p999=1.0 max=1.0 us MiBps=1.0" \
        "PUBBENCH-DISKGATE pre bs=8192 n=none p50_us=none p99_us=none p999_us=none FAIL"
    want pre r8192 "$(printf "$L" 100.0 100.0 100.0)
$(printf "$L" 100.0 100.0 100.0)" "PUBBENCH-DISKGATE pre bs=8192 n=none p50_us=none p99_us=none p999_us=none FAIL"
    want pre r8192 "$(printf "$W" 999.0)" "PUBBENCH-DISKGATE pre bs=8192 n=none p50_us=none p99_us=none p999_us=none FAIL"
    [ -z "$why" ] && ok BP-GATE || bad BP-GATE "$why"
}

trap cleanup EXIT
fail=0
FXD="$HERE/fixtures"
step() { echo; echo "=== $*"; }
ok() { echo "SELFTEST-ROW $1: PASS"; }
bad() { echo "SELFTEST-ROW $1: FAIL ($2)"; fail=1; }
setup_fail() { echo "SELFTEST-ROW $1: SETUP-FAIL ($2)"; fail=1; }

# queue_rows: the (Amendment 5) rows that need a shell: row WATCH (remote-run.sh's stop poll, local, a `sleep` job) and
# row STOPREQ (the bench-host script stopreq refuses a bad run id before any ssh).  `selftest.sh pq` runs only these.
queue_rows() {
    local P=$S/pq rid=pb-main-b0-a4-20261226-000000-cctest rid2=pb-main-b0-a4-20261226-000001-cctest rc t i pg w1 w2
    mkdir -p "$P/stub" || { setup_fail CC-WATCH "no scratch dir"; return; }
    local pidsfile=$HOME/bench-root/logs/${BENCH_ROUND:-pubbench-selftest}.pids
    # run_watch ID SECONDS LOG RC: the real watch loop on a `sleep SECONDS` job, started in its own session; its group goes to $pidsfile
    run_watch() {
        setsid -f bash -c "echo \$\$ >> '$pidsfile'; timeout --foreground 150 bash '$HERE/remote-run.sh' watchtest '$P' '$1' $2 > '$3' 2>&1; echo \$? > '$4'" < /dev/null > /dev/null 2>&1
    }
    # (1) without a request file: the job (20 s) ends by itself; exit 0, no ABORT line
    t=$SECONDS; run_watch $rid2 20 "$P/w2.log" "$P/w2.rc"
    # (2) with the request file after 15 s: PUBBENCH-ABORT EARLY, exit 6 within 30 s, the job's group gone, the files removed
    run_watch $rid 120 "$P/w1.log" "$P/w1.rc"
    sleep 15; : > "$P/pubbench-$rid.stopreq"; local t1=$SECONDS
    for i in $(seq 1 60); do [ -s "$P/w1.rc" ] && [ -s "$P/w2.rc" ] && break; sleep 1; done
    pg=$(sed -n 's/^PUBBENCH-JOB group //p' "$P/w1.log" | head -1)
    cat "$P/w1.log" "$P/w2.log"
    if [ -s "$P/w1.rc" ] && [ "$(cat "$P/w1.rc")" = 6 ] && grep -q '^PUBBENCH-ABORT EARLY request at ' "$P/w1.log" && [ $((SECONDS - t1)) -le 30 ] \
       && [ -n "$pg" ] && [ ! -d "/proc/$pg" ] && grep -qx "$pg" "$P/pubbench.pids"; then
        [ ! -e "$P/pubbench-$rid.stopreq" ] && [ ! -e "$P/pubbench-$rid-job.pgid" ] && w1=ok || w1="files left"
    else
        w1="rc=$(cat "$P/w1.rc" 2>/dev/null) pg=$pg alive=$([ -d "/proc/${pg:-0}" ] && echo yes || echo no) $(tr '\n' '|' < "$P/w1.log" | cut -c1-200)"
    fi
    if [ -s "$P/w2.rc" ] && [ "$(cat "$P/w2.rc")" = 0 ] && ! grep -q 'PUBBENCH-ABORT' "$P/w2.log" && grep -q '^PUBBENCH-JOB ended after ' "$P/w2.log"; then w2=ok
    else w2="rc=$(cat "$P/w2.rc" 2>/dev/null) $(tr '\n' '|' < "$P/w2.log" | cut -c1-200)"; fi
    [ "$w1" = ok ] && [ "$w2" = ok ] && ok CC-WATCH || bad CC-WATCH "with request: $w1; without: $w2"
    # row STOPREQ: a bad run id exits 2 before any ssh (a stub ssh in front of PATH records a call and exits 99)
    printf '#!/bin/bash\necho called > "%s/ssh-called"\nexit 99\n' "$P" > "$P/stub/ssh"; chmod 755 "$P/stub/ssh"
    local bad_ok=1 a
    for a in 'pb-main-b0-a4;touch x' '../x' ''; do
        PATH="$P/stub:$PATH" bash "$HARNESS/benchhost.sh" stopreq "$a" > "$P/sr.out" 2>&1; rc=$?
        [ $rc = 2 ] || { bad_ok=0; echo "stopreq '$a': rc=$rc"; }
    done
    PATH="$P/stub:$PATH" bash "$HARNESS/benchhost.sh" stopreq > "$P/sr.out" 2>&1; [ $? = 2 ] || bad_ok=0
    local re_ok
    re_ok=$(python3 -I - "$HARNESS/benchhost.sh" <<'PYEOF'
import re, sys
src = open(sys.argv[1]).read()
m = re.search(r"^RUNID_RE='([^']*)'$", src, re.M)
if not m:
    print("no RUNID_RE")
    sys.exit(0)
rx = re.compile(m.group(1))
good = ["pb-main-b0-a4-20261225-225103-childcg3", "pb-main-b0-a4-20261225-055712-childcg", "pb-main-b0-a4-20261224-044009",
        "pb-main-b0-a4-20261224-134909-metatrial", "pb-A-b3-a1-20261226-000000-smoke", "pb-B-b0-a2-20261226-000000-set1"]
bad = ["pb-main-b0-a4;touch x", "../x", "", "pb-main-b0-a4-20261225-225103-x y", "pb-main-b0-a4-20261225-225103-x\n$(id)",
       "pb-C-b0-a4-20261225-225103", "pb-main-b0-a4-20261225-225103-a.b"]
print("ok" if all(rx.search(g) for g in good) and not any(rx.search(b) for b in bad) else "regex wrong")
PYEOF
)
    for a in 'pb-main-b0-a4;touch x' '../x' ''; do      # the check mode refuses the same ids, before any ssh
        PATH="$P/stub:$PATH" bash "$HARNESS/benchhost.sh" stopreq check "$a" > "$P/sr.out" 2>&1; rc=$?
        [ $rc = 2 ] || { bad_ok=0; echo "stopreq check '$a': rc=$rc"; }
    done
    PATH="$P/stub:$PATH" bash "$HARNESS/benchhost.sh" stopreq check > "$P/sr.out" 2>&1; [ $? = 2 ] || bad_ok=0
    if [ "$bad_ok" = 1 ] && [ ! -e "$P/ssh-called" ] && [ "$re_ok" = ok ]; then ok CC-STOPREQ
    else bad CC-STOPREQ "refusals ok=$bad_ok ssh-called=$([ -e "$P/ssh-called" ] && echo yes || echo no) regex: $re_ok"; fi
    lostguest_rows
    startby_rows
    pq_cleanup
}
if [ "${1:-}" = pq ]; then
    step "QUEUE shell rows only"
    queue_rows
    echo
    [ $fail = 0 ] && echo "PUBBENCH-SELFTEST-PQ: PASS" || echo "PUBBENCH-SELFTEST-PQ: FAIL"
    exit $fail
fi
# `selftest.sh row NAME`: one row alone (the mutant runs of use it); a-d: the whole of `pubbench.py selftest-data` (its
# set rows call set_init), as step (a)-(d) runs it
if [ "${1:-}" = row ]; then
    case ${2:-} in
    PIN-FILE) pin_file_row ;; PIN-REPIN) pin_repin_row ;; PIN-STALE) pin_stale_row ;; PIN-COUNTERS) pin_counters_row ;; BP-GATE) bp_gate_row ;;
    GUESTCHECK-TIME|PRODHOOKS|LEST|PIN-CONTENT|SPILLWERR|LOCALPORT|BENCHSET) $PY selftest-data --row "$2" || fail=1 ;;      # the python rows of `pubbench.py selftest-data`
    a-d) $PY selftest-data || fail=1 ;;
    *) echo "usage: $0 row PIN-FILE|PIN-REPIN|PIN-STALE|PIN-COUNTERS|BP-GATE|GUESTCHECK-TIME|PRODHOOKS|LEST|PIN-CONTENT|SPILLWERR|LOCALPORT|BENCHSET|a-d" >&2; exit 2 ;;
    esac
    echo
    [ $fail = 0 ] && echo "PUBBENCH-SELFTEST-ROW: PASS" || echo "PUBBENCH-SELFTEST-ROW: FAIL"
    exit $fail
fi

# from here on stdout and stderr also go to $S/all.out, which the last row (no-unmarked-fail) reads.  fds 3 and 4 keep the
# real ones; the tees end when the last check closes the pipes (each pid kept from $!, waited for with a timeout).
exec 3>&1 4>&2
exec > >(tee -a "$S/all.out"); tee_out=$!
exec 2> >(tee -a "$S/all.out" >&4); tee_err=$!

step "syntax"
bash -n "$HERE/remote-run.sh" && bash -n "$HERE/selftest.sh" && bash -n "$HARNESS/run.sh" && bash -n "$HARNESS/benchhost.sh" \
    && sh -n "$HARNESS/tests/pubbench/run.sh" && $PY --help > /dev/null && ok syntax || bad syntax "bash -n / sh -n / --help"

step "hostgate.sh --replay: the pass fixture and five failing copies, each at its exact boundary naming one criterion"
gt="$HERE/hostgate.sh"
out=$("$gt" --replay "$FXD/hostgate-pass.txt"); rc=$?
echo "$out"
[ $rc = 0 ] && [ "$out" = "HOSTGATE PASS iowait=0.50 other=0.60 load1=1.20 memavail_kb=20971520 pswpout_delta=0 window_s=60" ] && ok hostgate-pass || bad hostgate-pass "rc=$rc"
gate_fail() {   # NAME EXPECTED-NAME SED-EXPR: a copy of the pass fixture with the edit applied must FAIL naming exactly EXPECTED-NAME
    sed "$3" "$FXD/hostgate-pass.txt" > "$S/hg-$1.txt"
    out=$("$gt" --replay "$S/hg-$1.txt"); rc=$?
    echo "$out"
    case "$out" in "HOSTGATE FAIL "*" fail=$2") [ $rc = 1 ] && ok "hostgate-$1" || bad "hostgate-$1" "rc=$rc" ;; *) bad "hostgate-$1" "got [$out]" ;; esac
    rm -f "$S/hg-$1.txt"
}
gate_fail iowait iowait '/^=== B/,$ s/^cpu  103000 0 50600 8000000 23000 /cpu  103000 0 50600 8000000 26000 /'
gate_fail other other '/^=== B/,$ s/^cpu  103000 0 50600 /cpu  105400 0 50600 /'
gate_fail load1 load1 '/^=== B/,$ s/^1\.10 /4.00 /'
gate_fail memavail memavail '/^=== B/,$ s/20971520/12582912/'
gate_fail pswpout pswpout '/^=== B/,$ s/^pswpout 5000/pswpout 5001/'

step "(a)-(d) plan, discard rules, UNMEASURED, never-discard"
if $PY selftest-data > "$S/hdr.txt"; then ok a-d; else bad a-d "selftest-data"; fi
cat "$S/hdr.txt"
if [ "$($PY plan --seed 20261223 | md5sum)" = "$($PY plan --seed 20261223 | md5sum)" ]; then ok a-plan-cli-repeat; else bad a-plan-cli-repeat differs; fi
$PY plan --seed 20261223 | head -3

step "guest driver build (the flags mkinitramfs.sh uses) and a tiny all-phase host run"
if gcc -std=c11 -Wall -Wextra -Werror -O2 -o "$S/pubgen" "$HARNESS/tests/pubbench/pubgen.c"; then ok build-pubgen; else bad build-pubgen gcc; exit 1; fi
# R-VDALINE: the vda keys of a sample, byte-exact, from the fixtures (17- and 11-field lines, an absent inflight file)
base=" vda_rd_ios=239590 vda_rd_sec=12066858 vda_wr_ios=35530 vda_wr_sec=2010000"
v17=$("$S/pubgen" vdaline "$FXD/vda-diskstats-17.txt" "$FXD/vda-inflight.txt")
[ "$v17" = "$base vda_inflight_rd=3 vda_inflight_wr=1 vda_dc_ios=120 vda_dc_sec=983040" ] && ok vdaline-17 || bad vdaline-17 "got [$v17]"
v11=$("$S/pubgen" vdaline "$FXD/vda-diskstats-11.txt" "$FXD/vda-inflight.txt")
[ "$v11" = "$base vda_inflight_rd=3 vda_inflight_wr=1" ] && ok vdaline-11 || bad vdaline-11 "got [$v11]"
vno=$("$S/pubgen" vdaline "$FXD/vda-diskstats-17.txt" "$S/no-such-inflight")
[ "$vno" = "$base vda_dc_ios=120 vda_dc_sec=983040" ] && ok vdaline-no-inflight || bad vdaline-no-inflight "got [$vno]"
common="memtotal_kb=65536 app_mb=8 nolock=1 sample_s=2 self=$S/pubgen"
timeout --foreground 300 nice -n 19 "$S/pubgen" drive arm=1 case=main block=0 switches=20 cap_x=4 idle_s=3 $common > "$S/drive-main.log" 2>&1
echo "drive main rc=$? lines=$(wc -l < "$S/drive-main.log")"
timeout --foreground 120 nice -n 19 "$S/pubgen" drive arm=1 case=smoke block=0 phases=1,5 $common > "$S/drive-smoke.log" 2>&1
echo "drive smoke rc=$? lines=$(wc -l < "$S/drive-smoke.log")"
for c in main smoke; do
    grep -q 'PUBBENCH-RESULT .*datafail=0' "$S/drive-$c.log" && ok "drive-$c-result" || bad "drive-$c-result" "no RESULT with datafail=0"
done

step "(e) extract: add the disk and statfs keys a guest has (no source on ctl), then extract"
for c in main smoke; do
    awk 'BEGIN { print "PUBBENCH-FS-BASE path=/data f_blocks=4000000 f_bfree=3999000 f_bavail=3900000 bsize=4096" } /^PUBBENCH-SAMPLE/ { n++; printf "%s vda_rd_ios=%d vda_rd_sec=%d vda_wr_ios=%d vda_wr_sec=%d vda_inflight_rd=%d vda_inflight_wr=1 vda_dc_ios=%d vda_dc_sec=%d fs_blocks=4000000 fs_bfree=%d fs_bavail=3900000 fs_bsize=4096\n", $0, n, n*2048, n, n*4096, n % 4, n, n*8, 3999000 - n*10; next } { print }' \
        "$S/drive-$c.log" > "$S/fix-$c.log"
done
$PY extract --p99 "$S/p99.csv" "$S/fix-main.log" "$S/fix-smoke.log" > "$S/extract.csv"
echo "extract rc=$?"
head -c 600 "$S/extract.csv"; echo ...
rows=$(($(wc -l < "$S/extract.csv") - 1))
[ "$rows" = 2 ] && ok e-one-row-per-run || bad e-one-row-per-run "rows=$rows"
hdr=$(head -1 "$S/extract.csv")
miss=""
for col in M1_wr_GiB_p1 M1_wr_GiB_p1_2 M1_wr_GiB_p1_5_info M2_rd_GiB_p1 M2_rd_GiB_p1_2 M2_rd_GiB_p1_5_info M3_held_per_mem M3r_density M4_GiB M5a_GiB M5b_GiB \
           M6_sys_s_p1_2 M6_sys_s_p1_5_info rankworst_p1_2 added_GiB_p3 M1_wr_per_GiB_added_p3_info M1_wr_per_GiB_verified_p5_info \
           M6_user_s_p1_5 M6_steal_s_p1_5 M6_iowait_s_p1_5 M6_kswapd_s_p1_5 M6_prov_s_p1_5 \
           M7_p2_p50_ms M7_p2_p95_ms M7_p2_max_ms M7_p3_p50_ms M7_p3_p95_ms M7_p3_max_ms \
           M8_mem_some_s_p1_2 M8_mem_full_s_p1_2 M8_io_full_s_p1_2 M8_mem_some_s_p1_5_info M9_s_per_GiB M9_rankworst M9_partial_s_info M9_partial_GiB_info M9_partial_s_per_GiB_info p99_info_p2_ms smoke; do
    case ",$hdr," in *",$col,"*) ;; *) miss="$miss $col" ;; esac
done
[ -z "$miss" ] && ok e-columns || bad e-columns "missing:$miss"
# the main fixture (all phases): every measure whose source exists on the host must be non-empty
$PY extract "$S/fix-main.log" > "$S/hdr.txt"
empty=$(python3 -I - "$S/hdr.txt" <<'PYEOF'
import csv, sys
r = list(csv.DictReader(open(sys.argv[1])))[0]
need = ["M1_wr_GiB_p1_2", "M2_rd_GiB_p1_2", "M3_held_per_mem", "M3r_density", "M4_GiB", "M5a_GiB", "M5b_GiB", "M6_sys_s_p1_2",
        "M7_p2_p50_ms", "M7_p2_p95_ms", "M7_p2_max_ms", "M7_p3_p50_ms", "M7_p3_p95_ms", "M7_p3_max_ms",
        "M8_mem_some_s_p1_2", "M9_s_per_GiB", "p99_info_p2_ms"]
print(" ".join(k for k in need if r.get(k, "") == ""))
PYEOF
)
[ -z "$empty" ] && ok e-main-measures-nonempty || bad e-main-measures-nonempty "empty: $empty"
smoke_flag=$(python3 -I - "$S/extract.csv" <<'PYEOF'
import csv, sys
rows = list(csv.DictReader(open(sys.argv[1])))
print(",".join("%s:%s:M7p2=%s:ratio=%s" % (r["case"], r["smoke"], r["M7_p2_p50_ms"] or "N/A", r.get("ratio_a4_a1_M6_sys_s_p1_2") or "none") for r in rows))
PYEOF
)
echo "case:smoke:M7:ratio per row: $smoke_flag"
case $smoke_flag in *"smoke:1:M7p2=N/A:ratio=none"*) ok e-smoke-row-marked-no-ratio ;; *) bad e-smoke-row-marked-no-ratio "$smoke_flag" ;; esac
[ "$(wc -l < "$S/p99.csv")" = 2 ] && grep -q '^main,1,20,' "$S/p99.csv" && ok e-p99-apart || bad e-p99-apart "$(cat "$S/p99.csv")"
cat "$S/p99.csv"

step "(g) FIXES F2: an app lost to a signal is APP-LOST, not an OOM stop (host-only inject_sig=APP:SIG:PHASE)"
# inj_row NAME SPEC WANT_STOP WANT_PHASE [oomcheck]: the main drive plus inject_sig=SPEC.  A row whose injection did not fire,
# or whose host oom_kill counter moved during the drive, is a SETUP-FAIL (vacuous), not a PASS.
inj_row() {
    local n=$1 spec=$2 ws=$3 wp=$4 log="$S/inj-$1.log" o1 o2
    o1=$(sed -n 's/^oom_kill //p' /proc/vmstat)
    timeout --foreground 300 nice -n 19 "$S/pubgen" drive arm=1 case=main block=0 switches=200 cap_x=4 idle_s=3 $common inject_sig=$spec > "$log" 2>&1
    o2=$(sed -n 's/^oom_kill //p' /proc/vmstat)
    if ! grep -q '^PUBBENCH-INJECT ' "$log"; then
        echo "SELFTEST-ROW $n: SETUP-FAIL (inject_sig=$spec never fired: $(tail -2 "$log" | cut -c1-160 | tr '\n' '|'))"; fail=1; rm -f "$log"; return
    fi
    if [ "$o1" != "$o2" ]; then
        echo "SELFTEST-ROW $n: SETUP-FAIL (the host's oom_kill moved $o1 -> $o2 during the drive)"; fail=1; rm -f "$log"; return
    fi
    $PY extract "$log" > "$S/inj-$n.csv"
    local app=${spec%%:*} sig=${spec#*:}; sig=${sig%%:*}
    if grep -Eq "^PUBBENCH-APP-LOST app $app pid [0-9]+ signal $sig " "$log" &&
       grep -q "PUBBENCH-RESULT .* stop=$ws stop_phase=$wp .*apps_lost=1 .*m4_bytes=-1 " "$log" &&
       python3 -I - "$S/inj-$n.csv" <<'PYEOF'
import csv, sys
r = list(csv.DictReader(open(sys.argv[1])))[0]
sys.exit(0 if "APP-LOST" in r["classes"].split(",") and r["M4_GiB"] == "" else 1)
PYEOF
    then ok "$n"; else bad "$n" "expected stop=$ws stop_phase=$wp apps_lost=1 m4_bytes=-1 and class APP-LOST; $(grep -h 'PUBBENCH-APP-LOST\|PUBBENCH-RESULT\|PUBBENCH-STOP' "$log" | cut -c1-200 | tr '\n' '|')"; fi
    rm -f "$log" "$S/inj-$n.csv"
}
inj_row f2-sigbus-p2 3:7:2 applost 2
inj_row f2-sig9-no-oom 3:9:2 applost 2
inj_row f2-sigbus-p5 2:7:5 applost 5

step "(h) FIXES R1: the data-disk template's sha256 is checked (remote-run.sh check_sha), on every run"
# a 1 MiB stand-in: the right sha passes (rc 0, a PUBBENCH-SHA line); one changed byte at 4096 is SETUP-FAIL (rc 2)
head -c 1048576 /dev/zero > "$S/tpl-mini.img"
want=$(sha256sum "$S/tpl-mini.img" | cut -d' ' -f1)
bash "$HERE/remote-run.sh" checksha "$S/tpl-mini.img" "$want" template > "$S/tpl-a.txt" 2>&1; rc_a=$?
printf '\001' | dd of="$S/tpl-mini.img" bs=1 seek=4096 conv=notrunc 2> /dev/null
bash "$HERE/remote-run.sh" checksha "$S/tpl-mini.img" "$want" template > "$S/tpl-b.txt" 2>&1; rc_b=$?
cat "$S/tpl-a.txt" "$S/tpl-b.txt"
# and the run path really checks the template with it (a mutant that only tests for the file's existence has no such call)
if [ "$rc_a" = 0 ] && [ "$rc_b" = 2 ] && grep -q '^PUBBENCH-SHA template ' "$S/tpl-a.txt" && grep -q 'SETUP-FAIL template sha256 differs' "$S/tpl-b.txt" \
   && grep -q '^check_sha "\$TEMPLATE" "\$TPL_SHA" template' "$HERE/remote-run.sh" \
   && "${NOPIN_ENV[@]}" bash "$HERE/remote-run.sh" pins > "$S/tpl-pins.txt" 2>&1 \
   && grep -q " tpl_sha=$(pin_get "$HERE/PUBLIC.pins" template_sha256)\$" "$S/tpl-pins.txt" \
   && [[ $(pin_get "$HERE/PUBLIC.pins" template_sha256) =~ ^[0-9a-f]{64}$ ]]; then     # the design's sha is PUBLIC.pins' template pin
    ok r1-template-sha
else
    bad r1-template-sha "rc_a=$rc_a (want 0) rc_b=$rc_b (want 2), or the run path has no check_sha of \$TEMPLATE against PUBLIC.pins' template_sha256"
fi
cat "$S/tpl-pins.txt"; rm -f "$S/tpl-pins.txt"
rm -f "$S/tpl-mini.img" "$S/tpl-a.txt" "$S/tpl-b.txt"

step "(i) CHILDCG (amendment 3): the cgroup check of the driver and of pubgen cgcheck (host, no join)"
# The host runs the driver in whatever cgroup the selftest is in: cg_want=<that path> must pass, cg_want=/pubbench-none must be
# caught (rc 4 and a SETUP-FAIL line at app 0).  Mutant M1 (the compare always true, a scratch copy in $S) must fail cg-caught and
# cgcheck-root: a check that cannot fail is the counter-case.  Each row function returns 0 on PASS.
cg_own=$(sed -n 's/^0:://p' /proc/self/cgroup | head -1)
cg_drive() { local bin=$1; shift; timeout --foreground 120 nice -n 19 "$bin" drive arm=1 case=smoke block=0 phases=1,5 memtotal_kb=65536 app_mb=8 nolock=1 sample_s=2 self="$bin" "$@"; }
cg_row_caught() {	# BIN
    local rc
    cg_drive "$1" cg_want=/pubbench-none > "$S/cg-row.log" 2>&1; rc=$?
    [ "$rc" = 4 ] && grep -q "^SETUP-FAIL: pubbench cgroup: app 0 pid [0-9]* cgroup '0::" "$S/cg-row.log" && ! grep -q 'PUBBENCH-RESULT' "$S/cg-row.log"
}
cg_row_ok() {	# BIN [extra drive args]: rc 0, a RESULT with datafail=0, one PUBBENCH-CG line per app started
    local bin=$1 rc started n
    shift
    cg_drive "$bin" cg_want="$cg_own" "$@" > "$S/cg-ok.log" 2>&1; rc=$?
    started=$(sed -n 's/.*PUBBENCH-RESULT .*apps_started=\([0-9]*\) .*/\1/p' "$S/cg-ok.log")
    n=$(grep -c '^PUBBENCH-CG app=' "$S/cg-ok.log")
    echo "cg-ok: rc=$rc apps_started=${started:-none} PUBBENCH-CG lines=$n"
    [ "$rc" = 0 ] && grep -q 'PUBBENCH-RESULT .*datafail=0' "$S/cg-ok.log" && [ -n "$started" ] && [ "$n" = "$started" ] && [ "$n" -gt 0 ]
}
cg_row_cgcheck_root() { "$1" cgcheck $$ /pubbench-none > "$S/cg-row.log"; local rc=$?; cat "$S/cg-row.log"; [ "$rc" = 1 ] && grep -q ' match=0$' "$S/cg-row.log"; }
cg_row_cgcheck_self() { "$1" cgcheck $$ "$cg_own" > "$S/cg-row.log"; local rc=$?; cat "$S/cg-row.log"; [ "$rc" = 0 ] && grep -q ' match=1$' "$S/cg-row.log"; }
if [ -z "$cg_own" ]; then
    bad cg-rows "no '0::' line in /proc/self/cgroup (not a cgroup v2 host)"
else
    cg_cd=/sys/fs/cgroup$cg_own
    cg_row_caught "$S/pubgen" && ok cg-caught || bad cg-caught "rc 4 and SETUP-FAIL at app 0 expected: $(head -c 300 "$S/cg-row.log" | tr '\n' '|')"
    if [ -r "$cg_cd/memory.stat" ]; then cg_row_ok "$S/pubgen" cg_dir="$cg_cd"; else cg_row_ok "$S/pubgen"; fi && ok cg-ok || bad cg-ok "see the cg-ok line"
    echo "cg-ok: longest PUBBENCH-SAMPLE line $(grep '^PUBBENCH-SAMPLE' "$S/cg-ok.log" | awk '{ if (length($0) > m) m = length($0) } END { print m + 1 }') bytes (sbuf 16384); cg_dir=$([ -r "$cg_cd/memory.stat" ] && echo "$cg_cd" || echo none)"
    cg_row_cgcheck_root "$S/pubgen" && ok cgcheck-root || bad cgcheck-root "rc 1 and match=0 expected"
    cg_row_cgcheck_self "$S/pubgen" && ok cgcheck-self || bad cgcheck-self "rc 0 and match=1 expected"
    # M1: cg_match always true; the build must change the source (a sed that matches nothing is SETUP-FAIL, not a pass)
    sed 's|return !strncmp(line, "0::", 3) \&\& !strcmp(line + 3, want);|(void)line; (void)want; return 1;|' "$HARNESS/tests/pubbench/pubgen.c" > "$S/pubgen-m1.c"
    if cmp -s "$S/pubgen-m1.c" "$HARNESS/tests/pubbench/pubgen.c"; then
        echo "SELFTEST-ROW m1-mutant: SETUP-FAIL (the sed did not change cg_match)"; fail=1
    elif ! gcc -std=c11 -Wall -Wextra -Werror -O2 -I "$HARNESS/tests/pubbench" -o "$S/pubgen-m1" "$S/pubgen-m1.c"; then
        echo "SELFTEST-ROW m1-mutant: SETUP-FAIL (the mutant did not build)"; fail=1
    else
        m1a=PASS; m1b=PASS
        cg_row_caught "$S/pubgen-m1" > /dev/null 2>&1 || m1a=FAIL
        cg_row_cgcheck_root "$S/pubgen-m1" > /dev/null 2>&1 || m1b=FAIL
        echo "MUTANT CHILDCG-M1 (must FAIL): cg-caught $m1a, cgcheck-root $m1b (both must be FAIL)"
        [ "$m1a" = FAIL ] && [ "$m1b" = FAIL ] && ok m1-caught || bad m1-caught "the mutant passed cg-caught=$m1a cgcheck-root=$m1b"
    fi
fi
rm -f "$S/cg-row.log" "$S/cg-ok.log" "$S/pubgen-m1" "$S/pubgen-m1.c"

step "(j) QUEUE (amendment 5): the stop poll of remote-run.sh and the refusals of benchhost.sh stopreq (the data rows are in (a)-(d))"
queue_rows

step "(k) PINPORT (R3, R4): the one pin file PUBLIC.pins, its readers, no stale pin literal, pincheck"
pinport_rows

step "(l) B12, B12LOG: RESPLIT8-EQUIV from the console logs (SPILLWERR row, its four mutants on scratch copies of pubbench.py)"
# The row itself (also part of (a)-(d)): kept cpte runs read from their console logs: a block-layer WRITE error line -> FAIL; a READ line -> a note;
# a missing or empty console -> UNKNOWN; clean console + write_err 2, or a WRITE line + write_err 0 -> `console/werr disagree` FAIL; a stock-arm run is
# n/a; a discarded run is ignored.  M1: a missing PUBBENCH-SPILL-WERR line counts as 0 (equiv_werr); M2: the check reads discarded runs too
# (equiv_set_runs); M3: a missing console counts as ok (equiv_console_of; the only form of line seen is the WRITE one, so no one-form-only
# regex mutant); M4: READ lines count as write errors (BLK_WRITE_OPS).
# Each mutant must make the row FAIL; a sed that changes nothing is SETUP-FAIL, not a pass.  Its lines carry `MUTANT M1..M4 (must FAIL): `.
$PY selftest-data --row SPILLWERR > "$S/sw-row.out" 2>&1; sw_rc=$?
cat "$S/sw-row.out"
[ $sw_rc = 0 ] && grep -q '^SELFTEST-ROW SPILLWERR: PASS' "$S/sw-row.out" && ok spillwerr || bad spillwerr "rc=$sw_rc"
sed '/^def equiv_werr/,/^def equiv_set_runs/ s/ if str(v).isdigit() else None/ if str(v).isdigit() else 0/' "$HERE/pubbench.py" > "$S/pubbench-sw-m1.py"
sed '/^def equiv_set_runs/,/^def equiv_lines/ s/if r\["outcome"\] in KEPT_OUTCOMES\]/if True]/' "$HERE/pubbench.py" > "$S/pubbench-sw-m2.py"
sed '/^def equiv_console_of/,/^def equiv_set_runs/ s/return "none", /return "clean", /' "$HERE/pubbench.py" > "$S/pubbench-sw-m3.py"
sed 's/^BLK_WRITE_OPS = ("WRITE",)$/BLK_WRITE_OPS = ("WRITE", "READ")/' "$HERE/pubbench.py" > "$S/pubbench-sw-m4.py"
for m in m1 m2 m3 m4; do
    if cmp -s "$S/pubbench-sw-$m.py" "$HERE/pubbench.py"; then
        bad "spillwerr-$m" "SETUP-FAIL: the sed did not change the source"
    else
        python3 -I "$S/pubbench-sw-$m.py" selftest-data --row SPILLWERR > "$S/sw-row.out" 2>&1; sw_rc=$?
        grep '^SELFTEST-ROW SPILLWERR' "$S/sw-row.out" | cut -c1-300 | sed "s/^/MUTANT ${m^^} (must FAIL): /"
        [ $sw_rc != 0 ] && grep -q '^SELFTEST-ROW SPILLWERR: FAIL' "$S/sw-row.out" && ok "spillwerr-$m-caught" || bad "spillwerr-$m-caught" "the mutant passed (rc=$sw_rc)"
    fi
done
rm -f "$S/pubbench-sw-m1.py" "$S/pubbench-sw-m2.py" "$S/pubbench-sw-m3.py" "$S/pubbench-sw-m4.py" "$S/sw-row.out"

step "(m) LOCALPORT: the guest disk gate's limits (notice 2); the V1-V5, DISKGATE and local-D1 rows are in (a)-(d)"
bp_gate_row

step "(f) harness/run.sh differs from its base only inside PUBBENCH blocks"
# base = the reviewed run.sh (D2 item 3: the bench host's host-limit hunks were reviewed 2026-12-27) plus A (7c9ffc8d, rule (b)) and (a4c33fd7 rule (b) widening, d5e88e35 qemu_boot under timeout --foreground); later changes to run.sh must be PUBBENCH blocks
base=d5e88e35d8c8c99f6af8caab45fcb1991b4076cf
if git -C "$HARNESS" cat-file -e "$base^{commit}" 2>/dev/null; then
    git -C "$HARNESS" diff -U0 "$base" -- "$HARNESS/run.sh" > "$S/hdr.txt"
    python3 -I - "$S/hdr.txt" <<'PYEOF' && ok f-run-sh-diff || bad f-run-sh-diff "see lines above"
import re, sys
removed = 0
groups, cur = [], None
for line in open(sys.argv[1]):
    line = line.rstrip("\n")
    if line.startswith("+++") or line.startswith("---"):
        continue
    if line.startswith("-"):
        removed += 1
    if line.startswith("@@"):
        cur = None
        groups.append([])
        cur = groups[-1]
    elif line.startswith("+") and cur is not None:
        cur.append(line[1:])
bad = 0
if removed:
    print("f: %d removed lines" % removed)
    bad = 1
opener = re.compile(r'^\s*if \[ -n "\$\{PUBBENCH:-\}"( \] && \[ [^\n]*)? \]; then')
for g in groups:
    body = [l for l in g]
    while body and body[0].strip() == "":
        body.pop(0)
    while body and body[-1].strip() == "":
        body.pop()
    if not body:
        continue
    first, last = body[0], body[-1]
    if not opener.match(first) or not (re.match(r"^\s*fi\s*$", last) or last.rstrip().endswith("; fi")):
        print("f: a group of added lines is not one PUBBENCH block: %r ... %r" % (first[:70], last[:70]))
        bad = 1
print("f: %d groups of added lines, %d removed lines" % (len(groups), removed))
sys.exit(bad)
PYEOF
else
    echo "(f) skipped: base commit $base not in this clone"
fi

step "no-unmarked-fail: no SELFTEST-ROW FAIL line in this run's output outside a MUTANT line (B12B)"
# close the tees' pipes (the real fds come back from 3 and 4), wait for both tees to write their last line, then read all.out
exec 1>&3 2>&4 3>&- 4>&-
tee_left=""
for t in $tee_out $tee_err; do
    for i in $(seq 1 60); do
        [ -d "/proc/$t" ] && [ "$(sed 's/^.*) \(.\).*/\1/' "/proc/$t/stat" 2> /dev/null)" != Z ] || break
        sleep 1
    done
    [ -d "/proc/$t" ] && [ "$(sed 's/^.*) \(.\).*/\1/' "/proc/$t/stat" 2> /dev/null)" != Z ] && tee_left="$tee_left $t"
done
wait $tee_out $tee_err 2> /dev/null
if [ -n "$tee_left" ]; then
    bad no-unmarked-fail "the output capture did not end within 60 s (tee pid$tee_left: a child still holds the pipe)"
elif [ ! -s "$S/all.out" ]; then
    bad no-unmarked-fail "no captured output in $S/all.out"
else
    unmarked=$(grep -cE '^SELFTEST-ROW [^ ]+: FAIL' "$S/all.out")
    echo "no-unmarked-fail: $unmarked unmarked FAIL lines, $(grep -c '^MUTANT ' "$S/all.out") MUTANT lines, $(wc -l < "$S/all.out") lines read"
    grep -E '^SELFTEST-ROW [^ ]+: FAIL' "$S/all.out" | cut -c1-200
    [ "$unmarked" = 0 ] && ok no-unmarked-fail || bad no-unmarked-fail "$unmarked SELFTEST-ROW FAIL lines without a MUTANT marker"
fi

echo
[ $fail = 0 ] && echo "PUBBENCH-SELFTEST: PASS" || echo "PUBBENCH-SELFTEST: FAIL"
exit $fail
