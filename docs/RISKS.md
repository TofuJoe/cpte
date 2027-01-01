# Risks

This was the README's earlier "Read this first" section; the README now has a short list of these risks under "Risks".
Its item "How it was tested" is now at the top of [TESTING.md](TESTING.md).

- **Status.** This is an experimental kernel. It is a large out-of-tree change to Linux
  memory management (26 patches on mainline commit `4843f6873f7c`, 921 commits after
  v7.4-rc3). It is not upstream, it is not meant for merging, and nobody supports it:
  not the kernel community, not any distribution and not the author. Problem reports
  about it do not belong at kernel.org or a distribution.
- **Architectures and page sizes.** x86-64 only: nothing else was built or tested. Kconfig allows other 64-bit
  architectures (`CONFIG_CPTE` depends on `64BIT` and not on sparc64). 4 KiB pages only.
- **Data loss.** With cpte on, reclaim takes anonymous memory (the private
  memory of programs) and shmem/tmpfs pages, compresses them, and from then on keeps them
  *only* in cpte's compressed RAM tier or in its spill files on disk. If cpte has a bug,
  or the machine crashes while it holds pages, those pages can be lost or come back
  wrong. A program whose page cannot be read back gets `SIGBUS`. What is at risk is
  whatever programs hold in memory: unsaved work, open documents, tmpfs files (such as
  `/tmp` on many systems), and shared memory. Files on disk filesystems are written as
  usual and are not stored in cpte.
- **The spill files are not persistent.** The disk tier is valid only for the running
  kernel. Encrypted chunks use a key that exists only in memory. Nothing in them
  survives a reboot or a crash (as with swap).
- **Direct block writes.** The disk tier writes to the blocks of its chunk
  files directly, as swap does. A bug there could, in principle, write to the wrong
  blocks of the filesystem that holds them. There is no default directory for the chunk
  files: one must be named (`--dir`, see BUILD.md, section 3), and the provisioner's
  service refuses to start without it. On a filesystem of its own, only that filesystem
  is exposed to such a bug; on the root filesystem, the system's own files are.
- **The provisioner's floor leaves little free.** The provisioner stops growing the disk
  tier when the filesystem has only max(5 % of its size, 2 GiB) free. So the chunk files
  can fill the filesystem to within that much of full, and anything else that lives on
  it has only that much room left.
- **A failed spill disk loses data.** Pages that cpte holds exist only in RAM and in the
  spill files, and nothing keeps a second copy. If the disk under them fails, or fills in
  a way the provisioner's floor does not prevent, or the files are damaged, those pages
  are lost: a program that touches one gets `SIGBUS` or is killed, and the data is gone.
- **Hibernation.** Tested in a small guest only (1 GiB QEMU/KVM, virtio disks), with the kernel's
  own resume (`resume=` on the kernel command line), one run per case
  ([TESTING.md](TESTING.md#hibernation)): every page of a 512 MiB test process came back intact
  after the resume, from the RAM tier and from the disk tier. Not tested: a real machine, NVMe, a
  resume by systemd or from an initramfs, uswsusp.
  Not proven safe: a background worker of cpte that is not frozen could write to the disk tier
  between the snapshot and the power-off, after the image was taken. The code counts such writes
  (`pm_io_storage_off`) and prints a warning ("submitted while storage is suspended"); 0 were seen
  in the tests.
  The image needs an ordinary swap device: with none, hibernation is refused ("No such device")
  and the machine keeps running with its pages intact. Advice from reading the code, not tested:
  do not mount the chunk filesystem or start the provisioner before the resume has run. If you
  rely on hibernation, try it on your own machine first with nothing you cannot lose.
- **Booting without cpte.** A boot without `cpte=on` on the kernel command line runs without cpte (the default is off),
  and so does the distribution's kernel, picked in the GRUB menu while it is still installed. Details:
  [BUILD.md](../BUILD.md), section 4.
- **How it was tested:** see [TESTING.md](TESTING.md).
- **AI models wrote it.** AI agent sessions wrote the code, the tests and these texts.
  Other AI sessions reviewed them. The texts call the one person behind the work the
  **owner**. The owner set the goals and made the decisions marked as theirs; AI
  supervisor sessions planned the work, set priorities between rounds and approved rules
  and test plans, within the owner's goals. See [DISCLOSURE.md](../DISCLOSURE.md).

## When it still runs out

cpte holds an OOM kill while its disk part grows, but it does not always prevent one. In these cases
the kernel still kills a program, as it does without cpte (details in `Documentation/admin-guide/mm/cpte.rst`):

- **A cgroup at `memory.swap.max`.** Each stored page is charged one page of `memory.swap`, so the store is refused and the
  cgroup reaches its OOM killer. By default such a cgroup does not wait for a grow either, since a grow cannot make its
  pages storable.
- **No disk part, or no room in it and no grow coming.** Without a provisioner there is no disk part; after the provisioner
  is gone, or when a grow is refused (`-ENOSPC`: no room under `spill/max_bytes` or the filesystem's floor), it cannot grow.
  Without room in it, pages that compress to more than 3/4 of a page, or not at all, are not stored (a swap device takes them
  if one is on), and the RAM part keeps the rest in memory until memory is full.
- **A grow slower than the wait.** A kill is held only while the grow's window is open, `grow_wait_ms` in debugfs, 30 s by
  default (a cgroup at `memory.max` may charge over it for the window plus 10 s); then the OOM killer runs as before.
- **`grow_wait_off=1`** (debugfs): no grow counts as coming, so no kill is held. Kernel threads and the provisioner never
  wait for a grow.
- **Memory that reclaim cannot store at all.** cpte stores only the anonymous and shmem pages that reclaim takes. Kernel
  memory, and mlocked or unevictable pages, run out as without cpte.
- **GPU buffers in system RAM.** An iGPU's buffers, and the system-memory buffers of TTM drivers, are not charged to the
  app's memory cgroup (TTM allocates their pages with `GFP_USER`, without `__GFP_ACCOUNT`). The drm-ttm_pool and
  drm-xe_gem shrinkers are not memcg-aware, so a cgroup's reclaim (`memory.reclaim`, `memory.high`, a cgroup OOM) does not
  reach them; only global reclaim does. In global reclaim, xe can back idle buffers up to shmem, and with cpte on that
  works without a swap device, since its check for backup space counts cpte's room; i915, msm and panthor get the same
  check. Unspillable buffers, the ones the driver cannot evict, stay in RAM: pinned ones (a framebuffer on display is
  pinned), ones the GPU is still using when reclaim cannot wait for it, and ones locked at that moment. Buffer pages mapped
  into a process are PFN mappings, not anonymous memory, so cpte never stores them directly. Unspillable GPU memory counts
  against RAM, and enough of it ends in an OOM kill as without cpte.

## Known limits

The full list is in [REFERENCE.md](REFERENCE.md#known-limits). One more:

- **A frozen app over its `memory.high`.** Since this release a memory cgroup above its `memory.high` (or below an
  ancestor above its own) has every WARM chunk in the disk tier's spill scope, not only those older than its oldest
  COLD chunk (patches 13 and 16). A frozen app over its `memory.high` that is given a single `memory.reclaim` write can end slightly above its high:
  in 1 of 4 parks of a test on the development kernel with the same fix, the app held 43 MiB 60 s after the write, for a
  32 MiB `memory.high` and a test bound of 40 MiB (high + 8 MiB); the other 3 held 37-38 MiB. No second write was
  made in that test.
