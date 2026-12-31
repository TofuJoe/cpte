// SPDX-License-Identifier: GPL-2.0-only
/*
 * cpte-provisioner: creates the spill tier's file chunks and attaches them.
 * It has no policy of its own: it does what the kernel's
 * /sys/kernel/mm/cpte/spill/want says.  "grow N" means attach chunks until the
 * kernel's pending bytes are used up; "idle" means nothing to do.
 *
 * Usage: cpte-provisioner --dir D [--chunk-mb N] [--encrypt=auto|on|off]
 *                         [--once] [--floor-mb N]
 *   --dir D       Required: the spill directory, an absolute path with no trailing '/'.  It must be
 *                 a directory (not a symlink) owned by root and writable by no one else (mode & 022 == 0); one
 *                 provisioner at a time holds it (flock), --once included.
 *   --floor-mb N  Sets the free-space floor to N MiB in place of max(5% of the fs, 2 GiB).
 *                 N is decimal digits only, at most 2^44 - 1 (N << 20 bytes must not
 *                 wrap); anything else exits 2.  0 (no floor) is refused.
 *
 * The test build (-DCPTE_PROV_TEST, not shipped) also takes --floor-mb 0 and the options
 * below.  The production build (make) does not know them.
 *   --attach-delay-s N  Every grow waits N s before it makes its chunk, so the provisioner is slower than
 *                 a fast fill.  0 (the default): none.
 *   --no-spare    Accepted and ignored: no spare chunk exists any more, so every grow is already what
 *                 --no-spare used to make it.
 *   --mut-reopen, --mut-no-premake-again, --mut-room-on-change, --mut-no-floor-resend
 *                 Counter-cases: the grow path opens the control
 *                 device again for each attach and room send; the next pre-made chunk file is not made again
 *                 after its use; the floor watch sends the room only when it changed (which also drops the
 *                 floor resend); the floor watch does not resend a room under one segment.
 *   --log-sync    Log lines are written by the calling thread.
 *   --test-power-dir D, --test-resume-dev P
 *                 The directory that holds resume and resume_offset (default /sys/power), and the
 *                 block device the header is read from (default /dev/block/M:m).
 *   --test-cmdline F
 *                 The command line the guard reads when /sys/power/resume is 0:0 (default /proc/cmdline).
 *   --test-dev-root D
 *                 A prefix for every /dev path the resume= lookup makes (/dev/NAME, /dev/block/M:m, the
 *                 by-uuid and similar links), so a fake device can be named.
 *   --test-owner-uid N
 *                 The uid the spill directory and its chunk files must have, in place of root's 0.
 *
 * Before anything is attached or truncated, the hibernation guard
 * checks the resume device: if its header at resume_offset is a hibernation image,
 * the provisioner exits 1 and leaves the chunks alone.  See hibernate_guard().
 *
 * A chunk is created empty with O_EXCL, marked NOCOW while empty (ignored where
 * the filesystem has no such attribute), fallocated to full size, checked, fsynced,
 * and attached.  The checks:
 *  - at most MAX_EXTENTS (64) extents (FIEMAP), else unlink and report.  btrfs
 *    caps a data extent at 128 MiB, so a 256 MiB chunk is never one extent, and
 *    on fragmented free space it is several; the kernel maps any number of
 *    extents, so the count only bounds how often a segment's IO is split.  What
 *    bounds the pinning is the block-group check below;
 *  - on btrfs, one data block group: the extents must fall in one block group
 *    (BLOCK_GROUP_ITEMs of the extent tree), else unlink, retry once after a
 *    second, then report;
 *  - the free-space floor: after the grow, the fs keeps at least
 *    max(5% of the fs, 2 GiB) free.  On btrfs the block groups that attached
 *    chunks pin count as used: their unused bytes are not free.  Below the floor:
 *    unlink, report, do not retry.
 * Each refusal or success is written to /run/cpte-provisioner/status (state and
 * reason) so a reader of the want can see why nothing is growing.
 *
 * No spare chunk is held.  Each chunk is attached as soon as it is made:
 *  - the control device is opened once, at start, and that fd (it also holds CPTE_PROV_HOLD) carries every
 *    ATTACH, FS_ROOM, FS_LOW and DETACH.  Nothing on the grow path opens /dev/cpte-ctl;
 *  - the next chunk's file is pre-made empty (O_CREAT, NOCOW, no data blocks, so it changes no room
 *    arithmetic) by a thread of its own, and its fd is held.  A grow is then fallocate, fsync and ATTACH on
 *    that fd, and no O_CREAT: the spill dir's i_rwsem is not taken at the brink.  The replacement is made
 *    after the attach, off the grow thread;
 *  - the chunk's FIEMAP is read once, after the ATTACH, and kept while the chunk is attached (the kernel
 *    pins an attached chunk's extents).  The extent-count and one-block-group checks run on it; a chunk that
 *    fails them is detached again (it is empty) and unlinked.  The floor arithmetic sums the cached extents
 *    against the block-group table, which only the floor watch refreshes, plus one re-read after an attach
 *    whose extents lie outside the table (the fallocate added a block group; that re-read follows the ATTACH,
 *    never sits between a want and its attach);
 *  - there is no FIEMAP shared-extent pre-check: swap_activate refuses a shared extent with EINVAL, and
 *    the EINVAL handling below covers it;
 *  - the floor watch never runs between the want read and the grow, and it sends the room again while a want
 *    is raised, even when the room did not change (the kernel ages its last report).
 *
 * --chunk-mb defaults to min(256 MiB, the largest data block group) on btrfs,
 * 256 MiB elsewhere, so that a chunk can fit in one block group.
 * --encrypt: on attaches the chunk with the ENCRYPT flag; auto (the default)
 * does so unless the device under D is dm-crypt (CRYPT- uuid, at any layer).
 * At start, leftover chunk files in D are truncated and kept for reuse; a file
 * still attached to the kernel cannot be truncated and is left alone, and so is a
 * chunk-* name that is not a regular file owned by root (open_chunk).
 * SIGTERM is not handled: the process exits and the kernel keeps the chunks,
 * which is the designed behaviour.
 */
#define _GNU_SOURCE
#include <endian.h>
#include <errno.h>
#include <fcntl.h>
#include <getopt.h>
#include <linux/btrfs.h>
#include <linux/btrfs_tree.h>
#include <linux/fiemap.h>
#include <linux/fs.h>
#include <linux/magic.h>
#include <dirent.h>
#include <limits.h>
#include <poll.h>
#include <pthread.h>
#include <stdarg.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/ioctl.h>
#include <time.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/statfs.h>
#include <sys/sysmacros.h>
#include <unistd.h>
#include "cpte.h"

/*
 * Builds.  The production build defines nothing.  CPTE_PROV_TEST is the test build: the test-only options,
 * --floor-mb 0, and the counter-case code selected by a mutant define (CPTE_MUT_*, CPTE_PROV_MUT_*,
 * CPTE_PROV_TEST_MUT_*, CPTE_TEST_XALLOC_KIB), each of which is compiled only with CPTE_PROV_TEST.
 * CPTE_PROV_UNIT (with CPTE_PROV_TEST) adds the in-process fakes of the programs that include this file:
 * a scripted attach, injected ENOMEM, a failing post-attach check.  A production build given a mutant
 * define stops here rather than build a binary that silently is not the mutant.
 */
#ifndef CPTE_PROV_TEST
#if defined(CPTE_PROV_UNIT) || defined(CPTE_MUT_NO_ALT_SIG) || defined(CPTE_MUT_NO_CMDLINE) || \
	defined(CPTE_MUT_NO_CMDLINE_OFF) || defined(CPTE_MUT_NO_HIB_GUARD) || \
	defined(CPTE_PROV_MUT_ROOM_STATFS) || defined(CPTE_TEST_XALLOC_KIB) || \
	defined(CPTE_PROV_TEST_MUT_DIE) || defined(CPTE_PROV_TEST_MUT_ROOM_NO_TAIL) || \
	defined(CPTE_PROV_TEST_MUT_ROOM_NO_UNALLOC) || defined(CPTE_PROV_TEST_MUT_OLD_ORDER) || \
	defined(CPTE_PROV_TEST_MUT_NO_WAIT) || defined(CPTE_PROV_TEST_MUT_EINVAL_DROP) || \
	defined(CPTE_PROV_TEST_MUT_EINVAL_FOREVER) || defined(CPTE_PROV_TEST_MUT_NO_DETACH) || \
	defined(CPTE_MUT_DIR_FOLLOW) || defined(CPTE_MUT_FLOOR_WRAP) || defined(CPTE_MUT_DIR_SLASH)
#error "this define needs the test build (-DCPTE_PROV_TEST)"
#endif
#endif

/*
 * An older copy of the uapi header may predate
 * CPTE_PROV_HOLD.  The value is the uapi's (include/uapi/linux/cpte.h); when the header has
 * it, the guard leaves this alone.
 */
#ifndef CPTE_PROV_HOLD
#define CPTE_PROV_HOLD		_IO(CPTE_IOC_MAGIC, 6)
#endif

#ifndef CTL_DEV		/* a program that includes this file can point it elsewhere */
#define CTL_DEV		"/dev/cpte-ctl"
#endif

static void report_room(void);	/* Defined with the grow, used by the attach */
#define WANT_PATH	"/sys/kernel/mm/cpte/spill/want"
#define CHUNKS_PATH	"/sys/kernel/mm/cpte/spill/chunks"
#define STATUS_DIR	"/run/cpte-provisioner"
#define STATUS_PATH	STATUS_DIR "/status"
#define MAX_FREE	256
#define MAX_TRIES	4096
/*
 * An attach refused with EINVAL is kept (the file is retried) up to this many times in a row for
 * the same file.  btrfs refuses swapfile activation with EINVAL while a snapshot of the subvolume is being
 * created (fs/btrfs/inode.c, "cannot activate swapfile because snapshot creation is in progress"): transient.
 * A file the kernel can never accept (holes, COW, compression) also gets EINVAL, so the bound ends the retry.
 */
#define SPARE_EINVAL_MAX	5
#define MAX_EXTENTS	64
/* One more than MAX_EXTENTS: FIEMAP fills at most FM_MAX, so a full map means too many. */
#define FM_MAX		(MAX_EXTENTS + 1)
#define CHUNK_MAX_MB	256ULL
#define CPTE_MAX_ID	1024	/* CPTE_FILE_MAX_CHUNKS in the kernel */
#define SEG_BYTES	(64ULL << 10)
#define FLOOR_MIN	(2ULL << 30)

static char dir[4096];
/*
 * The spill directory, opened once at start (open_dir) and checked there.  Every file
 * operation in it after that goes through this fd (openat, unlinkat, fstatat, fdopendir, fstatfs), so a path
 * renamed or replaced after the check cannot send them elsewhere.  The fd also carries the flock.
 */
static int dir_fd = -1;
/* The uid the spill directory and every chunk file in it must have: root's. */
#ifdef CPTE_PROV_TEST
static uid_t owner_uid;			/* --test-owner-uid (test build) */
#else
static const uid_t owner_uid;
#endif
static unsigned long long chunk_bytes;
/* The size of the chunk being made: min(chunk_bytes, what the want still asks). */
static unsigned long long cur_bytes;
static const char *encrypt_arg = "auto";
static int chunk_enc;			/* the ENCRYPT flag for every attach */
static char *free_names[MAX_FREE];
/*
 * The step's time as "[t=SSS.mmm]" on CLOCK_BOOTTIME, so a log line can be laid against the
 * guest's printk stamps (printk uses local_clock(), nanoseconds since boot; the two agree with no suspend).
 * One static buffer: the provisioner is single-threaded.
 */
static const char *tstamp(void)
{
	static char buf[24];
	struct timespec ts;

	clock_gettime(CLOCK_BOOTTIME, &ts);
	snprintf(buf, sizeof(buf), "[t=%lld.%03ld]", (long long)ts.tv_sec, ts.tv_nsec / 1000000);
	return buf;
}

/* The path of each attached chunk, by id, for a shrink. */
static char *chunk_path[CPTE_MAX_ID];
/*
 * Ids this daemon has detached (1), and whose lagging want it has already logged (2).  A want
 * read right after a detach can still name the id; that is not an error and is not waited on.
 */
static unsigned char chunk_gone[CPTE_MAX_ID];
/* The next floor watch (CLOCK_MONOTONIC). */
static struct timespec floor_next;
static int nfree;
static int on_btrfs;
static int floor_set;			/* --floor-mb given */
static unsigned long long floor_mb;
/* Where the resume device and its header come from; the test build can override both. */
#define POWER_DIR	"/sys/power"
#define SYSDEV_BLOCK	"/sys/dev/block"
static const char *power_dir = POWER_DIR;	/* --test-power-dir (test build) */
static const char *resume_bdev;			/* --test-resume-dev (test build) */
static const char *dev_root = "";		/* --test-dev-root (test build): a prefix for /dev */
static const char *cmdline_path = "/proc/cmdline";	/* --test-cmdline (test build) */
static char last_reason[256];		/* the refusal printed last: no repeats */
/*
 * The status file's state and reason, kept so the floor watch can rewrite the file with its
 * count (a test counts watches by it, not by a clock), and that count.
 */
static char st_state[32] = "started", st_reason[256] = "-";
static unsigned long watches;
/* The grows tried (grow_once calls), in the status file: a test counts refused grows by it. */
static unsigned long grow_attempts;
/* The wait before each grow (--attach-delay-s, test build). */
static unsigned int attach_delay_s;
/*
 * 1 from before a grow's test delay until its attach or refusal, else 0.  The status file's
 * grow_pending line carries it, so the burst test can tell a grow in flight from an idle want.
 */
static int grow_pending;
/*
 * The control device is opened once, at start (CPTE_PROV_HOLD is taken on it), and that fd carries
 * every ioctl after: ATTACH, DETACH, FS_ROOM, FS_LOW.  ctl_opens counts the opens of CTL_DEV (status file: 1
 * once started, and it must stay 1).  --mut-reopen (test build) opens it again per attach and per room
 * send.
 */
static int ctl_fd = -1;
static unsigned long ctl_opens;
#ifdef CPTE_PROV_TEST
static int mut_reopen, mut_no_premake_again, mut_room_on_change;	/* the --mut-* options (test build) */
static int mut_no_floor_resend;		/* --mut-no-floor-resend (test build) */
static int no_spare;			/* --no-spare (test build), accepted and ignored (no spare exists) */
#else
/*
 * The production build has no --mut-* option, so nothing could set these.  Constants, not
 * variables: the counter-case branches that test them stay as written and compile to nothing.
 */
#define mut_reopen		0
#define mut_no_premake_again	0
#define mut_room_on_change	0
#define mut_no_floor_resend	0
#endif
/*
 * The next chunk's file, created empty and NOCOW (no data blocks) by premake_thread, its fd
 * in pre_fd (-1: none yet).  pre_path is written by the thread before it stores pre_fd and read by the grow
 * thread after it takes the fd; pre_hold keeps the thread from making the next file from the grow thread's
 * take until its attach has ended, so the O_CREAT of the replacement never runs at the brink.  The grow
 * thread and the thread share no lock: a lock held by a thread that waits for memory would stop the grow.
 * grow_creates counts the O_CREATs the grow thread made itself (a grow that found no pre-made file).
 *
 * The slot is EMPTY (pre_fd < 0, pre_making 0), MAKING (pre_making 1: the thread is in its create) or
 * READY (pre_fd >= 0).  The grow thread never creates while the slot is MAKING: it waits for it, up to
 * PREMAKE_WAIT_MS (take_chunk).  The two threads close the window between "pre_hold is 0" and the create the
 * way Dekker does: the thread stores pre_making and then reads pre_hold, the grow thread stores pre_hold and
 * then reads pre_making (all seq_cst), so at least one of them sees the other and the two creates never run
 * at the same time, except after the grow thread's bound ran out.
 */
static _Atomic int pre_fd = -1;
static char pre_path[4352];
static _Atomic int pre_hold, pre_making;
static _Atomic unsigned long premade_made, premade_used;
static unsigned long grow_creates, attaches, room_watch_sends;
/* The kernel's want read "grow N" on the last pass: the floor watch then sends the room again. */
static bool want_raised;
/*
 * A chunk whose attach was refused with EINVAL is kept (fd, path, filled) and retried by the
 * next grow, up to SPARE_EINVAL_MAX in a row (attach_einval, status file).  Reset on a successful attach and
 * on a drop.  Bounded by SPARE_EINVAL_MAX (einval_keep).
 *
 * retry_bytes is its size (cur_bytes when it was kept).  The kept file is full size, so its blocks are
 * out of f_bavail and the floor watch reports them (kept_bytes(), in the fs_room line and the status file); at
 * the floor it is the first thing given back, as the old spare was (floor_watch).
 */
