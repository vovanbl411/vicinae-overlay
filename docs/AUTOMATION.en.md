# Release automation

[Русский](AUTOMATION.md) · [CI and security](CI_AND_SECURITY.en.md)

## Discovery and preview

[Release watcher](../.github/workflows/release-watcher.yml) runs daily at 03:17 UTC or manually. [Discover](../scripts/watch_release.py) reads GitHub's latest stable release for `vicinaehq/vicinae` and resolves its `vX.Y.Z` tag. Only a newer version qualifies. An open PR from an `automation/vicinae-` branch or with the expected release title suppresses the update. A leftover automation branch without an open PR stops discovery for owner review.

On `main`, Watcher passes the tag, commit, tag object (if present) and `dry_run` to [Release update](../.github/workflows/release-update.yml). Both manual workflows default to preview. Direct Release update requires the exact latest stable tag. [Prepare](../scripts/prepare_release.py) verifies the checkout, package state and upstream identities, including the packaged tag's commit. Preview stops before archive download, compatibility checks, Gentoo tools, artifact upload and publication. Scheduled runs are not previews.

## Preparation and rotation

For a real candidate, Prepare works in a clean clone of the exact base. It verifies the current and new archives against their commits and compares CMake declarations, fetched dependencies (including numen), build options, install rules, licenses and npm setup. These checks do not replace upstream diff review.

[Overlay policy](../scripts/overlay_policy.py) derives the new ebuild from the current one, updates the commit and npm blocks, copies both patches under versioned names and updates both README tables. The current version stays intact as fallback. Only an older fallback and its files retire. Patches must apply without fuzz and leave npm inputs unchanged. Prepare runs `pkgdev manifest` and `pkgcheck`, rechecks the tag and archive and validates the new and retained Manifest entries.

## Manual packaging review

[Scheduled run 45618101579](https://github.com/vovanbl411/vicinae-overlay/actions/runs/45618101579) stopped because upstream system dependency declarations (`find_package`/`pkg_check_modules`) changed between 0.29.2 and 0.30.1. This is separate from README validation. Keep the compatibility guard. Review the upstream CMake diff against Gentoo dependencies, version constraints, USE mappings and Wayland patches in a separate packaging change. Require owner review and full package validation before accepting an update. A retry or successful preview cannot establish compatibility.

## Handoff and publication

[Handoff](../scripts/release_handoff.py) checks staged paths and modes. One artifact contains `candidate.patch` and `release.json` recording the base, tree, run, attempt, source, archive and checks. [Publish](../scripts/publish_release.py) validates the handoff before creating `automation/vicinae-vX.Y.Z` and a Draft PR into `main`. The owner reviews and merges manually.
