# How cpte was made: AI use and size

## Short form (for the cover letter and the top of the README)

> AI models wrote this series. AI agent sessions wrote the code, the tests, the
> documentation and the commit messages. Other AI sessions, not the ones that wrote a
> change, reviewed it. Further AI sessions checked each round's report. One person, the
> owner, is behind the work. The owner set the goals and made the decisions marked as
> theirs; AI supervisor sessions planned the work, set priorities between rounds and
> approved rules and test plans, within the owner's goals. The models were Anthropic's
> Claude models (Haiku, Opus, Sonnet and Fable), plus DeepSeek for a few early commits.
> The commits name their model in an `Assisted-by:` trailer.
>
> The series is large: 26 patches, 74 files, 31,509 lines added and 410 removed.
> 21,584 of the added lines are in 11 new cpte files (7,563 of them are comment lines),
> and 4,735 are changes to 54 existing files. The other added lines are new tests (3,959),
> new documentation (872) and three new helper files (359).
>
> It is an experiment. It is published so that people can read it, and it is not meant
> for merging.

## Who did what

| Work | Done by |
|---|---|
| Goals, the decisions marked as the owner's, the decision to publish | one person, the owner (TofuJoe) |
| Planning the work, setting priorities between rounds, approving rules and test plans (within the owner's goals); checking each round's report | AI supervisor sessions |
| Design document, kernel code, tests, documentation, commit messages | AI agent sessions |
| Reviews | AI agent sessions, other than the one that wrote the change |
| The provisioner (`tools/cpte-provisioner/`) and its tests | AI agent sessions |
| Benchmark design, harness and discard rules | AI agent sessions; each rule was dated before the runs it judges, after the pilot runs; amendment 6 came after 7 runs of the set, for time, without reading results (see docs/BENCH-METHOD.md, section 7.3) |
| These texts (README, INSTALL, this file, the cover letter, BENCH-METHOD) | drafted by an AI agent session from the series and its documentation |

## The trailers

The development history is not published; the series and these tools are the release.
The 26 public patches are a new split of work from that history, not a copy of its commits.
The history also holds work that is not in this series, and some diagnostic counters that the
series leaves out; in it the read-back on `MADV_WILLNEED` is named `wakepf`, not `willneed`.

The commits of that history name their model in an `Assisted-by:` trailer. The forms are
`Claude Haiku (claude CLI)`, `Claude Opus (claude CLI)`, `Claude Opus (opencode)`,
`Claude Sonnet (claude CLI)`, `Claude Fable (claude CLI)` and `DeepSeek (opencode)`.

The project ran earlier versions of this code on one laptop, a Lenovo ThinkPad X1 Carbon Gen 10; this series itself has not run on real hardware.

Each of the 26 public patches carries `Assisted-by: Claude Opus (claude CLI)`, which
names the session that made the split. checkpatch reports that line as an error
("Unrecognized email address") in each patch. The kernel's
`Documentation/process/coding-assistants.rst` does not give a format for it.

No patch carries a Signed-off-by line: the series is not a submission, and the AI tools sign nothing off.

## Size, and how it was counted

All counts are on the public series: base mainline commit `4843f6873f7c` (921 commits after v7.4-rc3) and the tree after `git am` of the 26 patches (INSTALL.md, section 2), whose `git rev-parse 'HEAD^{tree}'` is `8bd00374aee540df5c0598c808a16f64fc5f9f45`. In the kernel clone after `git am`, `HEAD` is the series' tip, and the commands below count on it. The commit ids that `git am` makes differ with committer and date.

```sh
git diff --stat 4843f6873f7c HEAD | tail -1
#  74 files changed, 31509 insertions(+), 410 deletions(-)
git diff --numstat --diff-filter=A 4843f6873f7c HEAD   # 20 new files, 26,774 lines
git diff --numstat --diff-filter=M 4843f6873f7c HEAD   # 54 changed files, +4,735 / -410
```

| Part | Files | Lines added |
|---|---|---|
| New cpte files: `mm/cpte.c`, `cpte_ctab.c`, `cpte_file.c`, `cpte_file.h`, `cpte_gc.c`, `cpte_internal.h`, `cpte_shmem.c`, `cpte_size.c`, `cpte_spill.c`, `include/linux/cpte.h`, `include/uapi/linux/cpte.h` | 11 | 21,584 |
| ... of which comment lines / blank lines / other lines | | 7,563 / 1,591 / 12,430 |
| Other new code: `mm/acomp_pcpu.c` and `.h` (moved out of zswap), `include/linux/anon_backing.h` | 3 | 359 |
| New KUnit tests: `mm/cpte_ctab_kunit.c`, `mm/cpte_spill_kunit.c`, `mm/zsmalloc_kunit.c`, `drivers/gpu/drm/ttm/tests/ttm_backup_test.c` | 4 | 3,959 |
| New documentation: `Documentation/admin-guide/mm/cpte.rst`, `Documentation/ABI/testing/sysfs-kernel-mm-cpte` | 2 | 872 |
| Changes to existing files under `mm/` (the largest: `vmscan.c` +1,613, `shmem.c` +594, `internal.h` +357, `workingset.c` +354, `memcontrol.c` +352, `page_alloc.c` +212) | 23 | 4,218 (410 removed in all existing files: 395 of them in `mm/`) |
| Changes to other existing code (headers, `fs/proc`, `kernel/fork.c`, four DRM drivers, s390, MAINTAINERS) | 28 | 490 |
| Changes to existing documentation | 3 | 27 |
| **Total** | **74** | **31,509** |

A comment line is a line that starts a comment (`/*` or `//`, after any indentation) or
continues a block comment. A blank line is empty or white space. Other lines include
313 lines of code that end in a comment.

Two figures in earlier private drafts were wrong, and this text does not use them:

- "about 27,000 lines of core code". The new cpte files have 21,584 lines, 7,563 of them
  comments, and the changes to existing files add 4,735 more.
- A metadata budget (`meta_budget_pct`), a ceiling override (`ceiling_override_bytes`)
  and a cap on records of 2 % of RAM. None of these exists in the series. The only limit
  on the size of the disk tier is `/sys/kernel/mm/cpte/spill/max_bytes`, which defaults
  to 0 (no limit). The other writable files in `spill/` are `consolidator_off`,
  `readahead` (the read-ahead of a raw or big object's segment) and `willneed` (the
  read-back on `MADV_WILLNEED`); none of them is a limit.
