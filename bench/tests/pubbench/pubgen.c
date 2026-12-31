// SPDX-License-Identifier: GPL-2.0
/*
 * pubgen: the PUBBENCH workload (pubbench-DESIGN.md sections 3-5), guest side.  One binary, six modes:
 *
 *   pubgen drive KEY=VALUE...      the driver: starts the apps, runs the phases and stopping rules of section 4,
 *                                  prints PUBBENCH-CLK / PUBBENCH-SAMPLE / PUBBENCH-SWITCH / PUBBENCH-RESULT lines
 *   pubgen app ID S_B CASE         one app (started by the driver, fds 3 = commands in, 4 = acks out)
 *   pubgen fallocate PATH BYTES    the swapfile
 *   pubgen statfs PATH             f_blocks f_bfree f_bavail bsize and SWAP_BYTES (A1.1)
 *   pubgen vdaline DISKSTATS INFLIGHT  the vda keys of a sample for two given files (host-only test)
 *   pubgen cgcheck PID WANT        CHILDCG: PUBBENCH-CGCHECK line; 0 when /proc/PID/cgroup's "0::" line is 0::WANT, else 1
 *
 * The driver is single-threaded, mlockall'ed and oom_score_adj -1000, and reads its counter files with read:
 * no fork, no helper process.  Apps are exec'ed children (a fresh mm), oom_score_adj 0.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <poll.h>
#include <signal.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/statfs.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#include "pubgen-gen.h"

static uint64_t now_ns(void)
{
	struct timespec ts;

	clock_gettime(CLOCK_MONOTONIC, &ts);
	return (uint64_t)ts.tv_sec * 1000000000ull + (uint64_t)ts.tv_nsec;
}

static void say(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
static void say(const char *fmt, ...)
{
	va_list ap;

	va_start(ap, fmt);
	vprintf(fmt, ap);
	va_end(ap);
	printf("\n");
	fflush(stdout);
}

/* ------------------------------------------------------------------ the app */

enum { C_FILL = 1, C_SWITCH = 2, C_VERIFY = 3, C_EXIT = 4 };
enum { A_OK = 0, A_DATAFAIL = 1, A_ERR = 2 };

struct msg {
	uint32_t cmd;
	uint32_t id;
	uint64_t a, b, c;
};

struct ack {
	uint32_t status;
	uint32_t pad;
	uint64_t pages;		/* pages read and verified */
	uint64_t aux;		/* A_ERR: errno */
};

#define PG_TAG_RW 4u
#define PG_TAG_OFF 5u

static int rd_full(int fd, void *p, size_t n)
{
	size_t got = 0;

	while (got < n) {
		ssize_t r = read(fd, (char *)p + got, n - got);

		if (r == 0)
			return 0;
		if (r < 0) {
			if (errno == EINTR)
				continue;
			return -1;
		}
		got += (size_t)r;
	}
	return 1;
}

static int wr_full(int fd, const void *p, size_t n)
{
	size_t put = 0;

	while (put < n) {
		ssize_t r = write(fd, (const char *)p + put, n - put);

		if (r < 0) {
			if (errno == EINTR)
				continue;
			return -1;
		}
		put += (size_t)r;
	}
	return 0;
}

