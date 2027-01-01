"""Plugins: folders of skills the operator adds, turns on and off, and removes.

A skill is a folder with a `SKILL.md`, in the Agent Skills format (agentskills.io). A
plugin is a folder of skills in the layout Claude Code uses, or a single skill folder.
`read_plugin` checks one on disk, and `add` copies its files into the database, so what the
operator added is what jobs read, whatever later happens to the folder.

A skill is text and files for the sandbox, and grants nothing: `allowed-tools` in its
frontmatter is not read, and a tool it mentions still needs its own grant and approval.
The operator's CLI writes these tables, and so does `propose`, which saves a skill the agent
wrote. Such a draft is turned off, is never changed afterwards, and only the operator can turn
it on.
"""

import json
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, NoReturn

import yaml
from pydantic import AfterValidator, BaseModel, ValidationError
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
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
from sqlalchemy.ext.asyncio import AsyncEngine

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
    # The job whose agent wrote it, or NULL for a plugin the operator added. Not a foreign key:
    # checking one would wait for the job's row, which the call that writes this has locked.
    Column("written_by_job", String),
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
    Column("description", String, nullable=False),
)
skill_files = Table(
    "agent_skill_files",
    metadata,
    Column("plugin", String, primary_key=True),
    Column("skill", String, primary_key=True),
    # Relative to the skill's folder, with forward slashes.
    Column("path", String, primary_key=True),
    Column("content", LargeBinary, nullable=False),
    ForeignKeyConstraint(
        ["plugin", "skill"], ["agent_skills.plugin", "agent_skills.name"], ondelete="CASCADE"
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


async def add(
    engine: AsyncEngine, plugin: PluginFolder, written_by_job: str | None = None
) -> dict[str, object]:
    """Save a new plugin, turned off, and report what the operator is about to turn on.

    There is no edit: to change a plugin, remove it and add it again.
    """
    async with engine.begin() as connection:
        saved = await connection.execute(
            insert(plugins)
            .values(
                name=plugin.name,
                version=plugin.version,
                description=plugin.description,
                enabled=False,
                written_by_job=written_by_job,
            )
            .on_conflict_do_nothing(index_elements=[plugins.c.name])
        )
        if saved.rowcount != 1:
            raise PluginError(f"Plugin {plugin.name!r} already exists; remove it first")
        for skill in plugin.skills:
            await connection.execute(
                insert(skills).values(
                    plugin=plugin.name, name=skill.name, description=skill.description
                )
            )
            await connection.execute(
                insert(skill_files),
                [
                    {"plugin": plugin.name, "skill": skill.name, "path": path, "content": content}
                    for path, content in skill.files.items()
                ],
            )
    return {
        "plugin": plugin.name,
        "version": plugin.version,
        "enabled": False,
        "skills": [
            {
                "skill": Skill(plugin.name, skill.name, skill.description).full_name,
                "description": skill.description,
                "files": sorted(skill.files),
                "ignored_fields": skill.ignored_fields,
            }
            for skill in plugin.skills
        ],
        "not_loaded": plugin.not_loaded,
    }


def read_written(arguments: Mapping[str, object]) -> SkillFolder:
    """Check a skill the agent wrote, and lay it out as the folder the operator could add."""
    source = Path("skill")
    skill = _check(WrittenSkill, source, arguments)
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
    return SkillFolder(skill.name, skill.description, files, ignored_fields=())


async def propose(
    engine: AsyncEngine, job_id: str, arguments: Mapping[str, object]
) -> dict[str, object]:
    """Save a skill the agent wrote as a draft: a plugin of that one skill, turned off.

    A draft is never replaced, so what the operator read is what they turn on. A job that runs
    again after its worker died gets the same answer for the same skill.
    """
    skill = read_written(arguments)
    saved = {
        "skill": skill.name,
        "enabled": False,
        "next": f"The operator reads it with `personal-agent plugin show {skill.name}` and turns "
        f"it on with `personal-agent plugin enable {skill.name}`. Until then no job can use it.",
    }
    async with engine.connect() as connection:
        drafts = plugins.c.written_by_job.is_not(None) & ~plugins.c.enabled
        waiting = await connection.scalar(select(func.count()).select_from(plugins).where(drafts))
        writer = await connection.scalar(
            select(plugins.c.written_by_job).where(plugins.c.name == skill.name)
        )
    if writer == job_id:
        own = Skill(skill.name, skill.name, skill.description)
        if await SkillLibrary(engine).files(own) == skill.files:
            return saved
    if (waiting or 0) >= MAX_DRAFTS:
        raise PluginError(f"{waiting} drafts already wait for the operator; propose no more")
    plugin = PluginFolder(skill.name, None, None, (skill,), ())
    try:
        await add(engine, plugin, written_by_job=job_id)
    except PluginError:
        raise PluginError(
            f"{skill.name!r} is taken, and a saved skill is never replaced; if yours is "
            "different, use another name"
        ) from None
    return saved


async def show(engine: AsyncEngine, name: str) -> list[tuple[str, bytes]]:
    """Every file of a plugin, so the operator can read a skill before turning it on."""
    query = (
        select(skill_files.c.skill, skill_files.c.path, skill_files.c.content)
        .where(skill_files.c.plugin == name)
        # SKILL.md first, then the files it refers to.
        .order_by(skill_files.c.skill, skill_files.c.path != SKILL_FILE, skill_files.c.path)
    )
    async with engine.connect() as connection:
        rows = (await connection.execute(query)).all()
    if not rows:
        raise PluginError(f"Unknown plugin {name!r}")
    return [(f"{skill}/{path}", content) for skill, path, content in rows]


async def listing(engine: AsyncEngine) -> list[dict[str, Any]]:
    async with engine.connect() as connection:
        rows = await connection.execute(select(plugins).order_by(plugins.c.name))
        found = {row["name"]: {**row, "skills": []} for row in rows.mappings()}
        for row in await connection.execute(select(skills).order_by(skills.c.name)):
            skill = Skill(*row)
            # One added since the first query is left for the next listing.
            if skill.plugin in found:
                found[skill.plugin]["skills"].append(
                    {"skill": skill.full_name, "description": skill.description}
                )
    return list(found.values())


async def set_enabled(engine: AsyncEngine, name: str, enabled: bool) -> None:
    """Offer a plugin's skills, or stop offering them, from the next job on."""
    async with engine.begin() as connection:
        changed = await connection.execute(
            update(plugins).where(plugins.c.name == name).values(enabled=enabled)
        )
    if changed.rowcount != 1:
        raise PluginError(f"Unknown plugin {name!r}")


async def remove(engine: AsyncEngine, name: str) -> None:
    """Delete a plugin with its skills. What a job already learned from them stays in memory."""
    async with engine.begin() as connection:
        deleted = await connection.execute(delete(plugins).where(plugins.c.name == name))
    if deleted.rowcount != 1:
        raise PluginError(f"Unknown plugin {name!r}")


# With slots, the SDK copies one for each run as a value; it would write to its fields without.
@dataclass(frozen=True, slots=True)
class Skill:
    """One saved skill, as a job sees it before loading it."""

    plugin: str
    name: str
    description: str

    @property
    def full_name(self) -> str:
        """Its name with its plugin's, so two plugins can each have a skill of that name."""
        return self.name if self.name == self.plugin else f"{self.plugin}:{self.name}"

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
            .where(plugins.c.enabled)
            .order_by(skills.c.plugin, skills.c.name)
        )
        async with self.engine.connect() as connection:
            return tuple(Skill(*row) for row in await connection.execute(query))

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
            .where(plugins.c.enabled, words.bool_op("@@")(wanted))
            .order_by(func.ts_rank(words, wanted).desc(), skills.c.plugin, skills.c.name)
            .limit(MAX_FOUND)
        )
        async with self.engine.connect() as connection:
            return tuple(Skill(*row) for row in await connection.execute(query))

    async def files(self, skill: Skill) -> dict[str, bytes]:
        """Read a skill's files, or none if its plugin was removed after the job started."""
        query = select(skill_files.c.path, skill_files.c.content).where(
            skill_files.c.plugin == skill.plugin, skill_files.c.skill == skill.name
        )
        async with self.engine.connect() as connection:
            return {path: content for path, content in await connection.execute(query)}
