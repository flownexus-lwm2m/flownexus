#!/usr/bin/env python3
#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

"""Interactive local release helper for flownexus.

Validates repository state on ``main``, runs the full local verification gate,
previews commits since the latest SemVer ``vX.Y.Z`` tag, prompts for
``fix`` / ``minor`` / ``major``, and creates and pushes the annotated tag.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from dataclasses import dataclass

SEMVER_TAG_RE = re.compile(r"^v(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)$")
CONVENTIONAL_RE = re.compile(
    r"^(?P<type>[a-z]+)(?:\((?P<scope>[^)]+)\))?(?P<breaking>!)?:\s*(?P<desc>.+)$"
)

GROUP_ORDER: tuple[tuple[str, set[str]], ...] = (
    ("Features", {"feat"}),
    ("Fixes", {"fix"}),
    ("Documentation", {"docs"}),
    ("CI & Build", {"ci", "build"}),
    ("Tests", {"test"}),
    ("Refactoring & Chores", {"refactor", "chore", "perf", "style", "revert"}),
)


@dataclass(frozen=True, order=True)
class SemVer:
    major: int
    minor: int
    patch: int

    def bump(self, kind: str) -> SemVer:
        if kind in ("fix", "patch"):
            return SemVer(self.major, self.minor, self.patch + 1)
        if kind == "minor":
            return SemVer(self.major, self.minor + 1, 0)
        if kind == "major":
            return SemVer(self.major + 1, 0, 0)
        raise ValueError(f"Unknown bump kind: {kind}")

    def tag(self) -> str:
        return f"v{self.major}.{self.minor}.{self.patch}"


@dataclass(frozen=True)
class CommitInfo:
    short_sha: str
    subject: str
    body: str


class ReleaseError(RuntimeError):
    """Raised when a pre-flight check or release step fails."""


def run_cmd(
    args: list[str],
    *,
    capture: bool = True,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        args,
        text=True,
        capture_output=capture,
        check=False,
    )
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        cmd = " ".join(args)
        msg = f"Command failed ({result.returncode}): {cmd}"
        if detail:
            msg = f"{msg}\n{detail}"
        raise ReleaseError(msg)
    return result


def parse_semver_tag(tag: str) -> SemVer | None:
    match = SEMVER_TAG_RE.match(tag.strip())
    if not match:
        return None
    return SemVer(
        int(match.group("major")),
        int(match.group("minor")),
        int(match.group("patch")),
    )


def find_latest_semver_tag(tags: list[str]) -> tuple[str | None, SemVer]:
    parsed: list[tuple[SemVer, str]] = []
    for tag in tags:
        ver = parse_semver_tag(tag)
        if ver is not None:
            parsed.append((ver, tag.strip()))
    if not parsed:
        return None, SemVer(0, 0, 0)
    ver, tag = max(parsed, key=lambda item: item[0])
    return tag, ver


def group_commits(commits: list[CommitInfo]) -> list[tuple[str, list[str]]]:
    buckets: dict[str, list[str]] = {"Breaking Changes": []}
    for label, _ in GROUP_ORDER:
        buckets[label] = []
    buckets["Other"] = []

    for commit in commits:
        match = CONVENTIONAL_RE.match(commit.subject)
        line = f"- {commit.subject} ({commit.short_sha})"
        has_breaking_footer = "BREAKING CHANGE:" in commit.body or "BREAKING-CHANGE:" in commit.body
        if (match and match.group("breaking")) or has_breaking_footer:
            buckets["Breaking Changes"].append(line)
            continue
        if match:
            ctype = match.group("type")
            placed = False
            for label, types in GROUP_ORDER:
                if ctype in types:
                    buckets[label].append(line)
                    placed = True
                    break
            if placed:
                continue
        buckets["Other"].append(line)

    ordered: list[tuple[str, list[str]]] = []
    for label in ["Breaking Changes", *(lbl for lbl, _ in GROUP_ORDER), "Other"]:
        if buckets[label]:
            ordered.append((label, buckets[label]))
    return ordered


def format_commit_summary(grouped: list[tuple[str, list[str]]]) -> str:
    sections: list[str] = []
    for label, lines in grouped:
        sections.append(f"### {label}\n" + "\n".join(lines))
    return "\n\n".join(sections)


def preflight_checks(*, remote: str, fetch: bool) -> str:
    branch = run_cmd(["git", "rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
    if branch != "main":
        raise ReleaseError(f"Releases must be created from 'main' (currently on '{branch}').")

    tracked_status = run_cmd(["git", "status", "--porcelain", "--untracked-files=no"]).stdout
    if tracked_status.strip():
        raise ReleaseError(
            "Working tree has uncommitted changes to tracked files:\n" + tracked_status.rstrip()
        )

    untracked = run_cmd(["git", "ls-files", "--others", "--exclude-standard"]).stdout.strip()
    if untracked:
        print(
            "Note: untracked paths present (ignored by git tag):\n"
            + "\n".join(f"  {line}" for line in untracked.splitlines())
        )

    if fetch:
        print(f"Fetching main and tags from {remote}...")
        run_cmd(["git", "fetch", "--tags", remote, "main"])

    local_sha = run_cmd(["git", "rev-parse", "HEAD"]).stdout.strip()
    remote_ref = f"refs/remotes/{remote}/main"
    remote_sha = run_cmd(["git", "rev-parse", remote_ref]).stdout.strip()
    if local_sha != remote_sha:
        raise ReleaseError(
            f"HEAD ({local_sha[:7]}) does not match {remote}/main ({remote_sha[:7]}). "
            "Pull or push before releasing."
        )

    return local_sha


def find_previous_semver_tag(tags: list[str], current_tag: str) -> str | None:
    current_ver = parse_semver_tag(current_tag)
    parsed: list[tuple[SemVer, str]] = []
    for raw in tags:
        tag = raw.strip()
        if tag == current_tag:
            continue
        ver = parse_semver_tag(tag)
        if ver is None:
            continue
        if current_ver is not None and ver >= current_ver:
            continue
        parsed.append((ver, tag))
    if not parsed:
        return None
    return max(parsed, key=lambda item: item[0])[1]


def list_commits_since(prev_tag: str | None, *, end_ref: str = "HEAD") -> list[CommitInfo]:
    rev_range = f"{prev_tag}..{end_ref}" if prev_tag else end_ref
    raw = run_cmd(
        ["git", "log", rev_range, "--format=%h%x1f%s%x1f%b%x1e"],
    ).stdout
    commits: list[CommitInfo] = []
    for record in raw.split("\x1e"):
        record = record.strip()
        if not record:
            continue
        parts = record.split("\x1f", 2)
        if len(parts) < 2:
            continue
        short_sha = parts[0].strip()
        subject = parts[1].strip()
        body = parts[2].strip() if len(parts) > 2 else ""
        commits.append(CommitInfo(short_sha=short_sha, subject=subject, body=body))
    return commits


def prompt_bump(base_ver: SemVer) -> str:
    fix_tag = base_ver.bump("fix").tag()
    minor_tag = base_ver.bump("minor").tag()
    major_tag = base_ver.bump("major").tag()
    print("\nChoose release type:")
    print(f"  fix   -> {fix_tag}")
    print(f"  minor -> {minor_tag}")
    print(f"  major -> {major_tag}")

    while True:
        try:
            choice = input("Release type [fix/minor/major] (q to abort): ").strip().lower()
        except EOFError as exc:
            raise ReleaseError("Aborted (no interactive input available).") from exc
        if choice in ("q", "quit", ""):
            raise ReleaseError("Release aborted by user.")
        if choice in ("fix", "patch"):
            return "fix"
        if choice in ("minor", "major"):
            return choice
        print("Invalid choice. Enter 'fix', 'minor', 'major', or 'q'.")


def verify_tag_unused(tag: str, *, remote: str, check_remote: bool) -> None:
    local_tags = run_cmd(["git", "tag", "-l", tag]).stdout.strip()
    if local_tags:
        raise ReleaseError(f"Tag '{tag}' already exists locally.")

    if check_remote:
        remote_tags = run_cmd(
            ["git", "ls-remote", "--tags", remote, f"refs/tags/{tag}"]
        ).stdout.strip()
        if remote_tags:
            raise ReleaseError(f"Tag '{tag}' already exists on '{remote}'.")


def render_release_notes(tag: str, *, repo: str | None = None) -> str:
    tags_out = run_cmd(["git", "tag", "-l"]).stdout.splitlines()
    prev_tag = find_previous_semver_tag(tags_out, tag)
    commits = list_commits_since(prev_tag, end_ref=tag)
    parts: list[str] = []
    if commits:
        parts.append("## What's Changed\n\n" + format_commit_summary(group_commits(commits)))
    if repo and prev_tag:
        parts.append(f"**Full Changelog**: https://github.com/{repo}/compare/{prev_tag}...{tag}")
    return "\n\n".join(parts)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run local release checks, choose the next SemVer tag, and push it.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run checks and version selection without creating or pushing a tag.",
    )
    parser.add_argument(
        "--skip-checks",
        action="store_true",
        help="Skip 'make test-all build-renode test-fota-renode' (only if already verified).",
    )
    parser.add_argument(
        "--bump",
        choices=("fix", "minor", "major"),
        help="Pre-select the SemVer bump type instead of prompting.",
    )
    parser.add_argument(
        "--remote",
        default="origin",
        help="Git remote to check and push the release tag to (default: origin).",
    )
    parser.add_argument(
        "--no-fetch",
        action="store_true",
        help="Skip fetching main and tags from the remote before pre-flight checks.",
    )
    parser.add_argument(
        "--render-notes",
        metavar="TAG",
        help="Print Markdown release notes for TAG (since the previous SemVer tag) and exit.",
    )
    parser.add_argument(
        "--repo",
        default=os.getenv("GITHUB_REPOSITORY", ""),
        help="GitHub repository slug (owner/name) for the Full Changelog link.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    try:
        if args.render_notes:
            print(render_release_notes(args.render_notes, repo=args.repo or None))
            return 0

        head_sha = preflight_checks(remote=args.remote, fetch=not args.no_fetch)

        tags_out = run_cmd(["git", "tag", "-l"]).stdout.splitlines()
        prev_tag, base_ver = find_latest_semver_tag(tags_out)
        commits = list_commits_since(prev_tag)
        if not commits:
            raise ReleaseError(f"No new commits since {prev_tag or 'initial commit'}.")

        if not args.skip_checks:
            print("\nRunning full local release verification gate...")
            run_cmd(
                ["make", "test-all", "build-renode", "test-fota-renode"],
                capture=False,
            )
        else:
            print("\nSkipping local verification checks (--skip-checks).")

        grouped = group_commits(commits)
        summary = format_commit_summary(grouped)
        header = (
            f"\nCommits since {prev_tag} ({len(commits)} total):"
            if prev_tag
            else f"\nCommits in initial release ({len(commits)} total):"
        )
        print(header)
        print(summary)

        bump_kind = args.bump or prompt_bump(base_ver)
        next_tag = base_ver.bump(bump_kind).tag()
        verify_tag_unused(next_tag, remote=args.remote, check_remote=not args.no_fetch)

        tag_message = f"Release {next_tag}\n\n{summary}"

        if args.dry_run:
            print(f"\n[dry-run] Would create annotated tag {next_tag} at {head_sha[:7]}:")
            print(f"[dry-run]   git tag -a {next_tag} -m ...")
            print(f"[dry-run]   git push {args.remote} refs/tags/{next_tag}")
            return 0

        try:
            confirm = (
                input(
                    f"\nCreate annotated tag {next_tag} at {head_sha[:7]} "
                    f"and push to {args.remote}? [y/N]: "
                )
                .strip()
                .lower()
            )
        except EOFError as exc:
            raise ReleaseError("Aborted (no interactive confirmation available).") from exc
        if confirm not in ("y", "yes"):
            raise ReleaseError("Release aborted by user.")

        run_cmd(["git", "tag", "-a", next_tag, "-m", tag_message])
        run_cmd(["git", "push", args.remote, f"refs/tags/{next_tag}"], capture=False)
        print(
            f"\nPushed {next_tag}. Monitor the 'Release' GitHub Actions workflow "
            "for CI, GHCR publish, production deploy, and GitHub Release creation."
        )
        return 0
    except ReleaseError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
