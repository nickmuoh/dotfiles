from __future__ import annotations

import time
from typing import TextIO

from .reconcile import Issue, ManagedSkill, Skill

BLUE_BOLD = "\x1b[1;34m"
DIM = "\x1b[2m"
RESET = "\x1b[0m"
ERASE_LINE = "\x1b[2K"

COMPACT_LIMIT = 4


class Console:
    """Minimal terminal output helper with TTY progress and verbose stderr."""

    def __init__(self, stdout: TextIO, stderr: TextIO, *, verbosity: int = 0) -> None:
        self.stdout = stdout
        self.stderr = stderr
        self.verbosity = verbosity
        self.interactive = bool(getattr(stdout, "isatty", lambda: False)())
        self._progress_open = False
        self._started = time.time()

    def phase(self, icon: str, message: str) -> None:
        self._close_progress()
        prefix = f"{BLUE_BOLD}==>{RESET}" if self.interactive else "==>"
        self.stdout.write(f"{prefix} {icon} {message}\n")

    def progress(self, current: int, total: int, message: str) -> None:
        line = f"[{current}/{total}] ⬇️ {message}"

        if self.interactive:
            self.stdout.write(f"\r{ERASE_LINE}{DIM}{line}{RESET}")
            self.stdout.flush()
            self._progress_open = True
        else:
            self.stdout.write(line + "\n")

    def line(self, message: str) -> None:
        self._close_progress()
        self.stdout.write(message + "\n")

    def print_issues(
        self,
        heading: str,
        lockfile: str,
        issues: tuple[Issue, ...],
    ) -> None:
        self.line(heading)

        for issue in issues:
            self.line(f"  ✗ {issue.source}: {issue.skill}")
            self.line(f"    {issue.message}")

        kinds = {issue.kind for issue in issues}

        if "unavailable" in kinds and "indeterminate" in kinds:
            self.line(
                f"Next: edit {lockfile} to fix unavailable entries; "
                "retry when source access is available for the others."
            )
        elif "unavailable" in kinds:
            self.line(f"Next: edit {lockfile} to remove or fix unavailable entries.")
        elif "indeterminate" in kinds:
            self.line(
                "Next: retry when source access is available; "
                "indeterminate entries are preserved."
            )
        elif "ambiguous" in kinds:
            self.line(
                "Next: run `skillx sync` without `--prune`, "
                "or inspect the installed skill and clean it up manually."
            )

        if self.verbosity < 1:
            return

        for issue in issues:
            if not issue.diagnostic:
                continue

            self.stderr.write(f"{issue.source}: {issue.skill}:\n")

            for diag_line in issue.diagnostic.splitlines():
                self.stderr.write(f"  {diag_line}\n")

    def print_plan(
        self,
        installs: tuple[Skill, ...],
        prunes: tuple[ManagedSkill, ...],
    ) -> None:
        if installs:
            self.line("Planned installations:")
            by_source: dict[str, list[str]] = {}

            for skill in installs:
                by_source.setdefault(skill.source, []).append(skill.name)

            for source, names in by_source.items():
                visible = names if self.verbosity else names[:COMPACT_LIMIT]
                extra = len(names) - len(visible)
                suffix = f" … (+{extra} more)" if extra else ""
                self.line(f"  📦 {source}: {', '.join(visible)}{suffix}")

        if prunes:
            self.line("Planned removals:")

            for record in prunes:
                self.line(f"  ✗ {record.source}: {record.skill}")
                self.line(
                    f"    managed installation at {record.path} "
                    "is absent from desired state"
                )

    def print_failure(
        self,
        message: str,
        *,
        status: str = "no-changes",
        diagnostic: str = "",
        debug: str = "",
    ) -> None:
        self.line(f"❌ {message}")

        match status:
            case "rolled-back":
                self.line("Changes were rolled back safely.")
            case "recovery-required":
                self.line("Rollback failed, so manual recovery may be needed.")
            case _:
                self.line("No changes were made.")

        if self.verbosity < 1:
            return

        self.stderr.write(f"skillx: {message}\n")

        if diagnostic:
            self.stderr.write(diagnostic.rstrip() + "\n")

        if self.verbosity > 1 and debug:
            self.stderr.write(debug)

    def finish(self) -> None:
        elapsed = time.time() - self._started
        self.line(f"Finished in {elapsed:.2f}s")

    def _close_progress(self) -> None:
        if self._progress_open:
            self.stdout.write("\n")
            self._progress_open = False
