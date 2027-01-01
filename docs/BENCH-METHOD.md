# Benchmark (synthetic, one host, 3 runs per arm)

This summary was the README's "Benchmark" section, word for word. The method follows it, from
"Benchmark method" on.

A 2 GiB, 2-vCPU QEMU guest fills memory with compressible app-like pages, switches between them, adds apps until it stops (OOM,
stall, or a cap of 12 x RAM), idles 30 minutes and verifies every page. Four arms, each with **3 runs**, in an order drawn before
the first run: zram lzo-rle 2 GiB (Fedora's default); zram zstd 2 GiB + a 12.75 GiB swap file; zswap zstd (kernel defaults) + the
same swap file; cpte with the same 12.75 GiB disk budget. Host: one NUMA node of an AMD EPYC server, bare metal, on a disk that is
**2 to 3 times slower than a laptop NVMe**. Medians of 3 (ranges in docs/BENCH-METHOD.md); no significance tests.

| Measure | zram lzo-rle | zram zstd + file | zswap + file | cpte |
|---|---|---|---|---|
| Held at the stop, GiB (why it stopped) | 2.75 (OOM) | 15.75 (OOM, file full) | 14.0 (OOM, file full) | 23.0 (cap) |
| RAM-held density (M3r) | 1.57 | **1.96** | 1.45 | 1.45 |
| System CPU per GiB added, s | - | **4.6** | 11.8 | 13.9 |
| Memory stall per GiB added, s | - | **2.6** | 6.3 | 6.0 |
| Idle CPU, 30 min, s | **5.2** | 5.5 | 5.8 | 8.5 |
| Disk written per GiB added (phase 3) | - | 0.97 | 0.93 | **0.39** |
| Switch latency p95, ms | - | 762 | 1280 | **488** |

cpte held the most (it reached the cap, using 6.5 of its 12.75 GiB disk), with less disk written per GiB added and lower tail latency.
It costs about 3 times the CPU of zram + swap file and 1.2 times that of zswap, has lower density than both zram arms,
and spends more CPU while idle. The swap arms stopped because their
12.75 GiB swap file was full, not because swapping failed; a larger file would likely carry them further. The baselines are
untuned (zswap's pool limit binds; zram is Fedora-sized, and zram writeback, which the kernel offers, was not configured in arm 2). With 3 runs against 3, some of these separations could be chance.
Not run: the cases built for cpte to lose, and a CONFIG_CPTE=n control. Method, raw runs and every measure: docs/BENCH-METHOD.md.
The benchmark, its rules and this text were written by AI agent sessions and reviewed by other AI sessions (see DISCLOSURE.md).

# Benchmark method

This text describes the one benchmark set that was run on this series, how it was run, and every run it made.
**The set has 3 runs per arm.** There are no significance tests and no error bars. The numbers come from
`bench/results/set.csv` (13 rows: 12 valid runs and 1 void run); every table below is generated from that file.

The rules were written and dated before the runs they judge, after the pilot runs. Where a rule changed, it was a dated
amendment (section 7.3). Amendments 1 to 5 were written before the runs they apply to. Amendment 6 (5 runs per arm cut to 3,
for time) was made after 7 runs of the set had run and before any arm result was read; the earlier rule that an amendment
starts a new set was not followed for it. Run times in this text are UTC.

## 1. What it answers, and what it does not

On one kernel, with the same guest, the same data and the same disk, how do four memory set-ups ("arms") compare? It
measures disk traffic, data held per GiB of RAM, data held before the first OOM kill, disk space used, CPU, app-switch
latency and memory pressure.

It is one host and one synthetic workload, with 3 runs per arm. It is not a measure of speed on a laptop: the disk of this
host is **2 to 3 times slower than a laptop NVMe**, so every disk-bound number would move on a laptop. The benchmark was
not built to show a win for cpte. Chosen for the arms (section 4): the compressor zstd in arms 2 and 3, the zram size of 2048 MiB
(Fedora's rule) in arms 1 and 2, the 12.75 GiB swapfile of arms 2 and 3 (the size of cpte's disk budget), zswap's shrinker on in
arm 3, and the provisioner's directory in arm 4. Left at their defaults: arm 1's lzo-rle (the kernel's), zswap's pool limit
(`max_pool_percent` 20), every cpte setting, and in every arm swappiness, `vm.page-cluster` and MGLRU (section 3). The losses
are listed with the wins (the summary at the top of this file). The baselines are not tuned (section 4 and section 10).

## 2. The kernel

### 2.1 The kernel that ran

All four arms boot **one bzImage**, built from the series as benchmarked: Linux mainline commit `4843f6873f7c` (921 commits after v7.4-rc3) plus the 29 patches
of the previous release (`patches/` now holds 26; see the end of this section). The tree after `git am` was `137f506021ee1f645deb286fc74e570b78af3f35`, the kernel
release string is `7.4.0-rc3-g9b9ec9ccb6f9`, and the commit it was built from is
`9b9ec9ccb6f9b5c906b70585d7cf3e8a13819fdf`. Its bzImage has sha256
`ba18cf6e69c81c94f733c811b9eff90c9ec347970e32315ff65fcf65b320ecd9` (the `bzimage_sha256` pin in `bench/pubbench/BENCH.pins`).
The harness refuses to start a run if a pinned value does not match what it finds.
The patches in this release give the tree `8bd00374aee540df5c0598c808a16f64fc5f9f45`: against the benchmarked tree they drop
three fixes to mainline code that cpte does not need (the memcg reclaim stats flush, the shrinker bits and the i915 unlock),
put every WARM chunk of a memory cgroup above its `memory.high` in the spill scope (patches 13 and 16), and change comments,
SPDX tags, the ABI document's Contact lines and commit messages (copyright lines and credit). The benchmark did not run this tree.

The kernel config has sha256 `9e0e14755d6bdf5e7ea1ab537875446e0dd2a9a685ee0200599ba4565c121ab2` (the `config_sha256` pin). It
is Fedora 44's release config plus `CONFIG_CPTE=y` and `CONFIG_CPTE_FILE=y`, with `MAXSMP` off, `NR_CPUS=512` and
`NODES_SHIFT=4`. cpte's KUnit tests (`CONFIG_CPTE_KUNIT_TEST`) are not in the config, and the debug options KASAN, KCSAN,
`PROVE_LOCKING`, `DEBUG_VM`, `PAGE_TABLE_CHECK` and `SLUB_DEBUG_ON` are off. Fedora's own production options stay on in every
arm: `INIT_ON_ALLOC_DEFAULT_ON`, KFENCE, `DEBUG_LIST` and `SCHEDSTATS`. The file `config/cpte-bench.config` in this repository is
that config with one line changed: `CONFIG_SYSTEM_TRUSTED_KEYS`, a local path to a module-signing certificate, is blanked.
Its sha256 is `824e0407820ea2ce4f7bab3f22d2b95fd7cd04954c8fe2ad07ce32adc1fecb02`, so it is not byte for byte the pinned file
(`config/README.md`).

Arms 1 to 3 boot with `cpte=off`. Every run checks that cpte is inert there, or the run is a set-up failure and not a
result: `enabled` reads 0; `spill/` and `/dev/cpte-ctl` do not exist; the `Cpte`, `Cpted`, `CpteSpill` and `CpteSpillFile`
lines of `/proc/meminfo` read 0 at the end. The cpte code is still compiled in, so arms 1 to 3 carry a few untaken
branches. A control that would measure that residue (the same kernel with `CONFIG_CPTE=n`) was not run (section 11).

The provisioner of arm 4 is the program built from `tools/cpte-provisioner` in this repository (sha256
`e9aad2f319c5ffa7cf9c63469aa7779e59a0bcabe4853925aaac9655593a5fbe`, the `provisioner_sha256` pin).

### 2.2 The cut the functional tests booted, against the benchmarked series

The functional tests described in docs/TESTING.md booted a cut of the series one step before the benchmarked
one, whose tree is `d6ec83884b99cef0b4fcdcb24938b8fb5772d8e8`. This section lists what the benchmarked tree changes against
that cut. The benchmark in this text ran the benchmarked series, not that cut.

- `mm/Kconfig`: `CONFIG_CPTE` now depends on `ZSMALLOC=y` and on `CRYPTO_ZSTD=y` or `CRYPTO_LZ4=y` (it was `ZSMALLOC`,
  and the compressor was in the help text), and `ACOMP_PCPU` has `depends on CRYPTO` instead of `select CRYPTO`,
  which Kconfig needs once `CPTE` depends on a crypto symbol.
- One comment line above `cpte_disable()` in `mm/cpte.c` is reworded.
- A sentence of the message of that series' patch 1 (a fix this release drops) is dropped.

The default config, the benchmark-style config and the KASAN config give the same `.config` with and without these
changes. In a `CPTE=y` KASAN-and-KUnit build of the two cuts, 3259 objects were compared: `mm/cpte*.o`, `acomp_pcpu.o`,
`zswap.o` and `zsmalloc.o` are equal after the build paths, the release string and the build time are normalised out,
and the 8 that differ (the compressed image, the boot header, the order of KASAN string-literal descriptors in two objects,
and what follows from those) are not cpte code. That comparison is not of the benchmark's own bzImage.

### 2.3 Block-layer write errors in the arm-4 runs

If the disk fails a spill write, the guest's block layer prints a line such as
`I/O error, dev vda, sector N op 0x1:(WRITE)`. The harness has a check that reads the guest console log of each cpte run for
such lines (its output lines start with `RESPLIT8-EQUIV:`, the name the code gives the check), and compares it with the
guest's own spill write-error counter (the CSV column `spill_werr`).

- The harness's own verdict for this set printed `UNKNOWN`, not `ok`: it looks for the console logs in a directory that the
  local runs do not use. The check was therefore done by hand on the three arm-4 guest logs (about 435 to 442 KB each): no
  block-layer WRITE or READ error line in any of them.
- `spill_werr` is 0 in all three arm-4 rows.
- The limit of this check: it sees device write errors only. A write error that cpte raises before any bio exists (the file
  is gone, a mapping error) is counted in `spill_werr` but prints nothing.
- The console logs are not published.

## 3. The host and the guest

**Host.** A dual-socket AMD EPYC server, bare metal (not a nested virtual machine). One NUMA node (8 cores, 16 threads) was
reserved for the benchmark: QEMU, its threads and its memory were bound to that node (`bench_node` in `BENCH.pins`), and nothing
else of ours ran on it. Another CPU-bound workload ran on the other nodes of the same machine, which is why validity rules V1
and V6 exist (section 7). The data disk is a file on an SSD of the host. That SSD is 2 to 3 times slower than a laptop NVMe;
section 7.1 gives the gate it had to pass before every run.

**Guest.**

- 2048 MiB of RAM and 2 vCPUs. QEMU at nice 0, one guest at a time. The QEMU options include
  `-enable-kvm -cpu host -machine mem-merge=off -m 2048 -mem-prealloc -smp 2 -nographic -no-reboot`: no host page merging
  for guest RAM, and the guest RAM is touched at start.
- The data disk is a raw 16 GiB file with ext4, mounted at `/data` in the guest. It is attached with
  `format=raw,if=none,cache=none,aio=native,discard=ignore` and an I/O thread (`-object iothread,id=iot0`): no host
  page cache, native AIO, and the guest's discards do not punch holes in the host file.
  - The file is one preallocated no-copy-on-write file, the same file in every run and every arm. Before each run the ext4
    template is written into it in place (no new file), and the file's extent layout is checked against a pin
    (`disk_extents_sha256`). A changed layout stops the set (the code calls it STOP-IDENTITY).
  - `aio=native` with an I/O thread was chosen over `aio=threads` before the set, by one rule written first: the lower 8 KiB
    random-read p50 in the gate wins. It measured 197.8 microseconds against 260.6 for threads.
  - `discard=ignore` and `aio=native` differ from the original design's guest settings (unmap, threads). They are equal in
    every arm.
- The root filesystem is a busybox initramfs in tmpfs: a few MiB, the same in every arm. There is no systemd, so no
  systemd-oomd: the OOM killer is the kernel's.
- Kernel defaults in every arm, read back and logged: swappiness 60, `vm.page-cluster` 3, MGLRU on (`lru_gen/enabled`
  0x0007, `min_ttl_ms` 0), THP `madvise` (the workload does not madvise), KSM off. No memory limits. The apps run in one
  child cgroup with no limits, because cpte's promotion of disk objects back to RAM skips objects of the root cgroup, and
  desktop apps do not run in the root cgroup either. The driver and the sampler stay in the root, locked in memory, with OOM
  score adjustment -1000.
- The guest's kernel command line is `console=ttyS0 panic=-1 oops=panic`, then the arm's options (section 4), then
  `pub_arm=N pub_case=main pub_seed=20261223 pub_block=B pub_mem=2048`.
- A sample of the guest and the host is taken every 30 s and at each phase edge.

## 4. The four arms

| Arm | Set-up | Kernel options of the arm | In the guest |
|---|---|---|---|
| 1 | zram lzo-rle, Fedora's default | `cpte=off zswap.enabled=0` | zram0 of 2048 MiB (Fedora's `min(ram, 8192)` MiB) with the kernel's default lzo-rle, priority 100. No disk swap |
| 2 | zram zstd + swapfile | `cpte=off zswap.enabled=0` | zram0 of 2048 MiB with zstd, priority 100; a swapfile of 12.75 GiB on `/data`, priority 10. zram writeback is not configured |
| 3 | zswap zstd + swapfile | `cpte=off zswap.enabled=1 zswap.compressor=zstd zswap.shrinker_enabled=1` | the same swapfile, priority 10; zswap's kernel defaults, including `max_pool_percent` 20; no zram |
| 4 | cpte, defaults | `cpte=on zswap.enabled=0` | no swap device; the boot check passes; the provisioner runs with `--dir /data/cpte` |

**The disk budget is the same in arms 2, 3 and 4.** The swapfile of arms 2 and 3 is `swap_bytes` = 13690208256 bytes =
12.75 GiB. That is the most disk space cpte can take on the same disk: the provisioner keeps max(5 % of the filesystem,
2 GiB) free, which leaves room for 51 chunks of 256 MiB. So neither side's disk capacity is a size we picked. A fixed swapfile
takes its full size from set-up on; that is reported as a property of the set-up (M5a) next to the disk space that holds
live data (M5b). Arm 1 has no disk tier. Wherever "held at the stop" is shown against arm 1, it is said so.

**The baselines are untuned**, and each is the default of a stock Fedora kernel or of the kernel itself:

- Arm 1 is Fedora's zram-generator default: a 2 GiB zram device with the kernel's default compressor.
- Arm 2's zram is the same 2 GiB size, but with zstd; it is full by the end of phase 1. The kernel can write idle zram pages
  back to a disk device (zram writeback); it was not configured.
- Arm 3's zswap pool sits at its default limit (`max_pool_percent` 20: the pool limit binds, 372 of 401 MB) from phase 2 on.
- `vm.page-cluster` is 3 in every arm. Some zram users set it to 0.

A tuned baseline (a larger zram, writeback, a larger zswap pool, `vm.page-cluster` 0) was not run (section 10).

## 5. The workload

A page generator in C11 (libc only; its source is in `bench/pubbench/`), with one master seed, `20261223`. Each run's
seed comes from the master seed, the case and the block, so all four arms in a block run the same data in the same order.
No randomness comes from time, process ids or the system.

- **Apps.** An app is a process with one private anonymous mapping of 256 MiB. It writes every page once, then waits for
  commands.
- **Pages.** Each page has a fixed class:

  | Class | Content | zstd ratio (design target) |
  |---|---|---|
  | Z | all zero | (no data) |
  | E, easy | 64-byte records from a per-app template with a counter | at least 8 |
  | H, hard | 1536 random bytes plus 2560 bytes of phrases from a 32-phrase table | 1.6 to 2.5 |
  | I, incompressible | 4096 random bytes | at most 1.01 |

  A page's content is a pure function of the seed, the app, the page and a per-page version. The generator's self-test
  checks the ratio bands (`bench/selftest-data.sh`). The mix of Z/E/H/I in percent is 20/40/30/10, a design target of about
  3.5 times overall with zstd.
- **Phases.**
  1. **Fill:** start apps until they hold 2 x RAM.
  2. **Switch:** 200 switches in a seeded, Zipf-weighted order (never the same app twice in a row). A switch reads and checks a
     64 MiB window of one app and rewrites about one eighth of that window.
  3. **Add:** start one more app, then make 2 switches, and repeat. This stops at the first OOM kill, at the first step that
     takes over 60 s (a stall), or when the apps hold 12 x RAM (the cap; the cpte runs stopped at the cap, with 23.0 GiB held).
  4. **Idle:** 1800 s with every app blocked. This covers cpte's 300 s rest before the consolidator starts, the 600 s before an
     empty chunk is given back, and some chunk drains.
  5. **Verify:** every page of every live app is read and compared in full.
- **Data check.** Every page read, in a switch or in the final pass, is compared in full with its expected content. One
  mismatch is a data failure: it is a correctness result and is never discarded. The CSV column `datafail` is **0 in all 13
  rows**. Pages of an app that the kernel killed are not checked; the kill is counted (`apps_killed`).

## 6. What is measured

The same sampler reads the same files in every arm, every 30 s and at each phase edge. "p1-2" means phases 1 and 2 together.

| | Measure | Source | Unit |
|---|---|---|---|
| M1 | disk bytes written | guest `/proc/diskstats` of the data disk, per phase | GiB |
| M2 | disk bytes read | the same | GiB |
| M3 | data held per GiB of RAM at the stop | sum of the live apps' sizes / MemTotal | ratio |
| M3r | RAM density at the end of phase 1 | (data held minus data on disk) / MemTotal | ratio |
| M4 | data held before the first OOM kill (or at the cap) | the live apps' sizes just before the kill counter rose, with the stop reason | GiB |
| M5a | disk space allocated after the idle | `/data` used blocks after phase 4 minus before set-up; for arms 2 and 3 the swapfile's full size, by nature | GiB |
| M5b | disk space holding live data after the idle | arm 1: 0; arms 2, 3: used swap (arm 3: minus pages still in zswap's pool); arm 4: live bytes in disk segments (debugfs `cpte/stats` `gc_live_bytes`) | GiB |
| M6 | system CPU, kernel threads included | guest `/proc/stat`: system + irq + softirq, per phase | CPU s |
| M7 | switch time p50, p95 and max | the driver's times for the 200 switches of phase 2 | ms |
| M8 | memory pressure `some` and `full`; I/O pressure `full` | guest `/proc/pressure/memory` and `/proc/pressure/io` | s |
| M9 | final verify time | phase 5 wall time per GiB verified | s/GiB |

Diagnostics (vmstat, meminfo, zram and zswap statistics, cpte's sysfs and debugfs files, the provisioner's status) are logged
to explain results and are not compared. The CSV also has figures per GiB added in phase 3 and per GiB verified in phase 5
(columns ending `_info`); they are information, not measures of the original design. Raw seconds and milliseconds are shown,
not ratios only: the original design showed ratios only because its first host's clock was not trusted, and this host is bare
metal.

## 7. Gate, validity rules and amendments

### 7.1 The gate before every run

Before each run, in the guest, on the data disk `/dev/vda`, a probe (queue depth 1, direct I/O) measures:

- 8 KiB random read for 20 s: **p50 at most 0.3 ms, p99 at most 0.5 ms, p99.9 at most 5 ms**;
- 64 KiB write: **at least 120 MiB/s** (a 1 GiB direct-I/O file in `/data`, deleted afterwards).

If the gate fails, the run does not start; it is not counted as an attempt, and the harness waits 240 s and tries again.
**One attempt failed the gate in this set** (run 12, first try: 119.6 MiB/s against 120); it is not a run. The limits are
about 3 times the laptop per read; they exist so that the disk does not decide the 60 s stall. The rig was not tuned further.

### 7.2 Validity rules V1 to V6

Each is computed on the host, from the same counters for every arm, over the interval from phase 1's start to phase 5's end in
30 s samples. A run that breaks any of them is **invalid** (it is not an arm result, and it is repeated).

- **V1, vCPU wait.** W is the run-queue wait of QEMU's vCPU threads (`schedstat`) divided by their wait plus run time. Valid
  if W is at most 2 % over the run and at most 10 % in every sample. A share of runnable time, so an arm that keeps its vCPUs
  busy is not penalised for being busy.
- **V2, foreign disk traffic.** F is the bytes the SSD moved minus the bytes QEMU moved. Valid if F is at most 2 MiB/s on average
  and at most 20 MiB/s in every sample. An arm's own disk traffic is what is measured and differs by design; only another
  tenant's traffic can make a run unfair.
- **V3, disk after.** The same 8 KiB gate in the guest after phase 5: p99 at most 500 microseconds. The disk is thus checked at
  both ends, and V2 covers the time between.
- **V4, our own work.** No job of ours started on the machine during the run.
- **V5, host memory.** MemAvailable on the host stayed at least 32 GB.
- **V6, the node stays free** (amendments 4 and 5 below). The bench node's foreign process time is at most 5 % in every 30 s
  sample. Foreign process time is the node's user + nice + system time minus QEMU's own CPU time. Interrupt time (irq, softirq),
  steal and iowait are recorded for every sample but do not count. A pair of consecutive samples more than 45 s apart makes the
  run invalid (`V6:gap`). Kernel threads that work for our own disk (block and writeback workers) are process time and still count.

The design's older host rules (D1 to D7) are still computed and printed. In this set D1 (other host CPU) and D7 (the host's own
disk) are information only, and no other D rule fired in any run (the CSV column `discard` is empty in 12 rows and `V` in the void
one). The verdict of each run is its V1 to V6 reading, shown in Table C below.

### 7.3 Amendments

Amendments 1 to 5 were each written before the runs they apply to; amendment 6 was not (its item says when it was made).

1. **The disk gate.** The limits of section 7.1 replaced a stricter pair (8 KiB p50 at most 0.2 ms, 64 KiB write at least
   180 MiB/s) before any arm result was seen. There is no third set of limits.
2. **`aio=native` with an I/O thread** for every arm (section 3), chosen by the rule written first, before the pilot.
3. **A 0.1 ms scheduler slice** for QEMU's threads was tried on a probe and **dropped before the set** (amendment 4). The pin file
   still carries `vcpu_slice_ns=100000` as an optional key; it was not set, so the set ran with the default slice.
4. **The bench node must be free.** The set starts only when the node has been free over a 60 s window (the node under 5 % busy
   and every CPU of it under 5 % process time), and V6 judges every run. The reason: another workload shares the machine and
   cannot be asked to stop. Interrupt time is left out of the "free" test because device interrupts are routed to one CPU of
   the node even when no job runs there.
5. **V6 counts foreign process time only** (not interrupt time), with the same 5 % limit for every arm. The reason, from the
   recorded samples of a pilot: foreign busy time followed our own disk rate (correlation 0.96), so counting disk interrupts
   as foreign would have voided runs by arm.
6. **3 runs per arm instead of 5**, decided on 2026-12-29 for time, after 7 runs of the set had run and **before any arm result
   was read**. The earlier rule that an amendment starts a new set was not followed for it: the 7 runs stayed in the set. The set
   ends after block 2, repeats included: 12 valid runs. Blocks 3 and 4 were dropped. The operator stopped the set job 24 s after
   the last run of block 2 had written its result, before block 3 started.

## 8. Order, and every run

**Order.** One master workload seed (20261223). A block runs the four arms back to back on one workload seed, so the arms are
compared in pairs. The order of the arms in each block was drawn once, before run 1, with a fixed 32-bit seed (`7b2b3d37`)
in Python's `random.Random(seed).sample([1, 2, 3, 4], 4)`, block after block:

- block 0: arms 4, 1, 3, 2
- block 1: arms 3, 2, 4, 1
- block 2: arms 1, 4, 3, 2

A fresh guest and a rewritten disk for every run. An invalid run is repeated at the end of its block with the same arm. Stop
rules: two invalid runs in a row, or three in the set, stop the set. Pilot runs made earlier to test the rig are not part of the
set and are not in the tables.

**One run was void.** Run 5 (block 1, arm 3) was invalid by V6: its foreign process time on the bench node averaged 4.085 % and
reached 6.549 % in the worst 30 s sample, against the 5 % limit. The cause is not known. It was repeated as run 9, at the end of
block 1, and run 5 is **not counted** in the medians. It stays in the CSV (status `DISCARDED-INVALID`) and in the tables below,
marked. The other 12 runs are valid by V1 to V6.

**Table A: what each run held, and how it stopped.** Columns: n = place in the set; run = the run id without its `pb-main-` prefix (b = block, a = arm, then the UTC date and start time); status; stop = why phase 3 ended (oom = the kernel's OOM killer, cap = the cap of 12 x RAM); phase = the phase the stop fell in; GiB held at the stop (M4); apps started / killed by the OOM killer; data check mismatches (the CSV's `datafail`); density (M3r); data held per RAM at the stop (M3); disk space allocated after the idle (M5a) and holding live data (M5b), GiB; spill write errors read from the kernel (arm 4 only; blank = not applicable).

| n | run | arm | status | stop | phase | M4 GiB | apps started | apps killed | datafail | M3r density | M3 held/RAM | M5a GiB | M5b GiB | spill write errors |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | b0-a4-20261229-164014 | 4 | MEASURED | cap | 3 | 23 | 92 | 0 | 0 | 1.448 | 12.04 | 6.5 | 5.117 | 0 |
| 2 | b0-a1-20261229-172243 | 1 | MEASURED | oom | 1 | 2.75 | 12 | 1 | 0 | 1.571 | - | 0 | 0 | - |
| 3 | b0-a3-20261229-175737 | 3 | MEASURED | oom | 3 | 14 | 57 | 2 | 0 | 1.452 | 7.33 | 12.75 | 10.18 | - |
| 4 | b0-a2-20261229-184038 | 2 | MEASURED | oom | 3 | 15.75 | 64 | 1 | 0 | 1.962 | 8.247 | 12.75 | 10.13 | - |
| 5 | b1-a3-20261229-192055 | 3 | DISCARDED-INVALID (void, see below) | oom | 3 | 14 | 57 | 2 | 0 | 1.488 | 7.33 | 12.75 | 10.1 | - |
| 6 | b1-a2-20261229-200406 | 2 | MEASURED | oom | 3 | 15.75 | 64 | 1 | 0 | 1.964 | 8.247 | 12.75 | 10.08 | - |
| 7 | b1-a4-20261229-204444 | 4 | MEASURED | cap | 3 | 23 | 92 | 0 | 0 | 1.458 | 12.04 | 6.5 | 5.149 | 0 |
| 8 | b1-a1-20261229-212739 | 1 | MEASURED | oom | 1 | 2.75 | 12 | 1 | 0 | 1.571 | - | 0 | 0 | - |
| 9 | b1-a3-20261229-220230 | 3 | MEASURED | oom | 3 | 14 | 57 | 2 | 0 | 1.426 | 7.33 | 12.75 | 10.18 | - |
| 10 | b2-a1-20261229-224502 | 1 | MEASURED | oom | 1 | 2.75 | 12 | 1 | 0 | 1.571 | - | 0 | 0 | - |
| 11 | b2-a4-20261229-231954 | 4 | MEASURED | cap | 3 | 23 | 92 | 0 | 0 | 1.416 | 12.04 | 6.75 | 5.135 | 0 |
| 12 | b2-a3-20261230-001006 | 3 | MEASURED | oom | 3 | 14 | 57 | 2 | 0 | 1.466 | 7.33 | 12.75 | 10.09 | - |
| 13 | b2-a2-20261230-005337 | 2 | MEASURED | oom | 3 | 15.75 | 64 | 1 | 0 | 1.964 | 8.247 | 12.75 | 10.2 | - |

**Table B: cost and delay of each run.** Phases 1-2 are the fill and the 200 switches; phase 3 is the add phase; p4 is the 1800 s idle. M1/M2 = GiB written/read on the data disk in phases 1-2; M6 = system CPU seconds (kernel threads included); M7 = switch time of the 200 phase-2 switches (p50, p95, max, ms); M8 = seconds of memory pressure (full) and of I/O pressure (full) in phases 1-2; M9 = seconds per GiB verified in phase 5; the three columns before the last are per GiB added in phase 3: GiB written, system CPU seconds and memory-pressure (some) seconds; the last column is the GiB added in phase 3. M6 phase 4 is the system CPU of the idle 1800 s. A dash means no value: arm 1 was killed in phase 1, so it has no phase 2 or phase 3 measures. Run 5 is the void run (section 8)

| n | arm | M1 GiB written p1-2 | M2 GiB read p1-2 | M6 sys s p1-2 | M6 sys s p4 | M7 p50 ms | M7 p95 ms | M7 max ms | M8 mem full s | M8 io full s | M9 s/GiB | GiB written per GiB added | sys s per GiB added | mem some s per GiB added | GiB added p3 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | 4 | 1.317 | 1.087 | 71.98 | 8.44 | 107.7 | 487.9 | 608.8 | 27.34 | 6.202 | 11.66 | 0.3835 | 13.55 | 5.843 | 19 |
| 2 | 1 | - | - | - | 5.08 | - | - | - | - | - | 2.468 | - | - | - | - |
| 3 | 3 | 2.116 | 2.556 | 65.1 | 5.22 | 165.9 | 1282 | 1739 | 27.54 | 29.84 | 21.41 | 0.9371 | 12.09 | 6.264 | 10.25 |
| 4 | 2 | 1.17 | 1.415 | 52.86 | 5.46 | 115.4 | 762 | 1023 | 21.11 | 12.84 | 12.78 | 0.9653 | 4.652 | 2.701 | 12 |
| 5 | 3 | 2.004 | 2.261 | 62.89 | 5.7 | 148.8 | 1322 | 1690 | 28.21 | 31.74 | 21.91 | 0.9569 | 12.52 | 6.524 | 10.25 |
| 6 | 2 | 1.125 | 1.141 | 53.46 | 5.31 | 88.47 | 772.3 | 1038 | 20.94 | 10.71 | 14.02 | 0.9655 | 4.567 | 2.625 | 12 |
| 7 | 4 | 1.327 | 1.122 | 72.87 | 8.66 | 126.5 | 496.3 | 594.2 | 27.66 | 6.52 | 12.55 | 0.39 | 13.97 | 6.014 | 19 |
| 8 | 1 | - | - | - | 5.23 | - | - | - | - | - | 1.423 | - | - | - | - |
| 9 | 3 | 2.31 | 2.346 | 60.44 | 5.94 | 147 | 1276 | 2121 | 24.18 | 28.19 | 19.78 | 0.9172 | 11.76 | 6.378 | 10.25 |
| 10 | 1 | - | - | - | 5.19 | - | - | - | - | - | 1.319 | - | - | - | - |
| 11 | 4 | 1.253 | 1.02 | 67.34 | 8.47 | 103.1 | 469.5 | 623.7 | 25.83 | 5.676 | 10.96 | 0.3963 | 13.94 | 6.022 | 19 |
| 12 | 3 | 2.191 | 2.154 | 61.85 | 5.75 | 104.2 | 1280 | 1473 | 27.77 | 30.2 | 23.54 | 0.9319 | 11.66 | 6.199 | 10.25 |
| 13 | 2 | 1.233 | 1.611 | 47.74 | 5.55 | 97.75 | 761.1 | 1002 | 18.91 | 13.87 | 12.96 | 0.9814 | 4.406 | 2.571 | 12 |

**Table C: the validity readings of each run** (rules in section 7). V1 = vCPU wait, mean/worst 30 s sample, %; V2 = foreign disk traffic, mean/worst sample, MiB/s; V3 = 8 KiB read p99 after phase 5, microseconds; V4 = jobs of ours started during the run; V5 = lowest MemAvailable seen on the host, kB; V6 = foreign process time on the benchmark node, mean/worst 30 s sample, %; verdict.

| n | arm | V1 | V2 | V3 | V4 | V5 | V6 | verdict |
|---|---|---|---|---|---|---|---|---|
| 1 | 4 | 0.021/0.775 | 0.128/0.633 | 268.3 | 0 | 252628444 | -0.098/0.217 | valid |
| 2 | 1 | 0.060/1.476 | 0.165/1.131 | 258.4 | 0 | 250376980 | 0.021/1.698 | valid |
| 3 | 3 | 0.052/0.585 | 0.098/0.535 | 258.8 | 0 | 252525900 | 0.158/2.062 | valid |
| 4 | 2 | 0.071/0.585 | 0.074/0.195 | 261.6 | 0 | 252507224 | 0.176/2.812 | valid |
| 5 | 3 | 0.034/0.701 | 0.110/0.751 | 243.9 | 0 | 252496228 | 4.085/6.549 | invalid:V6 |
| 6 | 2 | 0.065/1.169 | 0.146/0.468 | 247.6 | 0 | 252497108 | 0.226/2.643 | valid |
| 7 | 4 | 0.030/2.604 | 0.722/7.756 | 262.2 | 0 | 249896100 | -0.038/1.053 | valid |
| 8 | 1 | 0.054/0.816 | 0.288/1.258 | 261.4 | 0 | 252105848 | 0.039/1.526 | valid |
| 9 | 3 | 0.058/0.578 | 0.211/0.803 | 255.7 | 0 | 252071732 | 0.203/2.189 | valid |
| 10 | 1 | 0.070/0.922 | 0.403/8.295 | 260.1 | 0 | 249460180 | 0.011/0.703 | valid |
| 11 | 4 | 0.018/0.856 | 0.132/0.342 | 255.3 | 0 | 251035072 | -0.112/0.311 | valid |
| 12 | 3 | 0.055/0.991 | 0.141/0.959 | 259.1 | 0 | 251317232 | 0.338/2.834 | valid |
| 13 | 2 | 0.086/1.020 | 0.100/0.319 | 257.0 | 0 | 251281604 | 0.160/2.536 | valid |

## 9. Medians

The median, with [minimum..maximum], of the 3 valid runs of each arm (12 valid runs; run 5 is left out). Arm 1 stopped in
phase 1 by an OOM kill, so it has no phase 2 or phase 3 values (`n/a`).

| measure | 1 zram lzo-rle | 2 zram zstd + swapfile | 3 zswap zstd + swapfile | 4 cpte |
|---|---|---|---|---|
| M1 GiB written, phases 1-2 | n/a (killed in phase 1) | 1.17 [1.125..1.233] | 2.191 [2.116..2.31] | 1.317 [1.253..1.327] |
| M2 GiB read, phases 1-2 | n/a (killed in phase 1) | 1.415 [1.141..1.611] | 2.346 [2.154..2.556] | 1.087 [1.02..1.122] |
| M3r density (RAM, end of phase 1) | 1.571 [1.571..1.571] | 1.964 [1.962..1.964] | 1.452 [1.426..1.466] | 1.448 [1.416..1.458] |
| M3 data held per RAM at the stop | n/a (killed in phase 1) | 8.247 [8.247..8.247] | 7.33 [7.33..7.33] | 12.04 [12.04..12.04] |
| M4 GiB held at the stop | 2.75 [2.75..2.75] | 15.75 [15.75..15.75] | 14 [14..14] | 23 [23..23] |
| M5a GiB allocated after idle | 0 [0..0] | 12.75 [12.75..12.75] | 12.75 [12.75..12.75] | 6.5 [6.5..6.75] |
| M5b GiB live after idle | 0 [0..0] | 10.13 [10.08..10.2] | 10.18 [10.09..10.18] | 5.135 [5.117..5.149] |
| M6 system CPU s, phases 1-2 | n/a (killed in phase 1) | 52.86 [47.74..53.46] | 61.85 [60.44..65.1] | 71.98 [67.34..72.87] |
| M6 system CPU s, phase 4 (idle 1800 s) | 5.19 [5.08..5.23] | 5.46 [5.31..5.55] | 5.75 [5.22..5.94] | 8.47 [8.44..8.66] |
| M7 phase-2 switch p50, ms | n/a (killed in phase 1) | 97.75 [88.47..115.4] | 147 [104.2..165.9] | 107.7 [103.1..126.5] |
| M7 phase-2 switch p95, ms | n/a (killed in phase 1) | 762 [761.1..772.3] | 1280 [1276..1282] | 487.9 [469.5..496.3] |
| M7 phase-2 switch max, ms | n/a (killed in phase 1) | 1023 [1002..1038] | 1739 [1473..2121] | 608.8 [594.2..623.7] |
| M8 memory pressure full s, phases 1-2 | n/a (killed in phase 1) | 20.94 [18.91..21.11] | 27.54 [24.18..27.77] | 27.34 [25.83..27.66] |
| M8 memory pressure some s, phases 1-2 | n/a (killed in phase 1) | 20.98 [18.95..21.15] | 27.89 [24.53..28.23] | 27.61 [26.1..27.94] |
| M8 I/O pressure full s, phases 1-2 | n/a (killed in phase 1) | 12.84 [10.71..13.87] | 29.84 [28.19..30.2] | 6.202 [5.676..6.52] |
| M9 verify s per GiB | 1.423 [1.319..2.468] | 12.96 [12.78..14.02] | 21.41 [19.78..23.54] | 11.66 [10.96..12.55] |
| GiB written per GiB added in phase 3 | n/a (killed in phase 1) | 0.9655 [0.9653..0.9814] | 0.9319 [0.9172..0.9371] | 0.39 [0.3835..0.3963] |
| GiB read per GiB added in phase 3 | n/a (killed in phase 1) | 0.2499 [0.2335..0.2713] | 0.234 [0.2277..0.2496] | 0.1294 [0.1276..0.1375] |
| system CPU s per GiB added in phase 3 | n/a (killed in phase 1) | 4.567 [4.406..4.652] | 11.76 [11.66..12.09] | 13.94 [13.55..13.97] |
| memory pressure some s per GiB added in phase 3 | n/a (killed in phase 1) | 2.625 [2.571..2.701] | 6.264 [6.199..6.378] | 6.014 [5.843..6.022] |
| GiB added in phase 3 | n/a (killed in phase 1) | 12 [12..12] | 10.25 [10.25..10.25] | 19 [19..19] |
| M4 stop reason | oom,oom,oom | oom,oom,oom | oom,oom,oom | cap,cap,cap |

## 10. Limits

- **3 runs per arm only.** The tables describe these 12 runs; nothing here is a test of significance. With 3 runs against 3,
  "all 3 beyond all 3" happens by chance 1 time in 10 for one comparison with no real difference (5 against 5: about 1 in 125).
  The comparisons of section 9 (about 45) of cpte with arms 1 to 3 could thus hold about 4 or 5 separations by chance.
  The design's win/loss rule needs 5 runs per arm and was not applied.
- **The baselines are not tuned.** Arm 3's zswap pool is at its default limit; a higher limit would likely raise its density and
  cut its disk traffic and latency (shrinking cpte's wins against it there), not its order in M4. Arm 2's zram is Fedora's
  2 GiB size and is full by the end of phase 1; a larger zram would likely raise its density and cut its disk I/O and latency,
  and would add roughly 1.5 GiB to M4. `vm.page-cluster` 0, which some zram users set, would lower the CPU of arms 1 and 2
  (widening cpte's CPU losses).
- **Why the swap arms stopped.** Arms 2 and 3 were OOM-killed at 15.75 and 14 GiB held because their swap file was full, not
  because swapping failed. Swap-file use at the end of phase 3, of 13369340 kB: arm 2 13243240, 13236488 and 13266412 kB; arm 3
  13269024, 13307116 and 13293048 kB: 99.0 to 99.5 % in all six runs. Part of those slots hold zero pages, which cost no disk
  write. A larger swap file would likely have carried them further (not measured). Arm 1 has only its 2 GiB zram device (no disk
  swap): OOM in phase 1 at 2.75 GiB in all three runs, with its swap slots full (the kernel's OOM report reads `Free swap  = 0kB`
  in each).
- **cpte's stop was the cap, not the disk.** Every cpte run reached the cap of 12 x MemTotal: 23.0 GiB held, 19 GiB added in
  phase 3, using 6.5 to 6.75 GiB of its 12.75 GiB disk.
- **The per-GiB figures average over different depths.** Per GiB added in phase 3, the arms are compared at different amounts
  added (cpte 19 GiB, arm 2 12, arm 3 10.25), so they compare different depths of overcommit.
- **Timings.** Switch latency, pressure stall and verify time (M7, M8, M9) are timings; the original design asks for 5 runs
  for them. With 3 runs they are descriptions only. This host's disk is 2 to 3 times slower than a laptop NVMe; every disk-bound
  number would move on a laptop.
- **One host, one page mix, one guest size** (2 GiB, 2 vCPUs). Nothing here says how the arms compare on other memory sizes,
  other page mixes or other disks.
- **Equal in every arm, but different from the original design:** `discard=ignore` and `aio=native`.

## 11. What was not run

- **Cases A and B** of the design: the cases where cpte is expected to lose (case A, incompressible pages; case B, a workload
  that fits in RAM). Only the main case ran.
- **The stock control** (`CONFIG_CPTE=n`), so the residue of `cpte=off` in arms 1 to 3 is not measured.
- **Tuned baselines** (section 10).
- **The earlier host.** Earlier sets were run on another machine (a desktop with an AMD Ryzen 7 9700X, with the guest nested
  inside a virtual machine layer) and are **not used**: its virtual data disk took 4 to 25 ms per read, where this set's gate asks
  for p50 at most 0.3 ms, p99 at most 0.5 ms and p99.9 at most 5 ms. No number from those sets is in this repository.

## 12. The code, and what the shipped copy is

`bench/pubbench/` is the benchmark's driver, page generator and pins as they ran, with the comments and docstrings cleaned of
internal names and paths; `bench/README.md` says what that changes (nothing in the code), what is not shipped (the QEMU
launcher, the initramfs builder and the guest template), and what a reader must change to run the local mode.
`bench/results/set.csv` is the set's result file, with every column of the harness. V1 to V6 are computed by the driver from
the host samples of each run and written to the CSV's `valid` column, which Table C shows.
