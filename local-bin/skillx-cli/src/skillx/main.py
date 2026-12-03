from __future__ import annotations

import io
import os
import sys
import traceback
from collections.abc import Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from .adapters import CommandResult, InstallRequest, Mutation, Runtime, default_runtime
from .cli import ArgumentParser
from .reconcile import (
    ConfigError,
    ManagedSkill,
    OwnershipError,
    Skill,
    merge_ownership,
    ownership_records,
    parse_inventory,
    parse_ledger,
    parse_lockfile,
    prune_candidates,
    serialize_ledger,
    validate_skills,
)
from .ui import Console

DEFAULT_LOCKFILE = os.environ.get(
    "LOCKFILE", str(Path.home() / ".agents" / ".skill-lock.json")
)

cli = ArgumentParser(prog="skillx")
cli.enable_subcommands()

common_arguments = cli.add_arguments(
    cli.argument("--lockfile", default=DEFAULT_LOCKFILE),
    cli.argument("-v", "--verbose", action="count", default=0),
)


class SkillxError(RuntimeError):
    """Operational failure carrying stderr diagnostics and rollback status."""

    def __init__(
        self, message: str, diagnostic: str = "", status: str = "no-changes"
    ) -> None:
        super().__init__(message)
        self.diagnostic = diagnostic
        self.status = status


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    word = singular if count == 1 else (plural or f"{singular}s")
    return f"{count} {word}"


def _diagnostics(result: CommandResult) -> str:
    return result.stderr.strip() or result.stdout.strip() or "no diagnostic output"


def _verbosity(arguments: Sequence[str]) -> int:
    count = 0

    for arg in arguments:
        if arg in {"-v", "--verbose"}:
            count += 1
        elif arg.startswith("-") and len(arg) > 1 and set(arg[1:]) == {"v"}:
            count += len(arg) - 1

    return count


def _read_ledger(runtime: Runtime) -> tuple[ManagedSkill, ...]:
    try:
        content = runtime.filesystem.read_text(runtime.ledger)
    except FileNotFoundError:
        return ()

    return parse_ledger(content)


def _load_inventory(result: CommandResult):
    if result.returncode != 0:
        raise SkillxError("inventory command failed", _diagnostics(result))

    return parse_inventory(result.stdout)


def _audit_sources(
    sources: tuple[str, ...],
    runtime: Runtime,
    *,
    fetch_inventory: bool = False,
) -> tuple[dict[str, CommandResult], CommandResult | None]:
    """Run upstream source checks (and optional inventory) in parallel threads.

    subprocess.run() releases the GIL while waiting on each npx child process,
    so a bounded thread pool gives OS-level parallelism without multiprocessing.
    """
    task_count = len(sources) + int(fetch_inventory)

    match task_count:
        case 0:
            return {}, None
        case 1 if fetch_inventory:
            return {}, runtime.npx.inventory()
        case 1:
            source = sources[0]
            return {source: runtime.npx.enumerate_source(source)}, None
        case _:
            workers = min(max(1, runtime.max_workers), task_count)

            with ThreadPoolExecutor(max_workers=workers) as pool:
                source_futures: list[tuple[str, Future[CommandResult]]] = [
                    (source, pool.submit(runtime.npx.enumerate_source, source))
                    for source in sources
                ]
                inv_future = (
                    pool.submit(runtime.npx.inventory) if fetch_inventory else None
                )

                source_results = {
                    source: future.result() for source, future in source_futures
                }
                inv_result = inv_future.result() if inv_future is not None else None

            return source_results, inv_result


def _group_requests(skills: tuple[Skill, ...]) -> tuple[InstallRequest, ...]:
    by_source: dict[str, list[str]] = {}

    for skill in skills:
        by_source.setdefault(skill.source, []).append(skill.name)

    return tuple(
        InstallRequest(source, tuple(names)) for source, names in by_source.items()
    )


