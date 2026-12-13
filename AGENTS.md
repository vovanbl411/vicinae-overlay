# Maintaining the Vicinae overlay

- Follow [Gentoo Overlay Standard v0.6](https://github.com/vovanbl411/gentoo-overlay-standard/blob/6873ecfe3765c95a1d258d8f0f32f8048b2b50b2/STANDARD.md). Use accepted `main` ebuilds, patches, Manifest, metadata and upstream release sources as packaging evidence. Check workflows against `scripts/` and `tests/`.
- Follow [overlay policy](scripts/overlay_policy.py) for stable releases only. Retain the previous current ebuild and both versioned patches, retire only the old fallback, and update both README tables together. Keep the Russian and English guides aligned.
- Stop for owner review on compatibility changes. Never bypass guards or silently change Wayland-only packaging, dependencies, USE flags, helper permissions, automation or repository settings.
- Run the [local checks](docs/CI_AND_SECURITY.en.md#local-checks) in order and report failures and skipped checks. Keep credentials, local configuration and generated caches out of Git.
- Follow the [release process](docs/AUTOMATION.en.md). Only trusted Publish may create a missing candidate branch and Draft PR. Never overwrite a branch or merge automatically. The owner handles recovery, exact-head acceptance and merge.
