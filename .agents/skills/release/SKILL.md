---
name: release
description: >
  Prepare and cut a flownexus release tag on main. Use when the user asks to
  release flownexus, cut a new version, check release readiness, or roll back
  a release. Reviews commits since the last v* tag, proposes a SemVer bump
  (fix, minor, or major), verifies docs and local checks via `make release`,
  pushes the tag only after user confirmation, and monitors the Release GitHub
  Actions workflow.
---

# flownexus Release Skill

Cutting a release creates an annotated SemVer tag (`vX.Y.Z`) on `main` and
pushes it to `origin`. Pushing a `v*` tag triggers
`.github/workflows/release.yml`, which runs full CI (including Tier-2 Renode
MCUboot FOTA), publishes `vX.Y.Z` and `sha-<short>` images to GHCR, deploys to
production, and creates the GitHub Release.

## Prerequisites

Before running `make release`, verify:

1. The checkout is on `main`, synced with `origin/main`, with no uncommitted
   changes to tracked files.
2. Recent PRs and documentation updates for the release are merged on `main`.
3. `origin` tags are up to date (`git fetch --tags origin`).

## Procedure

1. **Inspect changes since the latest release tag.**
   Run `make release RELEASE_ARGS="--dry-run --skip-checks --bump fix"` (or
   inspect `git log <last-tag>..HEAD --oneline`) to review commits grouped by
   Conventional Commit type.
2. **Recommend the SemVer bump.**
   - `fix` (`vX.Y.(Z+1)`): bug fixes, security patches, docs, or CI/maintenance
     changes with no new user-facing features.
   - `minor` (`vX.(Y+1).0`): backward-compatible features (`feat(...)`).
   - `major` (`v(X+1).0.0`): breaking changes (`!:` or `BREAKING CHANGE:`).
   Confirm the chosen bump and version with the user before proceeding.
3. **Check docs and migration readiness.**
   Verify that any new Django migrations, Ansible/env variables, or breaking
   configuration changes since the previous tag are documented in
   `doc/source/reference/configuration.rst`, `doc/source/admin/deployment.rst`,
   or the relevant guide.
4. **Run the release verification gate and tag.**
   Run `make release` (or `python3 devtools/release.py --bump <kind>`).
   - By default, `make release` runs `make test-all build-renode
     test-fota-renode` before prompting to create and push the tag.
   - Use `--skip-checks` only when the exact `HEAD` commit has already passed
     the full local verification gate (or a `workflow_dispatch` CI run with
     `run_renode: true`).
   - Never create or push the release tag without explicit user confirmation.
5. **Monitor the `Release` workflow.**
   After the tag push, verify that all jobs in `.github/workflows/release.yml`
   succeed:
   - `ci` (`checks`, `zephyr-build` with Renode images, `system-test` with
     Renode FOTA)
   - `publish` (GHCR images tagged `vX.Y.Z` and `sha-<short>`)
   - `deploy` (Ansible playbook + HTTPS endpoint checks, when
     `FLOWNEXUS_DASHBOARD_HOST` is set)
   - `github-release` (GitHub Release created with generated notes and image
     digests)

## Rollback

To roll back production or retry a failed deployment of an already-published
tag without rebuilding images:

1. Trigger `.github/workflows/release.yml` manually (`workflow_dispatch`) with
   `tag` set to the target published release (for example `v0.2.0`).
2. If the newer release applied incompatible database migrations, restore the
   pre-migration `pg_dump -Fc` backup on the server as documented in
   `doc/source/admin/deployment.rst` (*Rollback, Backups, and Troubleshooting*).
