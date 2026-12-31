// SPDX-License-Identifier: GPL-2.0
/*
 * pubgen-selftest: host-only check of the PUBBENCH page generator (pubbench-DESIGN.md section 3, plan R1).
 *
 *   build: gcc -std=c11 -Wall -Wextra -Werror -O2 -o pubgen-selftest pubgen-selftest.c -llz4 -lzstd
 *   run:   ./pubgen-selftest
 *
 * 1. Per class, 10000 pages at zstd level 3 and lz4 default, each page compressed on its own (as a swap
 *    store would): the ratios must lie in the bands of section 3.  Z must be all zero.
 * 2. Two runs with the same seed give byte-equal output (sha256 of 1000 pages per class); another seed differs.
 * 3. Counter-case: one flipped byte (page 777, byte 1234) of an E page and of an I page makes pg_verify return
 *    the mismatch (app, page, version, class); an unflipped buffer passes.
 * 4. Per-mix aggregate ratios (main, A), Z counted as 0 B.
 * Prints one "SELFTEST-ROW ..." line per check and "PUBGEN-SELFTEST: PASS" or "PUBGEN-SELFTEST: FAIL n".
 */
#define _GNU_SOURCE
#include <lz4.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <zstd.h>

#include "../tests/pubbench/pubgen-gen.h"

#define NPAGES 10000
#define NHASH 1000

static int fails;

static void check(int ok, const char *fmt, ...) __attribute__((format(printf, 2, 3)));
static void check(int ok, const char *fmt, ...)
{
	va_list ap;

	va_start(ap, fmt);
	printf("SELFTEST-ROW %s ", ok ? "ok  " : "FAIL");
	vprintf(fmt, ap);
	printf("\n");
	va_end(ap);
	if (!ok)
		fails++;
}

/* --- sha256 (FIPS 180-4), for the determinism check --- */
struct sha {
	uint32_t h[8];
	uint8_t buf[64];
	uint64_t len;
	unsigned n;
};

static const uint32_t K[64] = {
	0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
	0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
	0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
	0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
	0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
	0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
	0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
	0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2
};

static uint32_t ror(uint32_t x, int k)
{
	return (x >> k) | (x << (32 - k));
}

static void sha_block(struct sha *s, const uint8_t *p)
{
	uint32_t w[64], a, b, c, d, e, f, g, h;
	int i;

	for (i = 0; i < 16; i++)
		w[i] = (uint32_t)p[4 * i] << 24 | (uint32_t)p[4 * i + 1] << 16 | (uint32_t)p[4 * i + 2] << 8 | p[4 * i + 3];
	for (i = 16; i < 64; i++) {
		uint32_t s0 = ror(w[i - 15], 7) ^ ror(w[i - 15], 18) ^ (w[i - 15] >> 3);
		uint32_t s1 = ror(w[i - 2], 17) ^ ror(w[i - 2], 19) ^ (w[i - 2] >> 10);

		w[i] = w[i - 16] + s0 + w[i - 7] + s1;
	}
	a = s->h[0]; b = s->h[1]; c = s->h[2]; d = s->h[3];
	e = s->h[4]; f = s->h[5]; g = s->h[6]; h = s->h[7];
	for (i = 0; i < 64; i++) {
		uint32_t t1 = h + (ror(e, 6) ^ ror(e, 11) ^ ror(e, 25)) + ((e & f) ^ (~e & g)) + K[i] + w[i];
		uint32_t t2 = (ror(a, 2) ^ ror(a, 13) ^ ror(a, 22)) + ((a & b) ^ (a & c) ^ (b & c));

		h = g; g = f; f = e; e = d + t1; d = c; c = b; b = a; a = t1 + t2;
	}
	s->h[0] += a; s->h[1] += b; s->h[2] += c; s->h[3] += d;
	s->h[4] += e; s->h[5] += f; s->h[6] += g; s->h[7] += h;
}

static void sha_init(struct sha *s)
{
	static const uint32_t iv[8] = { 0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
					0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19 };

	memcpy(s->h, iv, sizeof(iv));
	s->len = 0;
	s->n = 0;
}

static void sha_update(struct sha *s, const uint8_t *p, size_t n)
{
	s->len += n;
	while (n--) {
		s->buf[s->n++] = *p++;
		if (s->n == 64) {
			sha_block(s, s->buf);
			s->n = 0;
		}
	}
}