def _commit_ledger(
    *,
    mutation: Mutation | None,
    action: str,
    skills: tuple[Skill, ...],
    managed: tuple[ManagedSkill, ...],
    candidates: tuple[ManagedSkill, ...],
    runtime: Runtime,
) -> None:
    """Verify live mutation, update hidden ledger, or roll back on any error."""
    try:
        if mutation is not None and mutation.result.returncode != 0:
            raise SkillxError(f"{action} failed", _diagnostics(mutation.result))

        removed_paths = {record.path for record in candidates}
        remaining = tuple(
            record for record in managed if record.path not in removed_paths
        )

        if skills:
            post_inventory = _load_inventory(runtime.npx.inventory())
            acquired = ownership_records(skills, post_inventory)
            updated = merge_ownership(remaining, acquired)
        else:
            updated = remaining

        runtime.filesystem.write_atomic(runtime.ledger, serialize_ledger(updated))
    except (SkillxError, ConfigError, OSError) as error:
        message = (
            str(error)
            if isinstance(error, SkillxError)
            else f"{action} could not be committed"
        )
        diag = error.diagnostic if isinstance(error, SkillxError) else str(error)
        status = "no-changes"

        if mutation is not None and mutation.has_rollback:
            try:
                mutation.rollback()
            except OSError as rollback_error:
                diag = f"{diag}; rollback failed: {rollback_error}"
                status = "recovery-required"
            else:
                status = "rolled-back"
        elif mutation is not None and mutation.result.returncode == 0:
            status = "recovery-required"

        raise SkillxError(message, diag, status) from error

    if mutation is not None:
        mutation.commit()


@cli.command(help="validate desired and remote state without mutation")
@common_arguments
def check(lockfile: str, runtime: Runtime, console: Console) -> int:
    """Report source and skill availability without changing state."""
    console.phase("🔍", "Auditing desired skill inventory...")

    skills = parse_lockfile(runtime.filesystem.read_text(lockfile))
    unique_sources = tuple(dict.fromkeys(skill.source for skill in skills))
    source_results, _ = _audit_sources(unique_sources, runtime)
    issues = validate_skills(skills, source_results)

    if not issues:
        if not skills:
            console.line("✨ No requested skills; nothing to check.")
        else:
            verb = "skill is" if len(skills) == 1 else "skills are"
            console.line(
                f"✨ All {len(skills)} requested {verb} available from their sources."
            )

        return 0

    has_indeterminate = any(issue.kind == "indeterminate" for issue in issues)

    if has_indeterminate:
        console.line(
            f"🛑 Blocked. {_plural(len(issues), 'skill')} could not be resolved; "
            "no files were changed."
        )
        console.print_issues("Unresolved skills:", lockfile, issues)
        return 1

    console.print_issues("Unavailable skills:", lockfile, issues)
    verb = "skill is" if len(issues) == 1 else "skills are"
    console.line(f"⚠ Check completed: {len(issues)} requested {verb} unavailable.")

    return 1


