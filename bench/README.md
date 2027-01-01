The method text (what the benchmark measures, the page classes, the rules, the pins, every run) is in `../docs/BENCH-METHOD.md`.

## What this directory is, and what it is not

This directory holds the benchmark's tools as they ran on the one set that is reported (3 runs per arm), and that set's result file.
**The benchmark cannot be run from this repository alone.** What is not shipped:

- the QEMU launcher (the project's `harness/run.sh`, which `remote-run.sh` starts for every run), its host limits file
  (`harness/hosts/<hostname>.conf`) and the other scripts of that harness;
- the guest image: the initramfs and the 16 GiB data-disk template, and the scripts that build them (the pins
  `initramfs_content_sha256` and `template_sha256` name what the runs used);
- the host script of the earlier remote bench host (`benchhost.sh`; it is the name `pubbench.py` calls in remote mode), and that host's
  pin file `PUBLIC.pins` (used by the remote mode only; in local mode the pins are `BENCH.pins`);
- the raw console logs and the per-run manifests of the set;
- the recorded runs and kernel checkouts that the full `pubbench.py selftest-data` and `pubbench/selftest.sh` read.

What is here is enough to read the rules as code, to check the pins, to look at the set's numbers, and to run the host-only
self-test (below).

## Files

- `pubbench/pubbench.py`: the driver (plan, run, extract, compare, rejudge, selftest-data).
- `pubbench/BENCH.pins`: the pins of the set that ran (kernel commit, tree and release, config, bzImage, initramfs, provisioner,
  generator and template hashes, the bench node, the disk extent pin, the QEMU binary hash, and an optional `vcpu_slice_ns` that the
  set did not use). Three values and the header comment differ from the file that ran: the values of `kernel_source`, `kbuild` and `provisioner_src`, which named the
  project's directories; here they read `linux-bench`, `bench-pub` and `tools/cpte-provisioner/cpte-provisioner`. The provisioner hash
  is that of the program built from `tools/cpte-provisioner` in this repository.
- `pubbench/local-host.sh`: the local host mode (`PUBBENCH_HOST=local`): the host is the machine the driver runs on, with no ssh.
- `pubbench/remote-run.sh`: starts one run (checks the pins, makes the disk, starts the guest job).
- `pubbench/benchfilt.py` (QEMU's console filter of a run, which also writes the host-side validity samples), `benchdisk.sh` (the
  in-place disk write and its extent check), `benchlive.sh` (live checks), `hostgate.sh` (the quiet-host gate), `node-busy.py` (the
  choice of the bench node).
- `pubbench/pubgen-selftest.c`, `tests/pubbench/pubgen.c`, `tests/pubbench/pubgen-gen.h`: the page generator and its host-only check.
- `tests/pubbench/run.sh`, `bench-run.sh`, `latb.c`: the guest-side scripts and the disk probe that runs in the guest (the gate before
  every run). `tests/pubbench/run.sh` is the guest's own driver script, not the host's QEMU launcher of the same name.
- `pubbench/selftest.sh`, `probe-tests.py`, `slicefix-tests.py`, `spillwerr-console.sh`, `spillwerr-console.py`: the project's fuller
  self-test and its parts; they need the files listed above as not shipped.
- `pubbench/fixtures/`: recorded inputs of the host-only checks. The `cmp-*.csv` files are **invented data** for the compare check;
  they are not results of any run.
- `results/set.csv`: the result file of the set: 13 rows (12 valid runs and 1 void run, run 5, status `DISCARDED-INVALID`) and
  97 columns, the harness's own column set. `../docs/BENCH-METHOD.md` has every run and the medians, generated from it.
- `selftest-data.sh`: the host-only check that runs from a clean checkout (`sh bench/selftest-data.sh`).

In the project's working tree, `bench/` was called `harness/`. `pubbench.py` finds its siblings through its own directory, and
`HARNESS` in it means the directory above `pubbench/`, which is `bench/` here.

## The host-only self-test

`sh bench/selftest-data.sh` runs the checks below with a scratch `$HOME` and prints one line per check,
`PUBREPO-ROW <name>: PASS` (or `FAIL`, or `SKIP` for the generator check when there is no compiler or no liblz4/libzstd headers),
and at the end `PUBREPO-SELFTEST: PASS` or `PUBREPO-SELFTEST: FAIL <n>`. It needs no network and starts no guest. Set `TMPDIR` if you
do not want its scratch directory in `/tmp`.

- `pins-check`: `BENCH.pins` is well formed (the kernel tree pin is skipped: there is no kernel tree here);
- `GUESTCHECK-TIME`, `LEST`, `PIN-CONTENT`: rows of `pubbench.py selftest-data`;
- `SPILLWERR`: the block-layer write-error check on the arm-4 console logs (BENCH-METHOD.md, section 2.3), against console fixtures;
- `LOCALPORT`: the local-host rules (V1 to V5, the disk gate, D1 in local mode), against fixtures;
- `BP-STALLDISK`: the disk reading of a stall window, against fixtures;
- `pubgen-selftest`: the page generator's bands, determinism and mismatch checks.

The rows `BENCHSET` and `PRODHOOKS` of the full `selftest-data` read files that are not shipped, so this script does not run them.

## Differences from the code that ran

The code in `pubbench/` and `tests/pubbench/` is the version that ran the set, with two kinds of change. The runs used the original
names. The names of the project's machines, its user name, its network address, its working directory and the name of another
workload on the same machine, the host and set name of the code, and internal ids in names and strings were replaced by the names
listed in `RENAMES.txt` (one `old -> new` per line; where an old name is private the file describes it instead of writing it; the
host script of the earlier remote host is now called `benchhost.sh` and is not shipped). Nothing else in the code differs from the version that ran, except comments. No column of
`results/set.csv` carried a renamed word, so its header and its cells are as the run wrote them.

1. **Comments and docstrings were cleaned.** Host names, user names, private paths, decision numbers and internal round names
   were removed from comments, docstrings and `--help` texts, or replaced by the neutral names of `RENAMES.txt` (round names that
   label self-test rows and steps, such as `LOCALPORT` or `QUEUE`); short item labels inside one text (R1 to R5, F2, M1) stay, and `harness/pubbench` became `bench/pubbench` in paths in comments. The
   code was checked after the cleaning and the renaming: for every Python file, the syntax tree without docstrings is identical to the
   syntax tree of the original with `RENAMES.txt` applied; for every shell and C file, a diff against the original with `RENAMES.txt`
   applied shows comment lines only. The names in `RENAMES.txt` also changed inside strings that the code prints or matches (the host
   name in `HOST=benchhost`, the manifest keys `harness_sha_benchhost` and `harness_ctl`, the test string `otherjob build needs the box`).
   The same holds for the set's host name, now `bench` (`BENCH.pins`, `pubbench-bench-set-<id>.csv`, `bench-disk/disk.img`, the
   default set id `bench`), the working directory, now `bench-root`, and the internal ids (`BENCH_LANE`, `BENCH_ROUND`, the queue's
   `GO <utc> ref=D<n>`, the names of self-test rows and steps such as `LOCALPORT`, `PINPORT`, `SETFIX`, `QUEUE`). The result file
   was renamed `results/set.csv`; its contents are unchanged.