static void sha_hex(struct sha *s, char out[65])
{
	uint64_t bits = s->len * 8;
	uint8_t pad = 0x80, z = 0, lb[8];
	int i;

	sha_update(s, &pad, 1);
	while (s->n != 56)
		sha_update(s, &z, 1);
	for (i = 0; i < 8; i++)
		lb[i] = (uint8_t)(bits >> (56 - 8 * i));
	sha_update(s, lb, 8);
	for (i = 0; i < 8; i++)
		snprintf(out + 8 * i, 9, "%08x", s->h[i]);
}

/* sha256 of NHASH pages of class cls, app 3, seed s_b, versions 0 and 1 */
static void class_hash(uint64_t s_b, enum pg_class cls, char out[65])
{
	struct pg_app a;
	struct sha s;
	uint8_t pg[PG_PAGE];
	int i;

	pg_app_init(&a, s_b, 3);
	sha_init(&s);
	for (i = 0; i < NHASH; i++) {
		pg_make(&a, cls, (uint64_t)i, (uint8_t)(i & 1), pg);
		sha_update(&s, pg, PG_PAGE);
	}
	sha_hex(&s, out);
}

static const char *cname[] = { "Z", "E", "H", "I" };

int main(void)
{
	const uint64_t master = 20261223;
	uint64_t s_b = pg_workload_seed(master, PG_CASE_MAIN, 0);
	struct pg_app a;
	double zr[4] = { 0 }, lr[4] = { 0 };
	uint8_t pg[PG_PAGE];
	size_t zbound = ZSTD_compressBound(PG_PAGE);
	size_t lbound = (size_t)LZ4_compressBound(PG_PAGE);
	uint8_t *cb = malloc(zbound > lbound ? zbound : lbound);
	int c;

	if (!cb)
		return 1;
	printf("seed: master %llu case main block 0 -> s_b %llu\n", (unsigned long long)master, (unsigned long long)s_b);
	pg_app_init(&a, s_b, 5);

	/* 1. ratio bands */
	for (c = 0; c < 4; c++) {
		uint64_t zt = 0, lt = 0, raw = 0;
		int i, nonzero = 0;

		for (i = 0; i < NPAGES; i++) {
			size_t z, l;
			unsigned j;

			pg_make(&a, (enum pg_class)c, (uint64_t)i, 0, pg);
			for (j = 0; j < PG_PAGE; j++)
				nonzero |= pg[j] != 0;
			z = ZSTD_compress(cb, zbound, pg, PG_PAGE, 3);
			l = (size_t)LZ4_compress_default((const char *)pg, (char *)cb, PG_PAGE, (int)lbound);
			if (ZSTD_isError(z) || !l) {
				check(0, "class %s page %d: compressor error", cname[c], i);
				return 1;
			}
			zt += z;
			lt += l;
			raw += PG_PAGE;
		}
		zr[c] = c == PG_Z ? 0 : (double)raw / zt;
		lr[c] = c == PG_Z ? 0 : (double)raw / lt;
		switch (c) {
		case PG_Z:
			check(!nonzero, "class Z: all %d pages zero (nonzero seen: %d)", NPAGES, nonzero);
			break;
		case PG_E:
			check(zr[c] >= 8 && lr[c] >= 5, "class E: zstd %.2f (want >= 8) lz4 %.2f (want >= 5)", zr[c], lr[c]);
			break;
		case PG_H:
			check(zr[c] >= 1.6 && zr[c] <= 2.5 && lr[c] >= 1.4 && lr[c] <= 2.2,
			      "class H: zstd %.2f (want 1.6-2.5) lz4 %.2f (want 1.4-2.2)", zr[c], lr[c]);
			break;
		case PG_I:
			check(zr[c] <= 1.01 && lr[c] <= 1.01, "class I: zstd %.3f lz4 %.3f (want <= 1.01 both)", zr[c], lr[c]);
			break;
		}
	}

	/* 4. per-mix aggregate, Z = 0 B */
	for (c = 0; c < 2; c++) {
		struct pg_mix m = pg_case_mix(c ? PG_CASE_A : PG_CASE_MAIN);
		double f[4] = { m.z / 100.0, m.e / 100.0, m.h / 100.0, m.i / 100.0 };
		double zb = 0, lb = 0;
		int k;

		for (k = 1; k < 4; k++) {
			zb += f[k] / zr[k];
			lb += f[k] / lr[k];
		}
		printf("SELFTEST-ROW info mix %s (Z/E/H/I %u/%u/%u/%u): aggregate zstd %.2fx lz4 %.2fx (Z counted as 0 B)\n",
		       c ? "A" : "main", m.z, m.e, m.h, m.i, zb > 0 ? 1 / zb : 0.0, lb > 0 ? 1 / lb : 0.0);
	}

	/* class map: shares of 100000 pages near the mix */
	for (c = 0; c < 2; c++) {
		struct pg_mix m = pg_case_mix(c ? PG_CASE_A : PG_CASE_MAIN);
		unsigned n[4] = { 0, 0, 0, 0 };
		unsigned long i;
		int ok;

		for (i = 0; i < 100000; i++)
			n[pg_class_of(&a, m, i)]++;
		ok = abs((int)n[0] - (int)m.z * 1000) < 700 && abs((int)n[1] - (int)m.e * 1000) < 700 &&
		     abs((int)n[2] - (int)m.h * 1000) < 700 && abs((int)n[3] - (int)m.i * 1000) < 700;
		check(ok, "class map %s: of 100000 pages Z %u E %u H %u I %u", c ? "A" : "main", n[0], n[1], n[2], n[3]);
	}

	/* 2. determinism */
	{
		char h1[4][65], h2[4][65], h3[4][65];
		uint64_t s2 = pg_workload_seed(master, PG_CASE_MAIN, 1);
		int same = 1, diff = 1;

		for (c = 0; c < 4; c++) {
			class_hash(s_b, (enum pg_class)c, h1[c]);
			class_hash(s_b, (enum pg_class)c, h2[c]);
			class_hash(s2, (enum pg_class)c, h3[c]);
			same &= !strcmp(h1[c], h2[c]);
			if (c != PG_Z)
				diff &= !!strcmp(h1[c], h3[c]);
			printf("SELFTEST-ROW info class %s sha256(1000 pages, seed s_b) %s, other seed %s\n", cname[c], h1[c], h3[c]);
		}
		check(same, "same seed, two runs: byte-equal output in all four classes");
		check(diff && s2 != s_b, "block 1 seed differs (s_b %llu vs %llu): E, H and I output differs",
		      (unsigned long long)s_b, (unsigned long long)s2);
	}

	/* 3. counter-case: one flipped byte (page 777, byte 1234) */
	{
		struct pg_mix m = pg_case_mix(PG_CASE_MAIN);
		struct pg_app va;
		enum pg_class want[2] = { PG_E, PG_I };
		int k;

		for (k = 0; k < 2; k++) {
			struct pg_mismatch mm = { 0 };
			uint8_t buf[PG_PAGE];
			uint8_t ver = 4;
			int r_ok, r_bad;

			/* page 777 of the first app (from 7) whose page 777 has the wanted class; flip byte 1234 */
			uint64_t page = 777;
			uint32_t app = 7;

			for (;; app++) {
				pg_app_init(&va, s_b, app);
				if (pg_class_of(&va, m, page) == want[k])
					break;
			}
			pg_make(&va, want[k], page, ver, buf);
			r_ok = pg_verify(&va, m, page, ver, buf, &mm);
			buf[1234] ^= 0x01;
			r_bad = pg_verify(&va, m, page, ver, buf, &mm);
			check(r_ok == 0 && r_bad == 1 && mm.app == app && mm.page == page && mm.version == ver &&
			      mm.cls == (int)want[k] && mm.off == 1234,
			      "flipped byte 1234 of a %s page (app %u page %llu): unflipped verify %d, flipped verify %d, "
			      "mismatch app %u page %llu version %u class %s byte %u",
			      cname[want[k]], app, (unsigned long long)page, r_ok, r_bad, mm.app,
			      (unsigned long long)mm.page, mm.version, cname[mm.cls], mm.off);
		}
	}

	free(cb);
	if (fails) {
		printf("PUBGEN-SELFTEST: FAIL %d\n", fails);
		return 1;
	}
	printf("PUBGEN-SELFTEST: PASS\n");
	return 0;
}
