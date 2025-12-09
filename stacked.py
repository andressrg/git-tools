#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "click>=8.0",
# ]
# ///
"""
Stacked PR Squash Tool
======================

CLI tool for squashing stacked PRs while preserving their individual changes.

Usage:
    uv run stacked.py squash --branches branch1,branch2,branch3
    uv run stacked.py validate --branches branch1,branch2,branch3

The branches should be listed in order from base to top of the stack.

You can also use PR URLs instead of branch names:
    uv run stacked.py squash -B "https://github.com/org/repo/pull/123,https://github.com/org/repo/pull/124"


What are Stacked PRs?
---------------------

Stacked PRs are a workflow where you build features incrementally by creating
a chain of pull requests, each based on the previous one:

    develop <- PR1 (feature-auth) <- PR2 (feature-auth-ui) <- PR3 (feature-auth-tests)

This is useful when:
- A large feature is easier to review in smaller, logical chunks
- You want to start work on part 2 while part 1 is being reviewed
- Different team members can work on different parts of the stack

On GitHub, this means:
- PR1 targets `develop`
- PR2 targets `feature-auth` (PR1's branch)
- PR3 targets `feature-auth-ui` (PR2's branch)


The Problem: Squash-and-Merge with Stacked PRs
----------------------------------------------

Many teams use "squash and merge" to keep a clean history on the main branch.
Each PR becomes a single commit. This works great for simple PRs, but creates
a problem for stacked PRs:

1. You squash-merge PR1 into develop → PR1 is now ONE commit on develop
2. PR2 still has the OLD history of PR1 (many commits) in its base
3. When you try to merge PR2, Git sees a completely different history
4. Result: Massive conflicts, duplicate changes, or a broken PR

The manual fix is tedious:
- After merging PR1, you must rebase PR2 onto develop
- But a simple `git rebase` replays ALL commits, causing conflicts for each one
- You need `git rebase --onto` with the right arguments
- Repeat for PR3, PR4, etc.


What This Tool Does
-------------------

This tool automates the process of preparing stacked PRs for squash-merge:

1. Squashes each PR in the stack into a single commit
2. Correctly rebases each PR onto the previous squashed PR
3. Preserves only the unique changes from each PR (no duplicates)
4. Minimizes conflicts (resolve once per PR, not once per commit)
5. Batches all force-pushes at the end for safety

After running this tool:
- Each PR shows exactly ONE commit
- Each PR contains only its own changes
- PRs can be squash-merged one by one without conflicts

Merge workflow after squashing:
1. Squash-merge PR1 to develop
2. `gh pr edit <PR2> --base develop` (change PR2's target)
3. Squash-merge PR2 to develop
4. Repeat for remaining PRs


The Algorithm
-------------

Given stacked PRs: develop <- PR1 <- PR2 <- PR3

### Why the naive approach fails

You might think: "Just `git reset --soft` each branch to squash it."

    # Squash PR1 - this works fine
    git checkout pr1-branch
    git reset --soft origin/develop
    git commit -m "PR1"

    # Squash PR2 - THIS BREAKS
    git checkout pr2-branch
    git reset --soft pr1-branch  # pr1-branch is now squashed
    git commit -m "PR2"          # This commit contains WAY too much!

The problem: PR2's branch was built on the OLD pr1-branch (with many commits).
When you reset to the NEW squashed pr1-branch, the diff includes:
- PR2's actual changes ✓
- Changes from develop that were merged into PR1 ✗
- Other unrelated changes ✗

You end up with hundreds of files changed instead of the few PR2 actually touched.

### The correct approach

The key insight: Extract the diff between ORIGINAL adjacent branch tips.

Before modifying anything, save the original commit hashes:
    OLD_PR1 = original tip of pr1-branch
    OLD_PR2 = original tip of pr2-branch
    OLD_PR3 = original tip of pr3-branch

Then:

1. Squash PR1 (the base of the stack):
       git checkout pr1-branch
       git reset --soft origin/develop
       git commit -m "PR1 message"

   PR1 is straightforward - just squash all commits since develop.

2. For each subsequent PR, extract and apply only its unique changes:
       git checkout pr2-branch
       git reset --hard pr1-branch           # Start from squashed PR1
       git diff OLD_PR1...OLD_PR2 | git apply --3way
       git commit -m "PR2 message"

   The diff `OLD_PR1...OLD_PR2` contains ONLY the changes PR2 introduced,
   not any history from PR1 or develop.

3. Repeat for PR3, PR4, etc:
       git checkout pr3-branch
       git reset --hard pr2-branch           # Start from squashed PR2
       git diff OLD_PR2...OLD_PR3 | git apply --3way
       git commit -m "PR3 message"

4. Review and push all branches at once.


Why This Minimizes Conflicts
----------------------------

- `git apply --3way` does a three-way merge for conflicts
- You resolve conflicts ONCE per PR, not once per original commit
- If PR2 had 10 commits, a normal rebase might have 10 conflict rounds
- With this approach, you have at most 1 conflict round per PR

The trade-off: You lose the granular commit history within each PR.
But if you're squash-merging anyway, that history would be lost regardless.


Safety Features
---------------

- Validates the PR stack before starting (correct base branches)
- Fetches latest from remote
- Checks for uncommitted changes
- Shows a summary before any destructive operations
- All pushes are batched at the end with confirmation
- If you abort before pushing, changes remain local only
- Uses `--force-with-lease` to prevent overwriting others' changes
"""

