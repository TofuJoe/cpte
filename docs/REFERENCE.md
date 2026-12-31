# cpte: compressed-page PTE entries for Linux (experimental)

This file holds sections of the README's earlier text, word for word; the README keeps a short form.
In them, "below" and the names of README sections point to where that text is now: "Read this first"
is [RISKS.md](RISKS.md), "Benchmark" is the top of [BENCH-METHOD.md](BENCH-METHOD.md), "How it was
tested" is [TESTING.md](TESTING.md), and "Interfaces" and "Known limits" are below in this file.
"The page table entry", the Status row "GPU drivers" and the line after the list in "Sizes, disk format and growth" are
new text.

## What it is

cpte lets reclaim store anonymous and shmem pages compressed, without a swap device of
fixed size. When reclaim takes such a page, cpte compresses it (zstd by default, or
lz4). The page table entry (for shmem, the page cache slot) then points to a 16-byte
record in a table in RAM. A fault on that entry decompresses the data into a new page.
Each stored page is charged to its memory cgroup as one page of `memory.swap`.

There are two tiers. You set the size of neither:

| Tier | Where the data is | When it is used |
|---|---|---|
| RAM | zsmalloc (by Nitin Gupta and Minchan Kim), one pool per NUMA node (as zram and zswap use it) | when reclaim stores a page |
| Disk (optional, `CONFIG_CPTE_FILE`) | chunk files of up to 256 MiB on a local filesystem, cut into 64 KiB segments, still compressed, optionally encrypted (AES-256-XTS; see "Known limits" for what the encryption does not hide) | under memory pressure, objects move from RAM to disk. A page that compresses badly goes to disk directly |

The kernel decides when the disk tier needs another chunk and when one can go. A small
root daemon, the **provisioner** (`tools/cpte-provisioner/` in this repository), creates
the files and attaches or detaches them through `/dev/cpte-ctl`. When memory runs out
while the disk tier is growing, the kernel holds an OOM kill for a bounded window (30 s
by default) instead of killing at once.

The target is a laptop or workstation whose programs together need more memory than it
has. Under shortage, cpte prefers a delay to an OOM kill, so an overloaded machine may
stay slow where a stock kernel would already have killed a program. A server that would
rather kill and restart quickly should not use it.

## The page table entry

The cpte entry borrows the swap entry format, with a type that no swap device can get; no swap device or swap slot is behind
it, only an id in cpte's own table. Each stored page is charged one page of memory.swap to its cgroup, whatever its
compressed size.

## Sizes, disk format and growth

The README's earlier list, word for word (its "Why?" section now compares cpte with zram and zswap).
How it differs from zram and zswap:

- **No size to pick.** zram needs a device size, and zswap a swap device of fixed size. cpte's RAM part has no size of its
  own, and its disk part has no limit until you write one to `/sys/kernel/mm/cpte/spill/max_bytes` (0, the default, means
  none). Do set one: each GiB on disk costs about 12 MiB of RAM, more for small objects ([INSTALL.md](../INSTALL.md),
  section 7).
- **Pages stay compressed on disk.** A swap file takes each page whole, 4 KiB. cpte writes the compressed data, packed
  together in 64 KiB segments. A page that does not compress is written as it is.
- **The disk space grows and shrinks.** It is a set of chunk files of 256 MiB each (less for one that reaches the size
  limit). The kernel asks for another chunk when free space in its chunks runs low, and asks back a chunk with no segment
  in use for 600 seconds, or an empty one at once when the filesystem falls under the provisioner's floor; the
  provisioner deletes it. Growth stops when the filesystem has max(5 %, 2 GiB) free.

zram, for comparison, writes pages back to its backing block device decompressed, unless its `compressed_writeback`
feature is turned on (`Documentation/admin-guide/blockdev/zram.rst`).

## What it is not

- Not a swap device. It does not appear in `/proc/swaps`, and `swapon` does not use it.
  It can be used next to a swap device: reclaim offers a page to cpte first, and a page
  cpte does not take goes to the swap device as before.
- Not persistent storage: what it holds is gone at reboot.
- Not tuned for speed. It was measured once, in one synthetic benchmark on one host, with 3 runs per
  arm (see "Benchmark" below); the method and every run are in
  [docs/BENCH-METHOD.md](BENCH-METHOD.md). The benchmark cannot be run from this repository
  alone: the QEMU launcher, the guest image and its template build, and the host scripts are
  not shipped. `bench/README.md` lists what is and is not here.
