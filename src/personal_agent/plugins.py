"""Plugins: folders of skills the operator adds, turns on and off, and removes.

A skill is a folder with a `SKILL.md`, in the Agent Skills format (agentskills.io). A
plugin is a folder of skills in the layout Claude Code uses, or a single skill folder.
`read_plugin` checks one on disk, and `add` copies its files into the database, so what the
operator added is what jobs read, whatever later happens to the folder.

A skill is text and files for the sandbox, and grants nothing: `allowed-tools` in its
frontmatter is not read, and a tool it mentions still needs its own grant and approval.
The operator's CLI writes these tables, and so does `propose`, which saves a skill the agent
wrote, or a new version of a saved one. No job gets it until the operator turns it on, and a saved
version is never changed.
"""

import json
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from itertools import groupby
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, NoReturn, Self

import yaml
from pydantic import AfterValidator, BaseModel, ValidationError
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Table,
    delete,
    func,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import TSQUERY, insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from .models import SkillVersion
from .store import storable_text

# Descriptions up to this many characters in total (about 2,000 tokens) go into every job's
# instructions. Past it none do, and a job searches for a skill instead.
LISTED_CHARS = 8_000
MAX_FOUND = 5

metadata = MetaData()
plugins = Table(
    "agent_plugins",
    metadata,
    Column("name", String, primary_key=True),
    Column("version", String),
    Column("description", String),
    Column("enabled", Boolean, nullable=False),
    Column("created_at", DateTime(timezone=True), server_default=func.now(), nullable=False),
)
skills = Table(
    "agent_skills",
    metadata,
    # Removing a plugin removes its skills and their files with it.
    Column(
        "plugin", String, ForeignKey("agent_plugins.name", ondelete="CASCADE"), primary_key=True
    ),
    Column("name", String, primary_key=True),
    # Counts up from 1. A saved version is never changed; a better one gets the next number.
    Column("version", Integer, primary_key=True, autoincrement=False),
    Column("description", String, nullable=False),
    # The version jobs get while the plugin is enabled.
    Column("in_use", Boolean, nullable=False),
    # The job whose agent wrote it, or NULL for one the operator added. Not a foreign key:
    # checking one would wait for the job's row, which the call that writes this has locked.
    Column("written_by_job", String),
    Column("created_at", DateTime(timezone=True), server_default=func.now(), nullable=False),
)
Index(
    "agent_skills_one_in_use",
    skills.c.plugin,
    skills.c.name,
    unique=True,
    postgresql_where=skills.c.in_use,
)
skill_files = Table(
    "agent_skill_files",
    metadata,
    Column("plugin", String, primary_key=True),
    Column("skill", String, primary_key=True),
    Column("version", Integer, primary_key=True, autoincrement=False),
    # Relative to the skill's folder, with forward slashes.
    Column("path", String, primary_key=True),
    Column("content", LargeBinary, nullable=False),
    ForeignKeyConstraint(
        ["plugin", "skill", "version"],
        ["agent_skills.plugin", "agent_skills.name", "agent_skills.version"],
        ondelete="CASCADE",
    ),
)

SKILL_FILE = "SKILL.md"
MANIFEST = Path(".claude-plugin/plugin.json")
# Left behind by tools, never part of a skill.
SKIPPED = frozenset({".git", ".DS_Store", "__pycache__", MANIFEST.parts[0]})
# Every file is copied to the database, and a loaded skill to the sandbox.
MAX_FILES = 500
MAX_BYTES = 5 * 1024 * 1024
# A skill the agent writes is an argument of its tool call, which the audit log keeps.
MAX_WRITTEN_FILES = 20
MAX_WRITTEN_CHARS = 100_000
# Drafts the operator has not turned on. Past this the agent has to wait for them to decide.
MAX_DRAFTS = 20
WRITTEN_PATH = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*(/[A-Za-z0-9_-][A-Za-z0-9._-]*)*")
SKILL_NAME = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")
# Looser than the format asks, because published plugins are. It is still one path segment.
PLUGIN_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
FRONTMATTER = re.compile(r"---[ \t]*\r?\n(.*?)^---[ \t]*(\r?\n|\Z)", re.DOTALL | re.MULTILINE)
# Frontmatter that only informs a reader. Any other field asks for something Mote ignores.
INFORMATIVE = frozenset({"name", "description", "license", "compatibility", "metadata"})
# Manifest fields that only describe the plugin, or that `read_plugin` uses.
DESCRIPTIVE = frozenset(
    {"$schema", "name", "displayName", "version", "description", "author", "homepage"}
    | {"repository", "license", "keywords", "metadata", "skills"}
)