import re
import shlex
import subprocess
from dataclasses import dataclass

import click


@dataclass
class PRInfo:
    branch: str
    base_branch: str
    pr_number: int | None
    original_tip: str | None = None


@dataclass
class StrategyAnalysis:
    """Analysis of squash vs rebase strategy for a PR."""

    branch: str
    commit_count: int
    files_changed: list[str]
    diff_stats: str
    # Squash analysis
    squash_clean: bool  # True if squash would apply cleanly
    squash_conflict_files: list[str]  # Files with conflicts in squash
    # Rebase analysis
    rebase_conflict_count: int  # Number of commits that would conflict
    rebase_conflict_files: list[str]  # Files with conflicts in rebase


def run_cmd(
    cmd: str, check: bool = True, capture: bool = True
) -> subprocess.CompletedProcess:
    """Run a shell command."""
    result = subprocess.run(cmd, shell=True, capture_output=capture, text=True)
    if check and result.returncode != 0:
        if capture:
            click.echo(f"Error: {result.stderr}", err=True)
        raise click.ClickException(f"Command failed: {cmd}")
    return result


def run_cmd_interactive(cmd: str) -> int:
    """Run a shell command interactively (for conflict resolution)."""
    return subprocess.run(cmd, shell=True).returncode


def get_current_branch() -> str:
    """Get the current git branch."""
    result = run_cmd("git branch --show-current")
    return result.stdout.strip()


def get_remote_tip(branch: str) -> str:
    """Get the commit hash of the remote branch tip."""
    result = run_cmd(f"git rev-parse origin/{branch}", check=False)
    if result.returncode != 0:
        raise click.ClickException(f"Branch origin/{branch} not found")
    return result.stdout.strip()


def get_local_tip(branch: str) -> str:
    """Get the commit hash of the local branch tip."""
    result = run_cmd(f"git rev-parse {branch}", check=False)
    if result.returncode != 0:
        raise click.ClickException(f"Branch {branch} not found")
    return result.stdout.strip()


def fetch_remote() -> None:
    """Fetch from origin."""
    click.echo("Fetching from origin...")
    run_cmd("git fetch origin")


def get_pr_info(branch: str) -> PRInfo:
    """Get PR information for a branch using gh CLI."""
    result = run_cmd(
        f"gh pr view {branch} --json number,baseRefName 2>/dev/null",
        check=False,
    )
    if result.returncode != 0:
        return PRInfo(branch=branch, base_branch="", pr_number=None)

    import json

    data = json.loads(result.stdout)
    return PRInfo(
        branch=branch,
        base_branch=data.get("baseRefName", ""),
        pr_number=data.get("number"),
    )


def check_branch_exists_remote(branch: str) -> bool:
    """Check if a branch exists on the remote."""
    result = run_cmd(f"git ls-remote --heads origin {branch}", check=False)
    return bool(result.stdout.strip())


def check_local_up_to_date(branch: str) -> bool:
    """Check if local branch is up to date with remote."""
    local = run_cmd(f"git rev-parse {branch} 2>/dev/null", check=False)
    remote = run_cmd(f"git rev-parse origin/{branch} 2>/dev/null", check=False)

    if local.returncode != 0 or remote.returncode != 0:
        return False

    return local.stdout.strip() == remote.stdout.strip()


def has_uncommitted_changes() -> bool:
    """Check if there are uncommitted changes."""
    result = run_cmd("git status --porcelain")
    return bool(result.stdout.strip())


def get_commit_list(from_ref: str, to_ref: str) -> list[tuple[str, str]]:
    """Get list of (hash, message) tuples between two refs."""
    result = run_cmd(
        f"git log --pretty=format:'%h|%s' {from_ref}..{to_ref}",
        check=False,
    )
    if not result.stdout.strip():
        return []
    commits = []
    for line in result.stdout.strip().split("\n"):
        if "|" in line:
            hash_part, msg = line.split("|", 1)
            commits.append((hash_part.strip(), msg.strip()))
    return commits


def try_squash_dry_run(
    diff_content: str, target_branch: str, original_branch: str
) -> tuple[bool, list[str]]:
    """
    Try applying the squash diff without committing.
    Returns (is_clean, list_of_conflict_files).
    """
    import tempfile

    # Write diff to temp file to avoid shell escaping issues
    with tempfile.NamedTemporaryFile(mode="w", suffix=".patch", delete=False) as f:
        f.write(diff_content)
        patch_file = f.name

    try:
        # Checkout target branch
        run_cmd(f"git checkout {target_branch}", check=False)

        # Try apply with --check (dry run)
        result = run_cmd(f"git apply --check --3way {patch_file}", check=False)

        if result.returncode == 0:
            return True, []

        # Parse conflict files from stderr
        conflict_files = []
        for line in result.stderr.split("\n"):
            # Look for "error: patch failed:" or similar
            if "error:" in line.lower() and "/" in line:
                # Extract filename
                parts = line.split(":")
                for part in parts:
                    part = part.strip()
                    if "/" in part or part.endswith(".py") or part.endswith(".ts"):
                        conflict_files.append(part.split()[-1])
                        break

        # Dedupe
        conflict_files = list(set(conflict_files))
        return False, conflict_files

    finally:
        # Cleanup and return to original branch
        import os

        os.unlink(patch_file)
        run_cmd(f"git checkout {original_branch}", check=False)
        run_cmd("git reset --hard HEAD", check=False)


