# cpte

**Be a user - stop obsessing over free RAM and just open everything all the time.**

Inline compressed pages for the Linux kernel, with dynamic spill to disk. Experimental: 26 patches on mainline `4843f6873f7c` (just after v7.4-rc3), 31,500
lines, written and reviewed by AI ([details](DISCLOSURE.md)). Off unless you boot with `cpte=on`.

## Why?

When Linux runs out of memory, it kills something. On a server that is reasonable, because we (should) design services to
be resilient. On a workstation you lose your work!

Some (many?) users would prefer a slow but recoverable system over sudden data loss by OOM kill. And have you seen RAM
prices? So this is a workstation-class memory model: inline compressed pages with dynamic spill (like swap), so only your
active pages need to be in RAM.

**But we already have zram.** A fixed-size swap device in RAM. In practice it gets paired with high swappiness, because that
looks like an easy knob for compressing more RAM. Then it's full, and whatever is in there is locked in. Writeback exists,
but it needs its own block device and something in userspace to trigger it.

**What about zswap + vswap?** zswap decompresses every page again on its way to a fixed-size swap file. vswap (still a
proposal) saves the swap slot, but what lands on disk is still ordinary, uncompressed swap.

**Did you really need a new PTE?** Yes. Compressed is a normal state for a page, so it shouldn't have to pretend to be
swapped out. cpte moves pages between RAM and disk without any extra de/compression.

## What you get

You can finally open a multitude of applications across multiple desktops, leave them running, and not worry about RAM. As
long as your active pages fit in your actual RAM, everything will feel seamlessly smooth.

Take browser tabs. The few you're using stay in RAM. The fifty you've been meaning to read since last month get compressed,
then spilled. Click one and it's back, with a short delay if it was on disk.

The spill file, aka swap, is dynamic. It grows under pressure and shrinks when it's no longer needed. You pick a directory,
not a size.

There's also a usermode "parking" helper that freezes idle apps and spills them, GPU buffers included. In our testing,
parking Chrome on a 16 GB laptop freed 5.5 GB in under 6 seconds. The helper and its GPU driver patches are not in this
release yet.

## Why not?

It's a huge addition to the kernel: 31,500 lines of functional AI slop. It takes a page flag and a swap type,
and it burns more CPU than zram.

It's experimental, and on an iGPU with shared memory, too many unspillable GPU buffers can still cause an OOM.

But it works, and it works well. Days until the year of the Linux desktop: *n* - 39.

## Benchmark

2 GiB VM, 12.75 GiB of disk for everything except plain zram. Open synthetic apps until OOM or 12x RAM.

| Median of 3 runs | zram lzo-rle (Fedora default) | zram zstd + swap file | zswap zstd + swap file | cpte zstd |
|---|---|---|---|---|
| Memory held at the end, GiB | 2.75 (OOM) | 15.75 (OOM) | 14 (OOM) | **23+** |
| Disk written per GiB opened, GiB | - | 0.97 | 0.93 | **0.39** |
| App switch p95, ms | - | 762 | 1280 | **488** |
| System CPU per GiB opened, s | - | **4.6** | 11.8 | 13.9 |