class PluginError(ValueError):
    """Raised for a plugin that cannot be used; the CLI reports it to the operator."""


def _skill_name(value: str) -> str:
    if len(value) > 64 or not SKILL_NAME.fullmatch(value):
        raise ValueError("use at most 64 lowercase letters, digits and single hyphens")
    return value


def _plugin_name(value: str) -> str:
    if len(value) > 64 or not PLUGIN_NAME.fullmatch(value):
        raise ValueError("use at most 64 letters, digits, hyphens and underscores")
    return value


def _one_line(value: str) -> str:
    # A description is one line of the agent's instructions; it must not start another.
    return " ".join(storable_text(value).split())


def _description(value: str) -> str:
    line = _one_line(value)
    if not 1 <= len(line) <= 1024:
        raise ValueError(f"use 1 to 1024 characters, not {len(line)}")
    return line


Line = Annotated[str, AfterValidator(_one_line)]


class Manifest(BaseModel):
    name: Annotated[str, AfterValidator(_plugin_name)]
    version: Line | None = None
    description: Line | None = None
    skills: str | list[str] = []


class Frontmatter(BaseModel):
    name: Annotated[str, AfterValidator(_skill_name)]
    description: Annotated[str, AfterValidator(_description)]


class WrittenFile(BaseModel):
    path: str
    content: str


class WrittenSkill(Frontmatter):
    """A skill as the agent hands it over; Mote writes the SKILL.md from it."""

    # Which plugin it belongs to, when it is a new version of a skill that is saved already.
    plugin: Annotated[str, AfterValidator(_plugin_name)]
    update: bool = False
    instructions: str
    files: list[WrittenFile] = []


@dataclass(frozen=True)
class SkillFolder:
    """One skill as it is on disk."""

    name: str
    description: str
    files: Mapping[str, bytes]
    ignored_fields: tuple[str, ...]


@dataclass(frozen=True)
class PluginFolder:
    """One plugin as it is on disk. `not_loaded` names what is in it that Mote does not use."""

    name: str
    version: str | None
    description: str | None
    skills: tuple[SkillFolder, ...]
    not_loaded: tuple[str, ...]


def _fail(path: Path, problem: str) -> NoReturn:
    raise PluginError(f"{path}: {problem}")


def _check[Model: BaseModel](model: type[Model], path: Path, raw: object) -> Model:
    try:
        return model.model_validate(raw)
    except ValidationError as error:
        problems = (
            f"{'.'.join(map(str, item['loc']))}: {item['msg']}".removeprefix(": ")
            for item in error.errors()
        )
        _fail(path, "; ".join(problems))


def _own(path: Path) -> Path:
    """Refuse a link or a `..`, which could copy any file of this machine into the sandbox."""
    if path.resolve() != path:
        _fail(path, "must be a real file or folder inside the plugin, not a link or a `..` path")
    return path


def _files(folder: Path) -> Iterator[Path]:
    for path in sorted(folder.iterdir()):
        if path.name in SKIPPED:
            continue
        if _own(path).is_dir():
            yield from _files(path)
        elif path.is_file():
            yield path
        else:
            _fail(path, "is not a regular file")