def try_rebase_dry_run(
    branch: str, old_base: str, new_base: str, original_branch: str
) -> tuple[int, int, list[str]]:
    """
    Try rebasing to count conflicts.
    Returns (conflicts_count, total_commits, list_of_conflict_files).
    """
    import uuid

    temp_branch = f"temp-rebase-test-{uuid.uuid4().hex[:8]}"
    conflict_files = set()
    conflicts_count = 0

    try:
        # Create temp branch at the branch tip
        run_cmd(f"git branch {temp_branch} {branch}")
        run_cmd(f"git checkout {temp_branch}")

        # Try rebase
        result = run_cmd(f"git rebase --onto {new_base} {old_base}", check=False)

        if result.returncode == 0:
            # Clean rebase
            total = len(get_commit_list(new_base, temp_branch))
            return 0, total, []

        # There are conflicts - count them
        total_commits = len(get_commit_list(old_base, branch))

        while True:
            # Check for conflicts
            status = run_cmd("git status --porcelain", check=False)
            conflict_lines = [
                line for line in status.stdout.split("\n") if line.startswith("UU")
            ]

            if conflict_lines:
                conflicts_count += 1
                for line in conflict_lines:
                    # Extract filename (format: "UU filename")
                    parts = line.split(None, 1)
                    if len(parts) > 1:
                        conflict_files.add(parts[1])

                # Skip this commit and continue
                skip_result = run_cmd("git rebase --skip", check=False)
                if skip_result.returncode != 0:
                    # Check if rebase is done or stuck
                    if "No rebase in progress" in skip_result.stderr:
                        break
                    # Try to abort if stuck
                    run_cmd("git rebase --abort", check=False)
                    break
            else:
                # No more conflicts
                break

        return conflicts_count, total_commits, list(conflict_files)

    finally:
        # Cleanup
        run_cmd("git rebase --abort", check=False)
        run_cmd(f"git checkout {original_branch}", check=False)
        run_cmd(f"git branch -D {temp_branch}", check=False)


def analyze_strategy_options(
    pr_info: PRInfo,
    prev_original_tip: str,
    new_base: str,
    original_branch: str,
) -> StrategyAnalysis:
    """
    Analyze a branch to help user decide between squash and rebase.

    Args:
        pr_info: The PR to analyze
        prev_original_tip: The original tip of the previous PR (old base)
        new_base: The new base to rebase onto (squashed previous PR)
        original_branch: Branch to return to after analysis
    """
    old_base = prev_original_tip
    branch_tip = pr_info.original_tip

    # Get commit count and list
    commits = get_commit_list(old_base, branch_tip)
    commit_count = len(commits)

    # Get files changed
    files_result = run_cmd(f"git diff --name-only {old_base}...{branch_tip}", check=False)
    files_changed = [f for f in files_result.stdout.strip().split("\n") if f]

    # Get diff stats
    stats_result = run_cmd(f"git diff --stat {old_base}...{branch_tip}", check=False)
    diff_stats = stats_result.stdout.strip().split("\n")[-1] if stats_result.stdout.strip() else ""

    # Get the diff content for squash analysis
    diff_content = run_cmd(f"git diff {old_base}...{branch_tip}", check=False).stdout

    # Try squash dry run
    squash_clean, squash_conflict_files = try_squash_dry_run(
        diff_content, new_base, original_branch
    )

    # Try rebase dry run
    rebase_conflicts, total_commits, rebase_conflict_files = try_rebase_dry_run(
        branch_tip, old_base, new_base, original_branch
    )

    return StrategyAnalysis(
        branch=pr_info.branch,
        commit_count=commit_count,
        files_changed=files_changed,
        diff_stats=diff_stats,
        squash_clean=squash_clean,
        squash_conflict_files=squash_conflict_files,
        rebase_conflict_count=rebase_conflicts,
        rebase_conflict_files=rebase_conflict_files,
    )