Synthetic load, default settings. [Method and every run](docs/BENCH-METHOD.md#benchmark-synthetic-one-host-3-runs-per-arm). These numbers are from the v0.1 series (29 patches); the benchmark has not run on this one.

## How it works

```
  anon/shmem page --(reclaim)--> compressed in RAM --(pressure)--> compressed on disk
        ^                              |                                 |
        +------------- fault ----------+---------------------------------+
```

Reclaim compresses the page (zstd by default) and leaves a cpte entry in the page table. Under more pressure the compressed
object moves to a spill file. Pages that compress badly go straight to disk. A fault brings the page back from either place.

A small root daemon, the provisioner, creates and deletes the spill files when the kernel asks. Without it you get the RAM
tier only. Details: [docs/REFERENCE.md](docs/REFERENCE.md).

## What it costs

- **CPU under pressure:** 3x zram zstd + swap file.
- **CPU idle:** 8.5 s per 30 minutes, vs 5.5 s.
- **Density:** 1.45 GiB of app data kept in RAM per GiB of RAM, vs 1.96.

## Try it

Build target: Lenovo ThinkPad X1 Carbon Gen 10 (i5-1240P, Iris Xe, 16 GB RAM, NVMe), Fedora 44. Nothing in it is specific to
that laptop, but it's the only physical machine it has seen.

1. Apply `patches/` to the base commit `4843f6873f7c`.
2. Build with `CONFIG_CPTE=y` and `CONFIG_CPTE_FILE=y`. Fedora's config also needs `CONFIG_MAXSMP` off.
3. Boot with `cpte=on`.
4. Look for `cpte: ctab enabled` and `cpte: store path ready` in `dmesg`.
5. Start the provisioner for the disk tier ([BUILD.md](BUILD.md)).

Full steps, including how to turn it off: [INSTALL.md](INSTALL.md).

## Risks

- A cpte bug can lose or corrupt anon and shmem/tmpfs pages. Files on disk filesystems never go through cpte.
- A page that can't be read back is a `SIGBUS`.
- Like swap, the disk tier has no second copy and doesn't survive a reboot.
- It writes to the blocks of its spill files directly, also like swap. Give it its own filesystem.
- It grows until the filesystem is down to 5% or 2 GiB free, whichever is more. Cap it with `spill/max_bytes`.
- You can still OOM. cpte holds the kill for up to 30 s while the disk tier grows.
- This is the public, generic repo version. Our internal version is optimized for the target hardware.
- The public series has only run in VMs; the ThinkPad runs the internal one. Untested here: the OOM hold, shmem/tmpfs, memcg
  accounting, runtime disable, suspend. Full list: [docs/TESTING.md](docs/TESTING.md).
- Hibernation: tested in a 1 GiB VM only (virtio disks, `resume=`), one run per case: with cpte on,
  every page came back intact after the resume, from the RAM tier and from the disk tier. The image
  needs an ordinary swap device; with none, hibernation is refused and nothing is lost. Not tested: a
  real machine, NVMe, a systemd or initramfs resume, uswsusp. One window is not proven safe:
  [docs/RISKS.md](docs/RISKS.md). Details: [docs/TESTING.md](docs/TESTING.md#hibernation).
- x86-64 with 4 KiB pages. Not upstream, not supported.

More: [docs/RISKS.md](docs/RISKS.md), [docs/REFERENCE.md](docs/REFERENCE.md).

## Layout

| Path | What |
|---|---|
| `patches/` | the series |
| `tools/` | the provisioner, boot check and systemd units |
| `config/` | kernel config used for the benchmark |
| `bench/` | benchmark code and results |
| `docs/` | reference, risks, testing, benchmark method, cover letter |

## Built on

cpte builds on this kernel work. Names are from the file headers and MAINTAINERS of the base commit `4843f6873f7c`, and from the LWN articles linked. Thank you; this does not mean they endorse cpte.

- [zsmalloc](https://docs.kernel.org/mm/zsmalloc.html), the allocator of cpte's RAM tier: Nitin Gupta and Minchan Kim; maintained by Minchan Kim and Sergey Senozhatsky.
- [zram](https://docs.kernel.org/admin-guide/blockdev/zram.html): Nitin Gupta and Minchan Kim; maintained by Minchan Kim and Sergey Senozhatsky.
- [zswap](https://docs.kernel.org/admin-guide/mm/zswap.html), whose per-CPU compression context cpte shares: Seth Jennings; maintained by Johannes Weiner, Yosry Ahmed and Nhat Pham.
- [MGLRU](https://docs.kernel.org/admin-guide/mm/multigen_lru.html), the reclaim cpte requires: written by Yu Zhao ([LWN](https://lwn.net/Articles/856931/), [LWN](https://lwn.net/Articles/851184/)); maintained by Andrew Morton, reviewed by Kairui Song, Qi Zheng, Shakeel Butt, Barry Song, Axel Rasmussen, Yuanchu Xie, Wei Xu, Baoquan He and Baolin Wang.
- vswap, Nhat Pham's proposed virtual swap series ([LWN](https://lwn.net/Articles/1059201/)), compared above.

## Licence

GPL-2.0, like the kernel. Full text: [COPYING](COPYING). Per-file details: [LICENSES.md](LICENSES.md).

Questions and bugs: GitHub issues.