2. **`BENCH.pins`:** three values and the header comment changed, as described above. Every other line is the file that ran.
3. **Fixtures:** `pubbench/fixtures/` has the recorded inputs of the original, with user names, addresses and certificate names in a few
   files replaced by neutral names (`builder@buildhost` and the like), paths under the home and working directory of the account
   that ran them rewritten to `/bench-root/...`, a build directory renamed (`pubbench-kit` -> `pubbench-old`), and the names of
   `RENAMES.txt` applied.
4. **`selftest-data.sh`** is new in this repository. It runs a subset of the checks of `pubbench.py selftest-data` (above).
5. **`PUBLIC.pins` is not shipped.** The driver, `remote-run.sh` and `selftest.sh` still name it as the default pin file of the earlier
   remote host; in local mode the default is `BENCH.pins`, and `selftest-data.sh` names `BENCH.pins` explicitly.
6. **`config/cpte-bench.config`** is the config of the set, with `CONFIG_SYSTEM_TRUSTED_KEYS` blanked (`../config/README.md`).

## What to change to run the local mode on another machine

The code hardcodes the layout of the project's machine. It was not ported. To run `PUBBENCH_HOST=local` elsewhere you change at least
these (file:line of this tree):

1. **Working directory.** Everything lives under `$HOME/bench-root`: `pubbench.py:45` (`LOGS`), `remote-run.sh:34` (`ROOT`),
   `local-host.sh:18` and `:37`, `benchlive.sh:15`, `spillwerr-console.sh:27`, `slicefix-tests.py:15`, and `pubbench.py:4169`, `:4172`
   and `:4196` (the pinned kernel tree and provisioner are looked up under it).
