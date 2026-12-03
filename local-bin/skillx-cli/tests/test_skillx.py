from __future__ import annotations

import io
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from skillx.adapters import CommandResult, InstallRequest, Mutation, Runtime, SubprocessNpx
from skillx.main import main
from skillx.reconcile import Skill, validate_skills


class FakeFilesystem:
    def __init__(self, files: dict[str, str]) -> None:
        self.files = dict(files)
        self.fail_writes: set[str] = set()

    def read_text(self, path: str) -> str:
        if path not in self.files:
            raise FileNotFoundError(path)

        return self.files[path]

    def write_atomic(self, path: str, content: str) -> None:
        if path in self.fail_writes:
            raise OSError(f"cannot write {path}")

        self.files[path] = content


class FakeNpx:
    def __init__(self) -> None:
        self.inventory_result = CommandResult(0, "[]", "")
        self.source_results: dict[str, CommandResult] = {}
        self.mutations: list[tuple[object, ...]] = []
        self.sync_result = CommandResult(0, "", "")
        self.post_install_inventory: CommandResult | None = None
        self.fail_rollback = False
        self.transaction_events: list[str] = []
        self.on_enumerate = None
        self.on_inventory = None

    def inventory(self) -> CommandResult:
        if self.on_inventory is not None:
            self.on_inventory()

        return self.inventory_result

    def enumerate_source(self, source: str) -> CommandResult:
        if self.on_enumerate is not None:
            self.on_enumerate(source)

        return self.source_results[source]

    def sync_transaction(
        self,
        requests: tuple[InstallRequest, ...],
        removals: tuple[str, ...] = (),
    ) -> Mutation:
        for request in requests:
            self.mutations.append(("install", request.source, request.skills))

        for skill in removals:
            self.mutations.append(("remove", skill))

        previous = self.inventory_result

        if self.sync_result.returncode == 0:
            inventory = json.loads(previous.stdout)
            updated = {skill for request in requests for skill in request.skills}
            removed = set(removals)
            inventory = [
                item
                for item in inventory
                if item["name"] not in updated and item["name"] not in removed
            ]
            inventory.extend(
                {
                    "name": skill,
                    "path": f"/agents/skills/{skill}",
                    "scope": "global",
                    "agents": [],
                    "source": request.source,
                }
                for request in requests
                for skill in request.skills
            )
            self.inventory_result = self.post_install_inventory or CommandResult(
                0, json.dumps(inventory), ""
            )

        def rollback() -> None:
            self.transaction_events.append("sync-rollback")

            if self.fail_rollback:
                raise OSError("restore failed")

            self.inventory_result = previous

        return Mutation(
            self.sync_result,
            commit=lambda: self.transaction_events.append("sync-commit"),
            rollback=rollback,
        )


class TtyStringIO(io.StringIO):
    def isatty(self) -> bool:
        return True