@cli.command(help="validate and install or update desired skills")
@common_arguments
@cli.argument(
    "--prune",
    action="store_true",
    help="also remove managed skills absent from the lockfile",
)
@cli.argument("--dry-run", action="store_true", help="preview changes without mutating")
def sync(
    lockfile: str, prune: bool, dry_run: bool, runtime: Runtime, console: Console
) -> int:
    """Converge installed skills (and optionally prune retired ones) safely."""
    console.phase("🔍", "Auditing desired skill inventory...")

    skills = parse_lockfile(runtime.filesystem.read_text(lockfile))
    managed = _read_ledger(runtime)

    unique_sources = tuple(dict.fromkeys(skill.source for skill in skills))
    need_inventory = prune and bool(managed)
    source_results, inv_result = _audit_sources(
        unique_sources, runtime, fetch_inventory=need_inventory
    )

    issues = validate_skills(skills, source_results)

    if issues:
        console.line(
            f"🛑 Blocked. {_plural(len(issues), 'skill')} could not be resolved; "
            "no files were changed."
        )
        console.print_issues("Unresolved skills:", lockfile, issues)
        return 1

    pre_inventory = ()
    candidates: tuple[ManagedSkill, ...] = ()

    if need_inventory and inv_result is not None:
        pre_inventory = _load_inventory(inv_result)

        try:
            candidates = prune_candidates(skills, managed, pre_inventory)
        except OwnershipError as error:
            console.line(
                "🛑 Blocked. Ownership could not be established safely; "
                "no files were changed."
            )
            console.print_issues("Unresolved skills:", lockfile, error.issues)
            return 1

    total_changes = len(skills) + len(candidates)

    if total_changes == 0:
        console.line("✨ No requested skills; nothing changed.")
        return 0

    match (bool(skills), bool(candidates)):
        case (True, True):
            verb = "Planning sync" if dry_run else "Syncing"
            console.phase(
                "📦", f"{verb} ({len(skills)} to install, {len(candidates)} to prune)"
            )
        case (False, True):
            verb = "Planning prune for" if dry_run else "Pruning"
            console.phase("📦", f"{verb} {_plural(len(candidates), 'skill')}")
        case (True, False):
            verb = "Planning sync for" if dry_run else "Syncing"
            console.phase("📦", f"{verb} {_plural(len(skills), 'skill')}")

    if dry_run:
        console.print_plan(skills, candidates)
        console.line(
            f"✨ Dry run complete. {total_changes} change(s) planned; "
            "nothing was changed."
        )
        return 0

    requests = _group_requests(skills)
    installed_paths = {item.path for item in pre_inventory}
    removals = tuple(
        record.skill for record in candidates if record.path in installed_paths
    )

    for index, skill in enumerate(skills, start=1):
        console.progress(index, len(skills), f"Fetching {skill.source}: {skill.name}...")

    mutation = (
        runtime.npx.sync_transaction(requests, removals)
        if (requests or removals)
        else None
    )

    match (bool(requests), bool(removals)):
        case (True, True):
            action = "sync"
        case (True, False):
            action = "install"
        case _:
            action = "removal"

    _commit_ledger(
        mutation=mutation,
        action=action,
        skills=skills,
        managed=managed,
        candidates=candidates,
        runtime=runtime,
    )

    if skills:
        console.line(
            f"📦 Installed or updated {_plural(len(skills), 'requested skill')}"
        )

    if removals:
        console.line(f"📦 Removed {_plural(len(removals), 'managed skill')}")

    console.line(f"📝 Updated ownership ledger: {runtime.ledger}")
    console.line(f"🎉 Reconciled {_plural(total_changes, 'skill')}.")

    return 0


def main(argv: Sequence[str] | None = None, *, runtime: Runtime | None = None) -> int:
    """Parse arguments, run the selected subcommand, and return an exit code."""
    runtime = default_runtime() if runtime is None else runtime
    arguments = list(sys.argv[1:] if argv is None else argv)
    parser_stderr = io.StringIO()

    try:
        with redirect_stdout(runtime.stdout), redirect_stderr(parser_stderr):
            args = cli.parse_args(arguments)
    except SystemExit as error:
        code = 0 if error.code is None else int(error.code)

        if code == 0:
            return 0

        console = Console(
            runtime.stdout, runtime.stderr, verbosity=_verbosity(arguments)
        )
        console.print_failure(
            "invalid command usage",
            diagnostic=parser_stderr.getvalue(),
            debug="".join(traceback.format_exception(error)),
        )
        console.finish()
        return 2

    if args.command is None:
        cli.print_help(file=runtime.stdout)
        return 0

    console = Console(runtime.stdout, runtime.stderr, verbosity=args.verbose)
    args.runtime = runtime
    args.console = console
    exit_code = 2

    try:
        exit_code = args.func(args)
    except SkillxError as error:
        console.print_failure(
            str(error),
            status=error.status,
            diagnostic=error.diagnostic,
            debug="".join(traceback.format_exception(error)),
        )
    except (ConfigError, OSError) as error:
        console.print_failure(
            str(error),
            debug="".join(traceback.format_exception(error)),
        )

    console.finish()

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
