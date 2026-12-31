/* SPDX-License-Identifier: GPL-2.0 WITH Linux-syscall-note */
/*
 * cpte spill tier: file chunks.  The control device is
 * /dev/cpte-ctl; every ioctl needs CAP_SYS_ADMIN.
 */
#ifndef _UAPI_LINUX_CPTE_H
#define _UAPI_LINUX_CPTE_H

#include <linux/ioctl.h>
#include <linux/types.h>

#define CPTE_IOC_MAGIC		0xC7

/* A chunk's file is attached as a swap file that is not in swap_info[]. */
struct cpte_attach {
	__s32 fd;		/* open regular file, O_RDWR, size a multiple of 64 KiB */
	/* CPTE_ATTACH_ENCRYPT (bit 0): encrypt the chunk (AES-256-XTS, one random key per boot) */
	__u32 flags;
	__u32 id;		/* out: the file chunk id, 0..65535 */
	__u32 pad;		/* must be 0 */
	__u64 nr_segments;	/* out: usable 64 KiB segments (page 0 is a header page) */
};

struct cpte_detach {
	__u32 id;
	__u32 flags;		/* 0 */
};

#define CPTE_ATTACH_ENCRYPT	(1U << 0)

#define CPTE_ATTACH_CHUNK	_IOWR(CPTE_IOC_MAGIC, 1, struct cpte_attach)
#define CPTE_DETACH_CHUNK	_IOW(CPTE_IOC_MAGIC, 2, struct cpte_detach)
#define CPTE_WANT_GROW		_IOW(CPTE_IOC_MAGIC, 3, __u64)	/* bytes */
/*
 * The provisioner: the fs is under its floor.  The kernel gives an empty chunk back
 * at once, if there is one.
 */
#define CPTE_FS_LOW		_IO(CPTE_IOC_MAGIC, 4)
/*
 * The provisioner's room: the filesystem's free space minus the floor, in
 * bytes, 0 if below the floor.  Sent at start, after every attach or detach, and before a refusal.
 * It is the ceiling's filesystem term: the ceiling is min(max_bytes, attached + room, 16 TiB).
 */
#define CPTE_FS_ROOM		_IOW(CPTE_IOC_MAGIC, 5, __u64)	/* bytes */
/*
 * The provisioner registers the ctl fd it keeps open for its whole run.  A memcg charge
 * waits for a pending grow only while that fd is open; its release says the provisioner is gone.
 */
#define CPTE_PROV_HOLD		_IO(CPTE_IOC_MAGIC, 6)

#endif /* _UAPI_LINUX_CPTE_H */