class SkillxCommandTests(unittest.TestCase):
    def fixture(self, name: str) -> object:
        path = Path(__file__).with_name("fixtures") / name

        return json.loads(path.read_text(encoding="utf-8"))

    def runtime(
        self,
        lockfile: dict[str, object],
        *,
        max_workers: int = 4,
    ) -> tuple[Runtime, FakeFilesystem, FakeNpx, io.StringIO, io.StringIO]:
        filesystem = FakeFilesystem({"/config/lock.json": json.dumps(lockfile)})
        npx = FakeNpx()
        stdout = io.StringIO()
        stderr = io.StringIO()
        runtime = Runtime(
            filesystem=filesystem,
            npx=npx,
            ledger="/config/managed.json",
            max_workers=max_workers,
            stdout=stdout,
            stderr=stderr,
        )

        return runtime, filesystem, npx, stdout, stderr

    # --- check ---

    def test_check_hides_valid_entries_and_reports_success(self) -> None:
        runtime, _, npx, stdout, stderr = self.runtime(
            self.fixture("valid-lock.json")  # type: ignore[arg-type]
        )
        npx.source_results["nickmuoh/skills"] = CommandResult(
            0, '{"skills":[{"name":"in-ste"}]}', ""
        )

        exit_code = main(["check", "--lockfile", "/config/lock.json"], runtime=runtime)

        self.assertEqual(exit_code, 0)
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(npx.mutations, [])
        self.assertIn("==> 🔍 Auditing desired skill inventory...", stdout.getvalue())
        self.assertIn(
            "✨ All 1 requested skill is available from their sources.",
            stdout.getvalue(),
        )
        self.assertNotIn("\x1b", stdout.getvalue())
        self.assertNotIn("\r", stdout.getvalue())

    def test_check_with_empty_lockfile_reports_noop(self) -> None:
        runtime, _, npx, stdout, stderr = self.runtime({"skills": {}})

        exit_code = main(["check", "--lockfile", "/config/lock.json"], runtime=runtime)

        self.assertEqual(exit_code, 0)
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(npx.mutations, [])
        self.assertIn("No requested skills; nothing to check.", stdout.getvalue())

    def test_check_reports_confirmed_drift_and_points_to_lockfile(self) -> None:
        runtime, _, npx, stdout, stderr = self.runtime(
            {"skills": {"missing": {"source": "owner/source"}}}
        )
        npx.source_results["owner/source"] = CommandResult(
            0, '{"skills":[{"name":"other"}]}', ""
        )

        exit_code = main(["check", "--lockfile", "/config/lock.json"], runtime=runtime)

        output = stdout.getvalue()
        self.assertEqual(exit_code, 1)
        self.assertEqual(stderr.getvalue(), "")
        self.assertIn("Check completed: 1 requested skill is unavailable.", output)
        self.assertIn("Unavailable skills:", output)
        self.assertIn("✗ owner/source: missing", output)
        self.assertIn("edit /config/lock.json", output)
        self.assertNotIn("skillx repair", output)
        self.assertNotIn("Blocked.", output)

    def test_verbose_check_keeps_source_diagnostics_on_stderr(self) -> None:
        runtime, _, npx, stdout, stderr = self.runtime(
            {"skills": {"one": {"source": "owner/source"}}}
        )
        npx.source_results["owner/source"] = CommandResult(
            1, "clone output", "source diagnostic"
        )

        exit_code = main(
            ["check", "--lockfile", "/config/lock.json", "-v"], runtime=runtime
        )

        self.assertEqual(exit_code, 1)
        self.assertIn("clone output", stderr.getvalue())
        self.assertIn("source diagnostic", stderr.getvalue())
        self.assertNotIn("source diagnostic", stdout.getvalue())
        self.assertIn("retry when source access is available", stdout.getvalue())

    def test_check_parses_upstream_list_text_variants(self) -> None:
        cases = [
            (
                "case-insensitive",
                "◇  Found 1 skill\n│\n◇  Available Skills\n│  IN-STE\n│    Technical writing\n│\n└  Use --skill <name>\n",
                "in-ste",
                0,
            ),
            (
                "four-space-indentation",
                "◇  Available Skills\n│\n│    in-ste\n│\n└  Use --skill <name>\n",
                "in-ste",
                0,
            ),
            (
                "description-not-a-skill",
                "◇  Available Skills\n│  in-ste\n│    technical writing\n└  Use --skill <name>\n",
                "technical-writing",
                1,
            ),
            (
                "empty-enumeration",
                "◇  Available Skills\n└  Use --skill <name>\n",
                "bad",
                1,
            ),
        ]

        for label, raw_output, skill_name, expected_code in cases:
            with self.subTest(label=label):
                runtime, _, npx, _, _ = self.runtime(
                    {"skills": {skill_name: {"source": "owner/source"}}}
                )
                npx.source_results["owner/source"] = CommandResult(0, raw_output, "")
                exit_code = main(
                    ["check", "--lockfile", "/config/lock.json"], runtime=runtime
                )
                self.assertEqual(exit_code, expected_code)

    def test_validation_classifies_sources_without_side_effects(self) -> None:
        issues = validate_skills(
            (
                Skill("one", "owner/source"),
                Skill("bad", "owner/empty"),
                Skill("private", "owner/private"),
                Skill("gone", "provider/gone"),
            ),
            {
                "owner/source": CommandResult(0, '{"skills":[{"name":"one"}]}', ""),
                "owner/empty": CommandResult(
                    1, "", "No valid skills found. Skills require a SKILL.md."
                ),
                "owner/private": CommandResult(1, "", "Repository not found"),
                "provider/gone": CommandResult(
                    1, "", "authoritative", "confirmed-missing-source"
                ),
            },
        )
        self.assertEqual(
            [(issue.skill, issue.kind) for issue in issues],
            [
                ("bad", "unavailable"),
                ("private", "indeterminate"),
                ("gone", "unavailable"),
            ],
        )

    # --- sync ---

    def test_sync_installs_grouped_by_source_and_records_hidden_ledger(self) -> None:
        runtime, filesystem, npx, stdout, stderr = self.runtime(
            {
                "skills": {
                    "one": {"source": "owner/source"},
                    "two": {"source": "owner/source"},
                }
            }
        )
        npx.source_results["owner/source"] = CommandResult(
            0, '{"skills":[{"name":"one"},{"name":"two"}]}', ""
        )

        exit_code = main(["sync", "--lockfile", "/config/lock.json"], runtime=runtime)

        self.assertEqual(exit_code, 0)
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(npx.mutations, [("install", "owner/source", ("one", "two"))])
        self.assertEqual(npx.transaction_events, ["sync-commit"])
        self.assertIn("==> 📦 Syncing 2 skills", stdout.getvalue())
        self.assertIn("[1/2] ⬇️ Fetching owner/source: one...", stdout.getvalue())
        self.assertIn("📦 Installed or updated 2 requested skills", stdout.getvalue())
        self.assertIn("🎉 Reconciled 2 skills.", stdout.getvalue())
        self.assertEqual(
            json.loads(filesystem.files["/config/managed.json"]),
            {
                "schema_version": 1,
                "managed": [
                    {
                        "path": "/agents/skills/one",
                        "skill": "one",
                        "source": "owner/source",
                    },
                    {
                        "path": "/agents/skills/two",
                        "skill": "two",
                        "source": "owner/source",
                    },
                ],
            },
        )

    def test_sync_tty_uses_ansi_progress_and_closes_before_summary(self) -> None:
        runtime, _, npx, _, stderr = self.runtime(
            {"skills": {"one": {"source": "owner/source"}}}
        )
        stdout = TtyStringIO()
        runtime.stdout = stdout
        npx.source_results["owner/source"] = CommandResult(
            0, '{"skills":[{"name":"one"}]}', ""
        )

        exit_code = main(["sync", "--lockfile", "/config/lock.json"], runtime=runtime)

        output = stdout.getvalue()
        self.assertEqual(exit_code, 0)
        self.assertEqual(stderr.getvalue(), "")
        self.assertIn("\x1b[1;34m==>\x1b[0m 🔍", output)
        self.assertIn(
            "\r\x1b[2K\x1b[2m[1/1] ⬇️ Fetching owner/source: one...\x1b[0m", output
        )
        self.assertIn("\x1b[0m\n📦 Installed or updated", output)

    def test_sync_dry_run_groups_truncates_and_makes_no_changes(self) -> None:
        runtime, filesystem, npx, stdout, _ = self.runtime(
            {
                "skills": {
                    "one": {"source": "owner/one"},
                    "two": {"source": "owner/one"},
                    "three": {"source": "owner/one"},
                    "four": {"source": "owner/one"},
                    "five": {"source": "owner/one"},
                    "six": {"source": "owner/two"},
                }
            }
        )
        npx.source_results["owner/one"] = CommandResult(
            0,
            '{"skills":[{"name":"one"},{"name":"two"},{"name":"three"},'
            '{"name":"four"},{"name":"five"}]}',
            "",
        )
        npx.source_results["owner/two"] = CommandResult(
            0, '{"skills":[{"name":"six"}]}', ""
        )
        original_files = dict(filesystem.files)

        exit_code = main(
            ["sync", "--lockfile", "/config/lock.json", "--dry-run"],
            runtime=runtime,
        )

        output = stdout.getvalue()
        self.assertEqual(exit_code, 0)
        self.assertEqual(npx.mutations, [])
        self.assertEqual(filesystem.files, original_files)
        self.assertIn("Planned installations:", output)
        self.assertIn("📦 owner/one: one, two, three, four … (+1 more)", output)
        self.assertIn("📦 owner/two: six", output)
        self.assertIn(
            "✨ Dry run complete. 6 change(s) planned; nothing was changed.", output
        )

    def test_verbose_sync_dry_run_shows_full_source_group(self) -> None:
        runtime, _, npx, stdout, _ = self.runtime(
            {
                "skills": {
                    "one": {"source": "owner/source"},
                    "two": {"source": "owner/source"},
                    "three": {"source": "owner/source"},
                    "four": {"source": "owner/source"},
                    "five": {"source": "owner/source"},
                }
            }
        )
        npx.source_results["owner/source"] = CommandResult(
            0,
            '{"skills":[{"name":"one"},{"name":"two"},{"name":"three"},'
            '{"name":"four"},{"name":"five"}]}',
            "",
        )

        exit_code = main(
            ["sync", "--lockfile", "/config/lock.json", "--dry-run", "-v"],
            runtime=runtime,
        )

        self.assertEqual(exit_code, 0)
        self.assertIn("📦 owner/source: one, two, three, four, five", stdout.getvalue())
        self.assertNotIn("(+1 more)", stdout.getvalue())

    def test_sync_with_empty_lockfile_is_a_noop(self) -> None:
        runtime, _, npx, stdout, stderr = self.runtime({"skills": {}})

        exit_code = main(["sync", "--lockfile", "/config/lock.json"], runtime=runtime)

        self.assertEqual(exit_code, 0)
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(npx.mutations, [])
        self.assertIn("No requested skills; nothing changed.", stdout.getvalue())

    def test_sync_validation_failure_blocks_all_mutations(self) -> None:
        runtime, filesystem, npx, stdout, stderr = self.runtime(
            {
                "skills": {
                    "missing": {"source": "owner/available"},
                    "private": {"source": "owner/private"},
                }
            }
        )
        original = filesystem.files["/config/lock.json"]
        npx.source_results["owner/available"] = CommandResult(
            0, '{"skills":[{"name":"other"}]}', ""
        )
        npx.source_results["owner/private"] = CommandResult(
            1, "", "Repository not found or authentication required"
        )

        exit_code = main(["sync", "--lockfile", "/config/lock.json"], runtime=runtime)

        output = stdout.getvalue()
        self.assertEqual(exit_code, 1)
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(npx.mutations, [])
        self.assertEqual(filesystem.files["/config/lock.json"], original)
        self.assertIn(
            "🛑 Blocked. 2 skills could not be resolved; no files were changed.", output
        )
        self.assertIn("✗ owner/available: missing", output)
        self.assertIn("✗ owner/private: private", output)
        self.assertIn("edit /config/lock.json", output)
        self.assertNotIn("skillx repair", output)

    def test_sync_rejects_malformed_ledger_before_installing(self) -> None:
        for content in (
            "invalid",
            '{"schema_version":2,"managed":[]}',
            '{"schema_version":1,"managed":null}',
        ):
            with self.subTest(content=content):
                runtime, filesystem, npx, stdout, _ = self.runtime(
                    {"skills": {"one": {"source": "owner/source"}}}
                )
                npx.source_results["owner/source"] = CommandResult(
                    0, '{"skills":[{"name":"one"}]}', ""
                )
                filesystem.files["/config/managed.json"] = content

                exit_code = main(
                    ["sync", "--lockfile", "/config/lock.json"], runtime=runtime
                )

                self.assertEqual(exit_code, 2)
                self.assertEqual(npx.mutations, [])
                self.assertEqual(filesystem.files["/config/managed.json"], content)
                self.assertIn("No changes were made.", stdout.getvalue())

    def test_sync_rolls_back_on_mutation_or_ownership_commit_failure(self) -> None:
        owned = self.fixture("owned-inventory.json")
        assert isinstance(owned, list)
        cases = {
            "install-command": (CommandResult(1, "", "disk full"), None),
            "write": (CommandResult(0, "", ""), None),
            "inventory-command": (
                CommandResult(0, "", ""),
                CommandResult(1, "", "inventory unavailable"),
            ),
            "inventory-json": (
                CommandResult(0, "", ""),
                CommandResult(0, "invalid", ""),
            ),
            "inventory-missing": (
                CommandResult(0, "", ""),
                CommandResult(0, "[]", ""),
            ),
            "inventory-duplicate": (
                CommandResult(0, "", ""),
                CommandResult(0, json.dumps([*owned, *owned]), ""),
            ),
            "inventory-source": (
                CommandResult(0, "", ""),
                CommandResult(0, json.dumps([{**owned[0], "source": "owner/other"}]), ""),
            ),
            "ledger-conflict": (CommandResult(0, "", ""), None),
        }

        for case, (sync_result, inventory) in cases.items():
            with self.subTest(case=case):
                runtime, filesystem, npx, stdout, stderr = self.runtime(
                    {"skills": {"one": {"source": "owner/source"}}}
                )
                npx.source_results["owner/source"] = CommandResult(
                    0, '{"skills":[{"name":"one"}]}', ""
                )
                records = (
                    [
                        {
                            "skill": "other",
                            "source": "owner/source",
                            "path": "/agents/skills/one",
                        }
                    ]
                    if case == "ledger-conflict"
                    else []
                )
                content = json.dumps({"schema_version": 1, "managed": records})
                filesystem.files["/config/managed.json"] = content

                if case == "write":
                    filesystem.fail_writes.add("/config/managed.json")

                npx.sync_result = sync_result
                npx.post_install_inventory = inventory

                exit_code = main(
                    ["sync", "--lockfile", "/config/lock.json", "-v"], runtime=runtime
                )

                self.assertEqual(exit_code, 2)
                self.assertEqual(npx.transaction_events, ["sync-rollback"])
                self.assertEqual(filesystem.files["/config/managed.json"], content)
                self.assertEqual(npx.inventory_result.stdout, "[]")
                self.assertIn("Changes were rolled back safely.", stdout.getvalue())
                self.assertIn("skillx:", stderr.getvalue())

    def test_sync_reports_recovery_required_if_rollback_fails(self) -> None:
        runtime, filesystem, npx, stdout, _ = self.runtime(
            {"skills": {"one": {"source": "owner/source"}}}
        )
        npx.source_results["owner/source"] = CommandResult(
            0, '{"skills":[{"name":"one"}]}', ""
        )
        filesystem.fail_writes.add("/config/managed.json")
        npx.fail_rollback = True

        exit_code = main(["sync", "--lockfile", "/config/lock.json"], runtime=runtime)

        self.assertEqual(exit_code, 2)
        self.assertIn(
            "Rollback failed, so manual recovery may be needed.", stdout.getvalue()
        )

    # --- sync --prune ---

    def test_sync_prune_removes_retired_managed_skills_and_protects_manual_ones(
        self,
    ) -> None:
        runtime, filesystem, npx, stdout, stderr = self.runtime(
            {
                "skills": {
                    "one": {"source": "owner/source"},
                    "two": {"source": "owner/source"},
                }
            }
        )
        npx.source_results["owner/source"] = CommandResult(
            0, '{"skills":[{"name":"one"},{"name":"two"}]}', ""
        )
        stale = {
            "skill": "stale",
            "source": "owner/source",
            "path": "/agents/skills/stale",
        }
        filesystem.files["/config/managed.json"] = json.dumps(
            {"schema_version": 1, "managed": [stale]}
        )
        npx.inventory_result = CommandResult(
            0,
            json.dumps(
                [
                    {
                        "name": "stale",
                        "path": stale["path"],
                        "source": stale["source"],
                        "scope": "global",
                        "agents": [],
                    },
                    {
                        "name": "manual",
                        "path": "/agents/skills/manual",
                        "source": "owner/manual",
                        "scope": "global",
                        "agents": [],
                    },
                ]
            ),
            "",
        )

        # Plain sync preserves older managed records without deleting them
        self.assertEqual(
            main(["sync", "--lockfile", "/config/lock.json"], runtime=runtime), 0
        )
        managed = json.loads(filesystem.files["/config/managed.json"])["managed"]
        self.assertEqual(
            {record["skill"] for record in managed}, {"stale", "one", "two"}
        )

        # Remove "one" from lockfile, then run `sync --prune`
        filesystem.files["/config/lock.json"] = json.dumps(
            {"skills": {"two": {"source": "owner/source"}}}
        )
        stdout.seek(0)
        stdout.truncate()
        npx.mutations.clear()

        exit_code = main(
            ["sync", "--lockfile", "/config/lock.json", "--prune"], runtime=runtime
        )

        self.assertEqual(exit_code, 0)
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(
            npx.mutations,
            [
                ("install", "owner/source", ("two",)),
                ("remove", "stale"),
                ("remove", "one"),
            ],
        )
        managed = json.loads(filesystem.files["/config/managed.json"])["managed"]
        self.assertEqual([record["skill"] for record in managed], ["two"])
        self.assertIn("Installed or updated 1 requested skill", stdout.getvalue())
        self.assertIn("Removed 2 managed skills", stdout.getvalue())
        self.assertIn("🎉 Reconciled 3 skills.", stdout.getvalue())
        # Manual skill remains in inventory
        remaining_names = {
            item["name"] for item in json.loads(npx.inventory_result.stdout)
        }
        self.assertIn("manual", remaining_names)

    def test_sync_prune_dry_run_previews_both_installs_and_removals(self) -> None:
        runtime, filesystem, npx, stdout, stderr = self.runtime(
            {"skills": {"keep": {"source": "owner/source"}}}
        )
        npx.source_results["owner/source"] = CommandResult(
            0, '{"skills":[{"name":"keep"}]}', ""
        )
        filesystem.files["/config/managed.json"] = json.dumps(
            {
                "schema_version": 1,
                "managed": [
                    {
                        "skill": "stale",
                        "source": "owner/old",
                        "path": "/agents/skills/stale",
                    }
                ],
            }
        )
        npx.inventory_result = CommandResult(
            0,
            json.dumps(
                [
                    {
                        "name": "stale",
                        "path": "/agents/skills/stale",
                        "scope": "global",
                        "agents": [],
                        "source": "owner/old",
                    }
                ]
            ),
            "",
        )
        original_ledger = filesystem.files["/config/managed.json"]

        exit_code = main(
            ["sync", "--lockfile", "/config/lock.json", "--prune", "--dry-run"],
            runtime=runtime,
        )

        output = stdout.getvalue()
        self.assertEqual(exit_code, 0)
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(npx.mutations, [])
        self.assertEqual(filesystem.files["/config/managed.json"], original_ledger)
        self.assertIn("Planning sync (1 to install, 1 to prune)", output)
        self.assertIn("Planned installations:", output)
        self.assertIn("📦 owner/source: keep", output)
        self.assertIn("Planned removals:", output)
        self.assertIn("✗ owner/old: stale", output)
        self.assertIn("Dry run complete. 2 change(s) planned", output)

    def test_sync_prune_updates_source_change_without_deleting_skill(self) -> None:
        runtime, filesystem, npx, _, _ = self.runtime(
            {"skills": {"one": {"source": "owner/new"}}}
        )
        npx.source_results["owner/new"] = CommandResult(
            0, '{"skills":[{"name":"one"}]}', ""
        )
        filesystem.files["/config/managed.json"] = json.dumps(
            {
                "schema_version": 1,
                "managed": [
                    {
                        "skill": "one",
                        "source": "owner/old",
                        "path": "/agents/skills/one",
                    }
                ],
            }
        )
        npx.inventory_result = CommandResult(
            0,
            json.dumps(
                [
                    {
                        "name": "one",
                        "path": "/agents/skills/one",
                        "scope": "global",
                        "agents": [],
                        "source": "owner/old",
                    }
                ]
            ),
            "",
        )

        exit_code = main(
            ["sync", "--lockfile", "/config/lock.json", "--prune"], runtime=runtime
        )

        self.assertEqual(exit_code, 0)
        self.assertEqual(npx.mutations, [("install", "owner/new", ("one",))])
        self.assertEqual(
            json.loads(filesystem.files["/config/managed.json"])["managed"],
            [{"skill": "one", "source": "owner/new", "path": "/agents/skills/one"}],
        )

    def test_sync_prune_blocks_entire_run_on_ambiguous_ownership(self) -> None:
        runtime, filesystem, npx, stdout, stderr = self.runtime(
            {"skills": {"keep": {"source": "owner/source"}}}
        )
        npx.source_results["owner/source"] = CommandResult(
            0, '{"skills":[{"name":"keep"}]}', ""
        )
        filesystem.files["/config/managed.json"] = json.dumps(
            {
                "schema_version": 1,
                "managed": [
                    {
                        "skill": "stale",
                        "source": "owner/source",
                        "path": "/agents/skills/stale",
                    }
                ],
            }
        )
        npx.inventory_result = CommandResult(
            0,
            json.dumps(
                [
                    {
                        "name": "stale",
                        "path": "/different/stale",
                        "scope": "global",
                        "agents": [],
                        "source": "owner/source",
                    }
                ]
            ),
            "",
        )

        exit_code = main(
            ["sync", "--lockfile", "/config/lock.json", "--prune"], runtime=runtime
        )

        output = stdout.getvalue()
        self.assertEqual(exit_code, 1)
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(npx.mutations, [])
        self.assertIn("Ownership could not be established safely", output)
        self.assertIn("expected one inventory entry", output)
        self.assertIn("`skillx sync` without `--prune`", output)

    def test_sync_prune_cleans_stale_ledger_entry_when_already_removed(self) -> None:
        runtime, filesystem, npx, stdout, _ = self.runtime({"skills": {}})
        filesystem.files["/config/managed.json"] = json.dumps(
            {
                "schema_version": 1,
                "managed": [
                    {
                        "skill": "gone",
                        "source": "owner/source",
                        "path": "/agents/skills/gone",
                    }
                ],
            }
        )

        exit_code = main(
            ["sync", "--lockfile", "/config/lock.json", "--prune"], runtime=runtime
        )

        self.assertEqual(exit_code, 0)
        self.assertEqual(npx.mutations, [])
        self.assertEqual(
            json.loads(filesystem.files["/config/managed.json"])["managed"], []
        )
        self.assertIn("🎉 Reconciled 1 skill.", stdout.getvalue())

    def test_sync_prune_ledger_only_write_failure_reports_no_changes(self) -> None:
        runtime, filesystem, npx, stdout, _ = self.runtime({"skills": {}})
        content = json.dumps(
            {
                "schema_version": 1,
                "managed": [
                    {
                        "skill": "gone",
                        "source": "owner/source",
                        "path": "/agents/skills/gone",
                    }
                ],
            }
        )
        filesystem.files["/config/managed.json"] = content
        filesystem.fail_writes.add("/config/managed.json")

        exit_code = main(
            ["sync", "--lockfile", "/config/lock.json", "--prune"], runtime=runtime
        )

        self.assertEqual(exit_code, 2)
        self.assertEqual(npx.mutations, [])
        self.assertEqual(filesystem.files["/config/managed.json"], content)
        self.assertIn("No changes were made.", stdout.getvalue())

    def test_sync_prune_with_no_ledger_is_a_noop(self) -> None:
        runtime, filesystem, npx, _, _ = self.runtime({"skills": {}})

        exit_code = main(
            ["sync", "--lockfile", "/config/lock.json", "--prune"], runtime=runtime
        )

        self.assertEqual(exit_code, 0)
        self.assertEqual(npx.mutations, [])
        self.assertNotIn("/config/managed.json", filesystem.files)

    # --- Concurrency ---

    def test_check_enumerates_multiple_sources_concurrently(self) -> None:
        runtime, _, npx, _, _ = self.runtime(
            {
                "skills": {
                    "one": {"source": "owner/one"},
                    "two": {"source": "owner/two"},
                    "three": {"source": "owner/three"},
                }
            },
            max_workers=4,
        )
        for name in ("one", "two", "three"):
            npx.source_results[f"owner/{name}"] = CommandResult(
                0, json.dumps({"skills": [{"name": name}]}), ""
            )

        barrier = threading.Barrier(3, timeout=2.0)
        npx.on_enumerate = lambda _source: barrier.wait()

        exit_code = main(["check", "--lockfile", "/config/lock.json"], runtime=runtime)

        self.assertEqual(exit_code, 0)

    def test_sync_prune_fetches_inventory_concurrently_with_sources(self) -> None:
        runtime, filesystem, npx, _, _ = self.runtime(
            {
                "skills": {
                    "one": {"source": "owner/one"},
                    "two": {"source": "owner/two"},
                }
            },
            max_workers=4,
        )
        npx.source_results["owner/one"] = CommandResult(
            0, '{"skills":[{"name":"one"}]}', ""
        )
        npx.source_results["owner/two"] = CommandResult(
            0, '{"skills":[{"name":"two"}]}', ""
        )
        filesystem.files["/config/managed.json"] = json.dumps(
            {
                "schema_version": 1,
                "managed": [
                    {
                        "skill": "one",
                        "source": "owner/one",
                        "path": "/agents/skills/one",
                    }
                ],
            }
        )
        npx.inventory_result = CommandResult(
            0,
            json.dumps(
                [
                    {
                        "name": "one",
                        "path": "/agents/skills/one",
                        "scope": "global",
                        "agents": [],
                        "source": "owner/one",
                    }
                ]
            ),
            "",
        )

        # 2 sources + 1 pre-inventory lookup must all enter concurrently
        barrier = threading.Barrier(3, timeout=2.0)
        pre_inventory_calls = 0
        lock = threading.Lock()

        def on_inventory() -> None:
            nonlocal pre_inventory_calls
            with lock:
                pre_inventory_calls += 1
                is_first = pre_inventory_calls == 1
            if is_first:
                barrier.wait()

        npx.on_enumerate = lambda _source: barrier.wait()
        npx.on_inventory = on_inventory

        exit_code = main(
            ["sync", "--lockfile", "/config/lock.json", "--prune", "--dry-run"],
            runtime=runtime,
        )

        self.assertEqual(exit_code, 0)

    def test_audit_respects_max_workers_cap(self) -> None:
        runtime, _, npx, _, _ = self.runtime(
            {
                "skills": {
                    f"s{i}": {"source": f"owner/repo-{i}"} for i in range(6)
                }
            },
            max_workers=2,
        )
        for i in range(6):
            npx.source_results[f"owner/repo-{i}"] = CommandResult(
                0, json.dumps({"skills": [{"name": f"s{i}"}]}), ""
            )

        active = 0
        peak = 0
        lock = threading.Lock()

        def on_enumerate(_source: str) -> None:
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.02)
            with lock:
                active -= 1

        npx.on_enumerate = on_enumerate

        exit_code = main(["check", "--lockfile", "/config/lock.json"], runtime=runtime)

        self.assertEqual(exit_code, 0)
        self.assertEqual(peak, 2)

    # --- Errors & removed CLI surface ---

    def test_configuration_failure_and_double_verbose_traceback(self) -> None:
        runtime, filesystem, _, stdout, stderr = self.runtime({"skills": {}})
        filesystem.files["/config/lock.json"] = "not-json"

        exit_code = main(
            ["check", "--lockfile", "/config/lock.json", "-vv"], runtime=runtime
        )

        self.assertEqual(exit_code, 2)
        self.assertIn("invalid lockfile JSON", stdout.getvalue())
        self.assertIn("No changes were made.", stdout.getvalue())
        self.assertIn("invalid lockfile JSON", stderr.getvalue())
        self.assertIn("Traceback", stderr.getvalue())

    def test_removed_commands_and_flags_are_rejected_as_usage_errors(self) -> None:
        removed_invocations = [
            ["repair", "--lockfile", "/config/lock.json"],
            ["adopt", "--from-lock", "--lockfile", "/config/lock.json"],
            ["prune", "--lockfile", "/config/lock.json"],
            ["check", "--lockfile", "/config/lock.json", "--json"],
            ["sync", "--lockfile", "/config/lock.json", "--yes"],
            ["sync", "--lockfile", "/config/lock.json", "--ledger", "/tmp/l.json"],
            ["sync", "--lockfile", "/config/lock.json", "--agent", "codex"],
        ]

        for argv in removed_invocations:
            with self.subTest(argv=argv):
                runtime, _, _, stdout, stderr = self.runtime({"skills": {}})
                exit_code = main([*argv, "-v"], runtime=runtime)
                self.assertEqual(exit_code, 2)
                self.assertIn("invalid command usage", stdout.getvalue())
                self.assertNotEqual(stderr.getvalue(), "")