def display_strategy_analysis(
    pr_info: PRInfo, analysis: StrategyAnalysis, commits: list[tuple[str, str]]
) -> None:
    """Display the strategy analysis to the user."""
    click.echo(f"\n{'━' * 60}")
    click.echo(f"PR #{pr_info.pr_number}: {pr_info.branch}")
    click.echo(f"{'━' * 60}")

    # Basic stats
    click.echo(f"\nCommits: {analysis.commit_count}")
    if commits:
        for hash_, msg in commits[:5]:  # Show first 5
            click.echo(f"  • {hash_} {msg[:50]}{'...' if len(msg) > 50 else ''}")
        if len(commits) > 5:
            click.echo(f"  ... and {len(commits) - 5} more")

    click.echo(f"\nFiles changed: {len(analysis.files_changed)}")
    for f in analysis.files_changed[:5]:
        click.echo(f"  • {f}")
    if len(analysis.files_changed) > 5:
        click.echo(f"  ... and {len(analysis.files_changed) - 5} more")

    if analysis.diff_stats:
        click.echo(f"\nDiff: {analysis.diff_stats}")

    # Strategy comparison
    click.echo(f"\n{'─' * 60}")
    click.echo("Strategy comparison:")
    click.echo(f"{'─' * 60}")

    # Squash column
    if analysis.squash_clean:
        squash_status = "✓ Clean, no conflicts"
    else:
        squash_status = f"⚠ {len(analysis.squash_conflict_files)} file(s) may conflict"

    # Rebase column
    if analysis.rebase_conflict_count == 0:
        rebase_status = "✓ Clean, no conflicts"
    else:
        rebase_status = f"⚠ {analysis.rebase_conflict_count}/{analysis.commit_count} commits conflict"

    click.echo(f"\n  SQUASH (→ 1 commit):")
    click.echo(f"    {squash_status}")
    if analysis.squash_conflict_files:
        for f in analysis.squash_conflict_files[:3]:
            click.echo(f"      - {f}")
    click.echo(f"    Resolve: {'0 times' if analysis.squash_clean else '1 time'}")

    click.echo(f"\n  REBASE (keep {analysis.commit_count} commits):")
    click.echo(f"    {rebase_status}")
    if analysis.rebase_conflict_files:
        for f in analysis.rebase_conflict_files[:3]:
            click.echo(f"      - {f}")
    click.echo(
        f"    Resolve: up to {analysis.rebase_conflict_count} time(s)"
        if analysis.rebase_conflict_count > 0
        else "    Resolve: 0 times"
    )

    # Recommendation
    click.echo(f"\n{'─' * 60}")
    if analysis.commit_count == 1:
        click.echo("💡 Recommendation: Only 1 commit, both strategies are equivalent")
    elif analysis.squash_clean and analysis.rebase_conflict_count > 0:
        click.echo("💡 Recommendation: SQUASH (fewer conflicts)")
    elif not analysis.squash_clean and analysis.rebase_conflict_count == 0:
        click.echo("💡 Recommendation: REBASE (fewer conflicts)")
    elif analysis.squash_clean and analysis.rebase_conflict_count == 0:
        click.echo("💡 Recommendation: Both clean - choose based on history preference")
    else:
        # Both have conflicts
        if len(analysis.squash_conflict_files) <= analysis.rebase_conflict_count:
            click.echo("💡 Recommendation: SQUASH (resolve conflicts once)")
        else:
            click.echo("💡 Recommendation: REBASE (may have fewer total conflicts)")


def validate_stack(branches: list[str], base_branch: str) -> list[PRInfo]:
    """Validate that the branches form a proper stack."""
    click.echo("\nValidating PR stack...")

    pr_infos = []
    expected_base = base_branch

    for branch in branches:
        pr_info = get_pr_info(branch)

        if pr_info.pr_number is None:
            raise click.ClickException(f"No PR found for branch: {branch}")

        if pr_info.base_branch != expected_base:
            raise click.ClickException(
                f"PR #{pr_info.pr_number} ({branch}) has base '{pr_info.base_branch}', "
                f"expected '{expected_base}'"
            )

        pr_info.original_tip = get_remote_tip(branch)
        pr_infos.append(pr_info)

        click.echo(
            f"  PR #{pr_info.pr_number}: {branch} -> {pr_info.base_branch} "
            f"(tip: {pr_info.original_tip[:8]})"
        )

        expected_base = branch

    return pr_infos


