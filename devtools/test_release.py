#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

"""Unit tests for devtools/release.py."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from devtools import release


def _git(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test User",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test User",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    res = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        text=True,
        capture_output=True,
        check=True,
    )
    return res.stdout.strip()


def _init_repo_with_origin(tmp_path: Path) -> tuple[Path, Path]:
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    origin.mkdir()
    work.mkdir()
    _git(origin, "init", "--bare", "-b", "main")
    _git(work, "init", "-b", "main")
    _git(work, "config", "user.name", "Test User")
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "remote", "add", "origin", str(origin))
    (work / "README.md").write_text("hello\n", encoding="utf-8")
    _git(work, "add", "README.md")
    _git(work, "commit", "-m", "chore: initial commit")
    _git(work, "push", "-u", "origin", "main")
    return work, origin


def test_semver_parse_and_bump() -> None:
    assert release.parse_semver_tag("v0.2.0") == release.SemVer(0, 2, 0)
    assert release.parse_semver_tag("v1.10.3") == release.SemVer(1, 10, 3)
    assert release.parse_semver_tag("delete") is None
    assert release.parse_semver_tag("v0.2.0-rc1") is None

    ver = release.SemVer(0, 2, 9)
    assert ver.bump("fix").tag() == "v0.2.10"
    assert ver.bump("minor").tag() == "v0.3.0"
    assert ver.bump("major").tag() == "v1.0.0"


def test_find_latest_semver_tag_orders_numerically() -> None:
    tag, ver = release.find_latest_semver_tag(["delete", "v0.2.0", "v0.10.0", "v0.9.5"])
    assert tag == "v0.10.0"
    assert ver == release.SemVer(0, 10, 0)

    assert release.find_latest_semver_tag(["delete"]) == (None, release.SemVer(0, 0, 0))


def test_group_commits_conventional_and_breaking() -> None:
    commits = [
        release.CommitInfo("aaaa111", "feat(fota): add rollback", ""),
        release.CommitInfo("bbbb222", "fix(deploy): pin tag", ""),
        release.CommitInfo("cccc333", "feat(api)!: change response", ""),
        release.CommitInfo("dddd444", "docs(deploy): update guide", ""),
        release.CommitInfo("eeee555", "misc cleanup without prefix", ""),
    ]
    grouped = dict(release.group_commits(commits))
    assert list(grouped.keys()) == [
        "Breaking Changes",
        "Features",
        "Fixes",
        "Documentation",
        "Other",
    ]
    assert grouped["Breaking Changes"] == ["- feat(api)!: change response (cccc333)"]
    assert grouped["Features"] == ["- feat(fota): add rollback (aaaa111)"]
    assert grouped["Fixes"] == ["- fix(deploy): pin tag (bbbb222)"]


def test_dry_run_prompts_and_leaves_repo_clean(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    work, _origin = _init_repo_with_origin(tmp_path)
    _git(work, "tag", "-a", "v0.2.0", "-m", "Release v0.2.0")
    _git(work, "push", "origin", "v0.2.0")

    (work / "README.md").write_text("hello world\n", encoding="utf-8")
    _git(work, "add", "README.md")
    _git(work, "commit", "-m", "feat(ci): consolidate workflows")
    _git(work, "push", "origin", "main")

    # Untracked local symlink/file should not block a release.
    (work / "local_notes.txt").write_text("note\n", encoding="utf-8")

    monkeypatch.chdir(work)
    monkeypatch.setattr("builtins.input", lambda _prompt="": "minor")

    rc = release.main(["--dry-run", "--skip-checks"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "### Features" in out
    assert "feat(ci): consolidate workflows" in out
    assert "minor -> v0.3.0" in out
    assert "[dry-run] Would create annotated tag v0.3.0" in out
    assert _git(work, "tag", "-l", "v0.3.0") == ""


def test_preflight_rejects_non_main_branch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    work, _origin = _init_repo_with_origin(tmp_path)
    _git(work, "checkout", "-b", "feature/test")
    monkeypatch.chdir(work)

    rc = release.main(["--dry-run", "--skip-checks"])
    assert rc == 1
    assert "must be created from 'main'" in capsys.readouterr().err


def test_preflight_rejects_dirty_tracked_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    work, _origin = _init_repo_with_origin(tmp_path)
    (work / "README.md").write_text("dirty\n", encoding="utf-8")
    monkeypatch.chdir(work)

    rc = release.main(["--dry-run", "--skip-checks"])
    assert rc == 1
    assert "uncommitted changes" in capsys.readouterr().err


def test_preflight_rejects_unsynced_main(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    work, _origin = _init_repo_with_origin(tmp_path)
    (work / "README.md").write_text("unpushed\n", encoding="utf-8")
    _git(work, "add", "README.md")
    _git(work, "commit", "-m", "fix: unpushed change")
    monkeypatch.chdir(work)

    rc = release.main(["--dry-run", "--skip-checks"])
    assert rc == 1
    assert "does not match origin/main" in capsys.readouterr().err


def test_real_release_creates_and_pushes_tag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work, origin = _init_repo_with_origin(tmp_path)
    _git(work, "tag", "-a", "v0.2.0", "-m", "Release v0.2.0")
    _git(work, "push", "origin", "v0.2.0")

    (work / "README.md").write_text("patched\n", encoding="utf-8")
    _git(work, "add", "README.md")
    _git(work, "commit", "-m", "fix(fota): handle retry")
    _git(work, "push", "origin", "main")

    answers = iter(["fix", "y"])
    monkeypatch.chdir(work)
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))

    rc = release.main(["--skip-checks"])
    assert rc == 0
    assert _git(work, "tag", "-l", "v0.2.1") == "v0.2.1"
    assert "refs/tags/v0.2.1" in _git(origin, "show-ref", "--tags")


def test_render_notes_groups_commits_and_links_previous_tag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    work, _origin = _init_repo_with_origin(tmp_path)
    _git(work, "tag", "-a", "v0.2.0", "-m", "Release v0.2.0")

    (work / "README.md").write_text("v0.2.1\n", encoding="utf-8")
    _git(work, "add", "README.md")
    _git(work, "commit", "-m", "fix(fota): handle retry")
    (work / "README.md").write_text("v0.2.1 docs\n", encoding="utf-8")
    _git(work, "add", "README.md")
    _git(work, "commit", "-m", "docs: update guide")
    _git(work, "tag", "-a", "v0.2.1", "-m", "Release v0.2.1")

    # Later tag should be ignored when rendering notes for v0.2.1.
    (work / "README.md").write_text("v0.3.0\n", encoding="utf-8")
    _git(work, "add", "README.md")
    _git(work, "commit", "-m", "feat: later feature")
    _git(work, "tag", "-a", "v0.3.0", "-m", "Release v0.3.0")

    monkeypatch.chdir(work)
    rc = release.main(["--render-notes", "v0.2.1", "--repo", "flownexus-lwm2m/flownexus"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "## What's Changed" in out
    assert "### Fixes" in out
    assert "fix(fota): handle retry" in out
    assert "### Documentation" in out
    assert "docs: update guide" in out
    assert "later feature" not in out
    assert (
        "**Full Changelog**: https://github.com/flownexus-lwm2m/flownexus/compare/v0.2.0...v0.2.1"
        in out
    )
