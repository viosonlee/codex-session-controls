"""Safe, explicit fast-forward updates from the configured Git remote."""
from __future__ import annotations

from pathlib import Path
import subprocess


class UpdateError(RuntimeError):
    pass


def _git(repo: Path, *args: str, quiet: bool = False) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            text=True,
            capture_output=True,
            check=False,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise UpdateError("could not run Git; check that Git is installed and responsive") from exc
    if result.returncode:
        message = result.stderr.strip() or result.stdout.strip()
        if quiet:
            raise UpdateError("could not fetch the branch from origin; check its name and remote access")
        raise UpdateError(message[:400] or "Git update failed")
    return result.stdout.strip()


def update_project(repo_root: Path, *, check_only: bool = False) -> str:
    """Fetch origin and fast-forward the checkout, never overwriting local edits."""
    repo = repo_root.resolve()
    top = Path(_git(repo, "rev-parse", "--show-toplevel")).resolve()
    if top != repo:
        raise UpdateError("project path does not match the Git checkout root")

    try:
        _git(repo, "remote", "get-url", "origin")
    except UpdateError as exc:
        raise UpdateError("no 'origin' remote is configured for this checkout") from exc

    branch = _git(repo, "branch", "--show-current")
    if not branch:
        raise UpdateError("detached HEAD; switch to the release branch before updating")

    if not check_only:
        dirty = _git(repo, "status", "--porcelain", "--untracked-files=all")
        if dirty:
            raise UpdateError("local changes detected; commit or stash them before updating")

    tracking = _git(repo, "for-each-ref", "--format=%(upstream:remotename) %(upstream:remoteref)",
                    f"refs/heads/{branch}")
    remote_ref = f"refs/heads/{branch}"
    if tracking:
        remote, _, remote_ref = tracking.partition(" ")
        if remote != "origin" or not remote_ref.startswith("refs/heads/"):
            raise UpdateError("current branch does not track a branch on origin; update refused")

    # Fetch this exact head, including in single-branch checkouts. Pin the comparison
    # and merge to the same commit even if a background fetch updates the ref.
    target = "refs/remotes/origin/" + remote_ref.removeprefix("refs/heads/")
    _git(repo, "fetch", "--quiet", "origin", f"+{remote_ref}:{target}", quiet=True)
    upstream = _git(repo, "rev-parse", "--verify", f"{target}^{{commit}}")

    counts = _git(repo, "rev-list", "--left-right", "--count", f"HEAD...{upstream}").split()
    if len(counts) != 2:
        raise UpdateError("could not compare the local branch with origin")
    local_ahead, remote_ahead = map(int, counts)

    if local_ahead:
        raise UpdateError("local branch contains commits not present on origin; update refused")
    if not remote_ahead:
        return "already up to date"
    if check_only:
        return f"update available ({remote_ahead} commit(s)); run :cs update"

    _git(repo, "merge", "--ff-only", "--quiet", upstream)
    short_hash = _git(repo, "rev-parse", "--short", "HEAD")
    return f"updated to {short_hash}; new code is used by the next hook invocation"
