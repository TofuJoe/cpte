// SPDX-License-Identifier: GPL-2.0-only
/* latb: QD1 O_DIRECT latency probe.  latb FILE MODE BS SECONDS [SIZE_MIB]
 * MODE: randread | randwrite | seqwrite | seqwrite1.  Prints count, mean, p50, p99, p99.9, max (us), MiB/s.
 * seqwrite1 (write gate): one sequential pass over SIZE_MIB, then stop (or at SECONDS, whichever
 * comes first); FILE may be empty (the writes extend it).  The other modes are unchanged.
 * (pubbench.py probe): MODE busy | burst, FILE and BS ignored, SECONDS as above, pinned to CPU 0: busy spins the whole
 * time; burst spins 1 ms at the start of every 100 ms.  Prints one PROBE-LOAD line. */
#define _GNU_SOURCE
#include <fcntl.h>
#include <sched.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <sys/stat.h>
#include <sys/ioctl.h>
#include <linux/fs.h>

static double now_us(void)
{
	struct timespec t;

	clock_gettime(CLOCK_MONOTONIC, &t);
	return t.tv_sec * 1e6 + t.tv_nsec / 1e3;
}

static int cmp(const void *a, const void *b)
{
	double x = *(const double *)a, y = *(const double *)b;

	return x < y ? -1 : x > y;
}

static double spin_until_us(double end)
{
	double t;

	do
		t = now_us();
	while (t < end);
	return t;
}

/* the probe loads: one thread on vCPU 0 */
static int load_mode(const char *mode, double secs)
{
	cpu_set_t set;
	int burst = strcmp(mode, "burst") == 0;
	double t0, end, next;
	unsigned long long n = 0;

	CPU_ZERO(&set);
	CPU_SET(0, &set);
	if (sched_setaffinity(0, sizeof(set), &set)) {
		perror("sched_setaffinity");
		return 1;
	}
	t0 = now_us();
	end = t0 + secs * 1e6;
	if (!burst) {
		spin_until_us(end);
		printf("PROBE-LOAD busy cpu=0 secs=%.2f\n", (now_us() - t0) / 1e6);
		return 0;
	}
	for (next = t0; next < end; next += 100000) {
		struct timespec ts;
		double now = now_us();

		if (next > now) {
			/* sleep to the start of the period (absolute, so a late wake-up does not shift the next one) */
			clock_gettime(CLOCK_MONOTONIC, &ts);
			double add = next - now;

			ts.tv_sec += (long)(add / 1e6);
			ts.tv_nsec += (long)((add - (long)(add / 1e6) * 1e6) * 1e3);
			if (ts.tv_nsec >= 1000000000L) {
				ts.tv_sec++;
				ts.tv_nsec -= 1000000000L;
			}
			clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &ts, NULL);
		}
		spin_until_us(now_us() + 1000);
		n++;
	}
	printf("PROBE-LOAD burst cpu=0 secs=%.2f bursts=%llu\n", (now_us() - t0) / 1e6, n);
	return 0;
}

int main(int argc, char **argv)
{
	if (argc < 5) {
		fprintf(stderr, "usage: latb FILE MODE BS SECONDS [SIZE_MIB]\n");
		return 2;
	}
	const char *mode = argv[2];

	if (strcmp(mode, "busy") == 0 || strcmp(mode, "burst") == 0)
		return load_mode(mode, atof(argv[4]));
	size_t bs = strtoul(argv[3], NULL, 0);
	double secs = atof(argv[4]);
	int once = strcmp(mode, "seqwrite1") == 0;
	int wr = strcmp(mode, "randread") != 0, seq = once || strcmp(mode, "seqwrite") == 0;
	int fd = open(argv[1], (wr ? O_RDWR : O_RDONLY) | O_DIRECT);

	if (fd < 0) {
		perror("open");
		return 1;
	}
	unsigned long long size;
	struct stat st;

	fstat(fd, &st);
	if (S_ISBLK(st.st_mode))
		ioctl(fd, BLKGETSIZE64, &size);
	else
		size = st.st_size;
	if (argc > 5)
		size = strtoull(argv[5], NULL, 0) << 20;
	unsigned long long nblk = size / bs;

	if (nblk == 0) {
		fprintf(stderr, "latb: size %llu is below one block of %zu\n", size, bs);
		return 1;
	}
	void *buf;

	if (posix_memalign(&buf, 4096, bs))
		return 1;
	for (size_t i = 0; i < bs; i++)
		((unsigned char *)buf)[i] = rand();
	size_t cap = 2000000, n = 0;
	double *lat = malloc(cap * sizeof(*lat));
	srand(12345);
	double t0 = now_us(), end = t0 + secs * 1e6;
	unsigned long long pos = 0;

	while (n < cap) {
		unsigned long long blk = seq ? pos++ % nblk :
			(((unsigned long long)rand() << 31) ^ rand()) % nblk;
		double a = now_us();
		ssize_t r = wr ? pwrite(fd, buf, bs, blk * bs) : pread(fd, buf, bs, blk * bs);
		double b = now_us();

		if (r != (ssize_t)bs) {
			perror("io");
			return 1;
		}
		lat[n++] = b - a;
		if (b >= end || (once && pos == nblk))
			break;
	}
	double tot = now_us() - t0, sum = 0;

	for (size_t i = 0; i < n; i++)
		sum += lat[i];
	qsort(lat, n, sizeof(*lat), cmp);
	printf("LATB %s bs=%zu n=%zu mean=%.1f p50=%.1f p99=%.1f p999=%.1f max=%.1f us MiBps=%.1f\n",
	       mode, bs, n, sum / n, lat[n / 2], lat[(size_t)(n * 0.99)], lat[(size_t)(n * 0.999)],
	       lat[n - 1], n * (double)bs / tot / 1.048576);
	return 0;
}
