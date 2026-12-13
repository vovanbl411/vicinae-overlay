# CI, security and recovery

[Русский](CI_AND_SECURITY.md) · [Automation](AUTOMATION.en.md)

## Local checks

[CI](../.github/workflows/ci.yml) runs `checks` on push, pull request and manual dispatch. From the repository root with Python, Git, curl, patch and pkgcheck with a configured Gentoo master:

```sh
export PYTHONDONTWRITEBYTECODE=1
python3 -m unittest discover -s tests -v
python3 scripts/prepare_release.py --check-repository
pkgcheck scan --exit=error,warning,-DuplicateFiles gui-apps/vicinae
git diff --check
```

Unit tests run offline. Repository validation checks both README tables and versioned files, downloads each packaged Vicinae archive, checks commit and hashes, compares npm blocks with both lockfiles, verifies Manifest inventory and applies actual `PATCHES` without fuzz. `DuplicateFiles` is nonfatal in pkgcheck because the policy separately restricts identical patches to copies of the same patch across versions. Check new files for whitespace too; plain `git diff` omits untracked files.

For a focused check against extracted sources, replace the paths and version in `python3 scripts/check-npm-distfiles.py --source-dir /path/to/source --ebuild gui-apps/vicinae/vicinae-X.Y.Z.ebuild`. Omit `--ebuild` only with one ebuild. `--generate` rewrites the npm blocks; do not use it for validation.

## Permissions and publication

CI, Discover and Prepare have read-only repository access. Checkout does not persist credentials. Actions are pinned to commit SHAs; Dependabot checks weekly. Only Publish has `actions: read`, `contents: write` and `pull-requests: write` after successful non-preview Prepare on trusted `main` in `vovanbl411/vicinae-overlay` via scheduled or manually dispatched release workflows.

Publish downloads the exact artifact ID with digest verification. It treats the files as data, checks origin, run, Prepare attempt and base, rechecks upstream and archive identity, validates the staged tree, expected rotation and Manifest, and checks remote refs and PRs before writing. It cannot replace an existing branch through the publication procedure.

## Recovery

Inspect the summary and first failed step, then compare `main`, the candidate ref and open PRs. Unknown state is not absence. For compatibility failures follow the [manual review](AUTOMATION.en.md#manual-packaging-review). If branch creation succeeded but PR creation failed, retry failed Publish in the same run with the original successful Prepare artifact (retained for 30 days). Reuse requires the exact tree with the original base as sole parent and any existing PR must be the matching open draft. For an expired artifact, stale base or conflict, stop for owner review of leftover branches before preparing again. Never force-push or remove branches automatically.

## Owner acceptance

Verify protection of `main` against direct and forced pushes and deletion, bypass rights, required `checks` and permission to create Draft PRs. These are expectations, not verified settings. Review the exact base, head, upstream diff, package changes and check results. If CI is missing, approve a pending run or dispatch CI on the candidate branch and confirm the tested SHA. Never bypass skipped, missing or failed checks.

Review dependency resolution, build and install, test with `typescript-extensions` off and on where supported, inspect ELF dependencies with `scanelf` and `lddtree`, and test launch, layer shell and snippet input under Wayland. Distinguish direct X11 links from transitive Qt dependencies. Record results and limitations before manual merge.