static int retry_fd = -1;
static char retry_path[4352];
static unsigned int attach_einval;
static unsigned long long retry_bytes;

/* The bytes the kept chunk holds: 0 with none kept. */
static unsigned long long kept_bytes(void)
{
	return retry_fd >= 0 ? retry_bytes : 0;
}

/* The block groups of the btrfs extent tree (BLOCK_GROUP_ITEMs), loaded per use. */
struct bg {
	unsigned long long start, length, used, flags;
};
static struct bg *bgs;
static int nbg, bgs_cap;

/*
 * The provisioner's log.  Every line is copied into a fixed ring (LOG_SLOTS lines of LOG_LINE_MAX
 * bytes, static, so it is resident before mlockall); a drainer thread writes the ring to fd 1 and 2.  The
 * main thread never waits for the sink: a full pipe, a stalled journald or a page the kernel must find for
 * the write holds up the drainer, not the grow.  A full ring drops the new line and counts it
 * (log_dropped, in the status file).  plog() makes no syscall and no allocation.  The drainer waits on the
 * condition with a timeout (LOG_WAIT_MS), so the main thread never signals it.
 *
 * log_sync (--log-sync, test build): the old behaviour, a direct write on the calling thread.
 * Lines written before log_start() and after log_stop() are direct writes too.  At exit (atexit) the
 * drainer writes what is left and is joined: a sink that never drains blocks the exit, as it blocked the
 * old write; a signal's death loses what the ring still holds.
 *
 * The status file is written by the drainer too.  set_status() formats the status text into
 * one resident slot (status_text, the latest wins) and wakes the drainer; the drainer copies the slot
 * and publishes it (tmp + rename), so the main thread does no status file I/O.  A pending status is
 * written before the drainer ends, so the exit flushes it.  With --log-sync, or before log_start(),
 * set_status() publishes in the caller, as the log lines do.  log_paused is a hook for a program that
 * includes this file: a paused drainer takes no line and publishes no status until it is resumed or the ring is closing.
 */
#define LOG_LINE_MAX	512
#define LOG_SLOTS	128		/* 128 x 512 bytes: the ring holds 64 KiB of text */
#define LOG_WAIT_MS	100		/* the drainer's idle wait: a line waits at most this long */
#define LOG_STACK	(64 * 1024)	/* small: mlockall locks the thread's stack as it is mapped */
#define STATUS_TEXT_MAX	8192		/* the status file's text: dir (4096) and reason (256) at most */

struct log_slot {
	int fd;
	unsigned int len;
	char text[LOG_LINE_MAX];
};
static struct log_slot log_ring[LOG_SLOTS];
static unsigned int log_tail, log_count;	/* under log_mu */
static unsigned long log_dropped;		/* under log_mu: lines the ring refused or a write lost */
static bool log_closing;			/* under log_mu */
static bool log_paused;				/* under log_mu: the pause hook (see above) */
static char status_text[STATUS_TEXT_MAX];	/* under log_mu: the latest status, formatted */
static size_t status_len;			/* under log_mu */
static bool status_dirty;			/* under log_mu: status_text is not yet published */
static char status_out[STATUS_TEXT_MAX];	/* the drainer's copy of status_text, written from */
static pthread_mutex_t log_mu = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t log_cv = PTHREAD_COND_INITIALIZER;
static bool log_started, log_sync;		/* the main thread only */
static pthread_t log_thread;
/* The status file.  STATUS_PATH by default; a program that includes this file can point it elsewhere. */
static const char *status_path = STATUS_PATH;

static void plog(int fd, const char *fmt, ...) __attribute__((format(printf, 2, 3)));

static int write_all(int fd, const char *p, size_t n)
{
	while (n) {
		ssize_t w = write(fd, p, n);

		if (w < 0) {
			if (errno == EINTR)
				continue;
			return -1;
		}
		p += w;
		n -= (size_t)w;
	}
	return 0;
}

static void log_count_lost(void)
{
	pthread_mutex_lock(&log_mu);
	log_dropped++;
	pthread_mutex_unlock(&log_mu);
}

/*
 * Publish the status file (tmp + rename).  Called from the drainer, or from the caller when
 * there is no drainer (--log-sync, before log_start, after log_stop).  Errors are logged, not retried.
 */
static void status_publish(const char *text, size_t n)
{
	char tmp[4352];
	FILE *f;

	snprintf(tmp, sizeof(tmp), "%s.tmp", status_path);
	mkdir("/run", 0755);
	mkdir(STATUS_DIR, 0755);
	f = fopen(tmp, "w");
	if (!f) {
		plog(2, "cpte-provisioner: cannot write %s: %s\n", tmp, strerror(errno));
		return;
	}
	if (fwrite(text, 1, n, f) != n || fclose(f) || rename(tmp, status_path))
		plog(2, "cpte-provisioner: cannot publish %s: %s\n", status_path, strerror(errno));
}

/* The drainer.  The ring is held only for the slot's copy; the write is made without the lock. */
static void *log_drain(void *arg)
{
	(void)arg;
	for (;;) {
		struct log_slot s;

		pthread_mutex_lock(&log_mu);
		/* The pause (the test hook) holds the drainer only while the ring is open: exit flushes. */
		while (!log_closing && (log_paused || (!log_count && !status_dirty))) {
			struct timespec ts;

			clock_gettime(CLOCK_REALTIME, &ts);
			ts.tv_nsec += LOG_WAIT_MS * 1000000L;
			if (ts.tv_nsec >= 1000000000L) {
				ts.tv_sec++;
				ts.tv_nsec -= 1000000000L;
			}
			pthread_cond_timedwait(&log_cv, &log_mu, &ts);
		}
		if (status_dirty) {
			/* The latest status wins: the copy is taken now, a newer one sets dirty again. */
			size_t n = status_len;

			memcpy(status_out, status_text, n);
			status_dirty = false;
			pthread_mutex_unlock(&log_mu);
			status_publish(status_out, n);
			continue;
		}
		if (!log_count) {
			pthread_mutex_unlock(&log_mu);
			return NULL;
		}
		s = log_ring[log_tail];
		log_tail = (log_tail + 1) % LOG_SLOTS;
		log_count--;
		pthread_mutex_unlock(&log_mu);
		if (write_all(s.fd, s.text, s.len))
			log_count_lost();
	}
}

/*
 * atexit: the drainer writes what the ring holds and a pending status (the pause does not hold it
 * now), then ends; the join returns after that, so the exit flushes both synchronously.
 */
static void log_stop(void)
{
	if (!log_started)
		return;
	pthread_mutex_lock(&log_mu);
	log_closing = true;
	pthread_cond_signal(&log_cv);
	pthread_mutex_unlock(&log_mu);
	pthread_join(log_thread, NULL);
	log_started = false;
}

/* Called once, after the options, before mlockall: the thread's stack is mapped (and locked) by then. */
static void log_start(void)
{
	pthread_attr_t attr;
	int rc;

	if (log_sync)
		return;
	if (atexit(log_stop)) {
		plog(2, "cpte-provisioner: atexit refused\n");
		exit(1);
	}
	if (pthread_attr_init(&attr) || pthread_attr_setstacksize(&attr, LOG_STACK)) {
		plog(2, "cpte-provisioner: log thread attr\n");
		exit(1);
	}
	rc = pthread_create(&log_thread, &attr, log_drain, NULL);
	pthread_attr_destroy(&attr);
	if (rc) {
		plog(2, "cpte-provisioner: log thread: %s\n", strerror(rc));
		exit(1);
	}
	log_started = true;
}

/* The log line: formatted here (the stamp, if any, was taken by the caller), then queued or written. */
static void plog(int fd, const char *fmt, ...)
{
	char line[LOG_LINE_MAX];
	va_list ap;
	int n;

	va_start(ap, fmt);
	n = vsnprintf(line, sizeof(line), fmt, ap);
	va_end(ap);
	if (n < 0)
		return;
	if (n >= (int)sizeof(line)) {
		n = sizeof(line) - 1;		/* cut, and the cut line still ends in a newline */
		line[n - 1] = '\n';
	} else if (n == 0 || line[n - 1] != '\n') {
		line[n++] = '\n';
	}
	if (log_sync || !log_started) {
		write_all(fd, line, n);
		return;
	}
	pthread_mutex_lock(&log_mu);
	if (log_count == LOG_SLOTS) {
		log_dropped++;
	} else {
		struct log_slot *s = &log_ring[(log_tail + log_count) % LOG_SLOTS];

		s->fd = fd;
		s->len = (unsigned int)n;
		memcpy(s->text, line, (size_t)n);
		log_count++;
	}
	pthread_mutex_unlock(&log_mu);
}

static unsigned long log_dropped_now(void)
{
	unsigned long n;

	pthread_mutex_lock(&log_mu);
	n = log_dropped;
	pthread_mutex_unlock(&log_mu);
	return n;
}

static void die(const char *what)
{
	plog(2, "cpte-provisioner: %s: %s\n", what, strerror(errno));
	exit(1);
}

/*
 * ENOMEM and EAGAIN from the chunk create, the want read and the want poll are a
 * refused grow, not a death.  The provisioner dying ends the grow wait (the kill goes on, and
 * systemd's start limit can leave the tier with no provisioner), and the kernel can refuse a page
 * allocation of a task at the brink (the grow's agent: cpte_grow_agent).  One log line per
 * episode (from the first transient refusal until the next successful read or grow); then the
 * grow back-off (1, 2, 4, 8, then 10 s) and a retry.  Other errnos keep their die().
 */
static unsigned int grow_fails;		/* Refused grows in a row, for the retry's wait */
static bool transient_logged;

static bool transient_errno(const char *what, int err)
{
#if defined(CPTE_PROV_TEST) && defined(CPTE_PROV_TEST_MUT_DIE)
	(void)what;
	(void)err;
	return false;		/* the counter-case (test build): the die restored */
#else
	if (err != ENOMEM && err != EAGAIN)
		return false;
	if (!transient_logged) {
		transient_logged = true;
		plog(2, "cpte-provisioner: %s: %s: refused, retrying with back-off\n",
			what, strerror(err));
	}
	return true;
#endif
}

/* The grow back-off: 1, 2, 4, 8, then 10 s, one step per refusal in a row. */
static void refused_wait(void)
{
	unsigned int w = grow_fails < 4 ? 1U << grow_fails : 10;

	grow_fails++;
	sleep(w);
}

#ifdef CPTE_PROV_UNIT
/*
 * In-process fake: the first call at a site is refused with ENOMEM; the second call is the
 * retry, and the process ends there with status 0 (alive, and the retry reached the site).  With the
 * die restored (CPTE_PROV_TEST_MUT_DIE) the first refusal dies, and the status is 1.
 */
enum test_site { TEST_CREATE, TEST_READ_WANT, TEST_POLL, TEST_NSITES };
static unsigned int test_calls[TEST_NSITES];

static bool test_refuse(enum test_site s)
{
	if (++test_calls[s] == 2)
		_exit(0);
	if (test_calls[s] == 1) {
		errno = ENOMEM;
		return true;
	}
	return false;
}
#define TEST_REFUSE(s) test_refuse(s)
#else
#define TEST_REFUSE(s) false
#endif

static void usage(void)
{
	/* Before log_start() (an unknown option) plog writes to fd 2 directly; after it, the atexit drain flushes the line. */
	plog(2, "usage: cpte-provisioner --dir D [--chunk-mb N] "
		"[--encrypt=auto|on|off] [--once] [--floor-mb N]"
#ifdef CPTE_PROV_TEST
		" [--attach-delay-s N] [--no-spare] [--test-power-dir D] [--test-resume-dev P] [--test-cmdline F]"
		" [--test-dev-root D] [--test-owner-uid N] [--log-sync]"
#endif
		"\n");
	exit(2);
}

/*
 * Opens the spill directory (dir_fd) and checks it, before anything reads or writes in it.
 * It must be the directory itself (O_NOFOLLOW: not a symlink to one; main refuses a trailing '/', which would
 * make the kernel follow it), owned by owner_uid (root), and
 * writable by nobody else: a user who can write in it could plant a chunk-* name there for the leftover
 * scan (open_chunk refuses those too).  Then the lock: one provisioner per directory, the service and a --once
 * beside it included, so that neither truncates or reuses the other's chunk files.  The lock is held on
 * dir_fd until the process exits.  Returns 0, or -1 with the refusal on stderr.
 */
