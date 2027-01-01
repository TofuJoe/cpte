# Installing the cpte kernel

cpte is experimental and can lose the data it holds:
anonymous and shmem/tmpfs pages that live only in its RAM tier or in its spill
files (docs/RISKS.md has every case).

This file covers the kernel. The disk tier also needs the userspace
provisioner; BUILD.md covers it.

Steps marked **(unverified)** were written from the documentation and the
source; nobody has run them in this form on this series. Unmarked steps are
the standard kernel build commands, or reads whose output was seen in this
series' test guests. Sections 2 and 3, and section 4 up to `make
modules_install`, were run on this series on Fedora 44 (from a local mainline
clone, built out of tree with `O=`, the modules installed into a staging
directory). No step here was run on an installed machine with this series.

## 1. What you need

- An x86-64 machine. Nothing else was built or booted.
- A distribution kernel config to start from, or `x86_64_defconfig`.
- Free disk space for a kernel build tree with your distribution's debug
  info: about 29 GB for the build directory with Fedora's full config
  (estimate, not measured on this series). A config trimmed to one laptop's
  modules (about 320 of them) used 8.5 GB.
- Build tools **(unverified)**:

  ```
  # Fedora
  sudo dnf install gcc make flex bison bc perl elfutils-libelf-devel \
       openssl openssl-devel dwarves rsync git ncurses-devel
  # Debian
  sudo apt install build-essential flex bison bc perl libelf-dev \
       libssl-dev dwarves rsync git cpio kmod libncurses-dev
  ```

## 2. Get the source

The series is 26 patches on mainline commit `4843f6873f7c` (921 commits after
v7.4-rc3), in full `4843f6873f7c4835e62f2c73ba0fd538e57a2f22` (`make
kernelversion` prints `7.4.0-rc3`). Do not check out the v7.4-rc3 tag: patch 5
does not apply there.

Take the 26 patches from `patches/` of the repository
https://github.com/TofuJoe/cpte at `v0.2-experimental` and apply them to a
mainline clone:

```
git clone https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git
cd linux
git checkout -b cpte 4843f6873f7c4835e62f2c73ba0fd538e57a2f22
git config user.name "Your Name"             # git am commits, so git needs an identity;
git config user.email you@example.org        # without one it stops with "Committer identity unknown"
git am /path/to/this-repository/patches/*.patch     # the 26 patch files, in order
git log --oneline 4843f6873f7c.. | wc -l # must print 26
git rev-parse 'HEAD^{tree}'              # must print 8bd00374aee540df5c0598c808a16f64fc5f9f45
git diff --stat 4843f6873f7c HEAD | tail -1   # 74 files changed, 31509 insertions(+), 410 deletions(-)
```

The tree id is what a check can rely on: it depends on the files only. The
commit ids that `git am` makes differ from run to run and from the series'
own ids, because a commit id includes the committer and the date.

The 26 patch files are in `patches/` (`0001-...` to `0026-...`); `patches/series` lists them in order and `patches/BASE` names the base commit.

## 3. Configure

Start from the running distribution config (or `make x86_64_defconfig`), then
run this block from the top of the tree:

```
cp /boot/config-"$(uname -r)" .config

scripts/config \
  -e SWAP -e ZSMALLOC -e LRU_GEN -e LRU_GEN_ENABLED \
  -e CRYPTO_ZSTD -e CRYPTO_LZ4 \
  -e CPTE -e CPTE_FILE \
  -d MAXSMP --set-val NR_CPUS 512 --set-val NODES_SHIFT 4

make olddefconfig

grep -E '^CONFIG_(CPTE|CPTE_FILE|ZSMALLOC|CRYPTO_ZSTD|CRYPTO_LZ4|LRU_GEN)=' .config
```

This block ran on this series with Fedora 44's config
(`config-7.3.11-200.fc44.x86_64`) and with a laptop config made from it, which
was then built; the same settings were built for earlier private versions.
The last command must print these six lines, in any order:

```
CONFIG_ZSMALLOC=y
CONFIG_LRU_GEN=y
CONFIG_CRYPTO_LZ4=y
CONFIG_CRYPTO_ZSTD=y
CONFIG_CPTE=y
CONFIG_CPTE_FILE=y
```

(`grep` prints the six lines, in any order.) If `CONFIG_CPTE=y` is missing,
`make olddefconfig` dropped it without a message because a dependency failed.
Check the list below.

**Why each line is needed.**

- `CONFIG_CPTE` (bool, default n) depends on `64BIT`, `SWAP`, `ZSMALLOC=y`,
  `CRYPTO_ZSTD=y` or `CRYPTO_LZ4=y`, and `LRU_GEN`. It is not available with
  `KMSAN`, `ARM64_MTE` or `PREEMPT_RT`, or on sparc64.
- With `NUMA_BALANCING` set (most distribution configs), `CONFIG_CPTE` also
  needs `SPARSEMEM_VMEMMAP`, no `KASAN_SW_TAGS`, and `NR_CPUS <= 4096` or
  `NODES_SHIFT <= 9`. cpte takes one page flag, and the build fails when
  `page->flags` has no bit left for it. `CONFIG_MAXSMP` (set by Fedora: 8192
  CPUs, `NODES_SHIFT` 10) hides `CONFIG_CPTE`. The block above sets 512 CPUs
  and 16 nodes, which fit. Machines with more CPUs or nodes than that are out
  of scope for this release.
- The RAM tier compresses through the kernel's acomp interface:
  `CONFIG_CRYPTO_ZSTD=y` or `CONFIG_CRYPTO_LZ4=y` (one of them, built in) is a
  dependency of `CONFIG_CPTE`: the store path is set up at `late_initcall`
  time, and `cpte.compressor=` defaults to zstd and falls back to lz4. As
  modules they are not used, and with neither built in `CONFIG_CPTE` is not
  offered. Fedora 44 ships `CRYPTO_ZSTD=m`; the block above makes it `y`.
- `CONFIG_ZSMALLOC` must be `y`: with `ZSMALLOC=m`, `CONFIG_CPTE` is not
  offered.
- `CONFIG_CPTE_FILE` (the disk tier) depends on `CPTE`. It selects
  `CRYPTO_AES` and `CRYPTO_XTS` for encrypted chunks.
- `CONFIG_CPTE_KUNIT_TEST` builds the KUnit suites `cpte_ctab` and
  `cpte_spill`. It needs `CONFIG_KUNIT=y` (Fedora has `KUNIT=m`). It is for
  test kernels; the benchmark's kernel did not have it.

**Module signing and certificates.** Debian's config names key files that a
source tree does not have. On Debian, add **(unverified)**:

```
scripts/config --set-str SYSTEM_TRUSTED_KEYS "" --set-str SYSTEM_REVOCATION_KEYS ""
make olddefconfig
```

Fedora's config has `SYSTEM_TRUSTED_KEYS=""` and generates its own module
signing key, which needs `openssl` (installed above).

**Optional, smaller build (unverified):** `scripts/config -d DEBUG_INFO_BTF -d
DEBUG_INFO_DWARF5 -e DEBUG_INFO_NONE` and `make olddefconfig` drop the debug
info. Tools that need BTF (bpftrace, some systemd features) then do not work
with this kernel.

## 4. Build and install

```
make -j"$(nproc)"
sudo make INSTALL_MOD_STRIP=1 modules_install
sudo make install
```

`INSTALL_MOD_STRIP=1` strips the debug info from the installed modules; they
stay signed. Without it, the trimmed laptop config above installed 1.1 GB of modules;
with it, 94 MB.

`make install` calls the distribution's `installkernel`. On Fedora, that runs
`kernel-install`, which builds the initramfs and adds a boot entry. On Debian,
it runs the `/etc/kernel/postinst.d` hooks (initramfs-tools, update-grub)
**(unverified on both)**.

Packages are an alternative **(unverified)**: `make -j"$(nproc)" binrpm-pkg`
(Fedora) or `make -j"$(nproc)" bindeb-pkg` (Debian), then install the package
the build prints.

**Secure Boot (unverified).** A kernel you build yourself is not signed by
your distribution, so firmware with Secure Boot on will not start it through
the distribution's shim. Either sign it with your own enrolled key, or turn
Secure Boot off.

The distribution kernel, while it stays installed, is the way back.

## 5. Boot parameters

cpte is off unless the kernel command line says otherwise.

- `cpte=on` enables it. The default is `cpte=off`, and any other value is
  ignored with a warning. After a `cpte=off` boot, cpte cannot be turned on
  until the next boot.
- `cpte.compressor=zstd|lz4` picks the RAM tier's algorithm. The default is
  `zstd`. A name cpte does not know, or an algorithm the kernel does not
  provide, falls back to `lz4` with a kernel message. It is read at boot only.
- `zswap.enabled=0` matches every tested set-up. cpte stores a page before
  the swap devices are tried. A page cpte does not take goes on to the swap
  devices, and zswap may take it. cpte with zswap on was not tested.

Add them to the cpte kernel's boot entry only **(unverified)**:

```
# Fedora (BLS entries, grubby)
sudo grubby --update-kernel=/boot/vmlinuz-<release> --args="cpte=on zswap.enabled=0"
sudo grubby --info=/boot/vmlinuz-<release>     # check the args line
```

Here `<release>` is what `make -s kernelrelease` prints in the build tree.

On Debian, `GRUB_CMDLINE_LINUX` in `/etc/default/grub` is shared by all
kernels, so parameters there reach every kernel: `zswap.enabled=0` would also reach
your stock kernel and turn zswap off for it. Either press `e` at the GRUB menu
and add them for one boot, or give the cpte kernel a boot entry of its own with
these parameters (a `menuentry` in `/etc/grub.d/40_custom`, then
`sudo update-grub`) **(unverified)**.

`cpte=` and `cpte.compressor=` are kernel parameters that only the cpte kernel
reads (patch 21 registers them with `__setup`). A stock kernel does not know
them. It does not stop: `cpte=on` is passed on to the init process as an
environment variable, and the kernel logs "Unknown kernel command line
parameters ... will be passed to user space". `cpte.compressor=lz4` has a dot
in its name, so the kernel takes it for a parameter of a module that is not
loaded and ignores it without a message. On the cpte kernel, a value of
`cpte=` other than `on` or `off` is ignored with a warning.

**zram and swap devices.** Pages cpte refuses go to a swap device when one is
on. The tested set-ups ran cpte with no other swap, or ran the other tiers
without cpte, never both. To match them, turn zram swap off for the cpte
kernel. On Fedora **(unverified)**:

```
sudo swapoff /dev/zram0
sudo touch /etc/systemd/zram-generator.conf   # an empty file: no zram swap at boot
```

This also turns zram swap off for the distribution kernel. Delete the file to
get it back.

## 6. Check that it is running

After a boot with `cpte=on`:

```
sudo dmesg | grep -E 'cpte: (ctab enabled|store path ready)'
#   cpte: ctab enabled (L1 32768 slots)
#   cpte: store path ready, compressor zstd

cat /sys/kernel/mm/cpte/enabled        # 1 while reclaim stores pages
cat /sys/kernel/mm/cpte/drain_left     # pages stored now, in either tier
grep ^Cpte /proc/meminfo               # Cpte, Cpted, CpteSpill, CpteSpillFile, CpteMeta (kB)
cat /sys/kernel/mm/lru_gen/enabled     # bit 0x0001 must be set
```

The two log lines were seen in the test guests. The `L1` slot count is a
constant (2^15 with 4 KiB pages).

With `CONFIG_CPTE_FILE`, the disk tier has its own directory:

```
cat /sys/kernel/mm/cpte/spill/want            # the kernel's request to the provisioner
cat /sys/kernel/mm/cpte/spill/chunks          # one line per attached chunk
cat /sys/kernel/mm/cpte/spill/attached_bytes
cat /sys/kernel/mm/cpte/spill/ceiling_bytes
cat /sys/kernel/mm/cpte/spill/max_bytes       # 0: no limit of your own
```

Each file is described in `Documentation/ABI/testing/sysfs-kernel-mm-cpte`.
Debugfs has more, as root, and its format is not stable:

```
sudo head -1 /sys/kernel/debug/cpte/spill      # write_err <n>: spill write errors, should stay 0
sudo cat /sys/kernel/debug/cpte/stats
sudo cat /sys/kernel/debug/cpte/disk_state     # node 0 only
```

Without a provisioner, the disk tier stays empty and `want` asks for a grow
that never comes. The RAM tier works without it. Under memory pressure,
`drain_left` and `Cpte` rise.

## 7. Limit the disk tier

Nothing limits the disk tier's size except free space on the provisioner's
filesystem and its floor (BUILD.md), which leaves only max(5 % of the
filesystem, 2 GiB) free. The provisioner has no default directory: you name
one in `CPTE_DIR=` of `/etc/cpte-provisioner.conf` (BUILD.md, sections 3 and
4; the unit fails to start without that file). The directory must exist, be absolute with no
trailing `/`, and its last component must be a directory (not a symlink)
owned by root and not writable by group or others; earlier components are
not checked, and the provisioner trusts whoever sets `CPTE_DIR` (BUILD.md,
section 3). Another path changes only the conf file. The unit must also wait
for that filesystem's mount: the drop-in `RequiresMountsFor=` in BUILD.md,
section 4, step 2, is required, or a missing mount leaves an empty directory
on the root filesystem that the provisioner accepts. The RAM cost grows with it: about
12 MiB of RAM per GiB of disk tier at typical 1.4 KiB objects, and up to about
64 MiB per GiB for small 256-byte objects. Set a limit of your own, in bytes:

```
echo 34359738368 | sudo tee /sys/kernel/mm/cpte/spill/max_bytes   # 32 GiB
cat /sys/kernel/mm/cpte/spill/ceiling_bytes
```

The ABI document allows suffixes (`32G`), but this series' tests wrote plain
byte counts only. `0` removes the limit. The value is lost at reboot. To set it
at every boot, use a tmpfiles.d line **(unverified)**:

```
echo 'w /sys/kernel/mm/cpte/spill/max_bytes - - - - 34359738368' | \
  sudo tee /etc/tmpfiles.d/cpte.conf
```

## 8. Turn it off at run time

This drain is untested on this series (the cover letter lists it as not
tested). What follows is what the code is meant to do.

```
echo 0 | sudo tee /sys/kernel/mm/cpte/enabled
```

This stops new stores and reads every stored page back into memory. The write
returns when none is left. It fails at once with `ENOMEM` when the stored
pages exceed both available memory and free swap space. If the drain fails,
stores resume and the pages not yet read back stay stored. An entry that
cannot be read is replaced by a poisoned one: the next access to that page
gets `SIGBUS`, and the kernel logs a warning.

The drain charges each page back to its memory cgroup. A cgroup at its
`memory.max` may then OOM-kill, as swapoff can (seen on earlier private
builds; not tested on this series).

`echo 1` turns stores back on.

## 9. Remove it

1. Stop the provisioner and the boot check, if you installed them (BUILD.md):
   `sudo systemctl disable --now cpte-provisioner.service cpte-enable.service`.
   Disable both: `cpte-enable.service` is wanted by `sysinit.target`, so left
   enabled it runs on every boot, and on a boot of a stock kernel it reports a
   failure. The kernel keeps the chunks it has attached until the next boot.
2. Optional: drain as in section 8 (untested on this series), so that no page
   is held only by cpte while you shut down.
3. Remove the boot parameters, or boot the distribution kernel from the menu.
   On Fedora **(unverified)**:
   `sudo grubby --update-kernel=/boot/vmlinuz-<release> --remove-args="cpte=on zswap.enabled=0"`
   and `sudo grubby --set-default /boot/vmlinuz-<distribution release>`.
4. Reboot into the distribution kernel.
5. Delete the spill files and the provisioner (BUILD.md, "Remove").
6. Remove the kernel **(unverified)**. On Fedora:
   `sudo kernel-install remove <release>`, then
   `sudo rm -rf /lib/modules/<release>`. On Debian: delete
   `/boot/{vmlinuz,initrd.img,System.map,config}-<release>` and
   `/lib/modules/<release>`, then `sudo update-grub`. With a package from
   section 4, remove the package instead.

The spill files hold nothing that survives a reboot: they are scratch space
for one boot.
