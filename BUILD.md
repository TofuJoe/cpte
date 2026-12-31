# Building and installing the provisioner

cpte's disk tier stores pages in files: chunks of up to 256 MiB that a
privileged userspace program, the provisioner, creates and attaches. The
kernel decides when it needs a chunk and when one can go. The provisioner
only does what the kernel asks, within a free-space floor of its own. Without
a provisioner, cpte runs with the RAM tier only.

Install the kernel first (INSTALL.md). Steps marked **(unverified)** were
written from the source and have not been run in this form. The provisioner's
tests are not published, and this release does not report a run of them.

## 1. Sources

`tools/cpte-provisioner/` of this repository:

- `cpte-provisioner.c`: the program, one file, C11, GPL-2.0-only.
- `cpte-provisioner.service`: its systemd unit.
- `cpte-provisioner.conf.example`: the conf file the unit reads (section 4); the rules for
  the directory are in its comments.
- `Makefile`: builds the program (section 2).
- `include/linux/cpte.h`: a copy of the kernel's UAPI header for `/dev/cpte-ctl`
  (`include/uapi/linux/cpte.h` of the patched kernel tree).

The provisioner's unit tests are not published.

The unit requires a second unit, `cpte-enable.service`, and its script
`cpte-enable`. They are in `tools/cpte-install/` of this repository (see
section 4), with `cpte-spill.conf`, a tmpfiles.d file for the spill limit.

## 2. Build

Needs gcc, the C library headers and the kernel's UAPI headers for `btrfs.h`,
`btrfs_tree.h` and `fiemap.h` (the Debian line is **unverified**):

```
# Fedora
sudo dnf install gcc glibc-devel kernel-headers
# Debian
sudo apt install gcc libc6-dev linux-libc-dev
```

`cpte.h` must be the patched kernel's own header. This repository carries a
copy, `include/linux/cpte.h`, identical to `include/uapi/linux/cpte.h` of the
tree that INSTALL.md section 2 makes. To use another, copy the header from the
patched kernel tree:

```
cd tools/cpte-provisioner
cp /path/to/patched/linux/include/uapi/linux/cpte.h include/linux/cpte.h
make    # gcc -std=c11 -Wall -Wextra -Werror -O2 -pthread -Iinclude/linux -o cpte-provisioner cpte-provisioner.c
```

The build line is the one the project's own builds use. It has no other
dependency.

## 3. What it does with your disk

Start it with one directory: `cpte-provisioner --dir D`. Everything it writes
is in `D` and in `/run/cpte-provisioner/`.

