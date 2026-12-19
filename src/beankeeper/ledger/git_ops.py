"""Small, auditable git operations for the ledger repository."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from beankeeper.config import GitConfig


class GitError(RuntimeError):
    pass


class GitOps:
    def __init__(self, root: Path, config: GitConfig):
        self.root = root
        self.config = config

    def _run(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["GIT_TERMINAL_PROMPT"] = "0"
        result = subprocess.run(
            ["git", *args],
            cwd=self.root,
            check=False,
            text=True,
            capture_output=True,
            env=env,
            timeout=30,
        )
        if check and result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise GitError(f"git {' '.join(args)} failed: {detail}")
        return result

    def is_repo(self) -> bool:
        try:
            result = self._run("rev-parse", "--is-inside-work-tree", check=False)
        except (OSError, subprocess.SubprocessError):
            return False
        return result.returncode == 0 and result.stdout.strip() == "true"

    def ensure_repo(self) -> None:
        if not self.is_repo():
            raise GitError(f"ledger root is not a git repository: {self.root}")

    def commit(self, paths: list[Path], message: str) -> str:
        if not self.config.enabled or not self.config.auto_commit:
            return ""
        self.ensure_repo()
        rel_paths = [str(path.relative_to(self.root)) for path in paths]
        self._run("add", "--", *rel_paths)
        result = self._run(
            "-c",
            f"user.name={self.config.author_name}",
            "-c",
            f"user.email={self.config.author_email}",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-m",
            message,
            "--",
            *rel_paths,
            check=False,
        )
        if result.returncode != 0:
            combined = (result.stdout + result.stderr).strip()
            if "nothing to commit" in combined:
                return ""
            raise GitError(f"git commit failed: {combined}")
        return self.head()

    def head(self) -> str:
        result = self._run("rev-parse", "HEAD", check=False)
        return result.stdout.strip() if result.returncode == 0 else ""

    def restore(self, paths: list[Path]) -> None:
        """Best-effort restore of only the paths this service touched.

        Tracked files are restored from HEAD; files that did not exist in HEAD
        are removed. Unrelated working-tree changes are left alone.
        """
        if not self.is_repo():
            return
        rel_paths = [str(path.relative_to(self.root)) for path in paths]
        for rel in rel_paths:
            tracked = self._run("ls-files", "--error-unmatch", "--", rel, check=False)
            if tracked.returncode == 0:
                self._run("restore", "--source=HEAD", "--staged", "--worktree", "--", rel, check=False)
            else:
                self._run("rm", "--cached", "--ignore-unmatch", "--", rel, check=False)
                target = self.root / rel
                if target.exists():
                    target.unlink()

    def unstage(self, paths: list[Path]) -> None:
        if not self.is_repo():
            return
        rel_paths = [str(path.relative_to(self.root)) for path in paths]
        self._run("restore", "--staged", "--", *rel_paths, check=False)