static int app_main(uint32_t id, uint64_t s_b, int case_id)
{
	struct pg_app a;
	struct pg_mix mix = pg_case_mix(case_id);
	uint8_t *base = NULL, *ver = NULL;
	uint64_t npages = 0;
	int fd;
	struct msg m;

	fd = open("/proc/self/oom_score_adj", O_WRONLY);
	if (fd >= 0) {
		/* a failed write (host self-test, no privilege) leaves the inherited value: nothing to lower */
		(void)!write(fd, "0", 1);
		close(fd);
	}
	pg_app_init(&a, s_b, id);

	for (;;) {
		struct ack ak = { 0, 0, 0, 0 };
		int r = rd_full(3, &m, sizeof(m));

		if (r <= 0)
			return r < 0 ? 1 : 0;
		if (m.cmd == C_EXIT)
			return 0;
		if (m.cmd == C_FILL) {
			uint64_t p;

			npages = m.a;
			base = mmap(NULL, npages * PG_PAGE, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
			/* the version array is the app's only locked memory: it must never fault */
			ver = mmap(NULL, npages, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
			if (base == MAP_FAILED || ver == MAP_FAILED) {
				ak.status = A_ERR;
				ak.aux = (uint64_t)errno;
			} else {
				if (mlock(ver, npages) < 0) {
					ak.status = A_ERR;
					ak.aux = (uint64_t)errno;
				}
				for (p = 0; ak.status == A_OK && p < npages; p++) {
					ver[p] = 0;
					pg_make(&a, pg_class_of(&a, mix, p), p, 0, base + p * PG_PAGE);
				}
			}
		} else if (m.cmd == C_SWITCH || m.cmd == C_VERIFY) {
			uint64_t off = m.cmd == C_SWITCH ? m.a : 0;
			uint64_t win = m.cmd == C_SWITCH ? m.b : npages;
			uint64_t p;

			for (p = off; p < off + win && p < npages; p++) {
				struct pg_mismatch mm;

				if (pg_verify(&a, mix, p, ver[p], base + p * PG_PAGE, &mm)) {
					say("PUBBENCH-DATA-FAIL app %u page %" PRIu64 " version %u class %c byte %u",
					    mm.app, mm.page, mm.version, "ZEHI"[mm.cls], mm.off);
					ak.status = A_DATAFAIL;
					break;
				}
				ak.pages++;
				if (m.cmd == C_SWITCH &&
				    (pg_h4(s_b, id, p, (m.c << 8) | PG_TAG_RW) & 7) == 0) {
					ver[p]++;
					pg_make(&a, pg_class_of(&a, mix, p), p, ver[p], base + p * PG_PAGE);
				}
			}
		} else {
			ak.status = A_ERR;
			ak.aux = EINVAL;
		}
		if (wr_full(4, &ak, sizeof(ak)) < 0)
			return 1;
	}
}

/* ------------------------------------------------------------------ small file helpers */

static int slurp(const char *path, char *buf, size_t n)
{
	int fd = open(path, O_RDONLY | O_CLOEXEC);
	ssize_t r, got = 0;

	if (fd < 0)
		return -1;
	while ((size_t)got < n - 1 && (r = read(fd, buf + got, n - 1 - (size_t)got)) > 0)
		got += r;
	close(fd);
	buf[got] = 0;
	return (int)got;
}

/* value of "key<sep>" at the start of a line (meminfo "Key:", vmstat "key "), -1 when absent */
static int64_t kv_find(const char *text, const char *key)
{
	size_t kl = strlen(key);
	const char *p = text;

	while (p && *p) {
		if (!strncmp(p, key, kl) && (p[kl] == ' ' || p[kl] == ':'))
			return (int64_t)strtoll(p + kl + 1, NULL, 10);
		p = strchr(p, '\n');
		if (p)
			p++;
	}
	return -1;
}

/* the number after the word "tok" anywhere in text ("gc_live_bytes 123"), -1 when absent */
static int64_t tok_find(const char *text, const char *tok)
{
	size_t tl = strlen(tok);
	const char *p = text;

	while ((p = strstr(p, tok))) {
		if ((p == text || p[-1] == ' ' || p[-1] == '\n') && (p[tl] == ' ' || p[tl] == ':' || p[tl] == '='))
			return (int64_t)strtoll(p + tl + 1, NULL, 10);
		p += tl;
	}
	return -1;
}

/* the word after "tok=" anywhere in text (debugfs cpte/disk_state, "state=ROOM cap=OK room=-1 ..."), copied
 * up to the next space or newline into out (n bytes); 0 when found and non-empty, -1 otherwise */
static int tok_word(const char *text, const char *tok, char *out, size_t n)
{
	size_t tl = strlen(tok), i = 0;
	const char *p = text;

	while ((p = strstr(p, tok))) {
		if ((p == text || p[-1] == ' ' || p[-1] == '\n') && p[tl] == '=') {
			p += tl + 1;
			while (p[i] && p[i] != ' ' && p[i] != '\n' && i + 1 < n) {
				out[i] = p[i];
				i++;
			}
			out[i] = 0;
			return i ? 0 : -1;
		}
		p += tl;
	}
	return -1;
}

/* CHILDCG: the "0::" line of /proc/<pid>/cgroup (cgroup v2), without its newline, copied into out (n bytes);
 * "none" when the process has no such line or cannot be read */
static void cg_line(pid_t pid, char *out, size_t n)
{
	char path[64], b[4096], *p = b;
	size_t i = 0;

	snprintf(out, n, "none");
	snprintf(path, sizeof(path), "/proc/%d/cgroup", (int)pid);
	if (slurp(path, b, sizeof(b)) <= 0)
		return;
	while (p && *p) {
		if (!strncmp(p, "0::", 3)) {
			while (p[i] && p[i] != '\n' && i + 1 < n) {
				out[i] = p[i];
				i++;
			}
			out[i] = 0;
			return;
		}
		p = strchr(p, '\n');
		if (p)
			p++;
	}
}

/* CHILDCG: 1 when line is exactly "0::<want>" (the one compare of the driver's checks and of cgcheck) */
static int cg_match(const char *line, const char *want)
{
	return !strncmp(line, "0::", 3) && !strcmp(line + 3, want);
}

/* pubgen cgcheck PID WANT: one PUBBENCH-CGCHECK line; 0 on a match, 1 otherwise */
static int do_cgcheck(const char *pid_s, const char *want)
{
	char line[256];
	pid_t pid = (pid_t)atoi(pid_s);
	int ok;

	cg_line(pid, line, sizeof(line));
	ok = cg_match(line, want);
	printf("PUBBENCH-CGCHECK pid=%d cgroup=%s want=0::%s match=%d\n", (int)pid, line, want, ok);
	return ok ? 0 : 1;
}

/* ------------------------------------------------------------------ the driver */

struct cfg {
	int arm, case_id, nolock;
	uint64_t master, block, s_b;
	struct pg_mix mix;
	uint64_t memtotal_kb;
	uint64_t app_pages;
	double fill_x, cap_x, b_frac;
	int n_switch, add_sw, idle_s, stall_s, sample_s;
	unsigned phases;	/* bit p set: phase p runs */
	pid_t prov_pid;
	pid_t kswapd_pid;
	const char *data_dir;
	const char *cg_join;	/* CHILDCG: cgroup.procs the app's child writes "0" to before exec (unset: no join) */
	const char *cg_want;	/* CHILDCG: the path every app's "0::" line must equal (unset: no check) */
	const char *cg_dir;	/* CHILDCG: the apps' memcg directory (memory.stat and memory.current in each sample) */
};

struct app {
	pid_t pid;
	int cmd_fd, ack_fd;
	uint64_t pages;
	int alive, filled;
	int sig;		/* killed by */
};

#define MAX_APPS 600
static struct app apps[MAX_APPS];
static int napps;
static struct cfg C;
static uint64_t t_next_sample;
static const char *cur_phase = "0";
static int64_t oom_base;
static int64_t nkilled;
static int datafail;
static int cg_failed;	/* CHILDCG: an app is not in the wanted memcg: drive returns 4 */
static const char *self_path;
static char sbuf[16384];
static uint64_t sample_no;
static struct pg_rng ord;

static uint64_t held_bytes(void)
{
	uint64_t t = 0;
	int i;

	for (i = 0; i < napps; i++)
		if (apps[i].alive && apps[i].filled)
			t += apps[i].pages * PG_PAGE;
	return t;
}

static int apps_alive(void)
{
	int i, n = 0;

	for (i = 0; i < napps; i++)
		n += apps[i].alive;
	return n;
}

static int64_t oom_kills(void)
{
	char b[32768];

	if (slurp("/proc/vmstat", b, sizeof(b)) < 0)
		return 0;
	return kv_find(b, "oom_kill");
}

static void put(char **o, char *end, const char *fmt, ...) __attribute__((format(printf, 3, 4)));
static void put(char **o, char *end, const char *fmt, ...)
{
	va_list ap;
	int n;

	va_start(ap, fmt);
	n = vsnprintf(*o, (size_t)(end - *o), fmt, ap);
	va_end(ap);
	if (n > 0 && *o + n < end)
		*o += n;
}

static void put_kv(char **o, char *end, const char *name, int64_t v)
{
	if (v >= 0)
		put(o, end, " %s=%" PRId64, name, v);
}

/* " name=<integer>" from "tok=<integer>" in text, the sign kept (disk_state's room and floor are signed;
 * put_kv would drop a negative value); nothing when the token is absent or not an integer */
static void put_tok_int(char **o, char *end, const char *name, const char *text, const char *tok)
{
	char w[32], *e;
	long long v;

	if (tok_word(text, tok, w, sizeof(w)))
		return;
	v = strtoll(w, &e, 10);
	if (*e == 0 && e != w)
		put(o, end, " %s=%lld", name, v);
}

/* uonly: utime alone (the provisioner's user time is not in the guest's sys ticks; its stime is) */
static void put_proc_cpu(char **o, char *end, const char *name, pid_t pid, int uonly)
{
	char path[64], b[1024], *p;
	unsigned long ut, st;

	if (pid <= 0)
		return;
	snprintf(path, sizeof(path), "/proc/%d/stat", (int)pid);
	if (slurp(path, b, sizeof(b)) < 0)
		return;
	p = strrchr(b, ')');	/* comm may hold spaces */
	if (p && sscanf(p + 2, "%*c %*d %*d %*d %*d %*d %*u %*u %*u %*u %*u %lu %lu", &ut, &st) == 2)
		put(o, end, " %s=%lu", name, uonly ? ut : ut + st);
}

/* The guest's data disk: the vda keys of one PUBBENCH-SAMPLE, from the text of /proc/diskstats and of
 * /sys/block/vda/inflight (NULL when the file is absent).  Order: the four counters the extract reads, then the in-flight
 * reads and writes (the queue depth the host's disk stall shows), then the discard I/Os and sectors (diskstats fields 12 and
 * 14; kernels with 15 or more fields).  Only the vda line is parsed: an older kernel's 11-field line must not run into the next. */
static void vda_sample(char **o, char *end, const char *diskstats, const char *inflight)
{
	unsigned long long f[15], rd, wr;
	const char *p = strstr(diskstats, " vda ");
	char line[256];
	size_t n;
	int got;

	if (p) {
		p += 5;
		n = strcspn(p, "\n");
		if (n >= sizeof(line))
			n = sizeof(line) - 1;
		memcpy(line, p, n);
		line[n] = 0;
		got = sscanf(line, "%llu %llu %llu %llu %llu %llu %llu %llu %llu %llu %llu %llu %llu %llu %llu",
			     &f[0], &f[1], &f[2], &f[3], &f[4], &f[5], &f[6], &f[7], &f[8], &f[9], &f[10], &f[11], &f[12], &f[13], &f[14]);
		if (got >= 7)
			put(o, end, " vda_rd_ios=%llu vda_rd_sec=%llu vda_wr_ios=%llu vda_wr_sec=%llu", f[0], f[2], f[4], f[6]);
		if (got >= 7 && inflight && sscanf(inflight, "%llu %llu", &rd, &wr) == 2)
			put(o, end, " vda_inflight_rd=%llu vda_inflight_wr=%llu", rd, wr);
		if (got >= 15)
			put(o, end, " vda_dc_ios=%llu vda_dc_sec=%llu", f[11], f[13]);
	}
}

/* One PUBBENCH-SAMPLE line: the raw counters of section 5, from files that exist in the arm (absent keys are
 * simply missing).  Units are the files' own: sectors, kB, ticks, PSI us. */
static void sample(const char *edge)
{
	char *o = sbuf, *end = sbuf + sizeof(sbuf);
	static char b[65536];
	char *p;
	struct statfs sf;
	uint64_t t = now_ns();
	uint64_t sn = sample_no;	/* this sample's n (the put below increments sample_no) */
	int64_t v;

	put(&o, end, "PUBBENCH-SAMPLE n=%" PRIu64 " t=%" PRIu64 " phase=%s edge=%s", sample_no++, t, cur_phase, edge ? edge : "-");
	if (slurp("/proc/stat", b, sizeof(b)) > 0) {
		unsigned long long u, n, s, id, io, irq, sirq, st;

		if (sscanf(b, "cpu %llu %llu %llu %llu %llu %llu %llu %llu", &u, &n, &s, &id, &io, &irq, &sirq, &st) == 8)
			put(&o, end, " cpu_user=%llu cpu_nice=%llu cpu_sys=%llu cpu_idle=%llu cpu_iowait=%llu cpu_irq=%llu cpu_softirq=%llu cpu_steal=%llu",
			    u, n, s, id, io, irq, sirq, st);
	}
	if (slurp("/proc/diskstats", b, sizeof(b)) > 0) {
		static char inf[128];

		vda_sample(&o, end, b, slurp("/sys/block/vda/inflight", inf, sizeof(inf)) > 0 ? inf : NULL);
	}
	if (slurp("/proc/vmstat", b, sizeof(b)) > 0) {
		static const char *const k[] = { "pswpin", "pswpout", "zswpin", "zswpout", "zswpwb", "oom_kill",
			"pgsteal_kswapd", "pgsteal_direct", "pgscan_kswapd", "pgscan_direct", "pgfault", "pgmajfault",
			"workingset_refault_anon", "workingset_refault_file", "cpte_disk_refault", "swpout_zero", "swpin_zero" };
		unsigned i;

		for (i = 0; i < sizeof(k) / sizeof(k[0]); i++) {
			char nm[64];

			snprintf(nm, sizeof(nm), "vm_%s", k[i]);
			put_kv(&o, end, nm, kv_find(b, k[i]));
		}
	}
	if (slurp("/proc/meminfo", b, sizeof(b)) > 0) {
		static const char *const k[] = { "MemTotal", "MemFree", "MemAvailable", "SwapTotal", "SwapFree", "AnonPages",
			"Shmem", "Cached", "Mlocked", "Zswap", "Zswapped", "Cpte", "Cpted", "CpteSpill", "CpteSpillFile", "CpteMeta" };
		unsigned i;

		for (i = 0; i < sizeof(k) / sizeof(k[0]); i++) {
			char nm[64];

			snprintf(nm, sizeof(nm), "mi_%s", k[i]);
			put_kv(&o, end, nm, kv_find(b, k[i]));
		}
	}
	/* PSI: "some avg10=0.00 avg60=0.00 avg300=0.00 total=N" */
	if (slurp("/proc/pressure/memory", b, sizeof(b)) > 0) {
		if ((p = strstr(b, "some ")) && (p = strstr(p, "total=")))
			put(&o, end, " psi_mem_some=%llu", strtoull(p + 6, NULL, 10));
		if ((p = strstr(b, "full ")) && (p = strstr(p, "total=")))
			put(&o, end, " psi_mem_full=%llu", strtoull(p + 6, NULL, 10));
	}
	if (slurp("/proc/pressure/io", b, sizeof(b)) > 0) {
		if ((p = strstr(b, "some ")) && (p = strstr(p, "total=")))
			put(&o, end, " psi_io_some=%llu", strtoull(p + 6, NULL, 10));
		if ((p = strstr(b, "full ")) && (p = strstr(p, "total=")))
			put(&o, end, " psi_io_full=%llu", strtoull(p + 6, NULL, 10));
	}
	if (statfs(C.data_dir, &sf) == 0)
		put(&o, end, " fs_blocks=%llu fs_bfree=%llu fs_bavail=%llu fs_bsize=%llu", (unsigned long long)sf.f_blocks,
		    (unsigned long long)sf.f_bfree, (unsigned long long)sf.f_bavail, (unsigned long long)sf.f_bsize);
	/* /proc/swaps: Used (kB) of the swapfile and of zram0 */
	if (slurp("/proc/swaps", b, sizeof(b)) > 0) {
		char *l = b;

		while (l && *l) {
			char fn[256], ty[32];
			unsigned long long sz, us;

			if (sscanf(l, "%255s %31s %llu %llu", fn, ty, &sz, &us) == 4) {
				if (!strcmp(fn, "/data/swapfile"))
					put(&o, end, " swapfile_used_kb=%llu swapfile_size_kb=%llu", us, sz);
				else if (!strcmp(fn, "/dev/zram0"))
					put(&o, end, " zram_swap_used_kb=%llu zram_swap_size_kb=%llu", us, sz);
			}
			l = strchr(l, '\n');
			if (l)
				l++;
		}
	}
	if (slurp("/sys/block/zram0/mm_stat", b, sizeof(b)) > 0) {
		unsigned long long od, cd, mu;

		if (sscanf(b, "%llu %llu %llu", &od, &cd, &mu) == 3)
			put(&o, end, " zram_orig=%llu zram_compr=%llu zram_memused=%llu", od, cd, mu);
	}
	if (slurp("/sys/kernel/debug/zswap/stored_pages", b, sizeof(b)) > 0)
		put(&o, end, " zswap_stored_pages=%lld", atoll(b));
	if (slurp("/sys/kernel/debug/zswap/pool_total_size", b, sizeof(b)) > 0)
		put(&o, end, " zswap_pool_bytes=%lld", atoll(b));
	if (slurp("/sys/kernel/debug/zswap/written_back_pages", b, sizeof(b)) > 0)
		put(&o, end, " zswap_wb_pages=%lld", atoll(b));
	/* CHILDCG: the apps' memcg, every sample of every arm, when the driver was given its directory */
	if (C.cg_dir) {
		static const char *const k[] = { "anon", "file", "shmem", "cpte", "cpted", "cpte_spill", "zswap", "zswapped",
			"pgfault", "pgmajfault", "pgsteal", "workingset_refault_anon", "cpte_disk_refault" };
		char path[256];
		unsigned i;

		snprintf(path, sizeof(path), "%s/memory.stat", C.cg_dir);
		if (slurp(path, b, sizeof(b)) > 0) {
			for (i = 0; i < sizeof(k) / sizeof(k[0]); i++) {
				char nm[64];

				snprintf(nm, sizeof(nm), "cg_%s", k[i]);
				put_kv(&o, end, nm, kv_find(b, k[i]));
			}
		}
		snprintf(path, sizeof(path), "%s/memory.current", C.cg_dir);
		if (slurp(path, b, sizeof(b)) > 0)
			put(&o, end, " cg_current=%lld", atoll(b));
	}
	if (C.arm == 4) {
		if (slurp("/sys/kernel/debug/cpte/ctab", b, sizeof(b)) > 0)
			put_kv(&o, end, "cpte_disk_entries", tok_find(b, "disk_entries"));
		/* gc_live_bytes and spill_live_bytes are printed in debugfs cpte/spill (mm/cpte_gc.c:320-324), not in
		 * cpte/stats.  The file is read only at phase edges (edge != NULL): the 30 s samples of arm 4 stay as
		 * short as the other arms' (review).  CHILDCG: also every 10th sample, for the spill_read_* counters
		 * (a run cut at the cap has no p5.end edge); the edge-only keys below stay edge-only. */
		if ((edge || sn % 10 == 0) && slurp("/sys/kernel/debug/cpte/spill", b, sizeof(b)) > 0) {
			put_kv(&o, end, "cpte_spill_read_staging", tok_find(b, "spill_read_staging"));
			put_kv(&o, end, "cpte_spill_read_disk", tok_find(b, "spill_read_disk"));
			put_kv(&o, end, "cpte_spill_reread", tok_find(b, "spill_reread"));
			put_kv(&o, end, "cpte_spill_read_err", tok_find(b, "spill_read_err"));
		}
		if (edge && slurp("/sys/kernel/debug/cpte/spill", b, sizeof(b)) > 0) {
			put_kv(&o, end, "cpte_gc_live_bytes", tok_find(b, "gc_live_bytes"));
			put_kv(&o, end, "cpte_spill_live_bytes", tok_find(b, "spill_live_bytes"));
			/* the room causes and the free segments at the edges (mm/cpte_spill.c:3667-3675,
			 * mm/cpte_gc.c:333) */
			put_kv(&o, end, "cpte_noroom_busy", tok_find(b, "noroom_busy"));
			put_kv(&o, end, "cpte_noroom_floor", tok_find(b, "noroom_floor"));
			put_kv(&o, end, "cpte_noroom_meta", tok_find(b, "noroom_meta"));
			put_kv(&o, end, "cpte_noroom_nochunk", tok_find(b, "noroom_nochunk"));
			put_kv(&o, end, "cpte_closed_floor_coming", tok_find(b, "closed_floor_coming"));
			put_kv(&o, end, "cpte_direct_reject_noroom", tok_find(b, "direct_reject_noroom"));
			put_kv(&o, end, "cpte_gc_free_segs", tok_find(b, "gc_free_segs"));
		}
		if (slurp("/sys/kernel/mm/cpte/spill/consolidator", b, sizeof(b)) > 0) {
			put_kv(&o, end, "cpte_cons_w_used", tok_find(b, "w_used_bytes"));
			put_kv(&o, end, "cpte_chunks_freed", tok_find(b, "chunks_freed"));
		}
		if (slurp("/sys/kernel/mm/cpte/spill/chunks", b, sizeof(b)) >= 0) {
			int n = 0;

			for (p = b; *p; p++)
				n += *p == '\n';
			put(&o, end, " cpte_chunks=%d", n);
		}
		if (slurp("/sys/kernel/mm/cpte/spill/free_segs", b, sizeof(b)) > 0)
			put(&o, end, " cpte_free_segs=%lld", atoll(b));
		if (slurp("/sys/kernel/mm/cpte/enabled", b, sizeof(b)) > 0)
			put(&o, end, " cpte_enabled=%lld", atoll(b));
		/* every sample: the store's counters (debugfs cpte/stats "name value" lines, mm/cpte.c:135-171,
		 * 4073), the metadata budget and the room in sysfs spill/ (one number each, mm/cpte_file.c:3720-3735), and
		 * the disk state of node 0 (debugfs cpte/disk_state, one line, mm/cpte_spill.c:3768-3779) */
		if (slurp("/sys/kernel/debug/cpte/stats", b, sizeof(b)) > 0) {
			static const char *const k[] = { "store_attempt", "store_ram", "store_commit", "store_reject_poor",
				"store_reject_alloc", "store_reject_swap", "store_reject_put",
				/* CHILDCG: the read-back and the promotion (mm/cpte.c:151-162, mm/cpte_spill.c:2425-2433, 2850-2860) */
				"fault_ok", "fault_disk", "fault_neighbour", "promote_trigger", "promote_queue_full", "promote_popped",
				"promote_walked", "promote_moved", "promote_bytes", "promote_skip_memcg", "promote_skip_margin",
				"promote_skip_state", "promote_skip_gone", "promote_skip_count", "promote_skip_loc", "promote_skip_raw",
				"promote_skip_big", "promote_abandon_zs", "promote_commit_dead", "promote_stale", "promote_memcg_gone",
				"promote_read_err", "promote_crc_err" };
			unsigned i;

			for (i = 0; i < sizeof(k) / sizeof(k[0]); i++) {
				char nm[64];

				snprintf(nm, sizeof(nm), "cpte_%s", k[i]);
				put_kv(&o, end, nm, kv_find(b, k[i]));
			}
		}
		{
			static const char *const k[] = { "meta_refused", "meta_used_bytes", "meta_budget_bytes", "fs_room",
				"attached_bytes", "ceiling_bytes" };
			unsigned i;

			for (i = 0; i < sizeof(k) / sizeof(k[0]); i++) {
				char path[96];

				snprintf(path, sizeof(path), "/sys/kernel/mm/cpte/spill/%s", k[i]);
				if (slurp(path, b, sizeof(b)) > 0)
					put(&o, end, " cpte_%s=%lld", k[i], atoll(b));
			}
		}
		if (slurp("/sys/kernel/debug/cpte/disk_state", b, sizeof(b)) > 0) {
			char w[32];

			if (!tok_word(b, "state", w, sizeof(w)))
				put(&o, end, " ds_state=%s", w);
			if (!tok_word(b, "cap", w, sizeof(w)))
				put(&o, end, " ds_cap=%s", w);
			put_tok_int(&o, end, "ds_room", b, "room");
			put_tok_int(&o, end, "ds_floor", b, "floor");
			put_tok_int(&o, end, "ds_can_grow", b, "can_grow");
			put_tok_int(&o, end, "ds_room_known", b, "room_known");
			put_tok_int(&o, end, "ds_prov", b, "prov");
			put_tok_int(&o, end, "ds_holds", b, "holds");
		}
	}
	v = held_bytes();
	put(&o, end, " held_kb=%" PRId64 " apps_alive=%d apps_started=%d killed=%" PRId64, v / 1024, apps_alive(), napps, nkilled);
	put_proc_cpu(&o, end, "kswapd_ticks", C.kswapd_pid, 0);
	put_proc_cpu(&o, end, "prov_ticks", C.prov_pid, 0);
	put_proc_cpu(&o, end, "prov_uticks", C.prov_pid, 1);
	put_proc_cpu(&o, end, "drv_ticks", getpid(), 0);
	say("%s", sbuf);
	if (C.arm == 4 && slurp("/sys/kernel/mm/cpte/spill/want", b, sizeof(b)) > 0) {
		for (p = b; *p; p++)
			if (*p == '\n')
				*p = ' ';
		say("PUBBENCH-DIAG t=%" PRIu64 " want='%s'", t, b);
	}
}

static void sample_if_due(void)
{
	uint64_t t = now_ns();

	if (t >= t_next_sample) {
		sample(NULL);
		/* next row on the 30 s grid, never a burst of catch-up rows */
		t_next_sample = t + (uint64_t)C.sample_s * 1000000000ull;
	}
}

static void edge(const char *name)
{
	say("PUBBENCH-CLK %s %" PRIu64, name, now_ns());
	sample(name);
}

enum step_rc { S_OK, S_OOM, S_STALL, S_DATAFAIL, S_DEAD, S_ERR };

static const char *step_name(enum step_rc r)
{
	static const char *const n[] = { "ok", "oom", "stall", "datafail", "dead", "err" };

	return n[r];
}

static int pending_app = -1;	/* a stalled step's app: its ack is still to come */

/* an app death is an OOM death iff the app died by signal 9 and the kernel's oom_kill counter has risen
 * above its B0 value by more than the OOM deaths seen so far (one OOM-killer victim per counter step).  Every other
 * death (any other signal, signal 9 without that rise, an exit status != 0 before C_EXIT) is APP-LOST: the app's data
 * is gone for a reason that is not the OOM killer's (cpte returns SIGBUS on several fault paths), so it is data loss,
 * never an OOM stop and never a credited M4. */
static int n_oom_deaths;
static int apps_lost;
static int last_dead_lost;	/* the latest reaped death was APP-LOST (set_stop reads it for S_DEAD) */

static void reap_account(int i, int st)
{
	int64_t rise = oom_kills() - oom_base;
	int lost = 0;

	if (WIFSIGNALED(st)) {
		apps[i].sig = WTERMSIG(st);
		nkilled++;
		say("PUBBENCH-KILLED app %d pid %d signal %d", i, (int)apps[i].pid, apps[i].sig);
		if (apps[i].sig == SIGKILL && rise > n_oom_deaths)
			n_oom_deaths++;
		else
			lost = 1;
	} else if (WIFEXITED(st) && WEXITSTATUS(st) != 0) {
		lost = 1;
	}
	last_dead_lost = lost;
	if (!lost)
		return;
	apps_lost++;
	if (WIFSIGNALED(st))
		say("PUBBENCH-APP-LOST app %d pid %d signal %d oom_rise %" PRId64 " phase %s", i, (int)apps[i].pid,
		    apps[i].sig, rise, cur_phase);
	else
		say("PUBBENCH-APP-LOST app %d pid %d exit %d oom_rise %" PRId64 " phase %s", i, (int)apps[i].pid,
		    WEXITSTATUS(st), rise, cur_phase);
}

/* Reap an app that closed its ack pipe: killed by a signal, or exited. */
static void app_gone(int i)
{
	int st = 0;
	pid_t r;

	if (!apps[i].alive)
		return;
	apps[i].alive = 0;
	close(apps[i].cmd_fd);
	close(apps[i].ack_fd);
	apps[i].cmd_fd = apps[i].ack_fd = -1;
	r = waitpid(apps[i].pid, &st, 0);
	last_dead_lost = 0;
	if (r == apps[i].pid)
		reap_account(i, st);
	if (r != apps[i].pid || !WIFSIGNALED(st))
		say("PUBBENCH-APPEXIT app %d pid %d status %d", i, (int)apps[i].pid, WIFEXITED(st) ? WEXITSTATUS(st) : -1);
}

/* host-only fault injection (inject_sig=APP:SIG:PHASE, needs nolock=1): the driver sends SIG to its child APP right
 * before it writes the first step command of phase PHASE to it.  The guest never sets nolock, so it never acts there. */
static int inj_app = -1, inj_sig, inj_phase, inj_done;

/* Send m to app i and wait for its ack.  stall_s 0: no stall rule (phase 5, draining).  Samples on the grid while
 * it waits.  The oom_kill counter is read once a second. */
static enum step_rc step(int i, const struct msg *m, struct ack *ak, int stall_s, uint64_t *ns)
{
	uint64_t t0 = now_ns(), t_last_oom = t0;
	int oom_seen = 0;

	/* injected before the command is written: sent after it, the app can finish a short step and ack first, and the
	 * death would be seen only at exit (a flaky row); sent before, the write or the ack read always sees it */
	if (inj_app == i && !inj_done && atoi(cur_phase) == inj_phase) {
		inj_done = 1;
		say("PUBBENCH-INJECT app %d signal %d phase %s", i, inj_sig, cur_phase);
		kill(apps[i].pid, inj_sig);
	}
	if (wr_full(apps[i].cmd_fd, m, sizeof(*m)) < 0) {
		app_gone(i);
		return S_DEAD;
	}
	for (;;) {
		struct pollfd pf = { .fd = apps[i].ack_fd, .events = POLLIN };
		uint64_t t = now_ns();
		int pr;

		sample_if_due();
		pr = poll(&pf, 1, 1000);
		t = now_ns();
		if (pr > 0) {
			int r = rd_full(apps[i].ack_fd, ak, sizeof(*ak));

			if (ns)
				*ns = t - t0;
			if (r <= 0) {
				app_gone(i);
				return S_DEAD;
			}
			if (ak->status == A_DATAFAIL)
				return S_DATAFAIL;
			if (ak->status == A_ERR) {
				say("PUBBENCH-APP-ERR app %d errno %" PRIu64, i, ak->aux);
				return S_ERR;
			}
			return oom_seen || oom_kills() > oom_base ? S_OOM : S_OK;
		}
		if (t - t_last_oom >= 1000000000ull) {
			t_last_oom = t;
			if (!oom_seen && oom_kills() > oom_base)
				oom_seen = 1;
		}
		if (stall_s && t - t0 > (uint64_t)stall_s * 1000000000ull) {
			if (ns)
				*ns = t - t0;
			pending_app = i;
			return oom_seen ? S_OOM : S_STALL;
		}
	}
}

/* After a stall stop, the stalled step's ack is still on its way: take it (no stall rule), so that the app's
 * pipe is in step for phase 5. */
static void drain_pending(void)
{
	struct ack ak;

	if (pending_app < 0)
		return;
	say("PUBBENCH-DRAIN app %d (waiting for the stalled step to finish)", pending_app);
	for (;;) {
		struct pollfd pf = { .fd = apps[pending_app].ack_fd, .events = POLLIN };

		sample_if_due();
		if (poll(&pf, 1, 1000) > 0) {
			if (rd_full(apps[pending_app].ack_fd, &ak, sizeof(ak)) <= 0)
				app_gone(pending_app);
			else if (ak.status == A_DATAFAIL)
				datafail = 1;
			break;
		}
	}
	pending_app = -1;
}

static int start_app(uint64_t pages)
{
	int cmd[2], ack[2], i = napps;
	char ids[16], sb[32], cs[16];
	pid_t pid;

	if (napps >= MAX_APPS)
		return -1;
	if (pipe2(cmd, O_CLOEXEC) < 0 || pipe2(ack, O_CLOEXEC) < 0)
		return -1;
	snprintf(ids, sizeof(ids), "%d", i);
	snprintf(sb, sizeof(sb), "%" PRIu64, C.s_b);
	snprintf(cs, sizeof(cs), "%d", C.case_id);
	pid = fork();
	if (pid < 0)
		return -1;
	if (pid == 0) {
		/* CHILDCG: join the apps' memcg before exec (cgroup v2: writing 0 to cgroup.procs moves the writer) */
		if (C.cg_join) {
			int jf = open(C.cg_join, O_WRONLY | O_CLOEXEC);

			if (jf < 0 || write(jf, "0", 1) != 1)
				_exit(126);
			close(jf);
		}
		/* the child's ends become fds 3 and 4; dup2 clears CLOEXEC, every other pipe end closes at exec */
		if (cmd[0] != 3 && dup2(cmd[0], 3) < 0)
			_exit(127);
		if (ack[1] != 4 && dup2(ack[1], 4) < 0)
			_exit(127);
		if (cmd[0] == 3 || ack[1] == 4) {
			int f = 3;

			fcntl(f, F_SETFD, 0);
			fcntl(4, F_SETFD, 0);
		}
		execl(self_path, self_path, "app", ids, sb, cs, (char *)NULL);
		_exit(127);
	}
	close(cmd[0]);
	close(ack[1]);
	apps[i].pid = pid;
	apps[i].cmd_fd = cmd[1];
	apps[i].ack_fd = ack[0];
	apps[i].pages = pages;
	apps[i].alive = 1;
	apps[i].filled = 0;
	napps++;
	return i;
}

static const char *stop_reason = "none";
static int stop_phase;
static int64_t m4_bytes = -1;
static uint64_t held_at_stop;
static int apps_killed_at_stop;
static uint64_t first_fill_ns;

/* A step ended with something other than S_OK: the phase stops with that reason (section 4). */
static void set_stop(int phase, enum step_rc rc, uint64_t held_before)
{
	/* a cap stop is a time bound, not a failure: an app lost in the final verify (phase 5) replaces it, without M4 */
	int over = phase == 5 && !strcmp(stop_reason, "cap") && rc == S_DEAD && last_dead_lost;

	if (rc == S_DATAFAIL)
		datafail = 1;
	if (strcmp(stop_reason, "none") && !over)
		return;
	if (over)
		m4_bytes = -1;
	switch (rc) {
	case S_OOM:
		stop_reason = "oom";
		m4_bytes = (int64_t)held_before;
		break;
	case S_DEAD:
		if (last_dead_lost) {
			stop_reason = "applost";
		} else {
			stop_reason = "oom";
			m4_bytes = (int64_t)held_before;
		}
		break;
	case S_STALL:
		stop_reason = "stall";
		break;
	case S_DATAFAIL:
		stop_reason = "datafail";
		break;
	default:
		stop_reason = "err";
	}
	stop_phase = phase;
	say("PUBBENCH-STOP phase %d reason %s held_before_bytes %" PRIu64, phase, stop_reason, held_before);
}

static int do_fill(int phase, uint64_t pages)
{
	uint64_t held0 = held_bytes(), ns = 0;
	struct msg m = { C_FILL, 0, pages, 0, 0 };
	struct ack ak;
	enum step_rc rc;
	int i = start_app(pages);

	if (i < 0) {
		say("PUBBENCH-ERR cannot start app %d: %s", napps, strerror(errno));
		set_stop(phase, S_ERR, held0);
		return -1;
	}
	m.id = (uint32_t)i;
	rc = step(i, &m, &ak, C.stall_s, &ns);
	if (rc == S_OK)
		apps[i].filled = 1;
	else if (rc == S_OOM && !apps[i].alive)
		;
	else if (rc == S_OOM)
		apps[i].filled = 1;	/* the fill finished; something else was killed */
	say("PUBBENCH-FILL %d %d %" PRIu64 " %s held_bytes %" PRIu64, phase, i, ns, step_name(rc), held_bytes());
	/* CHILDCG: the app has acked (after its exec), so its join has happened: its "0::" line must be the wanted one */
	if (C.cg_want && apps[i].alive) {
		char line[256];

		cg_line(apps[i].pid, line, sizeof(line));
		say("PUBBENCH-CG app=%d pid=%d cgroup=%s", i, (int)apps[i].pid, line);
		if (!cg_match(line, C.cg_want)) {
			say("SETUP-FAIL: pubbench cgroup: app %d pid %d cgroup '%s', want '0::%s'", i, (int)apps[i].pid, line,
			    C.cg_want);
			cg_failed = 1;
			return -1;
		}
	}
	if (rc != S_OK) {
		set_stop(phase, rc, held0);
		return -1;
	}
	return i;
}

/* seeded rank order of the live apps: sort key h(s_b, "perm", app) */
static int zipf_pick(int last)
{
	int live[MAX_APPS], key_ord[MAX_APPS], n = 0, i, j, pick = -1, tries;
	double tot = 0, w;
	uint64_t key[MAX_APPS];

	for (i = 0; i < napps; i++)
		if (apps[i].alive && apps[i].filled) {
			live[n] = i;
			key[n] = pg_h4(C.s_b, (uint64_t)i, 0, 0x7065726du);	/* "perm" */
			key_ord[n] = n;
			n++;
		}
	if (n == 0)
		return -1;
	for (i = 1; i < n; i++) {	/* insertion sort of indices by key: rank = position */
		int x = key_ord[i];

		for (j = i - 1; j >= 0 && key[key_ord[j]] > key[x]; j--)
			key_ord[j + 1] = key_ord[j];
		key_ord[j + 1] = x;
	}
	for (i = 0; i < n; i++)
		tot += 1.0 / (i + 1);
	for (tries = 0; tries < 64; tries++) {
		double u = (double)(pg_rng_next(&ord) >> 11) / 9007199254740992.0 * tot;

		w = 0;
		pick = live[key_ord[n - 1]];
		for (i = 0; i < n; i++) {
			w += 1.0 / (i + 1);
			if (u < w) {
				pick = live[key_ord[i]];
				break;
			}
		}
		if (pick != last || n == 1)
			return pick;
	}
	return pick;
}

static uint64_t sw_index;
static int last_switch_app = -1;

/* one switch to a seeded app; returns the step result */
static enum step_rc do_switch(int phase, int idx)
{
	int a = zipf_pick(last_switch_app);
	uint64_t win, off, held0 = held_bytes(), ns = 0;
	struct msg m;
	struct ack ak;
	enum step_rc rc;

	if (a < 0)
		return S_ERR;
	last_switch_app = a;
	win = apps[a].pages / 4;
	off = pg_h4(C.s_b, (uint64_t)a, sw_index, PG_TAG_OFF) % (apps[a].pages - win + 1);
	m = (struct msg){ C_SWITCH, (uint32_t)a, off, win, sw_index };
	sw_index++;
	rc = step(a, &m, &ak, C.stall_s, &ns);
	say("PUBBENCH-SWITCH %d %d %d %" PRIu64 "%s", phase, idx, a, ns, rc == S_OK ? "" : rc == S_OOM ? " oom" : rc == S_STALL ? " stall" : rc == S_DEAD ? " dead" : " err");
	if (rc != S_OK)
		set_stop(phase, rc, held0);
	return rc;
}

static int poll_deaths(void)
{
	int i, n = 0;

	for (i = 0; i < napps; i++) {
		int st;

		if (apps[i].alive && waitpid(apps[i].pid, &st, WNOHANG) == apps[i].pid) {
			apps[i].alive = 0;
			n++;
			reap_account(i, st);
		}
	}
	return n;
}

static int phase_on(int p)
{
	return (C.phases >> p) & 1;
}

static void sleep_until_sampling(uint64_t until_ns)
{
	for (;;) {
		uint64_t t = now_ns(), wake = until_ns;
		struct timespec ts;

		sample_if_due();
		if (t >= until_ns)
			return;
		if (t_next_sample < wake)
			wake = t_next_sample;
		ts.tv_sec = (time_t)(wake / 1000000000ull);
		ts.tv_nsec = (long)(wake % 1000000000ull);
		clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &ts, NULL);
	}
}

static void opt_u64(const char *k, const char *v, const char *name, uint64_t *dst)
{
	if (!strcmp(k, name))
		*dst = strtoull(v, NULL, 10);
}

static void opt_int(const char *k, const char *v, const char *name, int *dst)
{
	if (!strcmp(k, name))
		*dst = atoi(v);
}

static void opt_dbl(const char *k, const char *v, const char *name, double *dst)
{
	if (!strcmp(k, name))
		*dst = atof(v);
}

static int drive(int argc, char **argv)
{
	const char *case_name = "main", *phases = NULL;
	uint64_t app_mb = 256, memtotal_kb = 0, fill_pages_target;
	uint64_t t_p5_0, p5_bytes = 0, p5_pages = 0, t_start, memavail_kb = 0;
	char b[32768];
	int i, k, pi, a_arg, memavail_set = 0, apps_fill_n;
	enum step_rc rc;
	int ph_n;

	memset(&C, 0, sizeof(C));
	C.arm = 1;
	C.master = 20261223;
	C.fill_x = 2.0;
	C.cap_x = 12.0;
	C.b_frac = 0.85;
	C.n_switch = 200;
	C.add_sw = 2;
	C.idle_s = 1800;
	C.stall_s = 60;
	C.sample_s = 30;
	C.data_dir = "/data";
	self_path = "/test/pubgen";
	for (a_arg = 2; a_arg < argc; a_arg++) {
		char *eq = strchr(argv[a_arg], '='), key[64];

		if (!eq || (size_t)(eq - argv[a_arg]) >= sizeof(key)) {
			fprintf(stderr, "pubgen drive: bad argument %s\n", argv[a_arg]);
			return 2;
		}
		memcpy(key, argv[a_arg], (size_t)(eq - argv[a_arg]));
		key[eq - argv[a_arg]] = 0;
		eq++;
		opt_int(key, eq, "arm", &C.arm);
		opt_u64(key, eq, "seed", &C.master);
		opt_u64(key, eq, "block", &C.block);
		opt_u64(key, eq, "app_mb", &app_mb);
		opt_u64(key, eq, "memtotal_kb", &memtotal_kb);
		opt_dbl(key, eq, "fill_x", &C.fill_x);
		opt_dbl(key, eq, "cap_x", &C.cap_x);
		opt_dbl(key, eq, "b_frac", &C.b_frac);
		opt_int(key, eq, "switches", &C.n_switch);
		opt_int(key, eq, "add_sw", &C.add_sw);
		opt_int(key, eq, "idle_s", &C.idle_s);
		opt_int(key, eq, "stall_s", &C.stall_s);
		opt_int(key, eq, "sample_s", &C.sample_s);
		opt_int(key, eq, "nolock", &C.nolock);
		if (!strcmp(key, "case"))
			case_name = eq;
		if (!strcmp(key, "phases"))
			phases = eq;
		if (!strcmp(key, "data_dir"))
			C.data_dir = eq;
		if (!strcmp(key, "self"))
			self_path = eq;
		if (!strcmp(key, "cg_join"))
			C.cg_join = eq;
		if (!strcmp(key, "cg_want"))
			C.cg_want = eq;
		if (!strcmp(key, "cg_dir"))
			C.cg_dir = eq;
		if (!strcmp(key, "prov_pid"))
			C.prov_pid = atoi(eq);
		if (!strcmp(key, "inject_sig") && sscanf(eq, "%d:%d:%d", &inj_app, &inj_sig, &inj_phase) != 3) {
			fprintf(stderr, "pubgen drive: inject_sig wants APP:SIG:PHASE\n");
			return 2;
		}
		if (!strcmp(key, "memavail_kb")) {
			memavail_kb = strtoull(eq, NULL, 10);
			memavail_set = 1;
		}
	}
	C.case_id = pg_case_id(case_name);
	if (C.case_id < 0) {
		fprintf(stderr, "pubgen drive: unknown case %s\n", case_name);
		return 2;
	}
	C.mix = pg_case_mix(C.case_id);
	C.s_b = pg_workload_seed(C.master, C.case_id, C.block);
	C.app_pages = app_mb * 1048576ull / PG_PAGE;
	if (!phases)
		phases = C.case_id == PG_CASE_SMOKE ? "1,5" : C.case_id == PG_CASE_B ? "1,2,4,5" : "1,2,3,4,5";
	if (C.case_id == PG_CASE_B && C.idle_s == 1800)
		C.idle_s = 900;
	for (i = 0; phases[i]; i++)
		if (phases[i] >= '1' && phases[i] <= '5')
			C.phases |= 1u << (phases[i] - '0');

	signal(SIGPIPE, SIG_IGN);
	if (inj_app >= 0) {
		struct rlimit nocore = { 0, 0 };

		if (!C.nolock) {
			say("PUBBENCH-ERR inject_sig needs nolock=1");
			return 2;
		}
		setrlimit(RLIMIT_CORE, &nocore);	/* an injected SIGBUS must not leave a core file on the host */
	}
	if (!C.nolock) {
		if (mlockall(MCL_CURRENT | MCL_FUTURE) < 0)
			say("PUBBENCH-WARN mlockall failed: %s", strerror(errno));
		i = open("/proc/self/oom_score_adj", O_WRONLY);
		if (i >= 0) {
			if (write(i, "-1000", 5) < 0)
				say("PUBBENCH-WARN oom_score_adj -1000 failed: %s", strerror(errno));
			close(i);
		}
	}
	if (slurp("/proc/meminfo", b, sizeof(b)) > 0) {
		if (!memtotal_kb)
			memtotal_kb = (uint64_t)kv_find(b, "MemTotal");
		if (!memavail_set)
			memavail_kb = (uint64_t)kv_find(b, "MemAvailable");
	}
	C.memtotal_kb = memtotal_kb;
	/* kswapd0's pid, found once (the only /proc scan; the sampler itself reads fixed paths) */
	{
		char path[64], cm[64];

		for (k = 2; k < 400 && !C.kswapd_pid; k++) {
			snprintf(path, sizeof(path), "/proc/%d/comm", k);
			if (slurp(path, cm, sizeof(cm)) > 0 && !strncmp(cm, "kswapd0", 7))
				C.kswapd_pid = k;
		}
	}
	oom_base = oom_kills();
	pg_rng_seed(&ord, pg_h4(C.s_b, 0, 0, 0x6f726465u));	/* "orde" */
	say("PUBBENCH-SEED master %" PRIu64 " case %s case_id %d block %" PRIu64 " s_b %" PRIu64, C.master, case_name,
	    C.case_id, C.block, C.s_b);
	say("PUBBENCH-CONFIG arm=%d case=%s memtotal_kb=%" PRIu64 " memavail_kb=%" PRIu64 " app_mb=%" PRIu64
	    " fill_x=%.2f cap_x=%.2f switches=%d add_sw=%d idle_s=%d stall_s=%d sample_s=%d phases=%s prov_pid=%d kswapd_pid=%d oom_base=%" PRId64 " mix=%u/%u/%u/%u",
	    C.arm, case_name, C.memtotal_kb, memavail_kb, app_mb, C.fill_x, C.cap_x, C.n_switch, C.add_sw, C.idle_s,
	    C.stall_s, C.sample_s, phases, (int)C.prov_pid, (int)C.kswapd_pid, oom_base, C.mix.z, C.mix.e, C.mix.h, C.mix.i);

	/* CHILDCG: with a join configured the driver itself must not be in the apps' memcg */
	if (C.cg_join && C.cg_want) {
		char line[256];

		cg_line(getpid(), line, sizeof(line));
		say("PUBBENCH-CG driver pid %d cgroup=%s", (int)getpid(), line);
		if (cg_match(line, C.cg_want)) {
			say("SETUP-FAIL: pubbench cgroup: driver pid %d cgroup '%s' is in the apps' memcg", (int)getpid(), line);
			return 4;
		}
	}

	t_start = now_ns();
	t_next_sample = t_start + (uint64_t)C.sample_s * 1000000000ull;
	cur_phase = "0";
	edge("B0");

	/* ---- phase 1: fill to fill_x x MemTotal (case B: b_frac x MemAvailable at B0, the last app smaller) ---- */
	if (C.case_id == PG_CASE_B)
		fill_pages_target = (uint64_t)((double)memavail_kb * 1024.0 * C.b_frac) / PG_PAGE;
	else
		fill_pages_target = (uint64_t)((double)C.memtotal_kb * 1024.0 * C.fill_x) / PG_PAGE;
	apps_fill_n = (int)((fill_pages_target + C.app_pages - 1) / C.app_pages);
	cur_phase = "1";
	if (phase_on(1)) {
		uint64_t have = 0;

		edge("p1.start");
		for (i = 0; i < apps_fill_n && have < fill_pages_target; i++) {
			uint64_t pages = C.app_pages;

			if (C.case_id == PG_CASE_B && fill_pages_target - have < pages)
				pages = fill_pages_target - have;
			if (do_fill(1, pages) < 0) {
				if (cg_failed)
					return 4;
				break;
			}
			have += pages;
			sample_if_due();
		}
		held_at_stop = held_bytes();
		say("PUBBENCH-P1 apps %d held_bytes %" PRIu64 " target_pages %" PRIu64 " have_pages %" PRIu64, napps,
		    held_bytes(), fill_pages_target, have);
		drain_pending();
		edge("p1.end");
	}
	/* a stop in phase 1 or 2 goes on to phase 4 (section 4) */

	/* ---- phase 2: switches ---- */
	if (phase_on(2) && !strcmp(stop_reason, "none")) {
		cur_phase = "2";
		edge("p2.start");
		for (i = 0; i < C.n_switch; i++) {
			rc = do_switch(2, i);
			if (rc != S_OK)
				break;
			sample_if_due();
		}
		drain_pending();
		edge("p2.end");
	}

	/* ---- phase 3: add ---- */
	if (phase_on(3) && !strcmp(stop_reason, "none")) {
		uint64_t cap = (uint64_t)((double)C.memtotal_kb * 1024.0 * C.cap_x);

		cur_phase = "3";
		edge("p3.start");
		for (;;) {
			uint64_t held0 = held_bytes();
			int a;

			if (held0 >= cap) {
				stop_reason = "cap";
				stop_phase = 3;
				m4_bytes = (int64_t)held0;
				say("PUBBENCH-STOP phase 3 reason cap held_before_bytes %" PRIu64, held0);
				break;
			}
			a = do_fill(3, C.app_pages);
			if (a < 0) {
				if (cg_failed)
					return 4;
				break;
			}
			for (k = 0; k < C.add_sw; k++) {
				rc = do_switch(3, k);
				if (rc != S_OK)
					break;
			}
			if (strcmp(stop_reason, "none"))
				break;
			if (held_bytes() >= cap) {
				stop_reason = "cap";
				stop_phase = 3;
				m4_bytes = (int64_t)held_bytes();
				say("PUBBENCH-STOP phase 3 reason cap held_before_bytes %" PRIu64, held_bytes());
				break;
			}
		}
		drain_pending();
		poll_deaths();
		held_at_stop = held_bytes();
		edge("p3.end");
	}
	poll_deaths();
	apps_killed_at_stop = (int)nkilled;

	/* ---- phase 4: idle ---- */
	if (phase_on(4)) {
		cur_phase = "4";
		edge("p4.start");
		sleep_until_sampling(now_ns() + (uint64_t)C.idle_s * 1000000000ull);
		edge("p4.end");
	}

	/* ---- phase 5: final verify, app by app in seeded order ---- */
	if (phase_on(5)) {
		int order[MAX_APPS], n = 0;
		uint64_t key[MAX_APPS];

		cur_phase = "5";
		drain_pending();
		poll_deaths();
		edge("p5.start");
		t_p5_0 = now_ns();
		for (i = 0; i < napps; i++)
			if (apps[i].alive && apps[i].filled) {
				order[n] = i;
				key[i] = pg_h4(C.s_b, (uint64_t)i, 0, 0x76726679u);	/* "vrfy" */
				n++;
			}
		for (pi = 1; pi < n; pi++) {	/* sort by key */
			int x = order[pi], j;

			for (j = pi - 1; j >= 0 && key[order[j]] > key[x]; j--)
				order[j + 1] = order[j];
			order[j + 1] = x;
		}
		ph_n = n;
		for (pi = 0; pi < ph_n; pi++) {
			struct msg m = { C_VERIFY, (uint32_t)order[pi], 0, 0, 0 };
			struct ack ak = { 0, 0, 0, 0 };
			uint64_t ns = 0;

			rc = step(order[pi], &m, &ak, 0, &ns);
			if (rc == S_OK || rc == S_OOM) {
				p5_bytes += ak.pages * PG_PAGE;
				p5_pages += ak.pages;
			}
			say("PUBBENCH-VERIFY %d %d %" PRIu64 " %s pages %" PRIu64, pi, order[pi], ns, step_name(rc), ak.pages);
			if (rc == S_DATAFAIL) {
				datafail = 1;
				break;
			}
			if (rc == S_DEAD) {
				if (last_dead_lost)
					set_stop(5, rc, 0);	/* lost data, not a note; the other apps are still verified */
				else
					say("PUBBENCH-NOTE app %d died during the final verify (OOM victim)", order[pi]);
			}
		}
		edge("p5.end");
		say("PUBBENCH-P5 bytes %" PRIu64 " pages %" PRIu64 " ns %" PRIu64, p5_bytes, p5_pages, now_ns() - t_p5_0);
	}

	{
		struct msg m = { C_EXIT, 0, 0, 0, 0 };

		for (i = 0; i < napps; i++) {
			if (apps[i].alive)
				(void)wr_full(apps[i].cmd_fd, &m, sizeof(m));
		}
		for (i = 0; i < napps; i++)
			if (apps[i].alive)
				app_gone(i);
	}
	/* RESPLIT8-EQUIV: the spill write errors of the whole run, read once at its end (after phase 5 or the stop,
	 * every app gone), whichever way the run ended.  write_err is the first line of debugfs cpte/spill (mm/cpte_spill.c
	 * cpte_spill_show, both cuts of the series alike); a run that cannot read it prints no line, and
	 * the report then says UNKNOWN, never ok.  Arm 4 only: the other arms have no cpte. */
	if (C.arm == 4) {
		char wb[4096];
		int64_t werr = -1;

		if (slurp("/sys/kernel/debug/cpte/spill", wb, sizeof(wb)) > 0)
			werr = tok_find(wb, "write_err");
		if (werr >= 0)
			say("PUBBENCH-SPILL-WERR %" PRId64, werr);
	}
	say("PUBBENCH-RESULT arm=%d case=%s block=%" PRIu64 " s_b=%" PRIu64 " stop=%s stop_phase=%d datafail=%d oom_kills=%" PRId64
	    " apps_started=%d apps_killed=%" PRId64 " apps_lost=%d memtotal_kb=%" PRIu64 " held_stop_bytes=%" PRIu64
	    " m4_bytes=%" PRId64 " p5_bytes=%" PRIu64 " total_ns=%" PRIu64,
	    C.arm, case_name, C.block, C.s_b, stop_reason, stop_phase, datafail, oom_kills() - oom_base, napps, nkilled,
	    apps_lost, C.memtotal_kb, held_at_stop, m4_bytes, p5_bytes, now_ns() - t_start);
	(void)apps_killed_at_stop;
	(void)first_fill_ns;
	return datafail ? 3 : 0;
}

/* ------------------------------------------------------------------ small modes */

#define GIB (1024ull * 1024 * 1024)
#define CHUNK (256ull * 1024 * 1024)

static int do_statfs(const char *path)
{
	struct statfs sf;
	uint64_t total, avail, floor_b, room;

	if (statfs(path, &sf) < 0) {
		fprintf(stderr, "statfs %s: %s\n", path, strerror(errno));
		return 1;
	}
	total = (uint64_t)sf.f_blocks * (uint64_t)sf.f_bsize;
	avail = (uint64_t)sf.f_bavail * (uint64_t)sf.f_bsize;
	floor_b = total / 20 > 2 * GIB ? total / 20 : 2 * GIB;
	room = avail > floor_b ? (avail - floor_b) / CHUNK * CHUNK : 0;
	/* A1.1: SWAP_BYTES = floor((f_bavail x bsize - max(f_blocks x bsize / 20, 2 GiB)) / 256 MiB) x 256 MiB */
	printf("PUBBENCH-STATFS path=%s f_blocks=%llu f_bfree=%llu f_bavail=%llu bsize=%llu swap_bytes=%llu swap_mib=%llu\n",
	       path, (unsigned long long)sf.f_blocks, (unsigned long long)sf.f_bfree, (unsigned long long)sf.f_bavail,
	       (unsigned long long)sf.f_bsize, (unsigned long long)room, (unsigned long long)(room >> 20));
	return 0;
}

static int do_fallocate(const char *path, uint64_t bytes)
{
	int fd = open(path, O_CREAT | O_EXCL | O_WRONLY, 0600);

	if (fd < 0) {
		fprintf(stderr, "open %s: %s\n", path, strerror(errno));
		return 1;
	}
	if (posix_fallocate(fd, 0, (off_t)bytes) != 0) {
		fprintf(stderr, "fallocate %s %" PRIu64 ": %s\n", path, bytes, strerror(errno));
		return 1;
	}
	close(fd);
	return 0;
}

/* pubgen vdaline DISKSTATS INFLIGHT: the vda keys vda_sample gives for these two files (host-only test); a missing
 * INFLIGHT is an absent file, as in a guest without /sys/block/vda/inflight. */
static int vdaline(const char *diskstats, const char *inflight)
{
	static char b[65536], inf[128];
	char out[1024], *o = out;

	if (slurp(diskstats, b, sizeof(b)) <= 0) {
		fprintf(stderr, "vdaline: cannot read %s\n", diskstats);
		return 1;
	}
	vda_sample(&o, out + sizeof(out), b, slurp(inflight, inf, sizeof(inf)) > 0 ? inf : NULL);
	*o = 0;
	printf("%s\n", out);
	return 0;
}

int main(int argc, char **argv)
{
	setvbuf(stdout, NULL, _IOLBF, 0);
	if (argc >= 2 && !strcmp(argv[1], "drive"))
		return drive(argc, argv);
	if (argc == 5 && !strcmp(argv[1], "app"))
		return app_main((uint32_t)atoi(argv[2]), strtoull(argv[3], NULL, 10), atoi(argv[4]));
	if (argc == 4 && !strcmp(argv[1], "fallocate"))
		return do_fallocate(argv[2], strtoull(argv[3], NULL, 10));
	if (argc == 3 && !strcmp(argv[1], "statfs"))
		return do_statfs(argv[2]);
	if (argc == 4 && !strcmp(argv[1], "vdaline"))
		return vdaline(argv[2], argv[3]);
	if (argc == 4 && !strcmp(argv[1], "cgcheck"))
		return do_cgcheck(argv[2], argv[3]);
	fprintf(stderr, "usage: pubgen drive KEY=VALUE... | app ID S_B CASE | fallocate PATH BYTES | statfs PATH | cgcheck PID WANT | vdaline DISKSTATS INFLIGHT\n");
	return 2;
}
