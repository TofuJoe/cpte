/* SPDX-License-Identifier: GPL-2.0 */
/*
 * pubgen-gen.h: the PUBBENCH page generator (pubbench-DESIGN.md section 3).
 *
 * Shared by the guest binary (tests/pubbench/pubgen.c) and the host self-test
 * (bench/pubbench/pubgen-selftest.c), which include this one file.  libc only.
 *
 * A page's class is fixed for its life: class = h(s_b, app, page) mod 100 against the case's
 * mix.  Its 4096 bytes are a pure function of (s_b, app, page, version): no time, no pid, no
 * /dev/urandom.  The version is a per-page u8 the app keeps.
 *
 *   Z  all zero
 *   E  64 records of 64 B: a 56-byte record template per app + an 8-byte little-endian
 *      counter (page * 64 + i + version)
 *   H  1536 random bytes + 2560 bytes of 16-byte phrases picked at random from a 32-phrase
 *      table per app
 *   I  4096 random bytes
 */
#ifndef PUBGEN_GEN_H
#define PUBGEN_GEN_H

#include <stdint.h>
#include <string.h>

#define PG_PAGE 4096u

enum pg_class { PG_Z = 0, PG_E = 1, PG_H = 2, PG_I = 3 };

/* The cases (their id goes into the workload seed). */
enum pg_case { PG_CASE_SMOKE = 0, PG_CASE_MAIN = 1, PG_CASE_A = 2, PG_CASE_B = 3 };

struct pg_mix {
	unsigned z, e, h, i;	/* percent of pages, sum 100 */
};

static inline int pg_case_id(const char *name)
{
	if (!strcmp(name, "smoke"))
		return PG_CASE_SMOKE;
	if (!strcmp(name, "main"))
		return PG_CASE_MAIN;
	if (!strcmp(name, "A"))
		return PG_CASE_A;
	if (!strcmp(name, "B"))
		return PG_CASE_B;
	return -1;
}

/* main 20/40/30/10; case A (incompressible) 0/5/5/90; case B and the smoke use the main mix. */
static inline struct pg_mix pg_case_mix(int case_id)
{
	struct pg_mix main_mix = { 20, 40, 30, 10 };
	struct pg_mix a_mix = { 0, 5, 5, 90 };

	return case_id == PG_CASE_A ? a_mix : main_mix;
}

/* splitmix64: advances *x, returns the next output. */
static inline uint64_t pg_splitmix(uint64_t *x)
{
	uint64_t z = (*x += 0x9e3779b97f4a7c15ull);

	z = (z ^ (z >> 30)) * 0xbf58476d1ce4e5b9ull;
	z = (z ^ (z >> 27)) * 0x94d049bb133111ebull;
	return z ^ (z >> 31);
}

/* splitmix64 of a single value (the design's s_b = splitmix64(SEED ^ (case_id << 32) ^ block)). */
static inline uint64_t pg_mix64(uint64_t v)
{
	return pg_splitmix(&v);
}

/* The workload seed of a run: every arm in block b of a case gets the same one. */
static inline uint64_t pg_workload_seed(uint64_t master, int case_id, uint64_t block)
{
	return pg_mix64(master ^ ((uint64_t)case_id << 32) ^ block);
}

/* A keyed hash of a tuple, built from splitmix steps. */
static inline uint64_t pg_h4(uint64_t a, uint64_t b, uint64_t c, uint64_t d)
{
	uint64_t h = pg_mix64(a);

	h = pg_mix64(h ^ b ^ 0x2545f4914f6cdd1dull);
	h = pg_mix64(h + c * 0x9e3779b97f4a7c15ull);
	h = pg_mix64(h ^ (d * 0xd6e8feb86659fd93ull));
	return h;
}

/* xoshiro256** */
struct pg_rng {
	uint64_t s[4];
};

static inline uint64_t pg_rotl(uint64_t x, int k)
{
	return (x << k) | (x >> (64 - k));
}

static inline uint64_t pg_rng_next(struct pg_rng *r)
{
	uint64_t *s = r->s;
	uint64_t res = pg_rotl(s[1] * 5, 7) * 9;
	uint64_t t = s[1] << 17;

	s[2] ^= s[0];
	s[3] ^= s[1];
	s[1] ^= s[2];
	s[0] ^= s[3];
	s[2] ^= t;
	s[3] = pg_rotl(s[3], 45);
	return res;
}