def generate_commit_message_with_claude(
    branch_name: str,
    diff: str | None = None,
    commit_history: str | None = None,
    source: str = "diff",
) -> str | None:
    """Use Claude CLI to generate a commit message from a diff or commit history."""
    click.echo(f"Generating commit message with Claude (from {source})...")

    if source == "diff" and diff:
        prompt = f"""Summarize this git diff into a concise commit message.
The branch name is: {branch_name}

Rules:
- First line should be a short summary (max 72 chars)
- Leave a blank line after the first line
- Then add bullet points for the main changes
- Focus on WHAT changed and WHY, not HOW
- Be concise but informative

Diff:
{diff[:50000]}"""
    elif source == "commits" and commit_history:
        prompt = f"""Summarize these commit messages into a single concise commit message.
The branch name is: {branch_name}

Rules:
- First line should be a short summary (max 72 chars)
- Leave a blank line after the first line
- Then add bullet points for the main changes
- Combine related commits into single bullet points
- Focus on WHAT changed and WHY
- Be concise but informative

Commit history:
{commit_history[:50000]}"""
    else:
        click.echo("No content to summarize", err=True)
        return None

    try:
        result = subprocess.run(
            ["claude", "-p", prompt],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
        else:
            click.echo(f"Claude CLI failed: {result.stderr}", err=True)
            return None
    except FileNotFoundError:
        click.echo("Claude CLI not found. Install with: npm install -g @anthropic-ai/claude-code", err=True)
        return None
    except subprocess.TimeoutExpired:
        click.echo("Claude CLI timed out", err=True)
        return None


def get_commit_history(from_ref: str, to_ref: str) -> str:
    """Get commit messages between two refs."""
    result = run_cmd(
        f"git log --pretty=format:'%s%n%b%n---' {from_ref}..{to_ref}",
        check=False,
    )
    return result.stdout.strip()


def squash_first_pr(pr_info: PRInfo, base_branch: str, summarize: bool = False) -> str:
    """Squash the first PR in the stack. Returns the commit message used."""
    click.echo(f"\n{'=' * 60}")
    click.echo(f"Squashing PR #{pr_info.pr_number}: {pr_info.branch}")
    click.echo(f"{'=' * 60}")

    # Get commit history before resetting (we'll lose it after reset)
    commit_history = get_commit_history(f"origin/{base_branch}", pr_info.branch)

    # Checkout the branch
    run_cmd(f"git checkout {pr_info.branch}")

    # Reset soft to base
    run_cmd(f"git reset --soft origin/{base_branch}")

    # Get commit message
    default_msg = f"Squashed: {pr_info.branch}"

    # Optionally generate with Claude
    if summarize:
        click.echo("\nGenerate commit message with Claude?")
        click.echo("  1. From diff (code changes)")
        click.echo("  2. From commit history (commit messages)")
        click.echo("  3. Skip")
        choice = click.prompt("Choice", type=click.Choice(["1", "2", "3"]), default="3")

        ai_msg = None
        if choice == "1":
            diff = run_cmd("git diff --cached", check=False).stdout
            ai_msg = generate_commit_message_with_claude(pr_info.branch, diff=diff, source="diff")
        elif choice == "2":
            ai_msg = generate_commit_message_with_claude(pr_info.branch, commit_history=commit_history, source="commits")

        if ai_msg:
            click.echo(f"\n--- Generated message ---\n{ai_msg}\n-------------------------\n")
            click.echo("What would you like to do?")
            click.echo("  1. Use this message")
            click.echo("  2. Edit (enter your own)")
            click.echo("  3. Skip (use default)")
            action = click.prompt("Choice", type=click.Choice(["1", "2", "3"]), default="1")

            if action == "1":
                msg = ai_msg
            elif action == "2":
                msg = click.prompt("Commit message", default=default_msg)
            else:
                msg = click.prompt("Commit message", default=default_msg)
        else:
            msg = click.prompt("Commit message", default=default_msg)
    else:
        msg = click.prompt("Commit message", default=default_msg)

    # Commit
    run_cmd(f"git commit -m {shlex.quote(msg)}")

    click.echo(f"Done squashing PR #{pr_info.pr_number} (not pushed yet)")
    return msg


def squash_subsequent_pr(
    pr_info: PRInfo, prev_pr_info: PRInfo, prev_branch_local: str, summarize: bool = False
) -> str | None:
    """Squash a subsequent PR in the stack. Returns the commit message used, or None if empty."""
    click.echo(f"\n{'=' * 60}")
    click.echo(f"Squashing PR #{pr_info.pr_number}: {pr_info.branch}")
    click.echo(f"{'=' * 60}")

    # Get commit history before any changes (between the original tips)
    commit_history = get_commit_history(prev_pr_info.original_tip, pr_info.original_tip)

    # Checkout the branch
    run_cmd(f"git checkout {pr_info.branch}")

    # Reset hard to previous (squashed) branch - use local ref since we haven't pushed yet
    run_cmd(f"git reset --hard {prev_branch_local}")

    # Get the diff between original tips (we'll use this for both applying and summarizing)
    diff_cmd = f"git diff {prev_pr_info.original_tip}...{pr_info.original_tip}"
    diff_content = run_cmd(diff_cmd, check=False).stdout

    # Apply the diff
    click.echo(
        f"Applying changes from {prev_pr_info.original_tip[:8]}...{pr_info.original_tip[:8]}"
    )

    apply_result = run_cmd(f"{diff_cmd} | git apply --3way", check=False)

    if apply_result.returncode != 0:
        # Check if there are conflicts
        status = run_cmd("git status --porcelain")
        if "U" in status.stdout or "AA" in status.stdout or "DD" in status.stdout:
            click.echo("\nConflicts detected! Please resolve them.")
            click.echo("Files with conflicts:")
            run_cmd("git status", capture=False)

            click.echo("\nResolve the conflicts, then run: git add .")
            if not click.confirm(
                "Have you resolved all conflicts and staged the changes?"
            ):
                raise click.ClickException("Aborted by user")

    # Check if there are changes to commit
    status = run_cmd("git status --porcelain")
    if not status.stdout.strip():
        click.echo("No changes to commit (PR might be empty after squash)")
        return None

    # Get commit message
    default_msg = f"Squashed: {pr_info.branch}"

    # Optionally generate with Claude
    if summarize:
        click.echo("\nGenerate commit message with Claude?")
        click.echo("  1. From diff (code changes)")
        click.echo("  2. From commit history (commit messages)")
        click.echo("  3. Skip")
        choice = click.prompt("Choice", type=click.Choice(["1", "2", "3"]), default="3")

        ai_msg = None
        if choice == "1":
            ai_msg = generate_commit_message_with_claude(pr_info.branch, diff=diff_content, source="diff")
        elif choice == "2":
            ai_msg = generate_commit_message_with_claude(pr_info.branch, commit_history=commit_history, source="commits")

        if ai_msg:
            click.echo(f"\n--- Generated message ---\n{ai_msg}\n-------------------------\n")
            click.echo("What would you like to do?")
            click.echo("  1. Use this message")
            click.echo("  2. Edit (enter your own)")
            click.echo("  3. Skip (use default)")
            action = click.prompt("Choice", type=click.Choice(["1", "2", "3"]), default="1")

            if action == "1":
                msg = ai_msg
            elif action == "2":
                msg = click.prompt("Commit message", default=default_msg)
            else:
                msg = click.prompt("Commit message", default=default_msg)
        else:
            msg = click.prompt("Commit message", default=default_msg)
    else:
        msg = click.prompt("Commit message", default=default_msg)

    # Commit
    run_cmd(f"git commit -m {shlex.quote(msg)}")

    click.echo(f"Done squashing PR #{pr_info.pr_number} (not pushed yet)")
    return msg


def rebase_first_pr(pr_info: PRInfo, base_branch: str) -> str:
    """Rebase the first PR onto base, keeping individual commits. Returns a summary."""
    click.echo(f"\n{'=' * 60}")
    click.echo(f"Rebasing PR #{pr_info.pr_number}: {pr_info.branch} (keeping commits)")
    click.echo(f"{'=' * 60}")

    # Checkout the branch
    run_cmd(f"git checkout {pr_info.branch}")

    # Rebase onto base
    result = run_cmd(f"git rebase origin/{base_branch}", check=False)

    if result.returncode != 0:
        click.echo("\nConflicts detected during rebase!")
        click.echo("Please resolve them, then run: git rebase --continue")
        click.echo("Or run: git rebase --abort to cancel")

        while True:
            status = run_cmd("git status --porcelain", check=False)
            if "UU" in status.stdout or "AA" in status.stdout:
                run_cmd("git status", capture=False)
                if not click.confirm("Have you resolved all conflicts?"):
                    raise click.ClickException("Aborted by user")

                cont_result = run_cmd("git rebase --continue", check=False)
                if cont_result.returncode == 0:
                    break
            else:
                break

    # Count commits after rebase
    commit_count = len(get_commit_list(f"origin/{base_branch}", pr_info.branch))
    msg = f"Rebased: {pr_info.branch} ({commit_count} commits)"

    click.echo(f"Done rebasing PR #{pr_info.pr_number} - {commit_count} commits (not pushed yet)")
    return msg


def rebase_subsequent_pr(
    pr_info: PRInfo, prev_pr_info: PRInfo, prev_branch_local: str
) -> str | None:
    """Rebase a subsequent PR onto the previous branch, keeping individual commits."""
    click.echo(f"\n{'=' * 60}")
    click.echo(f"Rebasing PR #{pr_info.pr_number}: {pr_info.branch} (keeping commits)")
    click.echo(f"{'=' * 60}")

    # Checkout the branch
    run_cmd(f"git checkout {pr_info.branch}")

    # Rebase --onto new base from old base
    # git rebase --onto <new_base> <old_base> <branch>
    old_base = prev_pr_info.original_tip
    new_base = prev_branch_local

    click.echo(f"Rebasing onto {new_base} from {old_base[:8]}")

    result = run_cmd(f"git rebase --onto {new_base} {old_base}", check=False)

    if result.returncode != 0:
        click.echo("\nConflicts detected during rebase!")
        click.echo("Please resolve them, then run: git rebase --continue")
        click.echo("Or run: git rebase --abort to cancel")

        while True:
            status = run_cmd("git status --porcelain", check=False)
            if "UU" in status.stdout or "AA" in status.stdout:
                run_cmd("git status", capture=False)
                if not click.confirm("Have you resolved all conflicts?"):
                    raise click.ClickException("Aborted by user")

                cont_result = run_cmd("git rebase --continue", check=False)
                if cont_result.returncode == 0:
                    break
            else:
                break

    # Count commits after rebase
    commit_count = len(get_commit_list(new_base, pr_info.branch))

    if commit_count == 0:
        click.echo("No commits after rebase (PR might be empty)")
        return None

    msg = f"Rebased: {pr_info.branch} ({commit_count} commits)"
    click.echo(f"Done rebasing PR #{pr_info.pr_number} - {commit_count} commits (not pushed yet)")
    return msg


def prompt_strategy_choice(
    pr_info: PRInfo,
    analysis: StrategyAnalysis,
    commits: list[tuple[str, str]],
) -> str:
    """
    Display analysis and prompt user for strategy choice.
    Returns 'squash', 'rebase', or 'skip'.
    """
    display_strategy_analysis(pr_info, analysis, commits)

    click.echo("\nChoose strategy:")
    click.echo("  1. Squash (combine into 1 commit)")
    click.echo(f"  2. Rebase (keep {analysis.commit_count} commits)")
    click.echo("  3. Skip this PR")

    choice = click.prompt(
        "Choice",
        type=click.Choice(["1", "2", "3"]),
        default="1" if analysis.squash_clean else "2" if analysis.rebase_conflict_count == 0 else "1",
    )

    if choice == "1":
        return "squash"
    elif choice == "2":
        return "rebase"
    else:
        return "skip"


def resolve_to_branch(identifier: str) -> str:
    """
    Resolve a PR identifier to a branch name.

    Accepts:
    - Branch name: "feature-branch"
    - PR URL: "https://github.com/org/repo/pull/123"

    Returns the branch name.
    """
    identifier = identifier.strip()

    # Check if it's a GitHub PR URL
    url_match = re.match(r"https?://github\.com/[^/]+/[^/]+/pull/(\d+)", identifier)
    if url_match:
        pr_number = url_match.group(1)
        return get_branch_from_pr_number(pr_number)

    # Otherwise, assume it's a branch name
    return identifier


def get_branch_from_pr_number(pr_number: str) -> str:
    """Get the branch name for a PR number using gh CLI."""
    result = run_cmd(
        f"gh pr view {pr_number} --json headRefName -q '.headRefName'",
        check=False,
    )
    if result.returncode != 0:
        raise click.ClickException(f"Could not find PR #{pr_number}")
    return result.stdout.strip()


def parse_branches(ctx, param, value: str) -> list[str]:
    """Parse comma-separated branch names, PR numbers, or PR URLs."""
    if not value:
        return []

    identifiers = [b.strip() for b in value.split(",") if b.strip()]
    branches = []

    for identifier in identifiers:
        branch = resolve_to_branch(identifier)
        click.echo(f"  Resolved '{identifier}' -> '{branch}'")
        branches.append(branch)

    return branches


@click.group()
def cli():
    """CLI tool for managing stacked PRs."""
    pass


@cli.command()
@click.option(
    "--branches",
    "-B",
    required=True,
    callback=parse_branches,
    help="Comma-separated list of branches or PR URLs (in stack order)",
)
@click.option(
    "--base",
    "-b",
    default="develop",
    help="Base branch that the first PR targets (default: develop)",
)
@click.option(
    "--fetch/--no-fetch",
    default=True,
    help="Fetch from origin before starting (default: True)",
)
@click.option(
    "--summarize",
    "-s",
    is_flag=True,
    default=False,
    help="Use Claude CLI to generate commit message summaries (asks per branch)",
)
@click.option(
    "--analyze/--no-analyze",
    "-a",
    default=True,
    help="Analyze and show conflict prediction before each PR (default: True)",
)
def squash(branches: list[str], base: str, fetch: bool, summarize: bool, analyze: bool):
    """
    Process stacked PRs - squash or rebase each one.

    For each PR, you can choose to:
    - Squash: Combine all commits into one
    - Rebase: Keep individual commits

    The tool analyzes potential conflicts for each strategy to help you decide.

    Branches should be listed in order from base to top of the stack.

    Examples:
        uv run stacked.py squash -B feature-part1,feature-part2
        uv run stacked.py squash -B "https://github.com/org/repo/pull/123,https://github.com/org/repo/pull/124"
        uv run stacked.py squash -B branch1,branch2 --summarize
        uv run stacked.py squash -B branch1,branch2 --no-analyze  # Skip analysis
    """
    if len(branches) < 1:
        raise click.ClickException("At least one branch is required")

    branches = list(branches)

    # Check for uncommitted changes
    if has_uncommitted_changes():
        raise click.ClickException(
            "You have uncommitted changes. Please commit or stash them first."
        )

    # Save current branch to return to later
    original_branch = get_current_branch()

    # Fetch if requested
    if fetch:
        fetch_remote()

    # Check if base branch exists
    if not check_branch_exists_remote(base):
        raise click.ClickException(f"Base branch '{base}' not found on remote")

    # Check all branches exist on remote
    for branch in branches:
        if not check_branch_exists_remote(branch):
            raise click.ClickException(f"Branch '{branch}' not found on remote")

    # Validate the stack
    pr_infos = validate_stack(branches, base)

    # Show summary and confirm
    click.echo(f"\n{'=' * 60}")
    click.echo("Summary")
    click.echo(f"{'=' * 60}")
    click.echo(f"Base branch: {base}")
    click.echo(f"PRs to squash ({len(pr_infos)}):")
    for i, pr in enumerate(pr_infos):
        click.echo(f"  {i + 1}. PR #{pr.pr_number}: {pr.branch}")

    if not click.confirm("\nProceed?"):
        raise click.ClickException("Aborted by user")

    # Track processed branches for pushing later
    processed_branches: list[tuple[PRInfo, str, str]] = []  # (pr_info, summary_msg, strategy)

    # Process each PR locally (no pushing yet)
    try:
        for i, pr_info in enumerate(pr_infos):
            if i == 0:
                # First PR - simpler analysis (just rebase onto base)
                if analyze:
                    commits = get_commit_list(f"origin/{base}", pr_info.original_tip)
                    commit_count = len(commits)

                    click.echo(f"\n{'━' * 60}")
                    click.echo(f"PR #{pr_info.pr_number}: {pr_info.branch}")
                    click.echo(f"{'━' * 60}")
                    click.echo(f"\nCommits: {commit_count}")
                    for hash_, msg_text in commits[:5]:
                        click.echo(f"  • {hash_} {msg_text[:50]}{'...' if len(msg_text) > 50 else ''}")
                    if len(commits) > 5:
                        click.echo(f"  ... and {len(commits) - 5} more")

                    click.echo("\nChoose strategy:")
                    click.echo("  1. Squash (combine into 1 commit)")
                    click.echo(f"  2. Rebase (keep {commit_count} commits)")
                    click.echo("  3. Skip this PR")
                    choice = click.prompt("Choice", type=click.Choice(["1", "2", "3"]), default="1")

                    if choice == "3":
                        click.echo(f"Skipping PR #{pr_info.pr_number}")
                        continue
                    strategy = "squash" if choice == "1" else "rebase"
                else:
                    strategy = "squash"

                if strategy == "squash":
                    msg = squash_first_pr(pr_info, base, summarize=summarize)
                else:
                    msg = rebase_first_pr(pr_info, base)
                processed_branches.append((pr_info, msg, strategy))

            else:
                # Subsequent PRs - full analysis with conflict prediction
                prev_branch_local = pr_infos[i - 1].branch
                prev_pr_info = pr_infos[i - 1]

                if analyze:
                    click.echo(f"\nAnalyzing PR #{pr_info.pr_number}...")
                    analysis = analyze_strategy_options(
                        pr_info,
                        prev_pr_info.original_tip,
                        prev_branch_local,
                        original_branch,
                    )
                    commits = get_commit_list(prev_pr_info.original_tip, pr_info.original_tip)
                    strategy = prompt_strategy_choice(pr_info, analysis, commits)

                    if strategy == "skip":
                        click.echo(f"Skipping PR #{pr_info.pr_number}")
                        continue
                else:
                    strategy = "squash"

                if strategy == "squash":
                    msg = squash_subsequent_pr(pr_info, prev_pr_info, prev_branch_local, summarize=summarize)
                else:
                    msg = rebase_subsequent_pr(pr_info, prev_pr_info, prev_branch_local)

                if msg:
                    processed_branches.append((pr_info, msg, strategy))

        # Show summary of what will be pushed
        click.echo(f"\n{'=' * 60}")
        click.echo("Ready to push")
        click.echo(f"{'=' * 60}")

        if not processed_branches:
            click.echo("\nNo branches to push (all skipped)")
            return

        click.echo("\nThe following branches will be force-pushed:")
        for pr_info, msg, strategy in processed_branches:
            local_tip = run_cmd(f"git rev-parse {pr_info.branch}").stdout.strip()[:8]
            strategy_label = "squashed" if strategy == "squash" else "rebased"
            click.echo(f"  PR #{pr_info.pr_number}: {pr_info.branch} ({strategy_label})")
            click.echo(f"    {pr_info.original_tip[:8]} -> {local_tip}")
            click.echo(f'    "{msg}"')

        if not click.confirm("\nPush all branches?"):
            click.echo("\nChanges are still local. You can push manually or reset.")
            raise click.ClickException("Aborted by user")

        # Push all branches
        click.echo("\nPushing all branches...")
        for pr_info, _, _ in processed_branches:
            click.echo(f"  Pushing {pr_info.branch}...")
            run_cmd(f"git push --force-with-lease -u origin {pr_info.branch}")

    finally:
        # Return to original branch
        click.echo(f"\nReturning to original branch: {original_branch}")
        run_cmd(f"git checkout {original_branch}", check=False)

    click.echo(f"\n{'=' * 60}")
    click.echo("All done!")
    click.echo(f"{'=' * 60}")

    if processed_branches:
        click.echo("\nNext steps when ready to merge:")
        for i, (pr_info, _, strategy) in enumerate(processed_branches):
            merge_type = "Squash-merge" if strategy == "squash" else "Merge"
            if i == 0:
                click.echo(f"  1. {merge_type} PR #{pr_info.pr_number} to {base}")
            else:
                click.echo(f"  {i + 1}. gh pr edit {pr_info.pr_number} --base {base}")
                click.echo(f"     Then {merge_type.lower()} PR #{pr_info.pr_number} to {base}")


@cli.command()
@click.option(
    "--branches",
    "-B",
    required=True,
    callback=parse_branches,
    help="Comma-separated list of branches or PR URLs (in stack order)",
)
@click.option(
    "--base",
    "-b",
    default="develop",
    help="Base branch that the first PR targets (default: develop)",
)
def validate(branches: list[str], base: str):
    """
    Validate that branches form a proper PR stack.

    Branches should be listed in order from base to top of the stack.

    Examples:
        uv run stacked.py validate -B feature-part1,feature-part2
        uv run stacked.py validate -B "https://github.com/org/repo/pull/123,https://github.com/org/repo/pull/124"
    """
    if len(branches) < 1:
        raise click.ClickException("At least one branch is required")

    fetch_remote()

    # Check if base branch exists
    if not check_branch_exists_remote(base):
        raise click.ClickException(f"Base branch '{base}' not found on remote")

    # Check all branches exist on remote
    for branch in branches:
        if not check_branch_exists_remote(branch):
            raise click.ClickException(f"Branch '{branch}' not found on remote")

    pr_infos = validate_stack(list(branches), base)

    click.echo("\nStack is valid!")
    click.echo(f"  Base: {base}")
    for pr in pr_infos:
        click.echo(f"  -> PR #{pr.pr_number}: {pr.branch}")


if __name__ == "__main__":
    cli()