def _read_skill(folder: Path) -> SkillFolder:
    entry = _own(folder / SKILL_FILE)
    paths = list(_files(folder))
    if len(paths) > MAX_FILES or sum(path.stat().st_size for path in paths) > MAX_BYTES:
        _fail(folder, f"is larger than {MAX_FILES} files or {MAX_BYTES // 1024**2} MiB")
    files = {path.relative_to(folder).as_posix(): path.read_bytes() for path in paths}
    for name in files:
        if storable_text(name) != name:
            _fail(folder, f"has a file name that cannot be saved: {name!r}")
    try:
        text = files[SKILL_FILE].decode()
    except UnicodeDecodeError:
        _fail(entry, "is not UTF-8 text")
    front = FRONTMATTER.match(text)
    if front is None:
        _fail(entry, "must start with frontmatter between two --- lines")
    try:
        raw = yaml.safe_load(front[1])
    except yaml.YAMLError as error:
        _fail(entry, f"has frontmatter that is not valid YAML ({' '.join(str(error).split())})")
    fields = _check(Frontmatter, entry, raw)
    return SkillFolder(
        name=fields.name,
        description=fields.description,
        files=files,
        ignored_fields=tuple(sorted(set(map(str, raw)) - INFORMATIVE)),
    )


def _skill_folders(root: Path, manifest: Manifest | None) -> list[Path]:
    """Find skill folders: under `skills/`, and wherever the manifest adds to it."""
    listed = manifest.skills if manifest is not None else []
    places = [_own(root / place) for place in ([listed] if isinstance(listed, str) else listed)]
    for place in places:
        if not place.is_dir() or not place.is_relative_to(root):
            _fail(place, "is listed under skills in plugin.json but is not a folder of the plugin")
    if (root / "skills").is_dir():
        places.insert(0, _own(root / "skills"))
    elif not places and (root / SKILL_FILE).exists():
        return [root]
    found = []
    for place in places:
        if (place / SKILL_FILE).exists():
            found.append(place)
            continue
        found += [_own(entry.parent) for entry in sorted(place.glob(f"*/{SKILL_FILE}"))]
    return list(dict.fromkeys(found))


def read_plugin(path: Path) -> PluginFolder:
    """Read and check a plugin folder, or a single skill folder, without saving anything."""
    root = path.resolve()
    if not root.is_dir():
        _fail(path, "is not a folder")
    manifest, raw = None, {}
    if (root / MANIFEST).exists():
        source = _own(root / MANIFEST)
        try:
            raw = json.loads(source.read_bytes())
        except ValueError as error:
            _fail(source, f"is not valid JSON ({error})")
        manifest = _check(Manifest, source, raw)
    folders = _skill_folders(root, manifest)
    if not folders:
        _fail(root, "has no skills; a skill is a folder with a SKILL.md, under skills/")
    found = [_read_skill(folder) for folder in folders]
    # The format wants a skill's folder to have its name. Published plugins do not always do
    # that, and nothing here depends on it.
    names = set()
    for folder, skill in zip(folders, found, strict=True):
        if skill.name in names:
            _fail(folder, f"the plugin already has a skill named {skill.name!r}")
        names.add(skill.name)
    single = folders == [root]
    if manifest is None:
        manifest = _check(Manifest, root, {"name": found[0].name if single else root.name})
    used = {folder.relative_to(root).parts[0] for folder in folders if folder != root}
    left = [] if single else [p.name for p in root.iterdir() if p.name not in used | SKIPPED]
    return PluginFolder(
        name=manifest.name,
        version=manifest.version,
        description=manifest.description,
        skills=tuple(found),
        not_loaded=tuple(
            sorted(left + [f"plugin.json: {key}" for key in raw.keys() - DESCRIPTIVE])
        ),
    )


async def _save(
    connection: AsyncConnection,
    plugin: str,
    skill: SkillFolder,
    version: int,
    *,
    in_use: bool,
    written_by_job: str | None,
) -> None:
    await connection.execute(
        insert(skills).values(
            plugin=plugin,
            name=skill.name,
            version=version,
            description=skill.description,
            in_use=in_use,
            written_by_job=written_by_job,
        )
    )
    await connection.execute(
        insert(skill_files),
        [
            {
                "plugin": plugin,
                "skill": skill.name,
                "version": version,
                "path": path,
                "content": content,
            }
            for path, content in skill.files.items()
        ],
    )


