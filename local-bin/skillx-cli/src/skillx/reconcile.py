from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass

ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
LIST_ITEM_RE = re.compile(r"^[│|](?: {2}| {4})(\S+)\s*$")
GITHUB_URL_RE = re.compile(
    r"(?:https://github\.com/|git@github\.com:)([^/]+/[^/]+?)(?:\.git)?/?"
)
GITHUB_SHORTHAND_RE = re.compile(r"[^/]+/[^/]+")


@dataclass(frozen=True)
class Skill:
    name: str
    source: str


@dataclass(frozen=True)
class InstalledSkill:
    name: str
    path: str
    source: str | None
    source_url: str | None


@dataclass(frozen=True)
class ManagedSkill:
    skill: str
    source: str
    path: str


@dataclass(frozen=True)
class Issue:
    skill: str
    source: str
    kind: str  # "unavailable" | "indeterminate" | "ambiguous"
    message: str
    diagnostic: str = ""


class ConfigError(ValueError):
    """Raised when a lockfile, inventory, or ledger document is invalid."""


class OwnershipError(ConfigError):
    """Raised when installed skills cannot be matched safely to the ledger."""

    def __init__(self, issues: tuple[Issue, ...]) -> None:
        self.issues = issues
        super().__init__("; ".join(issue.message for issue in issues))


def parse_lockfile(content: str) -> tuple[Skill, ...]:
    try:
        doc = json.loads(content)
    except json.JSONDecodeError as error:
        raise ConfigError(f"invalid lockfile JSON: {error.msg}") from error

    match doc:
        case {"skills": dict(raw_skills)}:
            pass
        case _:
            raise ConfigError("lockfile must contain a skills object")

    skills: list[Skill] = []

    for name, meta in raw_skills.items():
        match (name, meta):
            case (str(skill_name), {"source": str(source)}) if (
                skill_name.strip() and source.strip()
            ):
                skills.append(Skill(name=skill_name, source=source))
            case _:
                raise ConfigError(f"skill {name!r} needs a non-empty name and source")

    return tuple(skills)


def parse_inventory(content: str) -> tuple[InstalledSkill, ...]:
    try:
        doc = json.loads(content)
    except json.JSONDecodeError as error:
        raise ConfigError(f"invalid inventory JSON: {error.msg}") from error

    match doc:
        case list(raw_items):
            pass
        case _:
            raise ConfigError("installed inventory must be a JSON array")

    installed: list[InstalledSkill] = []

    for i, item in enumerate(raw_items):
        match item:
            case {
                "name": str(name),
                "path": str(path),
                "scope": "global",
            } if name.strip() and path.startswith("/"):
                match (item.get("source"), item.get("sourceUrl")):
                    case (str() | None as source, str() | None as source_url):
                        installed.append(InstalledSkill(name, path, source, source_url))
                    case _:
                        raise ConfigError(
                            f"inventory entry {i} has an invalid source or sourceUrl"
                        )
            case _:
                raise ConfigError(
                    f"inventory entry {i} needs a global name and absolute path"
                )

    return tuple(installed)


def parse_ledger(content: str) -> tuple[ManagedSkill, ...]:
    try:
        doc = json.loads(content)
    except json.JSONDecodeError as error:
        raise ConfigError(
            f"invalid ownership ledger JSON: {error.msg}"
        ) from error

    match doc:
        case {"schema_version": 1, "managed": list(raw_records)}:
            pass
        case _:
            raise ConfigError(
                "ownership ledger must use schema_version 1 with a managed array"
            )

    records: list[ManagedSkill] = []
    seen_paths: set[str] = set()

    for i, item in enumerate(raw_records):
        match item:
            case {
                "skill": str(skill),
                "source": str(source),
                "path": str(path),
            } if skill.strip() and source.strip() and path.startswith("/"):
                if path in seen_paths:
                    raise ConfigError(
                        f"ownership ledger contains duplicate path {path!r}"
                    )

                seen_paths.add(path)
                records.append(ManagedSkill(skill, source, path))
            case _:
                raise ConfigError(f"ledger record {i} has an invalid shape")

    return tuple(records)


def serialize_ledger(managed: tuple[ManagedSkill, ...]) -> str:
    payload = {
        "schema_version": 1,
        "managed": [asdict(record) for record in managed],
    }

    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


def _listed_names(output: str) -> set[str] | None:
    try:
        doc = json.loads(output)
    except json.JSONDecodeError:
        if "Available Skills" not in output:
            return None

        names: set[str] = set()

        for raw_line in output.splitlines():
            clean = ANSI_ESCAPE_RE.sub("", raw_line)
            match = LIST_ITEM_RE.match(clean)

            if match:
                names.add(match.group(1).casefold())

        return names

    match doc:
        case {"skills": list(raw_skills)}:
            return {
                item["name"].casefold()
                for item in raw_skills
                if isinstance(item, dict) and isinstance(item.get("name"), str)
            }
        case _:
            return None