2. **Scratch directory** `.tmp-harness` under that directory: `local-host.sh:37`, `remote-run.sh:258-259`, `benchlive.sh:30`,
   `spillwerr-console.sh:46`, and the `base =` lines of the tests in `pubbench.py` (`:5255`, `:5402` and others).
3. **The host limits file** `harness/hosts/<short hostname>.conf` (keys `LOAD_MAX`, `MEM_FREE_MIN_KB`, `DISK_FREE_MIN_KB`): `pubbench.py:2112`
   and `remote-run.sh:86-87`. Write one for your host. The start gate of the set was: load (the other workload's included) plus the
   new work's threads at most 130; MemAvailable minus the guest at least 32 GB; at least 100 GB free on the disk written.
4. **The QEMU launcher** `harness/run.sh`, started by `remote-run.sh:391-396` and read by `pubbench.py:7119`. You supply it; its
   options are in BENCH-METHOD.md, section 3.
5. **Image and binary paths** in `remote-run.sh`: the data-disk template (`:54`, `images/pubbench-ext4-16g.img`), the provisioner (`:279`,
   `pubbench-bin/cpte-provisioner`), the NOCOW disk file (`:287`, `bench-disk/disk.img`) and the kernel tree (`:343-344`).
6. **The pins in `BENCH.pins`:** `bench_node=2` (the NUMA node of the project's machine), `disk_extents_sha256` (the extent layout of
   its disk file), `qemu_sha256`, `bzimage_sha256`, `initramfs_content_sha256`, `template_sha256` and the `kunit_*` lines name artefacts of
   its build. Replace them with yours; the harness refuses to start on a mismatch. `kernel_source`, `kbuild` and `provisioner_src` name
   directories under the working directory (item 1). `kernel_tree=137f506021ee...` is the tree that was benchmarked; the patches of this
   release give `8bd00374aee5...` (three fixes to mainline code dropped, the spill-scope change of patches 13 and 16, and comments
   and the ABI document's Contact lines), so the check (`pubbench.py:4199-4201`: `kernel_tree` must equal
   `git rev-parse <kernel_commit>^{tree}` in `<kernel_source>`) fails on a build of this release. For an own run set `kernel_commit` to
   the commit you built, `kernel_tree` to `git rev-parse HEAD^{tree}` there, and `release` to end in `-g<its first 12 hex>`.
7. **The host mode.** `PUBBENCH_HOST` defaults to `benchhost`, the earlier remote host, which needs `benchhost.sh`: `pubbench.py:49` and
   `remote-run.sh:41`. Export `PUBBENCH_HOST=local`. The code's name for the host script is `benchhost.sh` (`pubbench.py:53`); in local
   mode it calls `local-host.sh`.
8. **The lane.** `BENCH_LANE` and `PUBBENCH_LANE` (`pubbench.py:2011`, `:2488`, `remote-run.sh:52`) name a per-user tree under the working
   directory; leave the default (`pubbench`) or set it.
9. **The V5 limit** `VALID_V5_KB` (`pubbench.py:668`, 32 GB) and the V constants next to it are the set's; change them only if the
   method changes.
10. **The fixture stub** is named `stub-benchhost.sh`; the self-test selects it by that name.

Also: `selftest.sh` and the fuller self-test need the project's tree and are not expected to run elsewhere.

## The block-layer write-error check

The code calls it `RESPLIT8-EQUIV`; that token starts its output lines. (`RESPLIT8` is the label of the series cut it was first written
for; it is kept because the code prints it.) The check is described in BENCH-METHOD.md, section 2.3. It reads each arm-4 run's guest
console log (the file the manifest names as `guest_log`) for block-layer `WRITE` or `READ` error lines, and compares with the guest's
`PUBBENCH-SPILL-WERR` line. For this set the harness's verdict printed `UNKNOWN` because of the console log path, and the logs were read
by hand: no such line in the three arm-4 logs. The CSV column `spill_werr` is 0 in the three arm-4 rows. The check sees device write
errors only: a write error that cpte raises before any bio exists is counted but prints nothing. The row `SPILLWERR` of the self-test checks
the code with console fixtures (clean, WRITE line, a line split by guest text, READ only, missing, empty, no manifest; write_err 0, 2 and
no line; a stock run; a discarded run; compare).