async def _save_plugin(
    connection: AsyncConnection, plugin: PluginFolder, written_by_job: str | None
) -> bool:
    """Save a plugin, turned off, with version 1 of its skills; False if its name is taken."""
    saved = await connection.execute(
        insert(plugins)
        .values(
            name=plugin.name,
            version=plugin.version,
            description=plugin.description,
            enabled=False,
        )
        .on_conflict_do_nothing(index_elements=[plugins.c.name])
    )
    if saved.rowcount != 1:
        return False
    for skill in plugin.skills:
        await _save(connection, plugin.name, skill, 1, in_use=True, written_by_job=written_by_job)
    return True


async def add(engine: AsyncEngine, plugin: PluginFolder) -> dict[str, object]:
    """Save a new plugin, turned off, and report what the operator is about to turn on.

    There is no edit: to change a plugin, remove it and add it again.
    """
    async with engine.begin() as connection:
        if not await _save_plugin(connection, plugin, written_by_job=None):
            raise PluginError(f"Plugin {plugin.name!r} already exists; remove it first")
    return {
        "plugin": plugin.name,
        "version": plugin.version,
        "enabled": False,
        "skills": [
            {
                "skill": full_name(plugin.name, skill.name),
                "description": skill.description,
                "files": sorted(skill.files),
                "ignored_fields": skill.ignored_fields,
            }
            for skill in plugin.skills
        ],
        "not_loaded": plugin.not_loaded,
    }


def read_written(arguments: Mapping[str, object]) -> tuple[str, SkillFolder, bool]:
    """Check a skill the agent wrote, and lay it out as the folder the operator could add.

    Returns its plugin, its folder, and whether it is a new version of a saved skill.
    """
    source = Path("skill")
    name = str(arguments.get("name"))
    # Only an update can name a skill inside a plugin; a new one is its own plugin.
    plugin, own = skill_named(name) if arguments.get("update") else (name, name)
    skill = _check(WrittenSkill, source, {**arguments, "name": own, "plugin": plugin})
    if not skill.instructions.strip():
        _fail(source, "instructions: must not be empty")
    if len(skill.files) > MAX_WRITTEN_FILES:
        _fail(source, f"files: use at most {MAX_WRITTEN_FILES}")
    if len(skill.instructions) + sum(len(f.content) for f in skill.files) > MAX_WRITTEN_CHARS:
        _fail(source, f"is larger than {MAX_WRITTEN_CHARS} characters")
    front = yaml.safe_dump(
        {"name": skill.name, "description": skill.description}, sort_keys=False, allow_unicode=True
    )
    files = {SKILL_FILE: f"---\n{front}---\n\n{skill.instructions.strip()}\n".encode()}
    for file in skill.files:
        if len(file.path) > 200 or not WRITTEN_PATH.fullmatch(file.path):
            _fail(source, f"files: {file.path!r} must be a plain relative path")
        if file.path in files:
            _fail(source, f"files: {file.path!r} is there twice; SKILL.md holds the instructions")
        files[file.path] = file.content.encode()
    for path in files:
        if any(parent.as_posix() in files for parent in PurePosixPath(path).parents):
            _fail(source, f"files: {path!r} is inside another file")
    folder = SkillFolder(skill.name, skill.description, files, ignored_fields=())
    return skill.plugin, folder, skill.update


def full_name(plugin: str, skill: str) -> str:
    """A skill's name with its plugin's, so two plugins can each have a skill of that name."""
    return skill if skill == plugin else f"{plugin}:{skill}"


def skill_named(name: str) -> tuple[str, str]:
    """The plugin and the skill that a full name stands for."""
    plugin, _, skill = name.partition(":")
    return plugin, skill or plugin


