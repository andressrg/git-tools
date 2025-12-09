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
import subprocess
from dataclasses import dataclass

import click


@dataclass
class PRInfo:
    branch: str
    base_branch: str
    pr_number: int | None
    original_tip: str | None = None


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


def squash_first_pr(pr_info: PRInfo, base_branch: str) -> str:
    """Squash the first PR in the stack. Returns the commit message used."""
    click.echo(f"\n{'=' * 60}")
    click.echo(f"Squashing PR #{pr_info.pr_number}: {pr_info.branch}")
    click.echo(f"{'=' * 60}")

    # Checkout the branch
    run_cmd(f"git checkout {pr_info.branch}")

    # Reset soft to base
    run_cmd(f"git reset --soft origin/{base_branch}")

    # Get commit message
    default_msg = f"Squashed: {pr_info.branch}"
    msg = click.prompt("Commit message", default=default_msg)

    # Commit
    run_cmd(f"git commit -m {subprocess.shlex.quote(msg)}")

    click.echo(f"Done squashing PR #{pr_info.pr_number} (not pushed yet)")
    return msg


def squash_subsequent_pr(
    pr_info: PRInfo, prev_pr_info: PRInfo, prev_branch_local: str
) -> str | None:
    """Squash a subsequent PR in the stack. Returns the commit message used, or None if empty."""
    click.echo(f"\n{'=' * 60}")
    click.echo(f"Squashing PR #{pr_info.pr_number}: {pr_info.branch}")
    click.echo(f"{'=' * 60}")

    # Checkout the branch
    run_cmd(f"git checkout {pr_info.branch}")

    # Reset hard to previous (squashed) branch - use local ref since we haven't pushed yet
    run_cmd(f"git reset --hard {prev_branch_local}")

    # Apply the diff between original tips
    click.echo(
        f"Applying changes from {prev_pr_info.original_tip[:8]}...{pr_info.original_tip[:8]}"
    )

    diff_cmd = f"git diff {prev_pr_info.original_tip}...{pr_info.original_tip}"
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
    msg = click.prompt("Commit message", default=default_msg)

    # Commit
    run_cmd(f"git commit -m {subprocess.shlex.quote(msg)}")

    click.echo(f"Done squashing PR #{pr_info.pr_number} (not pushed yet)")
    return msg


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
def squash(branches: list[str], base: str, fetch: bool):
    """
    Squash stacked PRs into single commits.

    Branches should be listed in order from base to top of the stack.

    Examples:
        uv run stacked.py squash -B feature-part1,feature-part2
        uv run stacked.py squash -B "https://github.com/org/repo/pull/123,https://github.com/org/repo/pull/124"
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

    if not click.confirm("\nProceed with squashing?"):
        raise click.ClickException("Aborted by user")

    # Track squashed branches for pushing later
    squashed_branches: list[tuple[PRInfo, str]] = []  # (pr_info, commit_msg)

    # Squash each PR locally (no pushing yet)
    try:
        for i, pr_info in enumerate(pr_infos):
            if i == 0:
                msg = squash_first_pr(pr_info, base)
                squashed_branches.append((pr_info, msg))
            else:
                # Use local branch ref for previous branch (since we haven't pushed)
                prev_branch_local = pr_infos[i - 1].branch
                msg = squash_subsequent_pr(pr_info, pr_infos[i - 1], prev_branch_local)
                if msg:
                    squashed_branches.append((pr_info, msg))

        # Show summary of what will be pushed
        click.echo(f"\n{'=' * 60}")
        click.echo("Ready to push")
        click.echo(f"{'=' * 60}")
        click.echo("\nThe following branches will be force-pushed:")
        for pr_info, msg in squashed_branches:
            local_tip = run_cmd(f"git rev-parse {pr_info.branch}").stdout.strip()[:8]
            click.echo(f"  PR #{pr_info.pr_number}: {pr_info.branch}")
            click.echo(f"    {pr_info.original_tip[:8]} -> {local_tip}")
            click.echo(f'    "{msg}"')

        if not click.confirm("\nPush all branches?"):
            click.echo("\nChanges are still local. You can push manually or reset.")
            raise click.ClickException("Aborted by user")

        # Push all branches
        click.echo("\nPushing all branches...")
        for pr_info, _ in squashed_branches:
            click.echo(f"  Pushing {pr_info.branch}...")
            run_cmd(f"git push --force-with-lease -u origin {pr_info.branch}")

    finally:
        # Return to original branch
        click.echo(f"\nReturning to original branch: {original_branch}")
        run_cmd(f"git checkout {original_branch}", check=False)

    click.echo(f"\n{'=' * 60}")
    click.echo("All done!")
    click.echo(f"{'=' * 60}")
    click.echo("\nNext steps when ready to merge:")
    click.echo(f"  1. Squash-merge PR #{pr_infos[0].pr_number} to {base}")
    for i, pr in enumerate(pr_infos[1:], start=1):
        prev_pr = pr_infos[i - 1]
        click.echo(f"  {i + 1}. gh pr edit {pr.pr_number} --base {base}")
        click.echo(f"     Then squash-merge PR #{pr.pr_number} to {base}")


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