static inline void pg_rng_seed(struct pg_rng *r, uint64_t key)
{
	uint64_t x = key;

	r->s[0] = pg_splitmix(&x);
	r->s[1] = pg_splitmix(&x);
	r->s[2] = pg_splitmix(&x);
	r->s[3] = pg_splitmix(&x);
}

/* Uniform value in [0, n) (modulo bias is irrelevant here: n is tiny against 2^64). */
static inline uint64_t pg_rng_below(struct pg_rng *r, uint64_t n)
{
	return pg_rng_next(r) % n;
}

static inline void pg_rng_fill(struct pg_rng *r, uint8_t *p, size_t n)
{
	size_t i;

	for (i = 0; i + 8 <= n; i += 8) {
		uint64_t v = pg_rng_next(r);

		memcpy(p + i, &v, 8);
	}
}

/* Per-app constants: the E record template and the H phrase table. */
struct pg_app {
	uint64_t seed;		/* s_b */
	uint32_t app;
	uint8_t tmpl[56];
	uint8_t phr[32][16];
};

/* Key tags, so the streams of one tuple never coincide. */
#define PG_TAG_TMPL 1u
#define PG_TAG_CLASS 2u
#define PG_TAG_PAGE 3u

static inline void pg_app_init(struct pg_app *a, uint64_t s_b, uint32_t app)
{
	struct pg_rng r;
	unsigned i;

	a->seed = s_b;
	a->app = app;
	pg_rng_seed(&r, pg_h4(s_b, app, 0, PG_TAG_TMPL));
	pg_rng_fill(&r, a->tmpl, sizeof(a->tmpl));
	for (i = 0; i < 32; i++)
		pg_rng_fill(&r, a->phr[i], 16);
}

static inline enum pg_class pg_class_of(const struct pg_app *a, struct pg_mix mix, uint64_t page)
{
	unsigned v = (unsigned)(pg_h4(a->seed, a->app, page, PG_TAG_CLASS) % 100);

	if (v < mix.z)
		return PG_Z;
	if (v < mix.z + mix.e)
		return PG_E;
	if (v < mix.z + mix.e + mix.h)
		return PG_H;
	return PG_I;
}

/* Contents of (app, page, version) of class cls into out[PG_PAGE]. */
static inline void pg_make(const struct pg_app *a, enum pg_class cls, uint64_t page, uint8_t version,
			   uint8_t *out)
{
	struct pg_rng r;
	unsigned i;

	switch (cls) {
	case PG_Z:
		memset(out, 0, PG_PAGE);
		break;
	case PG_E:
		for (i = 0; i < 64; i++) {
			uint64_t ctr = page * 64 + i + version;

			memcpy(out + i * 64, a->tmpl, 56);
			memcpy(out + i * 64 + 56, &ctr, 8);	/* little-endian on x86 */
		}
		break;
	case PG_H:
		pg_rng_seed(&r, pg_h4(a->seed, a->app, page, ((uint64_t)version << 8) | PG_TAG_PAGE));
		pg_rng_fill(&r, out, 1536);
		for (i = 0; i < 160; i++)
			memcpy(out + 1536 + i * 16, a->phr[pg_rng_below(&r, 32)], 16);
		break;
	case PG_I:
		pg_rng_seed(&r, pg_h4(a->seed, a->app, page, ((uint64_t)version << 8) | PG_TAG_PAGE));
		pg_rng_fill(&r, out, PG_PAGE);
		break;
	}
}

struct pg_mismatch {
	uint32_t app;
	uint64_t page;
	uint8_t version;
	int cls;
	unsigned off;		/* first differing byte */
};

/* Compare buf[PG_PAGE] with the regenerated page.  0: equal.  1: mismatch, *mm filled. */
static inline int pg_verify(const struct pg_app *a, struct pg_mix mix, uint64_t page, uint8_t version,
			    const uint8_t *buf, struct pg_mismatch *mm)
{
	uint8_t exp[PG_PAGE];
	enum pg_class cls = pg_class_of(a, mix, page);
	unsigned i;

	pg_make(a, cls, page, version, exp);
	if (!memcmp(exp, buf, PG_PAGE))
		return 0;
	for (i = 0; i < PG_PAGE && exp[i] == buf[i]; i++)
		;
	if (mm) {
		mm->app = a->app;
		mm->page = page;
		mm->version = version;
		mm->cls = cls;
		mm->off = i;
	}
	return 1;
}

#endif /* PUBGEN_GEN_H */