async def _versions(connection: AsyncConnection, plugin: str, skill: str) -> list[SkillVersion]:
    """A skill's versions, oldest first. The plugin stays locked until the transaction ends."""
    await connection.execute(
        select(plugins.c.name).where(plugins.c.name == plugin).with_for_update()
    )
    rows = await connection.execute(
        select(skills)
        .where(skills.c.plugin == plugin, skills.c.name == skill)
        .order_by(skills.c.version)
    )
    return [SkillVersion.from_row(row) for row in rows.mappings()]


async def _saved_files(
    connection: AsyncConnection, saved: "Skill | SkillVersion"
) -> dict[str, bytes]:
    query = (
        select(skill_files.c.path, skill_files.c.content)
        .join(skills, skill_files.c.plugin == skills.c.plugin)
        .where(skill_files.c.skill == skills.c.name, skill_files.c.version == skills.c.version)
        .where(
            skills.c.plugin == saved.plugin,
            skills.c.name == saved.name,
            skills.c.version == saved.version,
            skills.c.created_at == saved.created_at,
        )
    )
    return {path: content for path, content in await connection.execute(query)}


async def _waiting(connection: AsyncConnection) -> int:
    """How many versions the agent wrote that the operator has not put to use."""
    current = skills.alias()
    newer = (
        select(current.c.version)
        .where(current.c.plugin == skills.c.plugin, current.c.name == skills.c.name)
        .where(current.c.in_use, current.c.version < skills.c.version)
        .exists()
    )
    query = (
        select(func.count())
        .select_from(skills.join(plugins, plugins.c.name == skills.c.plugin))
        .where(skills.c.written_by_job.is_not(None))
        .where(newer | (skills.c.in_use & ~plugins.c.enabled))
    )
    return await connection.scalar(query) or 0


async def propose(
    engine: AsyncEngine, job_id: str, arguments: Mapping[str, object]
) -> dict[str, object]:
    """Save a skill the agent wrote, or a new version of a saved one, for the operator to turn on.

    A new skill is a plugin of that one skill, turned off. A new version is not in use. Neither is
    changed afterwards, so what the operator read is what they turn on. A job that runs again
    after its worker died gets the same answer for the same skill.
    """
    plugin, skill, is_update = read_written(arguments)
    name = full_name(plugin, skill.name)
    async with engine.begin() as connection:
        saved = await _versions(connection, plugin, skill.name)
        for version in saved:
            if await _saved_files(connection, version) == skill.files:
                if version.written_by_job == job_id:
                    return await _proposed(connection, name, version)
                raise PluginError(f"{name!r} already has this text, as version {version.version}")
        if is_update and not saved:
            raise PluginError(f"There is no skill {name!r} to update")
        if (waiting := await _waiting(connection)) >= MAX_DRAFTS:
            raise PluginError(f"{waiting} drafts already wait for the operator; propose no more")
        if is_update:
            number = saved[-1].version + 1
            await _save(connection, plugin, skill, number, in_use=False, written_by_job=job_id)
        elif saved or not await _save_plugin(
            connection, PluginFolder(plugin, None, None, (skill,), ()), written_by_job=job_id
        ):
            raise PluginError(
                f"{name!r} is taken; use another name, or set `update` to save a new version of it"
            )
        latest = (await _versions(connection, plugin, skill.name))[-1]
        return await _proposed(connection, name, latest)


async def _proposed(
    connection: AsyncConnection, name: str, saved: SkillVersion
) -> dict[str, object]:
    """Tell the agent, and through it the operator, what happens to the version next."""
    number = saved.version
    enabled = await connection.scalar(
        select(plugins.c.enabled).where(plugins.c.name == saved.plugin)
    )
    enable = f"`personal-agent plugin enable {saved.plugin}`"
    if number == 1:
        steps = f"reads it with `personal-agent plugin show {name}` and turns it on with {enable}"
    else:
        steps = (
            f"compares it with `personal-agent plugin diff {name} {number}` and switches to it "
            f"with `personal-agent plugin use {name} {number}`"
        )
        if not enabled:
            steps += f", then {enable}"
    return {
        "skill": name,
        "version": number,
        "waiting": not (saved.in_use and enabled),
        "next": f"The operator {steps}. Until then no job gets this version.",
    }