- Needs a kernel built with `CONFIG_ZSMALLOC=y` and one of `CONFIG_CRYPTO_ZSTD=y` or
  `CONFIG_CRYPTO_LZ4=y` (built in, not modules): `CONFIG_CPTE` depends on them and is not
  offered otherwise. The RAM tier's store path is set up at `late_initcall` time, and
  `cpte.compressor=` defaults to zstd and falls back to lz4. The other requirements
  (`CONFIG_LRU_GEN` and the rest) are in INSTALL.md, section 3.
- Not for 64 KiB or 16 KiB page sizes (4 KiB pages only), not for 32-bit kernels, and not
  available with KMSAN, ARM64 MTE or PREEMPT_RT.

## Status

| | |
|---|---|
| Base | Linux mainline commit `4843f6873f7c` (921 commits after v7.4-rc3) |
| Series | 29 patches: 76 files changed, 31,525 lines added, 414 removed. After `git am` (INSTALL.md, section 2), `git diff --stat 4843f6873f7c HEAD` prints that diffstat and `git rev-parse 'HEAD^{tree}'` prints `dd0beca8b3cd47c6f106906e9f22b2306fc866dd`. The commit ids differ from run to run, because they include the committer and the date; the tree id does not |
| Patches 1-4 | fixes to mainline code found on the way (memcg reclaim stats flush, MGLRU aging, shrinker bits, i915). They do not depend on cpte. cpte does not need patches 1, 3 and 4: patch 1 acts only on the classic LRU (`prepare_scan_control()` returns before the flush under MGLRU, which cpte requires); patch 3 has no user in this series (every memcg-aware shrinker in the tree uses a memcg `list_lru`; xe registers with `shrinker_alloc(0, ...)`); patch 4 changes i915 code that is not reached today (shmem never sets `PAGECACHE_TAG_DIRTY`, which `writeback_iter()` looks up), and the same handling was posted first by Matthias Goergens. Patch 2 acts on the MGLRU path cpte runs on. In private tests (not published), without it an OOM kill was seen only with the aging publisher held on purpose by a test hook, with cpte off (conventional zram swap) and with cpte on (4 of 4 runs each); it was not seen without the hold (0 kills in 9 runs and in 36 boots of another layout), so the problem does not depend on cpte, and whether it happens without a forced hold is not shown. Follow-up for the next release: drop patches 1, 3 and 4 |
| GPU drivers | the series changes 7 files under `drivers/gpu`: the shrinkers' swap check in i915, msm and panthor, and TTM's `ttm_backup_bytes_avail()`, also count the room cpte has (`nr_anon_backing_pages()`, patch 13); i915 unlocks a folio that `shmem_write_folio()` returns still locked (patch 4; that code is not reached today); and a new KUnit test covers TTM's backup into shmem (`ttm_backup_test.c` and its Makefile line, also patch 13). Nothing else in the GPU drivers changes |
| Default | built in but off: nothing happens without `cpte=on` on the kernel command line |
| Architectures | x86-64 only, built and tested |
| Tested | QEMU/KVM guests (lockdep and `DEBUG_VM`, two of three runs with KASAN); functional tests, plus one timed benchmark. Earlier private builds ran on one laptop, a Lenovo ThinkPad X1 Carbon Gen 10. The list of what was **not** tested is in [TESTING.md](TESTING.md) |
| Benchmarks | one synthetic benchmark, one host, 3 runs per arm: see "Benchmark" below; method and every run in `docs/BENCH-METHOD.md` |
| Support | none |

## How to try it

See [INSTALL.md](../INSTALL.md). In short: build the tree with `CONFIG_CPTE=y` and
`CONFIG_CPTE_FILE=y`, boot it with `cpte=on`, check for `cpte: ctab enabled` and
`cpte: store path ready` in `dmesg`, and then build and start the provisioner for the
disk tier ([BUILD.md](../BUILD.md)). `echo 0 > /sys/kernel/mm/cpte/enabled` is meant to turn it off at run time: the write
reads every stored page back into memory before it returns. **This drain is untested
on this series.**

## Interfaces

All of them are documented in the tree, in `Documentation/admin-guide/mm/cpte.rst` and
`Documentation/ABI/testing/sysfs-kernel-mm-cpte`:

- boot: `cpte=on|off` (default off), `cpte.compressor=zstd|lz4` (default zstd);
- `/sys/kernel/mm/cpte/`: `enabled`, `drain_left`, `swp_type`;
- `/sys/kernel/mm/cpte/spill/`: the disk tier. Its files are read-only except four:
  `max_bytes` (the limit on the disk tier's size; 0, the default, means no limit),
  `consolidator_off`, `readahead` (1, the default, reads a raw or big object's segment
  ahead; 0 reads each object alone) and `willneed` (1, the default, lets `MADV_WILLNEED`
  read back the disk entries an app stored since its cgroup's last freeze began);
- `/proc/meminfo`: `Cpte`, `Cpted`, `CpteSpill`, `CpteSpillFile`, `CpteMeta`;
- `/dev/cpte-ctl`: the provisioner's ioctls (`include/uapi/linux/cpte.h`);
- debugfs `cpte/`: diagnostics, not a stable interface.

## Known limits

From `Documentation/admin-guide/mm/cpte.rst`, section "Known limits", and the
provisioner's source:

- 4 KiB pages only.
- The disk tier holds at most 65536 chunks of 4096 segments of 64 KiB (16 TiB). The
  provisioner gives back only chunks with ids below 1024 (256 GiB at 256 MiB a chunk).
- The disk tier is not persistent. The key of encrypted chunks is lost at reboot.
- A disk segment whose write fails is marked bad and never used again. A chunk that
  still has live data in such a segment is not given back until that data is gone.
- Without a provisioner there is no disk tier, and pages that compress badly stay in
  memory, or go to a swap device if one is on.
- The disk tier costs RAM: every object on disk keeps its 16-byte record in RAM, about
  12 MiB per GiB of disk tier for typical objects of 1.4 KiB, up to about 64 MiB per GiB
  for 256-byte objects. Nothing caps this except `spill/max_bytes`, so set it (see
  INSTALL.md).
- `cpte.compressor=` is read at boot only. After a boot without `cpte=on`, cpte cannot be
  turned on.
- Turning cpte off (`echo 0 > enabled`) needs memory, or free swap, for every stored
  page. This drain is untested on this series.
- The encryption of the disk tier reuses its key and tweak within a chunk id. The key
  is one random key per boot, and the tweak is only the chunk id and the page index.
  Patch 17 says: "chunk ids are reused after a detach, so a file attached later under
  the same id is encrypted under the same key and tweaks." In plain words: when the
  same page position of a chunk id is written twice, the two versions are encrypted in
  the same way, so equal 16-byte pieces give equal ciphertext. Someone who can read the
  disk at two different times (two copies of it) can see which 16-byte pieces of a page
  changed between the versions and which did not. They cannot read the contents from
  that. Do not rely on the encryption against someone who can copy the disk more than
  once while the machine runs.
- `mincore()` reports a stored page as not resident.
- The chunk files must be regular files on a local filesystem whose extents map the
  whole file, such as ext4 or btrfs. Swap files, fscrypt-encrypted files and network
  filesystems (NFS, CIFS) are refused.

## Repository layout

| Path | What |
|---|---|
| `patches/` | the 29 cpte patches (`0001-...` to `0029-...`), `series` (their order) and `BASE` (the base commit `4843f6873f7c`); apply them to that tree |
| `tools/cpte-provisioner/` | the provisioner: its C source, its Makefile, a copy of its UAPI header (`include/linux/cpte.h`), its systemd unit and the conf file example the unit reads (the provisioner's unit tests are not published) |
| `tools/cpte-install/` | `cpte-enable` (the boot check) and its systemd unit, and `cpte-spill.conf` (a tmpfiles.d file for the spill limit): see BUILD.md, section 4 |
| `config/` | `cpte-bench.config`, the kernel config of the benchmark |
| `bench/` | the benchmark's driver, page generator, pins, the set's result file (`bench/results/set.csv`) and a host-only self-test (not the whole benchmark: see `bench/README.md`) |
| `docs/` | `BENCH-METHOD.md` (the method and every run), `TESTING.md` (what was tested, in full) and `cover-resplit9.txt` (the cover letter; the file name is the name of the series split it was written for) |
| `docs/RISKS.md`, `docs/REFERENCE.md` | the risks in full, and this file: sections that were in the README |
| `README.md`, `INSTALL.md`, `BUILD.md`, `DISCLOSURE.md` | these texts |
| `COPYING`, `LICENSES.md` | the licence text and the licence table of this repository |

## Licence

The kernel tree is under the kernel's own licence terms (`COPYING` and `LICENSES/`). The
new kernel files carry SPDX lines: `GPL-2.0`, the UAPI header
`GPL-2.0 WITH Linux-syscall-note`, and the TTM test `GPL-2.0 AND MIT` (as the TTM code it
tests). The provisioner (`tools/cpte-provisioner/cpte-provisioner.c`) is
`GPL-2.0-only`. `LICENSES.md` has the table, and says which new file has no SPDX line.
