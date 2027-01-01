# How it was tested

The short form comes first. It was the "How it was tested" item of the README's "Read this first"
(now [RISKS.md](RISKS.md)), word for word, except that the patch numbers here and below are this release's.
The runs named here were of the previous release's series (its patch 25 is patch 22 here, its patches 26 to 29
are 23 to 26); that series also carried three fixes to mainline code that this release drops, and it did not have
the spill-scope change of patches 13 and 16 (a memory cgroup above its `memory.high` has every WARM chunk in scope).

## This series

This series (26 patches, kernel tree `8bd00374`) was checked as follows. Every patch was built on its own, and the
whole series once, with 0 warnings. A kernel built from this tree ran in QEMU/KVM guests: 4 first parks of frozen
apps over a 32 MiB `memory.high` (37 to 39 MiB 60 s after the park, against a bound of 40 MiB), 4 parks of apps
that kept running (16 to 30 MiB), and one 180 s run of an app below its `memory.high`, where the disk tier's drain
never started. After every wake all page contents were compared: 0 mismatches. **Not run on this series:**
KASAN or lockdep kernels, the benchmark, hibernation, and a real machine.

## Short form

- **How it was tested** (in full: [docs/TESTING.md](#in-full)). Untimed functional tests in
  QEMU/KVM guests; one timed benchmark. An earlier cut of patch 22 booted 3 times (lockdep,
  `DEBUG_VM`, KASAN in 2; 2 stored no page): KUnit passed; no BUG, WARNING, lockdep report or hung
  task. Patches 23 to 26 ran 4 read-back tests (lockdep, `DEBUG_VM`, no KASAN): no BUG, WARNING or
  lockdep report. Pages read back were compared only in one of those (16384 pages) and in the
  benchmark. **Not tested on this series:** real hardware; filling memory, except the benchmark; the
  grow wait, held OOM kill and return-to-user wait; the consolidator and disk GC as a whole; memcg
  accounting; shmem/tmpfs stores; the drain at turn-off; suspend; non-x86-64 builds. Hibernation:
  one run per case in a 1 GiB QEMU/KVM guest with virtio disks and `resume=`, every page compared
  after the resume; not on a real machine, NVMe, a systemd or initramfs resume, or uswsusp (see
  "Hibernation" in the full form).

## In full

The text below is the README's earlier
"How it was tested" item, word for word. "Below" in it means the README's own sections
("Benchmark" was a section of the README; it is now at the top of [BENCH-METHOD.md](BENCH-METHOD.md)).

- **How it was tested.** Functional tests, none of them timed; the one timed test is the benchmark (see "Benchmark" below). Patch 22 of the cut before the benchmarked
  series (tree `d6ec83884b99cef0b4fcdcb24938b8fb5772d8e8`, the cut compared in
  `docs/BENCH-METHOD.md`, section 2.2) was booted three times with `cpte=on` in an x86-64 QEMU/KVM guest, with lockdep and
  `CONFIG_DEBUG_VM` on, and KASAN on in two of the three. The kernel's built-in unit
  tests (KUnit) passed, and none of the runs reported a BUG, a WARNING, a lockdep
  warning or a hung task. Two of the three stored no page at all. **No run of that cut checked the
  contents of pages read back from either tier.** The cover letter
  (`docs/cover-resplit9.txt`) has the exact list. The benchmarked series differs from the
  booted cut in a Kconfig dependency change and one reworded comment line
  (`docs/BENCH-METHOD.md`, section 2.2). Patches 23 to 26 (before a later two-line
  change to the documentation text of patch 24) were booted in an x86-64 QEMU/KVM guest with `cpte=on` and
  ran four functional tests of the read-back on `MADV_WILLNEED`: the gate's room cases, the room of
  the global zone and of a memory cgroup, and a read-back of 16384 pages with their contents checked;
  that kernel was built with `CONFIG_PROVE_LOCKING=y` (lockdep) and `CONFIG_DEBUG_VM=y`, without
  KASAN (`# CONFIG_KASAN is not set`), and none of the four runs printed a BUG, a WARNING or a lockdep
  report. **Not tested on this series** (copied
  from the cover letter): real hardware; a workload that fills memory, except the
  benchmark's (see "Benchmark" below; it ran the benchmarked series in a 2 GiB QEMU guest, 3 runs of cpte);
  the grow wait, the held OOM kill and the
  return-to-user wait; the consolidator and the disk GC as a whole; memory cgroup
  accounting (`memory.swap.current`, `memory.swap.max`, the charge at fault,
  reparenting); shmem and tmpfs stores; the drain when cpte is turned off; suspend (to RAM);
  builds other than x86-64. Hibernation was tested later, see "Hibernation" below. Earlier, private
  builds of the code ran on one laptop, a Lenovo ThinkPad X1 Carbon Gen 10 (x86-64, Fedora 44, 16 GB
  RAM), from 2026-12-12; this exact series has not run on real hardware.

## Hibernation

Tested 2026-12-31 on the previous release's series (the laptop build, `3ecd99ab4962`;
no lockdep, KASAN or `DEBUG_VM`). Setup: a QEMU/KVM guest with 1 GiB RAM and 2 CPUs on virtio-blk disks.
The resume came from `resume=/dev/vdb` on the kernel command line, and `/sys/power/disk` was `shutdown`.
The public provisioner and cpte-enable were used, the same binaries as the release.

A test process held 512 MiB of anonymous memory in its own memory cgroup. Every 8-byte word encoded
the page, a per-run 64-bit seed and a generation. Three quarters of the pages compress well; one
quarter does not compress.

The steps of one run:

1. The memory was pushed out with `memory.reclaim`.
2. A quarter of the pages was rewritten (generation 1), so that a stale copy would show, and pushed
   out again.
3. The guest hibernated, QEMU exited, and the same disks were booted again.
4. The same process (same pid, same `boot_id`) compared every page.
5. It pushed the memory out again and compared every page again.

| Case | Before the hibernation | Pages compared (after resume / 2nd round) | Mismatches | Disk-tier reads during the compares |
|---|---|---|---|---|
| H1 control, `cpte=off`, swap | 512 MiB on swap | 131072 / 131072 | 0 | n/a |
| H2 `cpte=on`, RAM tier only | 384 MiB stored, 0 spilled | 131072 / 131072 | 0 | 0 |
| H3 `cpte=on`, RAM and disk tier | 512 MiB stored, 155 MiB spilled | 131072 / 131072 | 0 | 35139 / 35397 |
| H4 `cpte=on`, no swap device | 512 MiB stored, 155 MiB spilled | 131072 / 131072 | 0 | 35156 / 35383 |

In H4 the hibernation was refused with "No such device" (dmesg: "PM: Cannot find swap device, try
swapon -a"), and the guest kept running.

Checks:

- No console of any of the 9 boots printed a WARNING, BUG, Oops, lockdep report, hung task or cpte
  error line.
- A read-only `e2fsck -fn` of H3's spill filesystem after the run was clean.
- No console showed cpte's warning for a disk-tier write while storage is suspended ("submitted
  while storage is suspended"), and its counter `pm_io_storage_off` was 0 wherever it could be read
  (not in the hibernating boot after the snapshot, where nothing in user space runs).
- Each case ran once (H1 twice, both clean). This is a functional test, not a measure of how often a
  failure happens.

Not tested: a real machine; NVMe or any disk driver other than virtio-blk; a resume by systemd or
from an initramfs; uswsusp. The window between the snapshot and the power-off is not proven safe
([RISKS.md](RISKS.md)).

## Which tests compared page contents

Page contents that were read back were compared in three places only:

- the read-back test of patches 23 to 26 above (16384 pages, their contents checked);
- the benchmark: every page it read, in a switch or in the final pass, was compared in full
  with its expected content (`docs/BENCH-METHOD.md`, section 5, "Data check");
- the hibernation test (see "Hibernation" above): after a resume from hibernation, every page
  of a 512 MiB process, twice per case, in four cases (with and without cpte, RAM and disk
  tier).

No run of patch 22 compared them (the cover letter says: "No run listed
above checked the contents of pages read back from either tier; the benchmark below did.").
The KUnit suites compare the bytes of single objects in memory (objects written to and read
from the disk tier's staging buffers in `cpte_spill`, zsmalloc objects in `zsmalloc_slot`);
they do not read pages back from either tier.
