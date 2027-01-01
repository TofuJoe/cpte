# Benchmark kernel config

`cpte-bench.config` is the kernel `.config` the benchmark kernel was built with (x86-64, Linux mainline commit `4843f6873f7c`, 921 commits after v7.4-rc3, plus the previous release's 29 patches; the
benchmark kernel's tree after `git am` was `137f506021ee1f645deb286fc74e570b78af3f35`; this release's 26 patches in `patches/` give `8bd00374aee540df5c0598c808a16f64fc5f9f45`, which drops three fixes to mainline code that cpte does not need, puts every WARM chunk of a memory cgroup above its `memory.high` in the spill scope, and differs from it otherwise only in comments, SPDX tags and the ABI document's Contact lines).
The benchmark kernel was built from a config with sha256 `9e0e14755d6bdf5e7ea1ab537875446e0dd2a9a685ee0200599ba4565c121ab2` (the `config_sha256` pin of `bench/pubbench/BENCH.pins`).
This file differs from it in one line only, `CONFIG_SYSTEM_TRUSTED_KEYS`, a local path to a module-signing certificate, which is blanked here (`CONFIG_SYSTEM_TRUSTED_KEYS=""`); its sha256 is `824e0407820ea2ce4f7bab3f22d2b95fd7cd04954c8fe2ad07ce32adc1fecb02`.
The option does not affect cpte. So the file is not byte for byte the pinned one: the pin names the original, not this file.
What the config switches on and off is in `docs/BENCH-METHOD.md`, section 2.1.

To use it, copy it to `.config` in the kernel tree and build `bzImage`.