async def show(engine: AsyncEngine, name: str, version: int | None = None) -> dict[str, bytes]:
    """The files of a plugin or of one of its skills, so the operator can read them first.

    Without a version, the ones in use. A version belongs to one skill, so it needs that name.
    """
    plugin, skill = skill_named(name)
    query = (
        select(skill_files.c.skill, skill_files.c.path, skill_files.c.content)
        .join(skills, skill_files.c.plugin == skills.c.plugin)
        .where(skill_files.c.skill == skills.c.name, skill_files.c.version == skills.c.version)
        .where(skill_files.c.plugin == plugin)
        # SKILL.md first, then the files it refers to.
        .order_by(skill_files.c.skill, skill_files.c.path != SKILL_FILE, skill_files.c.path)
    )
    if version is not None or ":" in name:
        query = query.where(skills.c.name == skill)
    query = query.where(skills.c.in_use if version is None else skills.c.version == version)
    async with engine.connect() as connection:
        rows = (await connection.execute(query)).all()
    if not rows:
        if version is not None:
            raise PluginError(f"{name!r} has no version {version}")
        raise PluginError(f"Unknown plugin or skill {name!r}")
    return {f"{skill}/{path}": content for skill, path, content in rows}


async def listing(engine: AsyncEngine) -> list[dict[str, Any]]:
    async with engine.connect() as connection:
        rows = await connection.execute(select(plugins).order_by(plugins.c.name))
        found = {row["name"]: {**row, "skills": []} for row in rows.mappings()}
        versions = await connection.execute(
            select(skills).order_by(skills.c.plugin, skills.c.name, skills.c.version)
        )
        for (plugin, _), group in groupby(
            (SkillVersion.from_row(row) for row in versions.mappings()),
            key=lambda version: (version.plugin, version.name),
        ):
            # One added since the first query is left for the next listing.
            if plugin in found:
                found[plugin]["skills"].append(_listed(list(group)))
    return list(found.values())


def _listed(versions: list[SkillVersion]) -> dict[str, object]:
    current = next(version for version in versions if version.in_use)
    return {
        "skill": full_name(current.plugin, current.name),
        "description": current.description,
        "using": current.version,
        "versions": [
            {
                "version": version.version,
                "written_by_job": version.written_by_job,
                "created_at": version.created_at,
            }
            for version in versions
        ],
    }


async def set_enabled(engine: AsyncEngine, name: str, enabled: bool) -> dict[str, int]:
    """Offer a plugin's skills, or stop offering them, from the next job on.

    Returns the version in use of each. This never changes them: see `use`.
    """
    async with engine.begin() as connection:
        changed = await connection.execute(
            update(plugins).where(plugins.c.name == name).values(enabled=enabled)
        )
        if changed.rowcount != 1:
            raise PluginError(f"Unknown plugin {name!r}")
        rows = await connection.execute(
            select(skills).where(skills.c.plugin == name, skills.c.in_use).order_by(skills.c.name)
        )
        current = [SkillVersion.from_row(row) for row in rows.mappings()]
    return {full_name(saved.plugin, saved.name): saved.version for saved in current}


async def use(engine: AsyncEngine, name: str, version: int) -> bool:
    """Switch a skill to a newer or an older version from the next job on.

    A paused job counts as one when it continues, as it does for a plugin turned off meanwhile.
    Returns whether its plugin is enabled, because this does not turn on one that is off.
    """
    plugin, skill = skill_named(name)
    this = (skills.c.plugin == plugin) & (skills.c.name == skill)
    async with engine.begin() as connection:
        if version not in [saved.version for saved in await _versions(connection, plugin, skill)]:
            raise PluginError(f"{name!r} has no version {version}")
        # Two statements, because the index allows one version in use at every moment.
        await connection.execute(update(skills).where(this, skills.c.in_use).values(in_use=False))
        await connection.execute(
            update(skills).where(this, skills.c.version == version).values(in_use=True)
        )
        return bool(
            await connection.scalar(select(plugins.c.enabled).where(plugins.c.name == plugin))
        )