def validate_skills(
    skills: tuple[Skill, ...],
    source_results: Mapping[str, object],
) -> tuple[Issue, ...]:
    """Return any unavailable or indeterminate issues for declared skills."""
    issues: list[Issue] = []
    parsed_sources: dict[str, tuple[str, set[str], str]] = {}

    for source, result in source_results.items():
        returncode = getattr(result, "returncode")
        stdout = getattr(result, "stdout")
        stderr = getattr(result, "stderr")
        classification = getattr(result, "classification", None)
        diag = f"{stdout}\n{stderr}".strip()

        match (classification, returncode):
            case ("confirmed-missing-source", _):
                parsed_sources[source] = ("missing-source", set(), diag)
            case (_, code) if code != 0 and "No valid skills found." in diag:
                parsed_sources[source] = ("invalid-source", set(), diag)
            case (_, code) if code != 0:
                parsed_sources[source] = ("indeterminate", set(), diag)
            case _:
                match _listed_names(stdout):
                    case None:
                        parsed_sources[source] = ("indeterminate", set(), diag)
                    case names if not names:
                        parsed_sources[source] = ("invalid-source", set(), diag)
                    case names:
                        parsed_sources[source] = ("ok", names, diag)

    for skill in skills:
        match parsed_sources[skill.source]:
            case ("missing-source", _, diag):
                issues.append(
                    Issue(
                        skill.name,
                        skill.source,
                        "unavailable",
                        "authoritative provider response confirms the source is missing",
                        diag,
                    )
                )
            case ("invalid-source", _, diag):
                issues.append(
                    Issue(
                        skill.name,
                        skill.source,
                        "unavailable",
                        "source contains no valid discoverable skills",
                        diag,
                    )
                )
            case ("indeterminate", _, diag):
                issues.append(
                    Issue(
                        skill.name,
                        skill.source,
                        "indeterminate",
                        "source could not be validated",
                        diag,
                    )
                )
            case ("ok", names, _) if skill.name.casefold() not in names:
                issues.append(
                    Issue(
                        skill.name,
                        skill.source,
                        "unavailable",
                        "skill is not available from source",
                    )
                )

    return tuple(issues)


def _source_matches(desired: str, installed: InstalledSkill) -> bool:
    if installed.source == desired or installed.source_url == desired:
        return True

    if installed.source is not None or installed.source_url is None:
        return False

    github_url = GITHUB_URL_RE.fullmatch(installed.source_url)
    shorthand = GITHUB_SHORTHAND_RE.fullmatch(desired)

    return bool(github_url and shorthand and github_url.group(1) == desired)


def ownership_records(
    skills: tuple[Skill, ...],
    inventory: tuple[InstalledSkill, ...],
) -> tuple[ManagedSkill, ...]:
    records: list[ManagedSkill] = []

    for skill in skills:
        matches = [
            item for item in inventory if item.name.casefold() == skill.name.casefold()
        ]

        match matches:
            case [installed] if _source_matches(skill.source, installed):
                records.append(ManagedSkill(skill.name, skill.source, installed.path))
            case [_]:
                issue = Issue(
                    skill.name,
                    skill.source,
                    "ambiguous",
                    "installed source does not match desired source",
                )
                raise OwnershipError((issue,))
            case _:
                issue = Issue(
                    skill.name,
                    skill.source,
                    "ambiguous",
                    f"expected one installed path, found {len(matches)}",
                )
                raise OwnershipError((issue,))

    return tuple(records)


def merge_ownership(
    managed: tuple[ManagedSkill, ...],
    acquired: tuple[ManagedSkill, ...],
) -> tuple[ManagedSkill, ...]:
    """Update exact paths without forgetting retired records awaiting prune."""
    by_path = {record.path: record for record in managed}

    for record in acquired:
        previous = by_path.get(record.path)

        if previous is not None and previous.skill.casefold() != record.skill.casefold():
            issue = Issue(
                record.skill,
                record.source,
                "ambiguous",
                f"ownership path {record.path} already belongs to {previous.skill}",
            )
            raise OwnershipError((issue,))

        by_path[record.path] = record

    return tuple(by_path.values())


def prune_candidates(
    desired: tuple[Skill, ...],
    managed: tuple[ManagedSkill, ...],
    inventory: tuple[InstalledSkill, ...],
) -> tuple[ManagedSkill, ...]:
    desired_names = {skill.name.casefold() for skill in desired}
    candidates = tuple(
        record for record in managed if record.skill.casefold() not in desired_names
    )

    refusals: list[Issue] = []

    for record in candidates:
        by_name = [
            item for item in inventory if item.name.casefold() == record.skill.casefold()
        ]
        by_path = [item for item in inventory if item.path == record.path]

        match (by_name, by_path):
            case ([], []):
                continue
            case ([_], [installed]):
                if installed.name.casefold() != record.skill.casefold():
                    refusals.append(
                        Issue(
                            record.skill,
                            record.source,
                            "ambiguous",
                            "installed name conflicts with ledger",
                        )
                    )

                if not _source_matches(record.source, installed):
                    refusals.append(
                        Issue(
                            record.skill,
                            record.source,
                            "ambiguous",
                            "installed source conflicts with ledger",
                        )
                    )
            case ([_], _):
                refusals.append(
                    Issue(
                        record.skill,
                        record.source,
                        "ambiguous",
                        f"expected one inventory entry at {record.path}, found {len(by_path)}",
                    )
                )
            case _:
                refusals.append(
                    Issue(
                        record.skill,
                        record.source,
                        "ambiguous",
                        f"expected one inventory entry named {record.skill}, found {len(by_name)}",
                    )
                )

    if refusals:
        raise OwnershipError(tuple(refusals))

    return candidates