static int open_dir(void)
{
	struct stat st;

#if defined(CPTE_PROV_TEST) && defined(CPTE_MUT_DIR_FOLLOW)
	/* The counter-case (test build, -DCPTE_MUT_DIR_FOLLOW): no O_NOFOLLOW, a --dir that is a symlink is followed. */
	dir_fd = open(dir, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
#else
	dir_fd = open(dir, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
#endif
	if (dir_fd < 0) {
		plog(2, "cpte-provisioner: --dir %s: %s: refusing to start\n", dir, strerror(errno));
		return -1;
	}
	if (fstat(dir_fd, &st)) {
		plog(2, "cpte-provisioner: --dir %s: fstat: %s: refusing to start\n", dir, strerror(errno));
		return -1;
	}
	if (st.st_uid != owner_uid) {
		plog(2, "cpte-provisioner: --dir %s is owned by uid %u, not %u: refusing to start\n",
			dir, (unsigned int)st.st_uid, (unsigned int)owner_uid);
		return -1;
	}
	if (st.st_mode & 022) {
		plog(2, "cpte-provisioner: --dir %s has mode %04o, writable by group or others: refusing to start\n",
			dir, (unsigned int)(st.st_mode & 07777));
		return -1;
	}
	if (flock(dir_fd, LOCK_EX | LOCK_NB)) {
		if (errno == EWOULDBLOCK)
			plog(2, "cpte-provisioner: another cpte-provisioner holds %s: refusing to start\n", dir);
		else
			plog(2, "cpte-provisioner: --dir %s: flock: %s: refusing to start\n", dir, strerror(errno));
		return -1;
	}
	return 0;
}

#ifdef CPTE_PROV_TEST
/* For a program that includes this file and sets dir itself: open_dir's open, without its checks or lock. */
static __attribute__((unused)) void test_open_dir(void)
{
	if (dir_fd >= 0)
		close(dir_fd);
	dir_fd = open(dir, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
	if (dir_fd < 0)
		die("open dir");
	owner_uid = geteuid();
}
#endif

/*
 * Opens the existing chunk file @name of the spill directory.  O_NOFOLLOW: a chunk-* that is
 * a symlink fails (ELOOP), so the file it names is never opened, let alone truncated.  O_NOCTTY: a terminal
 * named chunk-* does not become the controlling tty.  (A FIFO opened O_RDWR does not block on Linux, so
 * O_NONBLOCK is not needed.)  What it opens must be a regular file owned by owner_uid (root); anything else
 * is closed again with nothing written, truncated or unlinked, and said once.  Returns the fd; -2 for a name
 * refused here (left alone); -1 if the open failed otherwise (errno is the open's).
 */
static int open_chunk(const char *name, int flags)
{
	struct stat st;
	int fd = openat(dir_fd, name, flags | O_NOFOLLOW | O_NOCTTY | O_CLOEXEC);

	if (fd < 0) {
		if (errno != ELOOP)
			return -1;
		plog(2, "cpte-provisioner: %s/%s is a symlink, not a chunk file: left alone\n", dir, name);
		errno = ELOOP;
		return -2;
	}
	if (fstat(fd, &st)) {
		plog(2, "cpte-provisioner: %s/%s: fstat: %s: left alone\n", dir, name, strerror(errno));
	} else if (!S_ISREG(st.st_mode) || st.st_uid != owner_uid) {
		plog(2, "cpte-provisioner: %s/%s is not a regular file owned by uid %u (mode %06o, uid %u): "
			"left alone\n", dir, name, (unsigned int)owner_uid, (unsigned int)st.st_mode,
			(unsigned int)st.st_uid);
	} else {
		return fd;
	}
	close(fd);
	errno = EPERM;
	return -2;
}

/* Unlinks the chunk file at @path ("<dir>/<name>", as every chunk path is) by its name in dir_fd. */
static int chunk_unlink(const char *path)
{
	const char *name = strrchr(path, '/');

	return unlinkat(dir_fd, name ? name + 1 : path, 0);
}

/*
 * The status file: the state and the reason, for the readers of the want, and the floor watches so
 * far.
 */
/*
 * The status text, formatted from the main thread's state (st_state, dir, the counters).  The
 * drainer never reads that state: it copies the text this formats.  The fields are the same as before.
 * Premade is 1 while the next chunk file is held; attaches, premade_made, premade_used, ctl_opens,
 * grow_creates and room_watch_sends count the grow path's own work (one ctl open, the pre-made files).
 * log_dropped counts the lines the ring refused (full) or a write lost; see plog().
 */
static size_t status_format(char *buf, size_t cap, unsigned long dropped)
{
	int n = snprintf(buf, cap, "state %s\nreason %s\ndir %s\nwatches %lu\ngrow_attempts %lu\n"
		"grow_pending %d\nattaches %lu\nattach_einval %u\npremade %d\npremade_made %lu\n"
		"premade_used %lu\nctl_opens %lu\ngrow_creates %lu\nroom_watch_sends %lu\nlog_dropped %lu\n"
		"kept_bytes %llu\n",
		st_state, st_reason, dir, watches, grow_attempts, grow_pending, attaches, attach_einval,
		atomic_load(&pre_fd) >= 0, (unsigned long)atomic_load(&premade_made),
		(unsigned long)atomic_load(&premade_used), ctl_opens, grow_creates, room_watch_sends, dropped,
		kept_bytes());

	return n < 0 ? 0 : (size_t)n < cap ? (size_t)n : cap - 1;
}

/*
 * The status goes to the drainer.  The text is formatted into the resident slot under log_mu
 * (latest wins) and the drainer is woken; no file I/O on this thread.  Without a drainer (--log-sync,
 * before log_start) the file is published here, as the log lines are written here.
 */
static void set_status(const char *state, const char *reason)
{
	if (state != st_state)
		snprintf(st_state, sizeof(st_state), "%s", state);
	if (reason != st_reason)
		snprintf(st_reason, sizeof(st_reason), "%s", reason ? reason : "-");
	if (log_sync || !log_started) {
		size_t n = status_format(status_text, sizeof(status_text), log_dropped_now());

		status_publish(status_text, n);
		return;
	}
	pthread_mutex_lock(&log_mu);
	status_len = status_format(status_text, sizeof(status_text), log_dropped);
	status_dirty = true;
	pthread_cond_signal(&log_cv);
	pthread_mutex_unlock(&log_mu);
}

/* A refusal: printed once per distinct reason, and recorded in the status file. */
static void refuse(const char *state, const char *reason)
{
	if (strcmp(last_reason, reason)) {
		plog(2, "cpte-provisioner: %s: %s\n", state, reason);
		snprintf(last_reason, sizeof(last_reason), "%s", reason);
	}
	set_status(state, reason);
}

/*
 * True if the block device at sysfs directory @dir, or a device it is built on
 * (its slaves, recursively), is a dm device whose uuid starts with CRYPT-.
 */
static int under_crypt(const char *sysdir, int depth)
{
	char path[PATH_MAX], link[PATH_MAX], real[PATH_MAX], uuid[256];
	struct dirent *de;
	DIR *d;
	FILE *f;
	int found = 0;

	if (depth > 8)
		return 0;
	snprintf(path, sizeof(path), "%s/dm/uuid", sysdir);
	f = fopen(path, "r");
	if (f) {
		if (fgets(uuid, sizeof(uuid), f) && !strncmp(uuid, "CRYPT-", 6))
			found = 1;
		fclose(f);
		if (found)
			return 1;
	}
	snprintf(path, sizeof(path), "%s/slaves", sysdir);
	d = opendir(path);
	if (!d)
		return 0;
	while (!found && (de = readdir(d))) {
		if (de->d_name[0] == '.')
			continue;
		snprintf(link, sizeof(link), "%s/slaves/%s", sysdir, de->d_name);
		if (realpath(link, real) && under_crypt(real, depth + 1))
			found = 1;
	}
	closedir(d);
	return found;
}

/*
 * The block device the mount holding @path is made from (its source in
 * /proc/self/mountinfo).  btrfs has no block device of its own: its st_dev is an
 * anonymous device, so the mount source is the only way to the disk.
 */
static int mount_device(const char *path, dev_t *dev)
{
	char real[PATH_MAX], best_src[PATH_MAX] = "", line[PATH_MAX + 512];
	size_t best = 0;
	FILE *f;
	struct stat st;

	if (!realpath(path, real))
		return -1;
	f = fopen("/proc/self/mountinfo", "r");
	if (!f)
		return -1;
	while (fgets(line, sizeof(line), f)) {
		char mp[PATH_MAX], fstype[64], src[PATH_MAX];
		const char *sep = strstr(line, " - ");
		size_t l;

		if (!sep || sscanf(line, "%*s %*s %*s %*s %4095s", mp) != 1 ||
		    sscanf(sep + 3, "%63s %4095s", fstype, src) != 2)
			continue;
		l = strlen(mp);
		if (!strncmp(real, mp, l) && (l == 1 || real[l] == '/' || real[l] == '\0') &&
		    l >= best) {
			best = l;
			snprintf(best_src, sizeof(best_src), "%s", src);
		}
	}
	fclose(f);
	if (!best || stat(best_src, &st) || !S_ISBLK(st.st_mode))
		return -1;
	*dev = st.st_rdev;
	return 0;
}

/*
 * Decide once whether chunks under dir are encrypted, and say why.  Auto
 * looks at the device the directory is on; if sysfs cannot say, it encrypts.
 */
static int decide_encrypt(void)
{
	struct stat st;
	dev_t dev;
	char path[PATH_MAX], real[PATH_MAX];

	if (!strcmp(encrypt_arg, "on")) {
		plog(1, "cpte-provisioner: encryption on (--encrypt=on)\n");
		return 1;
	}
	if (!strcmp(encrypt_arg, "off")) {
		plog(1, "cpte-provisioner: encryption off (--encrypt=off)\n");
		return 0;
	}
	if (fstat(dir_fd, &st))
		die("stat dir");
	/* The mount of the directory open_dir checked; realpath resolves the fd's link to its path. */
	snprintf(path, sizeof(path), "/proc/self/fd/%d", dir_fd);
	if (mount_device(path, &dev))
		dev = st.st_dev;	/* not in mountinfo: the fs's own device number */
	snprintf(path, sizeof(path), "/sys/dev/block/%u:%u", major(dev), minor(dev));
	if (!realpath(path, real)) {
		plog(1, "cpte-provisioner: encryption on (auto): %s not in sysfs, "
		       "cannot check dm-crypt\n", path);
		return 1;
	}
	if (under_crypt(real, 0)) {
		plog(1, "cpte-provisioner: encryption off (auto): dm-crypt under %u:%u\n",
		       major(dev), minor(dev));
		return 0;
	}
	plog(1, "cpte-provisioner: encryption on (auto): no dm-crypt under %u:%u\n",
	       major(dev), minor(dev));
	return 1;
}

static uint64_t rd64(const char *p)
{
	uint64_t v;

	memcpy(&v, p, sizeof(v));
	return le64toh(v);
}

/*
 * Loads every BLOCK_GROUP_ITEM (btrfs only): objectid is the block group's start,
 * offset its length, and the item holds used and flags.  The items are in the
 * block-group tree when that feature is on (tree 11), else in the extent tree
 * (tree 2).  BTRFS_IOC_TREE_SEARCH_V2 needs no btrfs-progs; it needs CAP_SYS_ADMIN.
 */
static int load_bgs_tree(int fd, unsigned long long tree_id)
{
	const size_t bufsz = 16384;
	struct btrfs_ioctl_search_args_v2 *args;
	unsigned long long min_obj = 0, min_off = 0;
	int ret = -1;

	args = malloc(sizeof(*args) + bufsz);
	if (!args)
		return -1;
	nbg = 0;
	for (;;) {
		const char *p;
		struct btrfs_ioctl_search_header last = { 0 };
		uint32_t n;

		memset(args, 0, sizeof(*args) + bufsz);
		args->key.tree_id = tree_id;
		args->key.min_objectid = min_obj;
		args->key.max_objectid = ~0ULL;
		args->key.min_offset = min_off;
		args->key.max_offset = ~0ULL;
		args->key.min_transid = 0;
		args->key.max_transid = ~0ULL;
		args->key.min_type = BTRFS_BLOCK_GROUP_ITEM_KEY;
		args->key.max_type = BTRFS_BLOCK_GROUP_ITEM_KEY;
		args->key.nr_items = 4096;
		args->buf_size = bufsz;
		if (ioctl(fd, BTRFS_IOC_TREE_SEARCH_V2, args))
			goto out_free;
		n = args->key.nr_items;
		if (n == 0)
			break;
		p = (const char *)args->buf;
		for (uint32_t i = 0; i < n; i++) {
			const struct btrfs_ioctl_search_header *h = (const void *)p;
			const char *data = p + sizeof(*h);

			if (h->type == BTRFS_BLOCK_GROUP_ITEM_KEY && h->len >= 24) {
				if (nbg == bgs_cap) {
					int cap = bgs_cap ? bgs_cap * 2 : 64;
					struct bg *nb = realloc(bgs, cap * sizeof(*bgs));

					if (!nb)
						goto out_free;
					bgs = nb;
					bgs_cap = cap;
				}
				bgs[nbg].start = h->objectid;
				bgs[nbg].length = h->offset;
				bgs[nbg].used = rd64(data);
				bgs[nbg].flags = rd64(data + 16);
				nbg++;
			}
			last = *h;
			p = data + h->len;
		}
		if (last.offset != ~0ULL) {
			min_obj = last.objectid;
			min_off = last.offset + 1;
		} else if (last.objectid != ~0ULL) {
			min_obj = last.objectid + 1;
			min_off = 0;
		} else {
			break;
		}
	}
	ret = 0;
out_free:
	free(args);
	return ret;
}

/*
 * The unallocated bytes of the one device (DEV_INFO total_bytes - bytes_used), read with the block-group
 * table and cached with it: the grow path gains no ioctl, sysfs read or FIEMAP.  bg_off is the reason
 * this read leaves the placeable bound off ("" = none): FS_INFO or DEV_INFO failed, or the fs has other than one device.
 *
 * bg_newbg is the size btrfs gives the next data block group: 10% of the device, at most 1 GiB, rounded up to 16 MiB
 * (fs/btrfs/volumes.c, init_alloc_chunk_ctl_policy_regular and decide_stripe_size_regular).  The table cannot tell it
 * on a fresh fs, whose only data block group is 8 MiB: a bound that took S from the table alone would read no slot
 * there and send room 0, and the kernel would never ask for the first grow.
 */
static unsigned long long bg_unalloc, bg_newbg;
static char bg_off[96];

static void load_devinfo(int fd)
{
	struct btrfs_ioctl_fs_info_args fi;
	struct btrfs_ioctl_dev_info_args di;

	bg_unalloc = 0;
	bg_newbg = 0;
	bg_off[0] = '\0';
	memset(&fi, 0, sizeof(fi));
	if (ioctl(fd, BTRFS_IOC_FS_INFO, &fi)) {
		snprintf(bg_off, sizeof(bg_off), "BTRFS_IOC_FS_INFO: %s", strerror(errno));
		return;
	}
	if (fi.num_devices != 1) {
		snprintf(bg_off, sizeof(bg_off), "%llu devices", (unsigned long long)fi.num_devices);
		return;
	}
	memset(&di, 0, sizeof(di));
	di.devid = fi.max_id;
	if (ioctl(fd, BTRFS_IOC_DEV_INFO, &di)) {
		snprintf(bg_off, sizeof(bg_off), "BTRFS_IOC_DEV_INFO: %s", strerror(errno));
		return;
	}
	bg_unalloc = di.total_bytes > di.bytes_used ? di.total_bytes - di.bytes_used : 0;
	bg_newbg = di.total_bytes / 10;
	if (bg_newbg > (1ULL << 30))
		bg_newbg = 1ULL << 30;
	bg_newbg = (bg_newbg + (16ULL << 20) - 1) & ~((16ULL << 20) - 1);
}

static int load_bgs(void)
{
	int fd = dir_fd, ret;	/* The ioctls go to the checked directory */

	if (fd < 0)
		return -1;
	/* With the block-group-tree feature the items are there, else in the extent tree. */
	ret = load_bgs_tree(fd, BTRFS_BLOCK_GROUP_TREE_OBJECTID);
	if (!ret && nbg == 0)
		ret = load_bgs_tree(fd, BTRFS_EXTENT_TREE_OBJECTID);
	/* A failed table read keeps the old unallocated figure with the old table (refresh_bgs). */
	if (!ret)
		load_devinfo(fd);
	return ret;
}

/* FIEMAP of @fd: up to FM_MAX extents.  On btrfs fe_physical is a logical address. */
static int fiemap_get(int fd, struct fiemap_extent *ext, unsigned int *mapped)
{
	struct fiemap *fm = calloc(1, sizeof(*fm) + FM_MAX * sizeof(*ext));
	int ret = -1;

	if (!fm)
		return -1;
	fm->fm_start = 0;
	fm->fm_length = FIEMAP_MAX_OFFSET;
	fm->fm_extent_count = FM_MAX;
	if (!ioctl(fd, FS_IOC_FIEMAP, fm)) {
		*mapped = fm->fm_mapped_extents;
		memcpy(ext, fm->fm_extents, *mapped * sizeof(*ext));
		ret = 0;
	}
	free(fm);
	return ret;
}

/*
 * Marks in @touched (one per block group) each DATA block group that the extents
 * overlap.  Returns how many were newly marked.  *@outside (if given) counts the extents that lie in
 * no known block group at all: the table is older than the chunk.
 */
static int mark_bgs(const struct fiemap_extent *ext, unsigned int n, char *touched, int *outside)
{
	int hits = 0;

	if (outside)
		*outside = 0;
	for (unsigned int i = 0; i < n; i++) {
		unsigned long long lo = ext[i].fe_physical;
		unsigned long long hi = lo + ext[i].fe_length;
		bool inside = false;

		for (int b = 0; b < nbg; b++) {
			if (lo < bgs[b].start + bgs[b].length && hi > bgs[b].start)
				inside = true;
			if (!(bgs[b].flags & BTRFS_BLOCK_GROUP_DATA))
				continue;
			if (lo < bgs[b].start + bgs[b].length && hi > bgs[b].start && !touched[b]) {
				touched[b] = 1;
				hits++;
			}
		}
		if (outside && !inside)
			(*outside)++;
	}
	return hits;
}

/* Attached chunk inodes, from the sysfs chunk list (column 3 is the inode). */
static int attached_inode(unsigned long long ino)
{
	FILE *f = fopen(CHUNKS_PATH, "r");
	char line[256];
	int found = 0;

	if (!f)
		return 0;
	while (!found && fgets(line, sizeof(line), f)) {
		unsigned int id;
		unsigned long long li;

		if (sscanf(line, "%u %*s %llu", &id, &li) == 2 && li == ino)
			found = 1;
	}
	fclose(f);
	return found;
}

/*
 * The extents of each attached chunk, read once (after its ATTACH, or at start for a chunk an earlier
 * run attached) and kept while it is attached: the kernel pins an attached chunk's extents (S_SWAPFILE), so
 * they cannot move.  pinned_unused() reads only this cache and the block-group table.
 */
struct cext {
	unsigned int n;
	struct fiemap_extent e[];
};
static struct cext *chunk_ext[CPTE_MAX_ID];

static void cext_free(unsigned int id)
{
	if (id < CPTE_MAX_ID) {
		free(chunk_ext[id]);
		chunk_ext[id] = NULL;
	}
}

static void cext_set(unsigned int id, const struct fiemap_extent *ext, unsigned int n)
{
	struct cext *c;

	if (id >= CPTE_MAX_ID)
		return;
	c = malloc(sizeof(*c) + n * sizeof(*ext));
	if (!c)
		die("malloc");
	c->n = n;
	memcpy(c->e, ext, n * sizeof(*ext));
	cext_free(id);
	chunk_ext[id] = c;
}

/*
 * Reads the extents of an already attached chunk's file @fd (start only: map_attached, which opened it with
 * open_chunk), and closes it.
 */
static void cext_load_fd(unsigned int id, int fd)
{
	struct fiemap_extent ext[FM_MAX];
	unsigned int mapped;

	if (!fiemap_get(fd, ext, &mapped))
		cext_set(id, ext, mapped);
	close(fd);
}

/*
 * Bytes the attached chunks pin, as used: the unused bytes of every data block group their cached extents
 * touch.  Only btrfs pins block groups; elsewhere this is 0.  No readdir, stat, sysfs read or FIEMAP: the
 * table is the floor watch's (refresh_bgs), the extents the cache's.
 */
static char *touched_bgs(void)
{
	char *touched;

	if (!on_btrfs || nbg == 0)
		return NULL;
	touched = calloc(nbg, 1);
	if (!touched)
		return NULL;
	for (unsigned int id = 0; id < CPTE_MAX_ID; id++)
		if (chunk_ext[id])
			mark_bgs(chunk_ext[id]->e, chunk_ext[id]->n, touched, NULL);
	return touched;
}

static unsigned long long pinned_sum(const char *touched)
{
	unsigned long long sum = 0;

	if (!touched)
		return 0;
	for (int b = 0; b < nbg; b++)
		if (touched[b] && bgs[b].length > bgs[b].used)
			sum += bgs[b].length - bgs[b].used;
	return sum;
}

static unsigned long long pinned_unused(void)
{
	char *touched = touched_bgs();
	unsigned long long sum = pinned_sum(touched);

	free(touched);
	return sum;
}

#if !(defined(CPTE_PROV_TEST) && defined(CPTE_PROV_MUT_ROOM_STATFS))
/*
 * The room in whole chunks the fs can place.  statfs counts every free byte, but on btrfs a chunk must lie
 * in one data block group (the span check after the attach), so a block group's tail under one chunk, and an
 * unallocated stretch's tail, hold no chunk.  A promise of room the span check refuses leaves the kernel waiting on
 * grows that cannot happen (the 3 GiB image: 9 chunks promised, 7 placed).
 *
 * The placeable slots, in order, each with the bytes it takes off the budget B = max(0, avail - pinned - floor):
 *  (a) each DATA block group no attached chunk touches (its unused bytes are not in the pinned figure):
 *      floor(free / C) slots of C, the last one C plus the tail of the group;
 *  (b) the unallocated bytes U, which btrfs hands out in block groups of the largest data size S (on a fresh fs,
 *      where no block group holds a chunk, the size of the next one, bg_newbg):
 *      floor(U / S) groups of floor(S / C) slots (the last C plus S mod C), then the rest of U the same way.
 * k is the most slots whose costs sum to at most B.  The tail is charged to the last slot because statfs counts it
 * and no chunk will use it.  Free space inside a group may be fragmented, so the slots are an upper bound: the span
 * check stays.  A touched group gives no slot: its unused bytes are in the pinned figure already.
 */
struct slot_acc {
	unsigned long long budget, cum, k, total;
	bool full;
};

/* @n slots of @cost each: all counted in total, and in k while their costs still fit the budget (cum <= budget). */
static void slot_add(struct slot_acc *a, unsigned long long cost, unsigned long long n)
{
	unsigned long long fit;

	a->total += n;
	if (a->full || !n)
		return;
	fit = (a->budget - a->cum) / cost;
	if (fit >= n) {
		a->k += n;
		a->cum += n * cost;
		return;
	}
	a->k += fit;
	a->cum += fit * cost;
	a->full = true;
}

/* @q slots of C in a stretch of @bytes (q = bytes / C), the last carrying the stretch's tail. */
static void slot_stretch(struct slot_acc *a, unsigned long long bytes, unsigned long long c)
{
	unsigned long long q = bytes / c;
#if defined(CPTE_PROV_TEST) && defined(CPTE_PROV_TEST_MUT_ROOM_NO_TAIL)
	unsigned long long tail = 0;	/* the counter-case (test build): every slot costs C, as if no tail existed */
#else
	unsigned long long tail = bytes - q * c;
#endif

	if (!q)
		return;
	slot_add(a, c, q - 1);
	slot_add(a, c + tail, 1);
}

/* The pure count: @tab (@n block groups), @touched (one flag per group), @unalloc (U), @newbg (the size of the next
 * data block group, 0 if unknown), @c (C), @budget (B).  S is the largest data block group of the table, or @newbg
 * where none holds a chunk (a fresh fs).  *@total (if given) is the slot count with no budget; *@large is S.
 */
static unsigned long long placeable_count(const struct bg *tab, int n, const char *touched,
					  unsigned long long unalloc, unsigned long long newbg,
					  unsigned long long c, unsigned long long budget,
					  unsigned long long *total, unsigned long long *large)
{
	struct slot_acc a = { .budget = budget };
	unsigned long long s = 0, gs, rest;

	for (int b = 0; b < n; b++) {
		if (!(tab[b].flags & BTRFS_BLOCK_GROUP_DATA))
			continue;
		if (tab[b].length > s)
			s = tab[b].length;
		if (touched && touched[b])
			continue;
		slot_stretch(&a, tab[b].length > tab[b].used ? tab[b].length - tab[b].used : 0, c);
	}
	if (s < c && newbg >= c)
		s = newbg;
	if (s && s >= c) {
		/* each new group is S bytes, so floor(S / C) slots; the tail of S is charged to the group's last slot */
		for (gs = unalloc / s, rest = unalloc % s; gs && !a.full; gs--)
			slot_stretch(&a, s, c);
		a.total += gs * (s / c);
		slot_stretch(&a, rest, c);
	}
	if (total)
		*total = a.total;
	if (large)
		*large = s;
	return a.k;
}

/* Why the bound is off (the reason, NULL if on): not btrfs, the device read, a data profile, no data group. */
static const char *placeable_off(void)
{
	if (!on_btrfs)
		return "not btrfs";
	if (bg_off[0])
		return bg_off;
	for (int b = 0; b < nbg; b++)
		if ((bgs[b].flags & BTRFS_BLOCK_GROUP_DATA) && (bgs[b].flags & BTRFS_BLOCK_GROUP_PROFILE_MASK))
			return "a data block group has a profile";
	for (int b = 0; b < nbg; b++)
		if (bgs[b].flags & BTRFS_BLOCK_GROUP_DATA)
			return NULL;
	return "no data block group";
}

/* Prints the bound's state when S, U, the slot count or the reason changed since the last print, never a repeat. */
static void placeable_log(unsigned long long s, unsigned long long u, unsigned long long slots, const char *off)
{
	static unsigned long long ls, lu, lslots;
	static char loff[128];
	static bool logged;
	char now[128];

	snprintf(now, sizeof(now), "%s", off ? off : "");
	if (logged && s == ls && u == lu && slots == lslots && !strcmp(now, loff))
		return;
	logged = true;
	ls = s;
	lu = u;
	lslots = slots;
	snprintf(loff, sizeof(loff), "%s", now);
	if (off)
		plog(1, "cpte-provisioner: btrfs placeable: bg %llu unalloc %llu slots %llu bound off (%s)\n", s, u, slots, off);
	else
		plog(1, "cpte-provisioner: btrfs placeable: bg %llu unalloc %llu slots %llu bound on\n", s, u, slots);
}
#endif /* !CPTE_PROV_MUT_ROOM_STATFS */

/*
 * The block-group table, re-read: by the floor watch only, and once after an attach whose extents lie
 * outside it.  A failed read keeps the old table (load_bgs clears it as it starts).
 */
static void refresh_bgs(void)
{
	static bool logged;
	struct bg *save = NULL;
	int n = nbg;

	if (!on_btrfs)
		return;
	if (n) {
		save = malloc(n * sizeof(*bgs));
		if (!save)
			return;
		memcpy(save, bgs, n * sizeof(*bgs));
	}
	if (load_bgs()) {
		if (!logged) {
			logged = true;
			plog(2, "cpte-provisioner: block-group table read: %s (the old table is kept)\n", strerror(errno));
		}
		if (save) {
			memcpy(bgs, save, n * sizeof(*bgs));
			nbg = n;
		}
	}
	free(save);
}

/*
 * The floor flap: a chunk that opens a fresh btrfs data block group pins that group's whole free space (floor_ok counts the
 * unused bytes of a chunk's block groups as gone), so the post-attach check can fail where the pre-check and the room, which
 * charge the chunk alone, passed.  The undo gave the chunk back, statfs showed the space again, the room said one chunk again
 * and the kernel asked again: an attach and a detach every 10 s, at idle too.
 *
 * The undo teaches the room instead.  flap_level is the free space (floor_ok's eff: avail less the pinned bytes) at which the
 * same attach would have held: the eff seen before the attempt plus the post-check's shortfall.  room_now reports 0 while eff
 * is below it.  No block-group layout is modelled: the level is what the one failed attempt measured.  The next attach that
 * holds drops it, and so does the age FLAP_LEVEL_TTL_S, so that a layout that changed meanwhile (another program freeing
 * space inside old block groups) gets one new attempt per period, never one every 10 s.  A restart forgets it: one attempt.
 */
#define FLAP_LEVEL_TTL_S 1800
static unsigned long long flap_level;		/* eff at which an attach holds; 0: none learned */
static long long flap_level_at;			/* CLOCK_MONOTONIC second it was learned */
static unsigned long long floor_seen_eff;	/* eff and floor of the last floor_ok(): the grow's pre- and post-check */
static unsigned long long floor_seen_floor;

static long long mono_s(void)
{
	struct timespec ts;

	clock_gettime(CLOCK_MONOTONIC, &ts);
	return ts.tv_sec;
}

/* The post-check failed on the floor and the chunk was given back: @eff_before is the eff before the attempt (the
 * chunk's own blocks included), @eff_after and @floor are the post-check's. */
static void flap_learn(unsigned long long eff_before, unsigned long long eff_after, unsigned long long floor)
{
	unsigned long long need = floor > eff_after ? floor - eff_after : 0;

	flap_level = eff_before + need;
	flap_level_at = mono_s();
	plog(2, "cpte-provisioner: the attach left %llu MiB below the floor of %llu MiB: no room until %llu MiB are free "
	     "(less pinned), or %d min\n", need >> 20, floor >> 20, flap_level >> 20, FLAP_LEVEL_TTL_S / 60);
}

/*
 * True while an attach is known to fail the floor (flap_learn): @eff is below the learned level.  The level ages out after
 * FLAP_LEVEL_TTL_S (dropped here, with its log line).  room_now asks it for the room; grow_once_body asks it after the
 * pre-check, because the kernel ignores a room report older than T_room (cpte_size_room_fresh in mm/cpte_size.c): a grow
 * asked from an aged-out report, or from a want raised before the 0 arrived, would pass the pre-check, repeat the attach
 * and the undo, and restart the 30 min clock.
 */
static bool flap_blocks(unsigned long long eff)
{
	if (flap_level && mono_s() - flap_level_at >= FLAP_LEVEL_TTL_S) {
		plog(1, "cpte-provisioner: the learned level of %llu MiB is %d min old: dropped, one new attempt\n",
		     flap_level >> 20, FLAP_LEVEL_TTL_S / 60);
		flap_level = 0;
	}
	return flap_level && eff < flap_level;
}

/*
 * The floor: the fs must keep at least the floor free after a grow
 * of @need bytes.  Returns 1 if it does; else 0 with the reason in @why.
 */
static int floor_ok(unsigned long long need, char *why, size_t n)
{
	struct statfs s;
	unsigned long long total, avail, pinned, eff, after, floor;

	if (fstatfs(dir_fd, &s))
		die("statfs dir");
	total = (unsigned long long)s.f_blocks * s.f_bsize;
	avail = (unsigned long long)s.f_bavail * s.f_bsize;
	if (floor_set) {
		floor = floor_mb << 20;
	} else {
		floor = total / 20 > FLOOR_MIN ? total / 20 : FLOOR_MIN;
	}
	pinned = pinned_unused();
	eff = avail > pinned ? avail - pinned : 0;
	floor_seen_eff = eff;
	floor_seen_floor = floor;
	after = eff > need ? eff - need : 0;
	if (after >= floor)
		return 1;
	snprintf(why, n, "free after the grow would be %llu MiB, below the floor of %llu MiB "
		 "(fs %llu MiB, %llu MiB unused in pinned block groups)",
		 after >> 20, floor >> 20, total >> 20, pinned >> 20);
	return 0;
}

/* The default chunk: min(256 MiB, the largest data block group) on btrfs. */
static unsigned long long default_chunk_mb(void)
{
	unsigned long long best = 0;

	if (!on_btrfs || load_bgs())
		return CHUNK_MAX_MB;
	for (int b = 0; b < nbg; b++)
		if ((bgs[b].flags & BTRFS_BLOCK_GROUP_DATA) && bgs[b].length > best)
			best = bgs[b].length;
	if (best == 0)
		return CHUNK_MAX_MB;
	best >>= 20;
	if (best == 0)
		return 1;
	return best < CHUNK_MAX_MB ? best : CHUNK_MAX_MB;
}

/* Writes zeros over the whole chunk: the fallback where fallocate is refused. */
static int zero_fill(int fd, const char *path)
{
	static char zeros[1 << 20];
	unsigned long long done = 0;

	while (done < cur_bytes) {
		size_t n = cur_bytes - done < sizeof(zeros) ? cur_bytes - done : sizeof(zeros);

		if (write(fd, zeros, n) != (ssize_t)n) {
			plog(2, "cpte-provisioner: %s: write: %s\n", path, strerror(errno));
			return -1;
		}
		done += n;
	}
	return 0;
}

/*
 * The attach ioctl (attach_chunk).  Under CPTE_PROV_UNIT (in-process fake) it returns the errnos a
 * script sets, one per call (0 is success; calls past the script succeed), and counts the calls and the last
 * result, so the caller can show its errno really came back.  Otherwise it is the ioctl.
 */
#ifdef CPTE_PROV_UNIT
#define TEST_ATTACH_SCRIPT_MAX	8
static int test_attach_errno[TEST_ATTACH_SCRIPT_MAX];
static unsigned int test_attach_nscript;
static unsigned int test_attach_calls;
static int test_attach_last;		/* the errno the last call returned, 0 for success */

static int test_attach_ioctl(int ctl, struct cpte_attach *a)
{
	unsigned int i = test_attach_calls++;

	(void)ctl;
	(void)a;
	test_attach_last = i < test_attach_nscript ? test_attach_errno[i] : 0;
	if (test_attach_last) {
		errno = test_attach_last;
		return -1;
	}
	return 0;
}
#define ATTACH_IOCTL(ctl, a)	test_attach_ioctl((ctl), (a))
#else
#define ATTACH_IOCTL(ctl, a)	ioctl((ctl), CPTE_ATTACH_CHUNK, (a))
#endif

/*
 * The fault hook of the post-attach check.  With test_fail_check set, check_attached()
 * fails as a FIEMAP error would, so the undo path (undo_attached) runs on a chunk the scripted attach accepted.
 */
#ifdef CPTE_PROV_UNIT
static bool test_fail_check;
#define TEST_CHECK_FAULT()	test_fail_check
#else
#define TEST_CHECK_FAULT()	false
#endif

#define PREP_ERR	-1
#define PREP_BLOCK_GROUPS -2	/* the chunk spans more than one block group: retry */

/* The one open of the control device: at start, and with --mut-reopen (test build). */
static int ctl_open(void)
{
	ctl_opens++;
	return open(CTL_DEV, O_RDWR | O_CLOEXEC);
}

/*
 * The grow's file work on a chunk made by create_chunk_file: full size and fsynced.  The FIEMAP checks
 * (extent count, one block group) come after the ATTACH, in check_attached.  fsync stays: the design
 * leaves dropping it unknown.
 */
static int fill_chunk(int fd, const char *path)
{
	if (fallocate(fd, 0, 0, (off_t)cur_bytes)) {
		/* Filesystems without extents (ext4 on a block-mapped layout) refuse it. */
		if (errno != EOPNOTSUPP) {
			plog(2, "cpte-provisioner: %s: fallocate: %s\n", path, strerror(errno));
			return PREP_ERR;
		}
		if (zero_fill(fd, path))
			return PREP_ERR;
	}
	if (fsync(fd)) {
		plog(2, "cpte-provisioner: %s: fsync: %s\n", path, strerror(errno));
		return PREP_ERR;
	}
	return 0;
}

/* The ATTACH, on the held ctl fd.  Returns the ioctl's result; the kernel fills @a (the chunk's id and segments). */
static int attach_chunk(int fd, struct cpte_attach *a)
{
	int c = ctl_fd, rc, err;

	if (mut_reopen) {		/* --mut-reopen (test build): a new open of the device for this attach */
		c = ctl_open();
		if (c < 0)
			return -1;
	}
	memset(a, 0, sizeof(*a));
	a->fd = fd;
	a->flags = chunk_enc ? CPTE_ATTACH_ENCRYPT : 0;
#if defined(CPTE_PROV_TEST) && defined(CPTE_TEST_XALLOC_KIB)
	/*
	 * The counter-case (test build): a known CPTE_TEST_XALLOC_KIB KiB of anonymous pages allocated by
	 * the registered thread per grow, so the GROWSZ measurement is shown to count an allocation it must.
	 */
	{
		size_t len = (size_t)CPTE_TEST_XALLOC_KIB * 1024;
		volatile char *m = mmap(NULL, len, PROT_READ | PROT_WRITE,
					MAP_PRIVATE | MAP_ANONYMOUS | MAP_POPULATE, -1, 0);

		if (m != MAP_FAILED) {
			for (size_t o = 0; o < len; o += 4096)
				m[o] = 1;
			munmap((void *)m, len);
		}
	}
#endif
	rc = ATTACH_IOCTL(c, a);
	err = errno;
	if (mut_reopen)
		close(c);
	errno = err;
	return rc;
}

/* A stream on dir_fd from its start.  It reads a dup, so closedir leaves dir_fd and its lock alone. */
static DIR *dir_stream(void)
{
	int fd = fcntl(dir_fd, F_DUPFD_CLOEXEC, 0);
	DIR *d;

	if (fd < 0)
		return NULL;
	d = fdopendir(fd);
	if (!d) {
		close(fd);
		return NULL;
	}
	rewinddir(d);
	return d;
}

/* Leftover chunk files from an earlier run: truncated, kept for reuse. */
static void scan_leftovers(void)
{
	DIR *d = dir_stream();
	struct dirent *de;

	if (!d)
		die("opendir");
	while ((de = readdir(d))) {
		int fd;

		if (strncmp(de->d_name, "chunk-", 6))
			continue;
		/* A name open_chunk refuses (-2) is left alone; it said so. */
		fd = open_chunk(de->d_name, O_RDWR);
		if (fd < 0)
			continue;
		/* Attached files cannot be truncated (ETXTBSY): leave them. */
		if (ftruncate(fd, 0) == 0 && nfree < MAX_FREE)
			free_names[nfree++] = strdup(de->d_name);
		close(fd);
	}
	closedir(d);
}

/*
 * The attached chunks of this dir, by inode: a chunk attached by an earlier run
 * (the daemon was killed) has no entry in chunk_path, and a shrink needs one.  Its extents are read here too,
 * so the floor arithmetic sees the block groups it pins.
 */
static void map_attached(void)
{
	DIR *d = dir_stream();
	struct dirent *de;
	FILE *f = fopen("/sys/kernel/mm/cpte/spill/chunks", "r");
	char line[256];

	if (!d || !f) {
		if (d)
			closedir(d);
		if (f)
			fclose(f);
		return;
	}
	while (fgets(line, sizeof(line), f)) {
		unsigned int id;
		unsigned long long ino;

		if (sscanf(line, "%u %*s %llu", &id, &ino) != 2 || id >= CPTE_MAX_ID || chunk_path[id])
			continue;
		rewinddir(d);
		while ((de = readdir(d))) {
			char path[4352];
			struct stat st;

			if (strncmp(de->d_name, "chunk-", 6))
				continue;
			snprintf(path, sizeof(path), "%s/%s", dir, de->d_name);
			if (!fstatat(dir_fd, de->d_name, &st, AT_SYMLINK_NOFOLLOW) &&
			    (unsigned long long)st.st_ino == ino) {
				int fd = open_chunk(de->d_name, O_RDONLY);

				if (fd == -2)
					break;		/* Refused, left alone and not used */
				chunk_path[id] = strdup(path);
				if (!chunk_path[id])
					die("strdup");
				if (fd >= 0)
					cext_load_fd(id, fd);
				break;
			}
		}
	}
	fclose(f);
	closedir(d);
}

/*
 * A new chunk file, empty, marked NOCOW (accepted only while the file is empty; ignored where the filesystem
 * has no such attribute).  It holds no data blocks, so it changes no room arithmetic.  @may_die: the grow
 * thread's own create (old behaviour: a transient error returns -1, another dies); the pre-make thread passes
 * false and every error returns -1, to be retried.  Only the pre-make thread (may_die false) reuses a
 * leftover name from free_names (scan_leftovers), so that array has one user once the thread runs.
 */
static int create_chunk_file(char *path, size_t pn, bool may_die)
{
	unsigned int flags = FS_NOCOW_FL;
	int fd = -1;

	if (!may_die && nfree > 0) {
		char *name = free_names[--nfree];

		snprintf(path, pn, "%s/%s", dir, name);
		fd = open_chunk(name, O_RDWR);
		if (fd < 0) {
			int err = errno;

			/*
			 * The name is out of free_names for good, so a file left on disk would be forgotten and
			 * hold its (empty) inode for ever.  It is a chunk-* name under the provisioner's own directory,
			 * truncated by scan_leftovers: unlink it, and say so once.  Not on ETXTBSY: that is a chunk
			 * somebody attached since the scan, and its name is its owner's.  Not for a name open_chunk
			 * refused (not a root-owned regular file): it said so, and such a file is left alone.
			 */
			if (fd == -2) {
				/* Left alone */
			} else if (err == ETXTBSY) {
				plog(2, "cpte-provisioner: leftover %s: open: %s (attached since the scan): left alone\n",
					path, strerror(err));
			} else {
				plog(2, "cpte-provisioner: leftover %s: open: %s: unlinked (provisioner-owned chunk name)\n",
					path, strerror(err));
				unlinkat(dir_fd, name, 0);
			}
			free(name);
			errno = err;
			return -1;
		}
		free(name);
	} else {
		unsigned int n;

		for (n = 0; n < MAX_TRIES; n++) {
			char name[32];

			snprintf(name, sizeof(name), "chunk-%u", n);
			snprintf(path, pn, "%s/%s", dir, name);
			/*
			 * O_CREAT | O_EXCL fails on any name that exists (a symlink included) and makes the file
			 * otherwise: a new regular file of this process's uid, so it needs no fstat check.
			 */
			if (TEST_REFUSE(TEST_CREATE))
				fd = -1;
			else
				fd = openat(dir_fd, name, O_RDWR | O_CREAT | O_EXCL | O_CLOEXEC | O_NOFOLLOW | O_NOCTTY,
					    0600);
			if (fd >= 0)
				break;
			if (errno != EEXIST) {
				if (!may_die || transient_errno("create chunk", errno))
					return -1;	/* a refused grow: the caller backs off and retries */
				die("create chunk");
			}
		}
		if (fd < 0) {
			plog(2, "cpte-provisioner: no free chunk name in %s\n", dir);
			return -1;
		}
	}
	/* NOCOW is only accepted while the file is empty; the rest is best effort. */
	if (ioctl(fd, FS_IOC_SETFLAGS, &flags) && errno != EOPNOTSUPP && errno != ENOTTY)
		plog(2, "cpte-provisioner: %s: FS_IOC_SETFLAGS: %s (continuing)\n", path, strerror(errno));
	return fd;
}

/*
 * The thread that makes the next chunk file.  It polls (no lock, no condition: the grow thread
 * waits on it only while the slot is MAKING, and for a bounded time) and makes a file only while none is
 * held and no grow is between its take and the end of its attach.  A failed create is logged once per run of
 * failures and retried.  The grow thread's take is take_chunk().  Started once, after mlockall: MCL_FUTURE
 * locks its small stack as it is mapped.
 *
 * The thread claims the slot (pre_making) before the create, then looks at pre_hold again; a grow that
 * began in between sees MAKING and waits (take_chunk), so the grow's own O_CREAT and this one do not run at
 * the same time.
 */
#define PREMAKE_POLL_MS	100
#define PREMAKE_STACK	(64 * 1024)
/*
 * The grow thread's wait for a MAKING slot: PREMAKE_WAIT_POLLS sleeps of PREMAKE_WAIT_STEP_US, 250 ms in all.  An
 * empty create takes no data blocks, so it is far below the fallocate and fsync the grow does next; the bound
 * only keeps a create the thread stalled in (memory, a journal commit) from holding the grow for longer than
 * its own create would.  When it runs out the grow makes its own file, as it did before the wait existed.
 */
#define PREMAKE_WAIT_POLLS	250
#define PREMAKE_WAIT_STEP_US	1000
/* In-process fake: the sleeps the grow thread made waiting for a MAKING slot. */
#ifdef CPTE_PROV_UNIT
static _Atomic unsigned int test_premake_waits;
#define TEST_PREMAKE_WAIT()	atomic_fetch_add(&test_premake_waits, 1)
#else
#define TEST_PREMAKE_WAIT()	((void)0)
#endif

static void *premake_thread(void *arg)
{
	bool failing = false;

	(void)arg;
	for (;;) {
		struct timespec ts = { 0, PREMAKE_POLL_MS * 1000000L };

		if (atomic_load(&pre_fd) < 0 && !atomic_load(&pre_hold) &&
		    !(mut_no_premake_again && atomic_load(&premade_made) >= 1)) {
			static char path[4352];
			int fd;

			atomic_store(&pre_making, 1);		/* EMPTY -> MAKING */
			if (atomic_load(&pre_hold)) {		/* a grow began since the test above: it owns the slot */
				atomic_store(&pre_making, 0);
			} else {
				fd = create_chunk_file(path, sizeof(path), false);
				if (fd < 0) {
					if (!failing)
						plog(2, "cpte-provisioner: pre-making the next chunk file: %s "
							"(retrying)\n", strerror(errno));
					failing = true;
				} else {
					failing = false;
					snprintf(pre_path, sizeof(pre_path), "%s", path);
					atomic_fetch_add(&premade_made, 1);
					atomic_store(&pre_fd, fd);	/* MAKING -> READY: the fd first, then the flag */
				}
				atomic_store(&pre_making, 0);
			}
		}
		nanosleep(&ts, NULL);
	}
	return NULL;
}

static void premake_start(void)
{
	pthread_attr_t attr;
	pthread_t t;

	pthread_attr_init(&attr);
	pthread_attr_setstacksize(&attr, PREMAKE_STACK);
	pthread_attr_setdetachstate(&attr, PTHREAD_CREATE_DETACHED);
	if (pthread_create(&t, &attr, premake_thread, NULL))
		die("pthread_create premake");
	pthread_attr_destroy(&attr);
}

/*
 * The grow's chunk file: the one kept after an EINVAL (already full size), else the pre-made one, else (no
 * pre-made file yet, or --once) a create on this thread, counted in grow_creates.  *@filled: the file is
 * already full size.  Sets pre_hold, which grow_attempt clears.
 */
static int take_chunk(char *path, size_t pn, int *filled)
{
	int fd;

	*filled = 0;
	atomic_store(&pre_hold, 1);
	if (retry_fd >= 0) {
		fd = retry_fd;
		retry_fd = -1;
		snprintf(path, pn, "%s", retry_path);
		*filled = 1;
		return fd;
	}
	fd = atomic_exchange(&pre_fd, -1);
#if !(defined(CPTE_PROV_TEST) && defined(CPTE_PROV_TEST_MUT_NO_WAIT))
	/*
	 * pre_hold is stored above and pre_making is read here (the thread stores pre_making and then reads
	 * pre_hold): a thread in its create is seen, and waited for, so this thread does not create at the same
	 * time.  The slot is READY when the thread is done: take it.  Bounded (PREMAKE_WAIT_POLLS): a create stalled
	 * for longer is not waited for, and the grow creates its own file.  (CPTE_PROV_TEST_MUT_NO_WAIT removes the wait.)
	 */
	for (unsigned int i = 0; fd < 0 && atomic_load(&pre_making) && i < PREMAKE_WAIT_POLLS; i++) {
		TEST_PREMAKE_WAIT();
		usleep(PREMAKE_WAIT_STEP_US);
		fd = atomic_exchange(&pre_fd, -1);
	}
	if (fd < 0)
		fd = atomic_exchange(&pre_fd, -1);	/* the thread may have stored the fd in the last step */
#endif
	if (fd >= 0) {
		snprintf(path, pn, "%s", pre_path);
		atomic_fetch_add(&premade_used, 1);
		return fd;
	}
	grow_creates++;
	plog(1, "%s cpte-provisioner: create in %s\n", tstamp(), dir);
	return create_chunk_file(path, pn, true);
}

/*
 * A failed grow's file is closed and unlinked, and the kernel does not hold it.
 */
static void drop_file(int fd, const char *path)
{
	close(fd);
	chunk_unlink(path);
}

/*
 * May an attach refused with EINVAL keep its file?  Yes while *@count (the consecutive EINVALs so
 * far) is below SPARE_EINVAL_MAX; the call counts this one.  The (SPARE_EINVAL_MAX+1)-th drops the file.
 */
static bool einval_keep(unsigned int *count)
{
#if defined(CPTE_PROV_TEST) && defined(CPTE_PROV_TEST_MUT_EINVAL_DROP)
	(void)count;
	return false;		/* the counter-case (test build): EINVAL drops at once, as before */
#elif defined(CPTE_PROV_TEST) && defined(CPTE_PROV_TEST_MUT_EINVAL_FOREVER)
	(*count)++;
	return true;		/* the counter-case (test build): no bound */
#else
	if (*count >= SPARE_EINVAL_MAX)
		return false;
	(*count)++;
	return true;
#endif
}

static void report_room(void);

/*
 * Gives an attached chunk back (its checks failed after the ATTACH): detach, unlink, forget its
 * extents.  The chunk is empty unless the kernel placed data on it in between: then the detach is EBUSY and
 * the chunk stays attached, which is said loudly.  Returns 0 if it was given back, -1 if it stays.
 */
static int undo_attached(unsigned int id, const char *path, const char *why)
{
	struct cpte_detach d;

	memset(&d, 0, sizeof(d));
	d.id = id;
#if defined(CPTE_PROV_TEST) && defined(CPTE_PROV_TEST_MUT_NO_DETACH)
	/* The counter-case (test build): the DETACH is skipped, the file is dropped under the kernel's feet. */
	if (0) {
#else
	if (ioctl(ctl_fd, CPTE_DETACH_CHUNK, &d)) {
#endif
		plog(2, "cpte-provisioner: %s: %s, but the detach is refused (%s): the chunk stays attached\n",
			path, why, strerror(errno));
		return -1;
	}
	chunk_unlink(path);
	cext_free(id);
	free(chunk_path[id]);
	chunk_path[id] = NULL;
	plog(2, "cpte-provisioner: %s: %s: detached and dropped\n", path, why);
	return 0;
}

/*
 * The checks of a chunk that is attached, on its FIEMAP read once now and kept:
 * at most MAX_EXTENTS extents; on btrfs, one data block group.  The one-block-group check uses the cached
 * block-group table.  An extent in no known block group means the fallocate added one after the table was
 * read: the table is then read again, here, after the ATTACH (the old prepare() re-read it between the
 * fallocate and the attach; that read cannot sit between a want and its attach).  Returns 0, PREP_ERR or
 * PREP_BLOCK_GROUPS; on a failure the chunk was given back unless *@stays says otherwise.
 */
static int check_attached(int fd, const char *path, unsigned int id, bool *stays)
{
	struct fiemap_extent ext[FM_MAX];
	unsigned int mapped = 0;
	const char *why = NULL;
	int rc = 0;

	*stays = false;
	if (TEST_CHECK_FAULT()) {
		plog(2, "cpte-provisioner: %s: test fault in the post-attach check\n", path);
		why = "test fault";
		rc = PREP_ERR;
	} else if (fiemap_get(fd, ext, &mapped)) {
		plog(2, "cpte-provisioner: %s: FIEMAP: %s\n", path, strerror(errno));
		why = "FIEMAP failed";
		rc = PREP_ERR;
	} else if (mapped > MAX_EXTENTS) {
		plog(2, "cpte-provisioner: %s: %u extents (max %d)\n", path, mapped, MAX_EXTENTS);
		why = "too many extents";
		rc = PREP_ERR;
	} else {
		cext_set(id, ext, mapped);
		if (on_btrfs) {
			char *touched;
			int blocks, outside;

			touched = calloc(nbg ? nbg : 1, 1);
			if (!touched)
				die("calloc");
			blocks = mark_bgs(ext, mapped, touched, &outside);
			free(touched);
			if (outside) {
				refresh_bgs();
				touched = calloc(nbg ? nbg : 1, 1);
				if (!touched)
					die("calloc");
				blocks = mark_bgs(ext, mapped, touched, &outside);
				free(touched);
			}
			if (blocks > 1) {
				plog(2, "cpte-provisioner: %s: spans %d block groups (max 1)\n", path, blocks);
				why = "spans more than one block group";
				rc = PREP_BLOCK_GROUPS;
			}
		}
	}
	if (rc) {
		/* undo_attached forgets the cache entry; a chunk that stays keeps it only if it was read */
		if (undo_attached(id, path, why))
			*stays = true;
	}
	return rc;
}

/*
 * One chunk, made and attached.  Returns 0 if attached; -1 otherwise, with *bgref set if it was refused
 * for spanning block groups (the caller may retry).  The chunk is the held file (take_chunk): fallocate,
 * fsync and the ATTACH on the held ctl fd, then its FIEMAP (check_attached).
 */
static int grow_attempt(int *bgref)
{
	char path[4352], why[256];
	struct cpte_attach a;
	unsigned long long eff_before;
	int fd, filled, rc, err;

	*bgref = 0;
	fd = take_chunk(path, sizeof(path), &filled);
	if (fd < 0) {
		atomic_store(&pre_hold, 0);
		return -1;
	}
	/* The eff of the pre-check (grow_once_body); a kept chunk's blocks were out of it already. */
	eff_before = floor_seen_eff + (filled ? retry_bytes : 0);
	if (!filled && fill_chunk(fd, path)) {
		drop_file(fd, path);
		goto out;
	}
	if (attach_chunk(fd, &a)) {
		struct stat st;

		err = errno;
		plog(2, "cpte-provisioner: attach %s: %s\n", path, strerror(err));
		/*
		 * A refused attach drops the file like every other failure here.  The kernel can refuse for a
		 * while (a btrfs exclusive op, the ceiling), and each retry makes a new file: kept, they ate the fs
		 * down to the floor.  The file is kept only if the kernel holds it after all (the attach's result
		 * could not be copied out and its undo was refused); map_attached() then finds its id.
		 */
		if (!fstat(fd, &st) && attached_inode(st.st_ino)) {
			plog(2, "cpte-provisioner: %s: attached despite the error: kept\n", path);
			close(fd);
			map_attached();
			goto out;
		}
		/*
		 * A btrfs snapshot makes the kernel refuse a swapfile with EINVAL for a while (and
		 * swap_activate refuses a shared extent the same way; the FIEMAP shared pre-check is gone).
		 * The file is kept, full size, and the next grow attaches it again, up to SPARE_EINVAL_MAX in a
		 * row.  Then it is dropped as any refusal is.
		 */
		if (err == EINVAL && einval_keep(&attach_einval)) {
			plog(2, "cpte-provisioner: attach of %s: %s: chunk kept (%u of %d; a btrfs snapshot can "
				"cause this)\n", path, strerror(err), attach_einval, SPARE_EINVAL_MAX);
			retry_fd = fd;
			snprintf(retry_path, sizeof(retry_path), "%s", path);
			retry_bytes = !fstat(fd, &st) ? (unsigned long long)st.st_size : cur_bytes;
			set_status(st_state, st_reason);
			goto out;
		}
		/* The reason is on the line: a test tells the bound's drop from any other refusal by it. */
		plog(2, "cpte-provisioner: attach refused: %s dropped (%s%s)\n", path, strerror(err),
			err == EINVAL ? ", the bound of kept EINVALs was reached" : "");
		snprintf(why, sizeof(why), "the kernel refused the attach: %s", strerror(err));
		refuse("refused", why);
		attach_einval = 0;
		drop_file(fd, path);
		goto out;
	}
	attach_einval = 0;
	if (a.id < CPTE_MAX_ID) {
		free(chunk_path[a.id]);
		chunk_path[a.id] = strdup(path);
		if (!chunk_path[a.id])
			die("strdup");
	}
	/* The grow is attached: the pre-made file's replacement may be made now (off the brink). */
	atomic_store(&pre_hold, 0);
	{
		bool stays;

		rc = check_attached(fd, path, a.id, &stays);
		close(fd);
		if (rc) {
			report_room();
			if (stays) {
				attaches++;	/* the kernel holds it after all: attached, and said loudly */
				return 0;
			}
			*bgref = rc == PREP_BLOCK_GROUPS;
			return -1;
		}
	}
	/* The post-check of the floor: the new chunk's block groups now count as pinned (its space is gone). */
	if (!floor_ok(0, why, sizeof(why))) {
		if (!undo_attached(a.id, path, "below the floor with the chunk's block groups pinned")) {
			/* Before the room is sent: it must say 0 now, not after the next floor watch. */
			flap_learn(eff_before, floor_seen_eff, floor_seen_floor);
			report_room();
			refuse("refused", why);
			return -1;
		}
	}
	/*
	 * `attaches` counts the chunks that stayed attached.  A chunk given back by undo_attached was attached
	 * for a moment and is not counted: tests gate on this counter (the attaches in a burst).
	 */
	attaches++;
	if (flap_level) {
		plog(1, "cpte-provisioner: an attach held: the learned level of %llu MiB is dropped\n", flap_level >> 20);
		flap_level = 0;		/* an attach held */
	}
	plog(1, "%s cpte-provisioner: attached %s as chunk %u (%llu segments)\n", tstamp(),
	       path, a.id, (unsigned long long)a.nr_segments);
	report_room();
	return 0;
out:
	atomic_store(&pre_hold, 0);
	return -1;
}

/* The last room the kernel accepted (or that ENOTTY ignored), for the floor watch. */
static unsigned long long last_sent_room;
static int room_sent;

/*
 * The room after the floor: the same arithmetic as floor_ok()
 * with a grow of zero, 0 if below the floor, in *@raw.  Returns -1 if the fs cannot be read.
 *
 * The room reported (*@room) is *@raw rounded down to whole chunks, the grain the
 * provisioner grows by.  The kernel's ceiling is attached + room, so a room below one chunk
 * (at the floor, btrfs gives a refused chunk's block group space back: 16 MiB with 32 MiB
 * chunks) made it ask for a grow no chunk could meet, and ask again after each refusal.
 * Rounded down, such a room is 0 and the kernel asks for nothing.  Down, not up: a room of
 * one chunk still reports that chunk, so freed space still reopens the spill.
 */
static int room_now(unsigned long long *room, unsigned long long *raw, unsigned long long *avail,
		    unsigned long long *floor, unsigned long long *pinned)
{
	struct statfs s;
	unsigned long long total, eff;
#if !(defined(CPTE_PROV_TEST) && defined(CPTE_PROV_MUT_ROOM_STATFS))
	char *touched;
	const char *off;
#endif

	if (fstatfs(dir_fd, &s))
		return -1;
	total = (unsigned long long)s.f_blocks * s.f_bsize;
	*avail = (unsigned long long)s.f_bavail * s.f_bsize;
	*floor = floor_set ? (unsigned long long)floor_mb << 20 :
		(total / 20 > FLOOR_MIN ? total / 20 : FLOOR_MIN);
#if defined(CPTE_PROV_TEST) && defined(CPTE_PROV_MUT_ROOM_STATFS)
	*pinned = pinned_unused();
#else
	touched = touched_bgs();
	*pinned = pinned_sum(touched);
#endif
	eff = *avail > *pinned ? *avail - *pinned : 0;
	/* raw = max(0, avail - pinned - floor).  No spare is held, and the pre-made empty file has no blocks. */
	*raw = eff > *floor ? eff - *floor : 0;
	*room = *raw / chunk_bytes * chunk_bytes;
#if !(defined(CPTE_PROV_TEST) && defined(CPTE_PROV_MUT_ROOM_STATFS))
	/*
	 * On btrfs the room is the chunks that fit a data block group, not the free bytes statfs counts
	 * (placeable_count).  The bound is off, with today's room, where it cannot be told (placeable_off).  It reads
	 * the cached table and U only: the grow path gains no ioctl, sysfs read or FIEMAP.
	 */
	off = placeable_off();
	{
		unsigned long long slots = 0, large = 0, u = bg_unalloc, k;

#if defined(CPTE_PROV_TEST) && defined(CPTE_PROV_TEST_MUT_ROOM_NO_UNALLOC)
		u = 0;		/* the counter-case (test build): the unallocated bytes are not counted */
#endif
		k = placeable_count(bgs, nbg, touched, u, bg_newbg, chunk_bytes, *raw, &slots, &large);
		if (!off)
			*room = k * chunk_bytes;
		placeable_log(large, u, off ? 0 : slots, off);
	}
	free(touched);
#endif
	/* An attach is known to fail the floor below the learned level (flap_learn): no room. */
	if (flap_blocks(eff))
		*room = 0;
	return 0;
}

/*
 * The floor resend sends room 0 at every floor watch (10 s) for as long as the floor lasts, and
 * its log line would be 8.6k lines a day.  A send that only repeats the last one is printed once every
 * ROOM_REPEAT_LOG_S, with the number of sends it stands for; every other send (a change, a want raised, the first)
 * prints as before.  The ioctl cadence is not touched.
 */
#define ROOM_REPEAT_LOG_S 600
static long long room_log_last;			/* CLOCK_MONOTONIC second of the last printed room line */
static unsigned long room_repeats;		/* repeated sends since then, not printed */

/* Sends @room and prints it with the @raw room it was rounded from, @by appended (the floor watch tags its lines).
 * @repeat: this send only repeats the last one (the floor resend alone): it is printed once per ROOM_REPEAT_LOG_S. */
static void send_room(unsigned long long room, unsigned long long raw, unsigned long long avail,
		      unsigned long long floor, unsigned long long pinned, const char *by, bool repeat)
{
	int ctl = ctl_fd;
	char tag[96] = "";
	struct timespec ts;

	if (mut_reopen)		/* --mut-reopen (test build): a new open of the device for this send */
		ctl = ctl_open();
	if (ctl < 0)
		return;
	/* The room sent is printed, so a refusal's log shows whether the room came first. */
	if (ioctl(ctl, CPTE_FS_ROOM, &room) && errno != ENOTTY) {
		plog(2, "cpte-provisioner: CPTE_FS_ROOM: %s\n", strerror(errno));
	} else {
		last_sent_room = room;
		room_sent = 1;
	}
	clock_gettime(CLOCK_MONOTONIC, &ts);
	if (repeat && ts.tv_sec - room_log_last < ROOM_REPEAT_LOG_S) {
		room_repeats++;
	} else {
		if (repeat)
			snprintf(tag, sizeof(tag), " (repeated %lu times)", room_repeats + 1);
		plog(1, "cpte-provisioner: fs_room sent %llu bytes (raw %llu, fs free %llu, floor %llu, unused pinned %llu, "
		       "kept %llu)%s%s\n", room, raw, avail, floor, pinned, kept_bytes(), by, tag);
		room_log_last = ts.tv_sec;
		room_repeats = 0;
	}
	if (mut_reopen)
		close(ctl);
}

/*
 * The room, sent to the kernel (CPTE_FS_ROOM): the ceiling's
 * filesystem term.  Sent at start, after every attach or detach, before a refusal, and by the
 * floor watch when it changed.  An older kernel without the ioctl (ENOTTY) keeps the
 * term absent, which is the old behaviour.
 */
static void report_room(void)
{
	unsigned long long room, raw, avail, floor, pinned;

	if (!room_now(&room, &raw, &avail, &floor, &pinned))
		send_room(room, raw, avail, floor, pinned, "", false);
}

/*
 * The grow: the floor is checked before the file is made, and a chunk refused
 * for spanning block groups is retried once after a second; then it is reported.
 */
static int grow_once_body(unsigned long long bytes);

/*
 * grow_pending is published before the test delay, so the status file shows the grow in flight
 * for the whole delay.  The clear is published after the body, which may already have published its
 * attach or refusal with grow_pending still 1 (a window of one call, which the burst test samples as
 * pending: it counts a kill as pending when either of two samples was).
 */
static int grow_once(unsigned long long bytes)
{
	int r;

	grow_attempts++;
	grow_pending = 1;
	set_status(st_state, st_reason);
	r = grow_once_body(bytes);
	grow_pending = 0;
	set_status(st_state, st_reason);
	return r;
}

static int grow_once_body(unsigned long long bytes)
{
	char why[256];

	if (attach_delay_s) {
		plog(2, "cpte-provisioner: test delay %u s before the grow\n", attach_delay_s);
		sleep(attach_delay_s);
	}
	cur_bytes = bytes < chunk_bytes ? bytes : chunk_bytes;
	for (int attempt = 0; attempt < 2; attempt++) {
		int bgref = 0;

		/*
		 * A chunk kept after an EINVAL is already full size: its blocks are out of f_bavail, so the
		 * floor test charges it nothing more.
		 */
		if (!floor_ok(retry_fd >= 0 ? 0 : cur_bytes, why, sizeof(why))) {
			report_room();
			refuse("refused", why);
			return -1;
		}
		/* The eff the pre-check saw; a kept chunk's blocks are out of it already (as eff_before in grow_attempt). */
		if (flap_blocks(floor_seen_eff + (retry_fd >= 0 ? retry_bytes : 0))) {
			snprintf(why, sizeof(why), "free space is below the learned level of %llu MiB, where an attach would "
				 "leave the fs under the floor", flap_level >> 20);
			report_room();
			refuse("refused", why);
			return -1;
		}
		if (!grow_attempt(&bgref)) {
			set_status("ok", "attached");
			return 0;
		}
		if (!bgref)
			return -1;
		if (attempt == 0) {
			plog(2, "cpte-provisioner: the chunk spans block groups: "
				"retrying once\n");
			sleep(1);
		}
	}
	refuse("refused", "the chunk spans more than one block group, on the retry too");
	return -1;
}

/* What the kernel wants: a chunk given back, bytes to grow, or nothing. */
enum want_kind { WANT_IDLE, WANT_GROW, WANT_SHRINK, WANT_RETRY };

/*
 * Reads the want: "idle", "grow N" or "shrink ID" (a shrink beats a grow).  WANT_RETRY: the
 * read was refused for a transient reason; the back-off has been taken, and the caller reads again.
 */
static enum want_kind read_want(int wfd, unsigned long long *val)
{
	char buf[64];
	ssize_t n;

	if (lseek(wfd, 0, SEEK_SET) < 0)
		die("lseek want");
	if (TEST_REFUSE(TEST_READ_WANT))
		n = -1;
	else
		n = read(wfd, buf, sizeof(buf) - 1);
	if (n < 0) {
		if (transient_errno("read want", errno)) {
			refused_wait();
			return WANT_RETRY;
		}
		die("read want");
	}
	transient_logged = false;
	buf[n] = '\0';
	if (!strncmp(buf, "shrink ", 7)) {
		*val = strtoull(buf + 7, NULL, 0);
		return WANT_SHRINK;
	}
	if (!strncmp(buf, "grow ", 5)) {
		*val = strtoull(buf + 5, NULL, 0);
		return WANT_GROW;
	}
	return WANT_IDLE;
}

/*
 * A shrink: detach the chunk the kernel named, then unlink its file.
 * EBUSY means it got data or a staging buffer is bound: it stays, and the want
 * keeps naming it, so the caller waits and asks again.  ENOENT: it is gone.
 */
static int do_shrink(unsigned long long id)
{
	struct cpte_detach d;
	int rc;

	if (id < CPTE_MAX_ID && !chunk_path[id] && chunk_gone[id]) {
		/*
		 * We detached it, and the want still names it (the kernel clears it at the detach;
		 * an older kernel does at its next tick).  Nothing to do and nothing to wait for: not
		 * an error, so no sleep; once per detach, so a re-read before the clear is not a flood.
		 */
		if (chunk_gone[id] == 1) {
			plog(1, "cpte-provisioner: shrink %llu: already detached (the want lags one tick)\n", id);
			chunk_gone[id] = 2;
		}
		return 0;
	}
	if (id >= CPTE_MAX_ID || !chunk_path[id]) {
		plog(2, "cpte-provisioner: shrink %llu: not a chunk of ours\n", id);
		return -1;
	}
	memset(&d, 0, sizeof(d));
	d.id = (__u32)id;
	rc = ioctl(ctl_fd, CPTE_DETACH_CHUNK, &d);
	if (rc) {
		if (errno == EBUSY)
			return -EBUSY;
		if (errno == ENOENT) {
			free(chunk_path[id]);
			chunk_path[id] = NULL;
			cext_free((unsigned int)id);
			chunk_gone[id] = 1;
			return 0;
		}
		plog(2, "cpte-provisioner: detach %llu: %s\n", id, strerror(errno));
		return -1;
	}
	if (chunk_unlink(chunk_path[id]))
		plog(2, "cpte-provisioner: unlink %s: %s\n", chunk_path[id], strerror(errno));
	plog(1, "cpte-provisioner: detached chunk %llu (%s)\n", id, chunk_path[id]);
	free(chunk_path[id]);
	chunk_path[id] = NULL;
	cext_free((unsigned int)id);
	report_room();
	chunk_gone[id] = 1;
	set_status("ok", "shrunk");
	return 0;
}

/*
 * The floor watch (every 10 s): below the floor, tell the kernel, which
 * gives back an empty chunk at once if it has one.  Nothing is printed for that:
 * a refusal to grow already reports the floor.
 *
 * The room is also sent here when it changed.  The other senders (start,
 * attach, detach, refusal) all follow a grow or a shrink, so after a floor refusal
 * has sent 0, space freed on the fs by anyone else would never be reported: the
 * kernel's ceiling stays at what is attached, its want stays idle and the spill
 * stays closed until a restart.
 *
 * With hysteresis: the fs's own churn (logs, btrfs giving back a few MiB)
 * must not cost an ioctl and a log line every 10 s.  The room is in whole
 * chunks (room_now), so any change of it is a change of at least one chunk, and to
 * or from 0 too: the watch sends the room iff it changed.  (An earlier rule, "a change to
 * or from 0, or of at least one chunk" is the same test on whole chunks: dropped.)
 * An unchanged room is never sent.
 * The room is computed once per watch and its numbers serve the floor test too,
 * so the pinned block groups are walked (FIEMAP) once.  The status file counts
 * the watches (a test waits on that count, not on a clock).
 */
/*
 * The idle wait for the want: 0 when the poll returned, 1 when it was refused for a
 * transient reason (the back-off is taken; the caller reads the want again).
 */
static int want_poll(struct pollfd *pfd, int wait_ms)
{
	int rc;

	if (TEST_REFUSE(TEST_POLL)) {
		rc = -1;
	} else {
		rc = poll(pfd, 1, wait_ms);
	}
	if (rc < 0 && errno != EINTR) {
		if (transient_errno("poll want", errno)) {
			refused_wait();
			return 1;
		}
		die("poll want");
	}
	return 0;
}

static void floor_watch(void)
{
	unsigned long long room, raw, avail, floor, pinned, eff;
	bool floor_resend;

	/* The block-group table is refreshed here and nowhere else on a normal pass (ROOM, not at a want). */
	refresh_bgs();
	if (room_now(&room, &raw, &avail, &floor, &pinned))
		die("statfs dir");
	/* floor_ok(0): below the floor iff the free space less the pinned is. */
	eff = avail > pinned ? avail - pinned : 0;
	/*
	 * A chunk kept after an EINVAL is unattached, so it is given back before an
	 * attached one: dropped here, the room recomputed on the space it returns, and FS_LOW sent only if the floor
	 * is still not met.  Its bytes are in the kept figure the room line and the status file report.
	 */
	if (eff < floor && retry_fd >= 0) {
		plog(2, "cpte-provisioner: kept chunk %s (%llu bytes) dropped at the floor\n", retry_path, kept_bytes());
		drop_file(retry_fd, retry_path);
		retry_fd = -1;
		attach_einval = 0;
		if (room_now(&room, &raw, &avail, &floor, &pinned))
			die("statfs dir");
		eff = avail > pinned ? avail - pinned : 0;
	}
	if (eff < floor && ioctl(ctl_fd, CPTE_FS_LOW) && errno != ENOTTY)
		plog(2, "cpte-provisioner: CPTE_FS_LOW: %s\n", strerror(errno));
	/*
	 * While a want is raised the room is sent again even when it did not change.  The kernel ages
	 * its last report: at a stable floor the report grew old, the state turned GROWING and the want was
	 * raised, and a refusal with a fresh report ended it only until the next age-out.  The test
	 * build's --mut-room-on-change keeps the old send-on-change.
	 */
	/*
	 * While the last report was a room under one segment (0: at the floor, the room is
	 * in whole chunks) it is sent again at every watch.  The kernel ages a report out after T_room (15 s), and
	 * at a quiet floor nothing else sends it: each age-out read GROWING for a moment (R' sleeps, the marks
	 * count, an OOM kill waits for the provisioner's refusal).  The watch period is 10 s (floor_tick), under
	 * T_room, so the report's age stays at most about 10 s and the state stays AT_LIMIT.  Not at every watch
	 * with room: there the ceiling is not held by the report and an age-out opens nothing.  The test
	 * build's --mut-room-on-change and --mut-no-floor-resend keep the send-on-change of before.
	 */
	floor_resend = room_sent && last_sent_room < SEG_BYTES && !mut_room_on_change && !mut_no_floor_resend;
	if (!room_sent || room != last_sent_room || (want_raised && !mut_room_on_change) || floor_resend) {
		/* The floor resend alone (same room, no want raised) prints once per ROOM_REPEAT_LOG_S. */
		send_room(room, raw, avail, floor, pinned, " at the floor watch",
			  room_sent && room == last_sent_room && !(want_raised && !mut_room_on_change));
		room_watch_sends++;
	}
	watches++;
	set_status(st_state, st_reason);
}

/*
 * No chunk reuse while a hibernation image may reference it.
 *
 *   truncate_allowed <=> !(resume device configured && the header page at resume_offset
 *                          ends in a hibernation signature)
 *
 * The device is /sys/power/resume.  A noresume boot leaves that at 0:0: software_resume_initcall
 * returns before find_resume_device (kernel/power/hibernate.c), so the image on the device is not
 * seen there.  So when /sys/power/resume reads 0:0 the guard takes resume= and resume_offset= from
 * the kernel command line (the last occurrence of each wins, as the kernel's __setup handlers do).
 *
 * The signature is not at byte 0 of the header page.  struct swsusp_header (kernel/power/swap.c)
 * ends the page with orig_sig[10] and sig[10]: sig is at PAGE_SIZE - 10.  The page size is
 * sysconf(_SC_PAGESIZE): the kernel's PAGE_SIZE on the machines this runs on.
 *
 * The signature is one of hib_sigs: S1SUSPEND (the kernel's), S2SUSPEND (the older kernel
 * signature) and ULSUSPEND (uswsusp's).  mkswap's SWAPSPACE2 at that place is not an image.
 *
 * The cases the formula does not settle:
 *  - /sys/power/resume absent: a kernel without hibernation; no image can exist: proceed.
 *  - 0:0 and no resume= on the command line: no resume device: proceed.
 *  - 0:0 (the command line fallback) and the resume= device does not exist: its open fails
 *    with ENOENT, which includes a by-uuid, by-partuuid, by-partlabel or by-label link that is
 *    not there.  Proceed with a log line.  A stale resume= would refuse every boot and lose the
 *    disk tier.  Any other open error on that path refuses.  The sysfs path refuses on any open
 *    error.
 *  - a resume= value in a form resolve_resume() does not take: refuse.
 *  - resume_offset or the device cannot be read (not a number, an open error, or a read error):
 *    refuse.  The image cannot be ruled out, and the kernel reads this same device on the next
 *    resume.  Refusing costs the spill tier (without it, cpte runs with the RAM tier only); proceeding could
 *    corrupt a resumed system.
 *  - the device ends before the signature: no header there, so no image: proceed.  (A zram
 *    device with no disksize reads like this before it is set up.)
 *
 * The header page is read uncached; see read_header_page().
 *
 * Returns 0 to proceed, -1 to refuse (the refusal is printed on stderr).
 */
#define HIB_SIG_LEN	10		/* the kernel compares these 10 bytes, NUL included */
#define CMDLINE_MAX	4096		/* the kernel's command line is at most 2048 bytes */

/* The signatures a hibernation image ends its header page with. */
static const char hib_sigs[][HIB_SIG_LEN] = { "S1SUSPEND", "S2SUSPEND", "ULSUSPEND" };
#if defined(CPTE_PROV_TEST) && defined(CPTE_MUT_NO_ALT_SIG)
/* The counter-case (test build, -DCPTE_MUT_NO_ALT_SIG): only the kernel's S1SUSPEND counts. */
#define HIB_NSIG	1
#else
#define HIB_NSIG	(sizeof(hib_sigs) / sizeof(hib_sigs[0]))
#endif

/* Reads a small sysfs file into @buf, NUL-terminated.  Returns its length, or -errno. */
static int read_small(const char *path, char *buf, size_t size)
{
	ssize_t n;
	int fd, err;

	fd = open(path, O_RDONLY | O_CLOEXEC);
	if (fd < 0)
		return -errno;
	n = read(fd, buf, size - 1);
	err = errno;
	close(fd);
	if (n < 0)
		return -err;
	buf[n] = '\0';
	return (int)n;
}

/*
 * The header page is read uncached.  The kernel clears a signature with a bio that does
 * not invalidate the page cache, so a buffered read can still see the old one.  O_DIRECT reads the
 * device itself.  Where it is refused (EINVAL on open, or on the read: no O_DIRECT on this
 * filesystem, or an unaligned transfer) the page is dropped from the cache and read buffered.
 * @buf is a page-aligned buffer of @ps bytes.  Returns the bytes read, or -1 with the errno in *@err.
 */
static ssize_t read_header_page(const char *dev, off_t pos, char *buf, size_t ps, int *err)
{
	ssize_t n;
	int fd;

	fd = open(dev, O_RDONLY | O_CLOEXEC | O_DIRECT);
	if (fd >= 0) {
		n = pread(fd, buf, ps, pos);
		*err = errno;
		close(fd);
		if (n >= 0 || *err != EINVAL)
			return n;
	} else if (errno != EINVAL) {
		*err = errno;
		return -1;
	}
	fd = open(dev, O_RDONLY | O_CLOEXEC);
	if (fd < 0) {
		*err = errno;
		return -1;
	}
	posix_fadvise(fd, pos, (off_t)ps, POSIX_FADV_DONTNEED);
	n = pread(fd, buf, ps, pos);
	*err = errno;
	close(fd);
	return n;
}

/*
 * The node for maj:min: /dev/block/M:m when udev made it, else the DEVNAME of its sysfs uevent
 * (a system without the udev links).  Left at /dev/block/M:m when neither exists: open() fails.
 * The /dev prefix is dev_root's (--test-dev-root, test build).
 */
static void resume_node(unsigned int maj, unsigned int min, char *dev, size_t size)
{
	char p[PATH_MAX], buf[512], *s, *e;

	snprintf(dev, size, "%s/dev/block/%u:%u", dev_root, maj, min);
	if (!access(dev, F_OK))
		return;
	snprintf(p, sizeof(p), SYSDEV_BLOCK "/%u:%u/uevent", maj, min);
	if (read_small(p, buf, sizeof(buf)) < 0)
		return;
	s = strstr(buf, "DEVNAME=");
	if (!s)
		return;
	s += strlen("DEVNAME=");
	e = strchr(s, '\n');
	if (e)
		*e = '\0';
	snprintf(dev, size, "%s/dev/%s", dev_root, s);
}

/* The refusal for a resume state that cannot be read: the image cannot be ruled out. */
static int guard_unknown(const char *why)
{
	fprintf(stderr, "cpte-provisioner: cannot tell whether a hibernation image is on the resume "
		"device (%s): refusing to reuse cpte chunks; check /sys/power/resume and the device\n", why);
	return -1;
}

#if !(defined(CPTE_PROV_TEST) && defined(CPTE_MUT_NO_CMDLINE))
/*
 * The resume= forms the kernel takes (name_to_dev_t): /dev/NAME, MAJ:MIN, UUID=, PARTUUID=,
 * PARTLABEL= and LABEL=.  Returns 0 with the node in @dev, or -1 for any other form.  A name
 * under by-uuid and the like is one path component: a '/' in it is refused.
 *
 * Not handled, and refused: PARTUUID=x/PARTNROFF=n, the hexadecimal MAJ:MIN form (MMmm), and a
 * bare name with no /dev/ (sda2).
 */
static int resolve_resume(const char *val, char *dev, size_t size)
{
	static const struct {
		const char *tag;
		const char *dir;
	} forms[] = {
		{ "UUID=", "/dev/disk/by-uuid/" },
		{ "PARTUUID=", "/dev/disk/by-partuuid/" },
		{ "PARTLABEL=", "/dev/disk/by-partlabel/" },
		{ "LABEL=", "/dev/disk/by-label/" },
	};
	unsigned int i;
	unsigned long maj, min;
	char *e1, *e2;

	if (!strncmp(val, "/dev/", 5)) {
		snprintf(dev, size, "%s%s", dev_root, val);
		return 0;
	}
	for (i = 0; i < sizeof(forms) / sizeof(forms[0]); i++) {
		size_t tl = strlen(forms[i].tag);

		if (strncmp(val, forms[i].tag, tl))
			continue;
		if (!val[tl] || strchr(val + tl, '/'))
			return -1;
		snprintf(dev, size, "%s%s%s", dev_root, forms[i].dir, val + tl);
		return 0;
	}
	maj = strtoul(val, &e1, 10);
	if (e1 == val || *e1 != ':')
		return -1;
	min = strtoul(e1 + 1, &e2, 10);
	if (e2 == e1 + 1 || *e2 || maj > UINT_MAX || min > UINT_MAX)
		return -1;
	resume_node((unsigned int)maj, (unsigned int)min, dev, size);
	return 0;
}

/*
 * The last resume= and resume_offset= on the command line, as the kernel's handlers see them.
 * A token quoted whole ("resume=/dev/x") is the same token.  resume_offset= is parsed as the
 * kernel parses it: its leading decimal digits, the rest ignored.
 * Returns -1 when a value is too long for @vsz, or resume_offset= does not start with a digit.
 */
static int cmdline_resume(const char *cmd, char *val, size_t vsz, int *have_res,
			  unsigned long long *off, int *have_off)
{
	const char *p = cmd, *e, *t, *te;
	char tmp[32], *end;
	size_t n;

	*have_res = *have_off = 0;
	*off = 0;
	while (*p) {
		p += strspn(p, " \t\n");
		if (!*p)
			break;
		e = p + strcspn(p, " \t\n");
		t = p;
		te = e;
		if (te - t >= 2 && *t == '"' && te[-1] == '"') {
			t++;
			te--;
		}
		n = (size_t)(te - t);
		if (n >= 7 && !strncmp(t, "resume=", 7)) {
			n -= 7;
			if (n >= vsz)
				return -1;
			memcpy(val, t + 7, n);
			val[n] = '\0';
			*have_res = 1;
		} else if (n >= 14 && !strncmp(t, "resume_offset=", 14)) {
			n -= 14;
			if (n == 0 || n >= sizeof(tmp))
				return -1;
			memcpy(tmp, t + 14, n);
			tmp[n] = '\0';
			if (tmp[0] < '0' || tmp[0] > '9')
				return -1;
			*off = strtoull(tmp, &end, 10);
			*have_off = 1;
		}
		p = e;
	}
	return 0;
}

#endif /* CPTE_MUT_NO_CMDLINE */
static int hibernate_guard(void)
{
	char path[PATH_MAX], buf[64], dev[PATH_MAX], name[PATH_MAX], why[2 * PATH_MAX + 128];
#if !(defined(CPTE_PROV_TEST) && defined(CPTE_MUT_NO_CMDLINE))
	char cmd[CMDLINE_MAX], val[PATH_MAX];
	int have_res = 0, have_off = 0;
#endif
	const char *src;
	unsigned int maj = 0, min = 0;
	unsigned long long off = 0;
	char *end, *page;
	void *mem = NULL;
	long ps;
	ssize_t got;
	size_t j;
	int n, err, cmdline = 0, ret = 0;

#if defined(CPTE_PROV_TEST) && defined(CPTE_MUT_NO_HIB_GUARD)
	/* The counter-case (test build, -DCPTE_MUT_NO_HIB_GUARD): the guard off. */
	printf("cpte-provisioner: hibernation guard: MUTANT (no guard): proceed\n");
	return 0;
#endif
	ps = sysconf(_SC_PAGESIZE);
	if (ps < HIB_SIG_LEN)
		return guard_unknown("no page size from sysconf");
	snprintf(path, sizeof(path), "%s/resume", power_dir);
	n = read_small(path, buf, sizeof(buf));
	if (n == -ENOENT) {
		printf("cpte-provisioner: hibernation guard: no %s (no hibernation support): proceed\n", path);
		return 0;
	}
	if (n < 0) {
		snprintf(why, sizeof(why), "%s: %s", path, strerror(-n));
		return guard_unknown(why);
	}
	if (sscanf(buf, "%u:%u", &maj, &min) != 2)
		return guard_unknown("unparsable /sys/power/resume");

	if (maj || min) {
		src = "from /sys/power/resume";
		snprintf(path, sizeof(path), "%s/resume_offset", power_dir);
		n = read_small(path, buf, sizeof(buf));
		if (n < 0) {
			snprintf(why, sizeof(why), "%s: %s", path, strerror(-n));
			return guard_unknown(why);
		}
		off = strtoull(buf, &end, 10);
		if (end == buf || (*end != '\0' && *end != '\n'))
			return guard_unknown("unparsable resume_offset");
		snprintf(name, sizeof(name), "%u:%u", maj, min);
		if (resume_bdev)
			snprintf(dev, sizeof(dev), "%s", resume_bdev);
		else
			resume_node(maj, min, dev, sizeof(dev));
	} else {
		/* 0:0: a noresume boot (or none configured): the command line says what the image's device is. */
		src = "from /proc/cmdline (noresume boot?)";
		cmdline = 1;
#if defined(CPTE_PROV_TEST) && defined(CPTE_MUT_NO_CMDLINE)
		/* The counter-case (test build, -DCPTE_MUT_NO_CMDLINE): the command line fallback off. */
		printf("cpte-provisioner: hibernation guard: no resume device: proceed\n");
		return 0;
#else
		n = read_small(cmdline_path, cmd, sizeof(cmd));
		if (n < 0) {
			snprintf(why, sizeof(why), "%s: %s", cmdline_path, strerror(-n));
			return guard_unknown(why);
		}
		if (cmdline_resume(cmd, val, sizeof(val), &have_res, &off, &have_off))
			return guard_unknown("unparsable resume= or resume_offset= on the command line");
#if defined(CPTE_PROV_TEST) && defined(CPTE_MUT_NO_CMDLINE_OFF)
		/* The counter-case (test build, -DCPTE_MUT_NO_CMDLINE_OFF): the command line's offset ignored. */
		off = 0;
#endif
		if (!have_res) {
			printf("cpte-provisioner: hibernation guard: no resume device (0:0, no resume= on the "
			       "command line): proceed\n");
			return 0;
		}
		snprintf(name, sizeof(name), "%s", val);
		if (resume_bdev) {
			snprintf(dev, sizeof(dev), "%s", resume_bdev);
		} else if (resolve_resume(val, dev, sizeof(dev))) {
			snprintf(why, sizeof(why), "resume=%s %s", val, src);
			return guard_unknown(why);
		}
#endif
	}

	if (off > (unsigned long long)(INT64_MAX / ps))
		return guard_unknown("resume_offset out of range");
	if (posix_memalign(&mem, (size_t)ps, (size_t)ps))
		return guard_unknown("no memory for the header page");
	page = mem;
	got = read_header_page(dev, (off_t)(off * (unsigned long long)ps), page, (size_t)ps, &err);
	if (got < 0 && err == ENOENT && cmdline) {
		printf("cpte-provisioner: hibernation guard: resume=%s names no device: proceed (%s)\n",
		       name, src);
		goto out;
	}
	if (got < 0) {
		snprintf(why, sizeof(why), "%s (%s), page %llu: %s", dev, src, off, strerror(err));
		ret = guard_unknown(why);
		goto out;
	}
	if (got < ps) {
		printf("cpte-provisioner: hibernation guard: %s ends before the signature of page %llu: "
		       "no header: proceed (%s)\n", name, off, src);
		goto out;
	}
	for (j = 0; j < HIB_NSIG; j++) {
		if (!memcmp(page + ps - HIB_SIG_LEN, hib_sigs[j], HIB_SIG_LEN)) {
			fprintf(stderr, "cpte-provisioner: hibernation image present on %s (%s): refusing to "
				"reuse cpte chunks; resume it or invalidate it (resume from it, or mkswap the "
				"resume swap area)\n", name, src);
			ret = -1;
			goto out;
		}
	}
	printf("cpte-provisioner: hibernation guard: %s page %llu has no hibernation signature: "
	       "proceed (%s)\n", name, off, src);
out:
	free(page);
	return ret;
}

/* The floor's own 10 s clock (loop_pass): due when it has never run or its time has come.  @now is set. */
static bool floor_due(struct timespec *now)
{
	clock_gettime(CLOCK_MONOTONIC, now);
	return floor_next.tv_sec == 0 || now->tv_sec > floor_next.tv_sec ||
	       (now->tv_sec == floor_next.tv_sec && now->tv_nsec >= floor_next.tv_nsec);
}

static void floor_tick(const struct timespec *now)
{
	floor_watch();
	floor_next = *now;
	floor_next.tv_sec += 10;
}

/*
 * One pass of the main loop (split out so the order of its calls can be checked).  The
 * floor is watched on its own 10 s clock, whatever the want says: a shrink or a refused grow that keeps
 * the loop busy must not starve it, so each branch ends with a due floor tick.
 *
 * The floor watch never runs between the want read and the grow.  It does statfs, the
 * room send and the block-group table read, and at the brink that filesystem work can need metadata reads
 * behind the very transaction the grow is waiting for.  The floor clock is served after the grow (the
 * counter-case: at the floor with no grow pending, the tick runs as before).  There is no spare, and every grow goes first.
 */
static void loop_pass(int wfd)
{
	struct pollfd pfd = { .fd = wfd, .events = POLLPRI };
	unsigned long long val = 0;
	enum want_kind kind;
	struct timespec now;
	int rc, wait_ms;

#if defined(CPTE_PROV_TEST) && defined(CPTE_PROV_TEST_MUT_OLD_ORDER)
	/* The counter-case (test build): the old order, the floor watch ahead of the want. */
	if (floor_due(&now))
		floor_tick(&now);
#endif
	kind = read_want(wfd, &val);
	if (kind != WANT_RETRY)
		want_raised = kind == WANT_GROW;
	if (kind == WANT_RETRY) {
		if (floor_due(&now))
			floor_tick(&now);
		return;		/* a refused read: backed off, the next pass reads again */
	}
	if (kind == WANT_SHRINK) {
		rc = do_shrink(val);
		if (rc)
			sleep(1);	/* busy, or not ours: the kernel names it again: wait */
		if (floor_due(&now))
			floor_tick(&now);
		return;
	}
	if (kind == WANT_GROW) {
		if (val >= SEG_BYTES) {
			/*
			 * A refused chunk is retried, not spun on.  The wait doubles
			 * per refusal in a row (1, 2, 4, 8, then 10 s, the floor watch's
			 * period), so a lasting refusal costs one create, fallocate and
			 * unlink every 10 s, not every second.
			 */
			if (grow_once(val)) {
				refused_wait();
			} else {
				grow_fails = 0;
				transient_logged = false;
			}
		} else {
			plog(2, "cpte-provisioner: grow %llu: below one segment\n", val);
			sleep(1);
		}
		if (floor_due(&now))
			floor_tick(&now);
		return;
	}
	/* idle: the floor's tick if due, then wait for the kernel's want or for the floor's next watch. */
	if (floor_due(&now))
		floor_tick(&now);
	clock_gettime(CLOCK_MONOTONIC, &now);
	wait_ms = (int)((floor_next.tv_sec - now.tv_sec) * 1000 +
			(floor_next.tv_nsec - now.tv_nsec) / 1000000);
	if (wait_ms < 0)
		wait_ms = 0;
	(void)want_poll(&pfd, wait_ms);	/* a refused poll is backed off; the next pass reads the want again */
}

/*
 * --floor-mb N.  N is decimal digits and nothing else (no sign, space, 0x prefix or suffix), and at
 * most FLOOR_MB_MAX, so that floor_mb << 20 (floor_ok, room_now) cannot wrap: 2^44 MiB shifts to a floor of 0,
 * which is refused.  A refused N exits 2, in both builds.  0 is refused by the caller, in production only.
 * (strtoull alone took "-1" as ULLONG_MAX, "64x" as 64 and "abc" as 0.)
 */
#define FLOOR_MB_MAX	(ULLONG_MAX >> 20)

static unsigned long long parse_floor_mb(const char *arg)
{
	unsigned long long v;
	char *end;

	errno = 0;
	v = strtoull(arg, &end, 10);
	/* The first character a digit: strtoull would skip leading space and take a sign. */
	if (arg[0] < '0' || arg[0] > '9' || *end != '\0') {
		fprintf(stderr, "cpte-provisioner: --floor-mb \"%s\" is not a decimal number of MiB: refusing to start\n",
			arg);
		exit(2);
	}
#if defined(CPTE_PROV_TEST) && defined(CPTE_MUT_FLOOR_WRAP)
	/* The counter-case (test build, -DCPTE_MUT_FLOOR_WRAP): no range check, 2^44 MiB wraps to a floor of 0. */
	if (errno == ERANGE) {
#else
	if (errno == ERANGE || v > FLOOR_MB_MAX) {
#endif
		fprintf(stderr, "cpte-provisioner: --floor-mb %s is out of range (at most %llu MiB): refusing to start\n",
			arg, FLOOR_MB_MAX);
		exit(2);
	}
	return v;
}

int main(int argc, char **argv)
{
	static const struct option opts[] = {
		{ "dir", required_argument, NULL, 'd' },
		{ "chunk-mb", required_argument, NULL, 'c' },
		{ "once", no_argument, NULL, 'o' },
		{ "encrypt", required_argument, NULL, 'e' },
		{ "floor-mb", required_argument, NULL, 'f' },
#ifdef CPTE_PROV_TEST
		{ "test-power-dir", required_argument, NULL, 'p' },
		{ "test-resume-dev", required_argument, NULL, 'r' },
		{ "test-cmdline", required_argument, NULL, 'k' },
		{ "test-dev-root", required_argument, NULL, 'R' },
		{ "test-owner-uid", required_argument, NULL, 'U' },
		{ "attach-delay-s", required_argument, NULL, 'a' },
		{ "no-spare", no_argument, NULL, 'N' },
		{ "mut-reopen", no_argument, NULL, 'M' },
		{ "mut-no-premake-again", no_argument, NULL, 'P' },
		{ "mut-room-on-change", no_argument, NULL, 'C' },
		{ "mut-no-floor-resend", no_argument, NULL, 'F' },
		{ "log-sync", no_argument, NULL, 'l' },
#endif
		{ NULL, 0, NULL, 0 },
	};
	unsigned long long chunk_mb = 0;
	struct statfs s;
	int once = 0, opt, wfd, dir_set = 0;

	while ((opt = getopt_long(argc, argv, "", opts, NULL)) != -1) {
		switch (opt) {
		case 'd':
			/* Refused below when empty, relative or too long (never cut to fit). */
			dir_set = 1;
			if (strlen(optarg) >= sizeof(dir)) {
				fprintf(stderr, "cpte-provisioner: --dir is too long: refusing to start\n");
				exit(2);
			}
			snprintf(dir, sizeof(dir), "%s", optarg);
			break;
		case 'c':
			chunk_mb = strtoull(optarg, NULL, 0);
			break;
		case 'o':
			once = 1;
			break;
		case 'e':
			encrypt_arg = optarg;
			break;
		case 'f':
			floor_set = 1;
			floor_mb = parse_floor_mb(optarg);
#ifndef CPTE_PROV_TEST
			/* A floor of 0 lets the fs fill up to the last block; only the test build takes it. */
			if (!floor_mb) {
				fprintf(stderr, "cpte-provisioner: --floor-mb 0 is refused (test build only)\n");
				exit(2);
			}
#else
			/* --floor-mb N > 0 is a production option; only 0 (no floor) is for tests. */
			if (!floor_mb)
				plog(2, "cpte-provisioner: --floor-mb 0 (no floor) is for tests only\n");
#endif
			break;
#ifdef CPTE_PROV_TEST
		case 'p':
			power_dir = optarg;
			fprintf(stderr, "cpte-provisioner: --test-power-dir is for tests only\n");
			break;
		case 'r':
			resume_bdev = optarg;
			fprintf(stderr, "cpte-provisioner: --test-resume-dev is for tests only\n");
			break;
		case 'k':
			cmdline_path = optarg;
			fprintf(stderr, "cpte-provisioner: --test-cmdline is for tests only\n");
			break;
		case 'R':
			dev_root = optarg;
			fprintf(stderr, "cpte-provisioner: --test-dev-root is for tests only\n");
			break;
		case 'U':
			owner_uid = (uid_t)strtoul(optarg, NULL, 0);
			fprintf(stderr, "cpte-provisioner: --test-owner-uid is for tests only\n");
			break;
		case 'a':
			attach_delay_s = (unsigned int)strtoul(optarg, NULL, 0);
			plog(2, "cpte-provisioner: --attach-delay-s is for tests only\n");
			break;
		case 'l':
			/* The old direct write, so a blocked log sink can hold a grow. */
			log_sync = true;
			plog(2, "cpte-provisioner: --log-sync is for tests only\n");
			break;
		case 'N':
			/* Kept for the tests that pass it.  No spare exists any more, so this changes nothing. */
			no_spare = 1;
			fprintf(stderr, "cpte-provisioner: --no-spare is for tests only (no spare exists: ignored)\n");
			break;
		case 'M':
		case 'P':
		case 'C':
		case 'F':
			/* The counter-cases of the attach, pre-make, room and floor sends. */
			if (opt == 'M')
				mut_reopen = 1;
			else if (opt == 'P')
				mut_no_premake_again = 1;
			else if (opt == 'F')
				mut_no_floor_resend = 1;
			else
				mut_room_on_change = 1;
			fprintf(stderr, "cpte-provisioner: a --mut-* option is for tests only\n");
			break;
#endif
		default:
			usage();
		}
	}
	/* The drainer starts here, before mlockall (its stack and the ring are locked with the rest). */
	log_start();
	/*
	 * There is no default directory.  The unit passes --dir ${CPTE_DIR}: an unset or empty CPTE_DIR gives
	 * an empty argument (or none), and a relative one would depend on the cwd.  All three are refused.
	 */
	if (!dir_set || !dir[0] || dir[0] != '/') {
		fprintf(stderr, "cpte-provisioner: --dir must name an absolute directory (got %s%s%s): refusing to start\n",
			dir_set ? "\"" : "", dir_set ? dir : "none", dir_set ? "\"" : "");
		exit(2);
	}
	/*
	 * O_NOFOLLOW applies to the last component only, and a trailing '/' makes the kernel
	 * resolve that component first: open("/swap/link/", O_DIRECTORY | O_NOFOLLOW) opens the link's target.
	 * So a --dir ending in '/' ("/" included) is refused, not stripped: the unit's CPTE_DIR must name the
	 * directory itself.  (The length test only guards a mutant that lets an empty --dir through.)
	 */
#if !(defined(CPTE_PROV_TEST) && defined(CPTE_MUT_DIR_SLASH))
	if (dir[0] && dir[strlen(dir) - 1] == '/') {
		fprintf(stderr, "cpte-provisioner: --dir %s: a trailing '/' is refused (it would follow a symlink): "
			"refusing to start\n", dir);
		exit(2);
	}
#endif
	if (chunk_mb > CHUNK_MAX_MB || optind != argc)
		usage();
	if (strcmp(encrypt_arg, "auto") && strcmp(encrypt_arg, "on") &&
	    strcmp(encrypt_arg, "off"))
		usage();
	/*
	 * Before the first statfs, scan_leftovers (which truncates) and any attach.
	 * A hibernation image in the chunks' blocks would be corrupted by the truncate.
	 */
	if (hibernate_guard())
		return 1;
	fflush(stdout);		/* the guard's decision is read from a log file: do not leave it buffered */
	/* The directory fd, its owner and mode, and the lock, before anything reads or changes it. */
	if (open_dir())
		return 1;
	if (fstatfs(dir_fd, &s))
		die("statfs dir");
	on_btrfs = (unsigned long)s.f_type == BTRFS_SUPER_MAGIC;
	if (on_btrfs && load_bgs())
		die("btrfs block groups (BTRFS_IOC_TREE_SEARCH_V2)");
	if (chunk_mb == 0) {
		chunk_mb = default_chunk_mb();
		plog(1, "cpte-provisioner: chunk size %llu MiB (%s)\n", chunk_mb,
		       on_btrfs ? "the largest data block group, at most 256 MiB" : "default");
	}
	chunk_bytes = chunk_mb << 20;
	chunk_enc = decide_encrypt();

	/* Locked pages: the provisioner runs when memory is short. */
	if (mlockall(MCL_CURRENT | MCL_FUTURE))
		die("mlockall");
	/*
	 * The control device is opened here, once, and this fd carries every ioctl after (ATTACH, DETACH,
	 * FS_ROOM, FS_LOW).  No path after this line opens CTL_DEV.
	 */
	ctl_fd = ctl_open();
	if (ctl_fd < 0)
		die("open " CTL_DEV);
	report_room();

	scan_leftovers();
	map_attached();

	cur_bytes = chunk_bytes;
	if (once)
		return grow_once(chunk_bytes) ? 1 : 0;

	wfd = open(WANT_PATH, O_RDONLY | O_CLOEXEC);
	if (wfd < 0)
		die("open " WANT_PATH);
	/*
	 * This fd is the holder.  The kernel waits for a pending grow on a memcg charge only while
	 * it is open, and its release (this process's exit) ends the wait.
	 */
	if (ioctl(ctl_fd, CPTE_PROV_HOLD) && errno != ENOTTY) {
		if (errno != EBUSY)
			die("CPTE_PROV_HOLD");
		/*
		 * Another process holds the registration.  This instance is
		 * then not the holder, and it says so loudly.  It still attaches: a holder elsewhere
		 * must not stop the provisioner from attaching chunks.
		 */
		fprintf(stderr, "cpte-provisioner: CPTE_PROV_HOLD: EBUSY: another holder; "
			"this instance is not registered and holds no grow wait\n");
	}
	/* The pre-make thread (it makes the first file at once, from the leftovers if there are any). */
	premake_start();
	for (;;)
		loop_pass(wfd);
}