async def remove(engine: AsyncEngine, name: str) -> None:
    """Delete a plugin with its skills. What a job already learned from them stays in memory."""
    async with engine.begin() as connection:
        deleted = await connection.execute(delete(plugins).where(plugins.c.name == name))
    if deleted.rowcount != 1:
        raise PluginError(f"Unknown plugin {name!r}")


async def remove_version(engine: AsyncEngine, name: str, version: int) -> None:
    """Delete one version of a skill that is not in use, such as a draft the operator refused."""
    plugin, skill = skill_named(name)
    async with engine.begin() as connection:
        saved = {v.version: v for v in await _versions(connection, plugin, skill)}
        if version not in saved:
            raise PluginError(f"{name!r} has no version {version}")
        if saved[version].in_use:
            raise PluginError(f"Version {version} of {name!r} is in use; switch to another first")
        await connection.execute(
            delete(skills).where(
                skills.c.plugin == plugin, skills.c.name == skill, skills.c.version == version
            )
        )


# With slots, the SDK copies one for each run as a value; it would write to its fields without.
@dataclass(frozen=True, slots=True)
class Skill:
    """One saved skill, as a job sees it before loading it."""

    plugin: str
    name: str
    description: str
    version: int
    # A removed version's number can come back with other text; this tells the two apart.
    created_at: datetime

    @classmethod
    def of(cls, saved: SkillVersion) -> Self:
        return cls(saved.plugin, saved.name, saved.description, saved.version, saved.created_at)

    @property
    def full_name(self) -> str:
        return full_name(self.plugin, self.name)

    @property
    def folder(self) -> PurePosixPath:
        return PurePosixPath(self.plugin, self.name)


def fits_in_instructions(found: Sequence[Skill]) -> bool:
    return sum(len(skill.full_name) + len(skill.description) for skill in found) <= LISTED_CHARS


@dataclass(frozen=True)
class SkillLibrary:
    """The enabled skills, read again for every job so a change needs no restart."""

    engine: AsyncEngine

    async def index(self) -> tuple[Skill, ...]:
        query = (
            select(skills)
            .join(plugins, plugins.c.name == skills.c.plugin)
            .where(plugins.c.enabled, skills.c.in_use)
            .order_by(skills.c.plugin, skills.c.name)
        )
        async with self.engine.connect() as connection:
            rows = await connection.execute(query)
            return tuple(Skill.of(SkillVersion.from_row(row)) for row in rows.mappings())

    async def search(self, text: str) -> tuple[Skill, ...]:
        """The enabled skills that share a word with this text, best match first.

        PostgreSQL's English search matches word stems, so "trips" finds "trip".
        """
        words = func.to_tsvector("english", skills.c.name + " " + skills.c.description)
        # plainto_tsquery wants every word; a model's query is a sentence, so any word will do.
        every = func.plainto_tsquery("english", storable_text(text)).cast(String)
        wanted = func.replace(every, "&", "|").cast(TSQUERY)
        query = (
            select(skills)
            .join(plugins, plugins.c.name == skills.c.plugin)
            .where(plugins.c.enabled, skills.c.in_use, words.bool_op("@@")(wanted))
            .order_by(func.ts_rank(words, wanted).desc(), skills.c.plugin, skills.c.name)
            .limit(MAX_FOUND)
        )
        async with self.engine.connect() as connection:
            rows = await connection.execute(query)
            return tuple(Skill.of(SkillVersion.from_row(row)) for row in rows.mappings())

    async def files(self, skill: Skill) -> dict[str, bytes]:
        """Read the files of the version the job was given, or none if it was removed since."""
        async with self.engine.connect() as connection:
            return await _saved_files(connection, skill)