- **The directory.** There is no default: you must name one, and the service
  refuses to start without it. `--dir` is required and must be an absolute
  path with no trailing `/` (a trailing `/` would make the kernel follow a
  symlink in the last component, so it is refused, not stripped). What is
  checked is exactly this: the last path component is opened without
  following a symlink, and must be a directory owned by root and not
  writable by group or others (mode & 022 = 0; for example
  `install -d -o root -g root -m 0700 /path/to/chunks`, or check an existing
  one with `stat -c '%U %a' /path/to/chunks`). The components before it are
  not checked, and a symlink in them is followed (so is a path that ends in
  `/.`). Whoever sets `CPTE_DIR` is root and is trusted to name a path that
  nobody else can change. The provisioner does not create
  it. It holds a lock on the directory in every mode, `--once` included, so a
  second provisioner on the same directory is refused. Otherwise it refuses
  to start: exit 1 for a missing directory, a last component that is a
  symlink, a directory that is not root's or is group/world-writable, or one
  that another provisioner holds; exit 2 for an unset,
  empty or relative `CPTE_DIR`, or one that ends in `/`. A chunk file it finds
  in the directory that is a symlink, or is not a regular file owned by root,
  is left alone: it is not opened for writing, truncated or deleted. The
  service reads the directory from `CPTE_DIR` in `/etc/cpte-provisioner.conf`
  (`cpte-provisioner.conf.example` shows the file); if that file is missing
  the unit fails to start. Another path changes only that conf file; the unit
  stays as shipped. On the root filesystem, the floor (below) would leave
  only max(5 %, 2 GiB) free for everything else; a filesystem of its own
  keeps the chunk files apart. The chunk files need a local filesystem such
  as ext4 or btrfs. The
  provisioner cannot tell whether that filesystem is mounted: if the mount is
  missing, the empty directory on the root filesystem passes every check
  above, and the chunk files fill the root filesystem down to the floor.
  Step 2 of section 4 (the `RequiresMountsFor=` drop-in) is required for that
  reason.
  The kernel refuses swap files, fscrypt-encrypted files and filesystems that
  do their own swap IO (NFS, CIFS). On btrfs, make `D` a subvolume of its
  own: btrfs refuses to snapshot a subvolume that holds an active swap file,
  and every attached chunk is one (seen on the developer's laptop with an
  earlier version; it is btrfs behaviour, not cpte's).
- **Chunk files.** Each chunk is `D/chunk-N`, mode 0600. It is created with
  `O_EXCL`, marked NOCOW where the filesystem has that attribute, fallocated
  to full size, checked, fsynced and attached. A chunk is 256 MiB by default
  (`--chunk-mb N`, N MiB, at most 256; 0 keeps the default). On btrfs it is at most the largest data block group. A
  chunk with more than 64 extents is refused and deleted. On btrfs, so is one
  whose extents span more than one block group.
- **The floor.** The floor leaves max(5 % of the
  filesystem's size, 2 GiB) free, and the chunk files may take the rest. After a
  grow, the filesystem must keep at least
  max(5 % of its size, 2 GiB) free, measured as the space available to
  unprivileged users (`f_bavail`). On btrfs, the unused part of a block group
  that an attached chunk pins counts as used. A grow that would cross the
  floor is undone (the file is deleted) and not retried. The provisioner
  reports the room above the floor to the kernel, which uses it to bound its
  ceiling. When the filesystem falls below the floor (other programs fill
  it), it tells the kernel, which then asks for an empty chunk back at once.
  A chunk that still holds pages is never given back early.
- **Shrink.** When the kernel asks for a chunk back (600 s with no segment in
  use, or the floor case above), the provisioner detaches it, then deletes
  the file.
- **Leftovers.** At start, leftover `chunk-*` files in `D` from an earlier boot
  are truncated and kept for reuse. A file still attached to the running
  kernel cannot be truncated and is left alone.
- **Encryption.** `--encrypt=auto` (the default) attaches chunks encrypted
  (AES-256-XTS, a random key made by the kernel at the first encrypting attach
  of the boot, never exported) unless the device under `D` is dm-crypt at any
  layer. `--encrypt=on` and `--encrypt=off` force it.
- **Hibernation guard.** Before it attaches or truncates anything, it reads
  the resume device. If that holds a hibernation image, it exits 1 and leaves
  the chunks alone.
- **Memory.** It locks its memory (`mlockall`), so it can still run when
  memory is short.
- **Stopping.** SIGTERM is not handled: the process exits, and the kernel
  keeps the attached chunks until the next boot. A restarted provisioner takes
  them over.
- **Status.** `/run/cpte-provisioner/status` holds its state and the reason
  of the last refusal.
- **Limit: 1024 chunks.** It tracks chunk ids below 1024 only, which is
  256 GiB at 256 MiB per chunk. The kernel allows 65536. A chunk with a higher
  id is attached but cannot be given back: the provisioner logs
  `shrink <id>: not a chunk of ours`. At the default chunk size, a
  `spill/max_bytes` of 256 GiB or less keeps the disk tier within 1024
  chunks (INSTALL.md, section 7).

`--once` attaches one chunk and exits. `--floor-mb N` sets the floor to N MiB
instead of max(5 %, 2 GiB); N is decimal digits only (at most 2^44 - 1), and
anything else, or 0, exits 2. Options that exist only for the project's tests
are compiled into a separate test build, which is not shipped (its tests are
not published); the program you build here does not know them.

## 4. Install (unverified)

Pages that cpte holds in the spill files (the chunk files in the provisioner's
directory) have no other copy; what a failed, full or damaged spill disk, or a
crash, loses is in docs/RISKS.md.

**To boot without cpte**, leave `cpte=on` off the kernel command line.
`Documentation/admin-guide/mm/cpte.rst` says of `cpte=`: "``on`` or ``off``,
default ``off``." So a boot entry without `cpte=on` runs without cpte.

- Once: at the GRUB menu press `e` on the entry, delete `cpte=on` from the
  line that starts with `linux`, and press Ctrl-x to boot. If the menu does
  not show, hold Shift (BIOS boot) or press Esc (UEFI boot) while GRUB
  starts **(unverified)**.
- For good, on Fedora **(unverified)**:
  `sudo grubby --update-kernel=/boot/vmlinuz-<release> --remove-args="cpte=on"`.
  On Debian, delete it from `GRUB_CMDLINE_LINUX` in `/etc/default/grub`
  and run `sudo update-grub`.
- Or pick your distribution's kernel in the GRUB menu (under "Advanced
  options" on most systems). It does not know `cpte=` and ignores it.
- The units below follow: on a boot without `cpte=on`, `cpte-enable`
  prints "cpte is off (cpte=off boot or an earlier refusal); nothing to
  check" and exits 1, and `cpte-provisioner.service`, which requires it,
  does not start. To stop the provisioner at the next boot even with
  `cpte=on`: `sudo systemctl disable cpte-provisioner.service`.
- On a running system, `echo 0 | sudo tee /sys/kernel/mm/cpte/enabled`
  stops new stores and reads every stored page back (INSTALL.md, section 8).
  It needs memory or free swap for all of them. This drain is untested on
  this series.

Choose the directory first (section 3): a directory of its own, here called
`/path/to/chunks`. Replace it below with your path. Do the steps in order;
step 2 is required.

1. Install the files, from the `tools/cpte-provisioner/` directory:

   ```
   sudo mkdir -p /path/to/chunks         # or: sudo btrfs subvolume create /path/to/chunks
   sudo chown root:root /path/to/chunks && sudo chmod 0700 /path/to/chunks
   echo 'CPTE_DIR=/path/to/chunks' | sudo tee /etc/cpte-provisioner.conf   # the path you chose: absolute, no trailing /
   sudo install -m 0755 cpte-provisioner /usr/local/bin/cpte-provisioner
   sudo install -m 0644 cpte-provisioner.service /etc/systemd/system/
   sudo install -m 0755 ../cpte-install/cpte-enable /usr/bin/cpte-enable
   sudo install -m 0644 ../cpte-install/cpte-enable.service /etc/systemd/system/
   sudo install -m 0644 ../cpte-install/cpte-spill.conf /etc/tmpfiles.d/cpte-spill.conf   # optional
   sudo systemctl daemon-reload
   ```

2. **Required: make the unit wait for your directory's mount.** Run
   `sudo systemctl edit cpte-provisioner.service` and put in the drop-in
   ```
   [Unit]
   RequiresMountsFor=/path/to/chunks
   ```
   (your directory). systemd expands `${CPTE_DIR}` in `ExecStart=` only, so
   the shipped unit cannot name the directory itself. Without this step, a
   boot where the filesystem is not mounted leaves an empty directory on the
   root filesystem, which the provisioner accepts, and the chunk files fill
   that filesystem down to the floor.

3. Start the units:

   ```
   sudo systemctl enable --now cpte-enable.service cpte-provisioner.service
   ```

`cpte-provisioner.conf.example` is the same file with the rules in its
comments; its `/path/to/chunks` is a placeholder that you replace, as above.

`cpte-spill.conf` changes nothing as shipped: its one line is commented out.
Edit it to set a limit on the disk tier (INSTALL.md, section 7), or skip it
and use the line shown there, not both. `enable --now cpte-enable.service`
reports a failure on a boot without `cpte=on`; that is the check refusing, not
a broken install.

Two notes on the shipped units:

- **`cpte-provisioner.service`** starts `/usr/local/bin/cpte-provisioner`
  with the directory named by `CPTE_DIR` in `/etc/cpte-provisioner.conf`.
  There is no default: with the file missing, or with a `CPTE_DIR` that the
  provisioner refuses (above), the start fails. Its other lines are in the
  file: it requires and starts after `cpte-enable.service`, it is protected
  from the OOM killer and from `systemd-oomd`, and it is restarted on failure,
  but not after 5 starts in 300 s (`StartLimitBurst`, `StartLimitIntervalSec`).
  To use another directory, change `CPTE_DIR`.
- **`cpte-enable.service`** runs `/usr/bin/cpte-enable` early in boot (before
  `swap.target`), and again at each `systemctl start cpte-enable`. The script
  checks that cpte is on and that `lru_gen` is enabled (bit 0x0001 of
  `/sys/kernel/mm/lru_gen/enabled`). If a check fails, it turns cpte off
  (the drain of INSTALL.md section 8, which is untested on this series) and
  exits 1 (2 if the drain cannot finish), and the provisioner does not start. On a `cpte=off` boot it exits 1 and changes nothing.

Without `cpte-enable.service`, `cpte-provisioner.service` does not start.
Delete the `Requires=` and `After=` lines that name it only if you run the
provisioner without the check.

## 5. Check

```
systemctl status cpte-provisioner.service
cat /run/cpte-provisioner/status
cat /sys/kernel/mm/cpte/spill/want
cat /sys/kernel/mm/cpte/spill/chunks
ls -l /path/to/chunks
```

The disk tier grows only when the RAM tier holds compressed data and the
attached chunks have too few free segments. On an idle machine,
`spill/chunks` can stay empty for a long time.

## 6. Remove (unverified)

```
sudo systemctl disable --now cpte-provisioner.service cpte-enable.service
# the kernel keeps the attached chunks until the next boot: reboot first
sudo rm -f /path/to/chunks/chunk-*
sudo rm -f /usr/local/bin/cpte-provisioner /usr/bin/cpte-enable \
     /etc/systemd/system/cpte-provisioner.service \
     /etc/systemd/system/cpte-enable.service \
     /etc/tmpfiles.d/cpte-spill.conf
sudo rm -f /etc/cpte-provisioner.conf
sudo rm -rf /etc/systemd/system/cpte-provisioner.service.d    # the RequiresMountsFor= drop-in of section 4, step 2
sudo systemctl daemon-reload
sudo rmdir /path/to/chunks            # or: sudo btrfs subvolume delete /path/to/chunks
```

The chunk files hold nothing a later boot can use. They are scratch space,
and with encryption their key is gone at reboot.
