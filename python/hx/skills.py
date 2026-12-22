"""Lazy loading of trusted skill instructions.

Only the one-line index enters the context by default. The full body is read
on request through the `skill` tool. Skill files are discovered under the
workspace `.opencode/skills` directory (plus any explicit `--skills-dir`
roots), resolved to their real paths, and required to stay inside the root
they were discovered from.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from .cap import cap_text

MAX_SKILL_BYTES = 64 * 1024
MAX_SKILL_CHARS = 12_000
MAX_DESCRIPTION_CHARS = 120
MAX_SKILLS = 50
MAX_INDEX_CHARS = 2_000
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class SkillError(ValueError):
    """A skill could not be loaded or did not pass the trust checks."""


@dataclass(frozen=True, slots=True)
class Skill:
    name: str
    description: str
    path: Path
    root: Path


class Skills:
    """The discovered skills and their lazy-load index."""

    def __init__(self, skills: Iterable[Skill] = ()) -> None:
        ordered = sorted(skills, key=lambda skill: skill.name)[:MAX_SKILLS]
        self._skills = {skill.name: skill for skill in ordered}

    @classmethod
    def discover(cls, workspace: Path, extra_roots: Iterable[Path] = ()) -> Skills:
        roots: list[Path] = []
        workspace_root: Path | None
        try:
            workspace_root = workspace.expanduser().resolve(strict=True)
        except OSError:
            workspace_root = None
        default_root = workspace / ".opencode" / "skills"
        resolved_default: Path | None
        try:
            resolved_default = default_root.expanduser().resolve(strict=True)
        except OSError:
            resolved_default = None
        if (
            workspace_root is not None
            and resolved_default is not None
            and resolved_default.is_dir()
            and resolved_default.is_relative_to(workspace_root)
        ):
            roots.append(resolved_default)
        for extra in extra_roots:
            try:
                resolved_extra = extra.expanduser().resolve(strict=True)
            except OSError:
                continue
            if resolved_extra.is_dir():
                roots.append(resolved_extra)

        found: dict[str, Skill] = {}
        for resolved_root in roots:
            try:
                entries = sorted(resolved_root.iterdir(), key=lambda entry: entry.name.lower())
            except OSError:
                continue
            for entry in entries:
                try:
                    skill = _read_skill(entry, resolved_root)
                except (OSError, SkillError):
                    continue
                if skill is not None and skill.name not in found:
                    found[skill.name] = skill
        return cls(found.values())

    def __bool__(self) -> bool:
        return bool(self._skills)

    def __len__(self) -> int:
        return len(self._skills)

    def index(self) -> list[str]:
        return [f"{skill.name}: {skill.description}" for skill in self._skills.values()]

    def index_message(self) -> str:
        entries = self.index()
        if not entries:
            return ""
        prefix = "Skills (load with the skill tool): "
        parts: list[str] = []
        used = len(prefix)
        omitted = 0
        for position, entry in enumerate(entries):
            separator = 3 if parts else 0
            reserve = 16 if position + 1 < len(entries) else 0
            if used + separator + len(entry) + reserve > MAX_INDEX_CHARS:
                omitted = len(entries) - position
                break
            parts.append(entry)
            used += separator + len(entry)
        message = prefix + " | ".join(parts)
        if omitted:
            message += f" (+{omitted} more)"
        return message

    def load(self, name: str) -> str:
        skill = self._skills.get(name)
        if skill is None:
            available = ", ".join(self._skills) or "none"
            raise SkillError(f"unknown skill '{name}' (available: {available})")
        real = _checked_path(skill)
        try:
            data = real.read_bytes()
        except OSError as exc:
            raise SkillError(f"cannot read skill '{name}': {exc}") from None
        if len(data) > MAX_SKILL_BYTES:
            raise SkillError(f"skill '{name}' is larger than {MAX_SKILL_BYTES} bytes")
        text = data.decode("utf-8", "replace")
        body = _strip_frontmatter(text).strip()
        if not body:
            raise SkillError(f"skill '{name}' is empty")
        capped, _ = cap_text(body, MAX_SKILL_CHARS)
        return capped


def _checked_path(skill: Skill) -> Path:
    try:
        real = skill.path.resolve(strict=True)
    except OSError as exc:
        raise SkillError(f"cannot resolve skill '{skill.name}': {exc}") from None
    if not real.is_relative_to(skill.root):
        raise SkillError(f"skill '{skill.name}' resolves outside its trusted root")
    if not real.is_file():
        raise SkillError(f"skill '{skill.name}' is not a regular file")
    return real


def _read_skill(entry: Path, root: Path) -> Skill | None:
    if entry.is_symlink():
        return None
    if entry.is_dir():
        path = entry / "SKILL.md"
        default_name = entry.name
    elif entry.is_file() and entry.suffix.lower() == ".md":
        path = entry
        default_name = entry.stem
    else:
        return None
    if not path.is_file() or path.is_symlink():
        return None
    try:
        real = path.resolve(strict=True)
    except OSError:
        return None
    if not real.is_relative_to(root) or not real.is_file():
        return None
    try:
        data = real.read_bytes()
    except OSError:
        return None
    if len(data) > MAX_SKILL_BYTES:
        return None
    text = data.decode("utf-8", "replace")
    meta, body = _split_frontmatter(text)
    name = (meta.get("name") or default_name).strip()
    if not _NAME_RE.fullmatch(name):
        return None
    description = (meta.get("description") or _first_description(body)).strip()
    description = " ".join(description.split())
    if len(description) > MAX_DESCRIPTION_CHARS:
        description = description[: MAX_DESCRIPTION_CHARS - 3].rstrip() + "..."
    if not description:
        description = "no description"
    return Skill(name=name, description=description, path=real, root=root)


def _split_frontmatter(text: str) -> tuple[dict[str, str], str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    meta: dict[str, str] = {}
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            return meta, "\n".join(lines[index + 1 :])
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        meta[key.strip().lower()] = value.strip().strip("\"'")
    return {}, text


def _strip_frontmatter(text: str) -> str:
    _, body = _split_frontmatter(text)
    return body


def _first_description(body: str) -> str:
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            stripped = stripped.lstrip("#").strip()
        return stripped
    return ""