class SubprocessNpxTests(unittest.TestCase):
    def test_sync_transaction_skips_staging_and_rolls_back_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as home_dir:
            home = Path(home_dir)
            existing_skill = home / ".agents" / "skills" / "old-skill"
            existing_skill.mkdir(parents=True)
            (existing_skill / "SKILL.md").write_text("v1", encoding="utf-8")
            lock_path = home / ".agents" / ".skill-lock.json"
            lock_path.write_text('{"skills":{"old-skill":{}}}', encoding="utf-8")

            adapter = SubprocessNpx(environment={"HOME": home_dir})
            calls: list[list[str]] = []

            def fake_run(
                arguments: list[str],
                *,
                environment=None,
                timeout: int = 120,
            ) -> CommandResult:
                del environment, timeout
                calls.append(arguments)
                if arguments[:3] == ["npx", "skills", "add"] and "owner/one" in arguments:
                    new_skill = home / ".agents" / "skills" / "new-skill"
                    new_skill.mkdir(parents=True, exist_ok=True)
                    lock_path.write_text('{"skills":{"mutated":{}}}', encoding="utf-8")
                    return CommandResult(0, "", "")
                if arguments[:3] == ["npx", "skills", "remove"]:
                    if "stale-skill" in arguments:
                        return CommandResult(1, "", "remove failed")
                    for skill in ("new-skill", "old-skill"):
                        if skill in arguments:
                            target = home / ".agents" / "skills" / skill
                            if target.exists():
                                for child in target.iterdir():
                                    child.unlink()
                                target.rmdir()
                    return CommandResult(0, "", "")
                return CommandResult(0, "", "")

            with patch.object(adapter, "_run", side_effect=fake_run):
                mutation = adapter.sync_transaction(
                    (InstallRequest("owner/one", ("new-skill",)),),
                    ("stale-skill",),
                )
                self.assertEqual(mutation.result.returncode, 1)
                # Verify live calls ran directly without any duplicate staging pass
                self.assertEqual(
                    calls,
                    [
                        [
                            "npx",
                            "skills",
                            "add",
                            "owner/one",
                            "-g",
                            "-y",
                            "--skill",
                            "new-skill",
                        ],
                        ["npx", "skills", "remove", "stale-skill", "-g", "-y"],
                    ],
                )
                mutation.rollback()

            # Rollback removed only the skill present on disk and restored lockfile
            self.assertEqual(
                calls[2], ["npx", "skills", "remove", "new-skill", "-g", "-y"]
            )
            self.assertEqual(
                lock_path.read_text(encoding="utf-8"), '{"skills":{"old-skill":{}}}'
            )


if __name__ == "__main__":
    unittest.main()
