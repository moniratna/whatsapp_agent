from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

# Runtime skills are deliberately enumerated. Candidate and work artifacts are
# private workflow data and must never be discovered by a directory glob.
ACTIVE_SKILL_MANIFEST: dict[str, str] = {
    "buyer": "buyer/SKILL.md",
    "seller": "seller/SKILL.md",
    "portfolio": "portfolio/SKILL.md",
    "general": "general/SKILL.md",
    "unknown": "fallback/SKILL.md",
    "skill_reviewer": "skill_reviewer/SKILL.md",
}


class SkillHeader(BaseModel):
    key: str = Field(pattern=r"^[a-z][a-z0-9_]{1,63}$")
    release: str = Field(min_length=1, max_length=64)
    intent: str = Field(pattern=r"^(buyer|seller|portfolio|general|unknown|skill_reviewer)$")
    triggers: list[str] = Field(min_length=1)
    required_fields: list[str] = Field(default_factory=list)
    optional_fields: list[str] = Field(default_factory=list)


@dataclass(frozen=True)
class Skill:
    header: SkillHeader
    instructions: str


class SkillValidationError(ValueError):
    pass


def load_skill(path: Path) -> Skill:
    text = path.read_text(encoding="utf-8")
    filename = f"{path.parent.name}/SKILL.md" if path.name == "SKILL.md" else path.name
    return parse_skill_text(text, filename)


def parse_skill_text(text: str, filename: str) -> Skill:
    match = re.match(r"\A---\s*\n(?P<header>.*?)\n---\s*\n(?P<body>.*)\Z", text, re.S)
    if match is None:
        raise SkillValidationError(f"{filename}: missing YAML front matter")
    # Keep the skill format intentionally small and dependency-free.
    values: dict[str, object] = {}
    lines = match.group("header").splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        if not line.strip():
            continue
        key, separator, value = line.partition(":")
        if not separator:
            raise SkillValidationError(f"{filename}: invalid header line")
        value = value.strip()
        # Accept a flow-list opener on the line after its key, as used by
        # buyer/SKILL.md (`triggers:` followed by `[` on the next line).
        if not value and index < len(lines) and lines[index].strip() == "[":
            value = "["
            index += 1
        # The buyer skill uses YAML's multiline flow-list style. Collect it
        # before parsing so continuation lines are not mistaken for keys.
        if value.startswith("[") and not value.endswith("]"):
            parts = [value]
            while index < len(lines):
                continuation = lines[index].strip()
                index += 1
                parts.append(continuation)
                if continuation.endswith("]"):
                    break
            value = " ".join(parts)
            if not value.endswith("]"):
                raise SkillValidationError(f"{filename}: invalid header line")
        if value.startswith("[") and value.endswith("]"):
            values[key.strip()] = [
                part.strip().strip("\"'") for part in value[1:-1].split(",") if part.strip()
            ]
        else:
            values[key.strip()] = value.strip("\"'")
    try:
        header = SkillHeader.model_validate(values)
    except ValidationError as exc:
        raise SkillValidationError(f"{filename}: invalid skill metadata") from exc
    expected_key = Path(filename).parent.name if Path(filename).name == "SKILL.md" else Path(filename).stem
    if expected_key == "fallback":
        expected_key = "unknown"
    if header.key != expected_key:
        raise SkillValidationError(f"{filename}: key must match filename")
    body = match.group("body").strip()
    if not body:
        raise SkillValidationError(f"{filename}: empty instructions")
    return Skill(header=header, instructions=body)


def load_skills(directory: Path) -> dict[str, Skill]:
    directory = Path(directory)
    if any(part.casefold() in {"candidate", "candidates", "work"} for part in directory.parts):
        raise SkillValidationError("candidate and work directories are not runtime skill sources")
    if not directory.is_dir():
        raise SkillValidationError(f"active skill directory does not exist: {directory}")

    resolved_directory = directory.resolve()
    missing = [
        key
        for key, filename in ACTIVE_SKILL_MANIFEST.items()
        if not (directory / filename).is_file()
    ]
    if missing:
        raise SkillValidationError(f"missing required skills: {', '.join(sorted(missing))}")

    skills: dict[str, Skill] = {}
    for key, filename in ACTIVE_SKILL_MANIFEST.items():
        path = directory / filename
        expected_parent = (directory / Path(filename).parent).resolve()
        if path.is_symlink() or path.resolve().parent != expected_parent:
            raise SkillValidationError(
                f"{filename}: active skill must be a regular file in {directory}"
            )
        skill = load_skill(path)
        if skill.header.intent != key:
            raise SkillValidationError(f"{filename}: intent must match active skill key {key}")
        skills[key] = skill
    return skills


def select_skill(text: str, skills: dict[str, Skill]) -> Skill:
    normalized = text.casefold()
    matched = [
        skill
        for skill in skills.values()
        if skill.header.intent != "skill_reviewer"
        and any(
            re.search(r"(?<!\w)" + re.escape(trigger.casefold()) + r"(?!\w)", normalized)
            for trigger in skill.header.triggers
        )
    ]
    if any(skill.header.key == "unknown" for skill in matched):
        return skills["unknown"]
    # A greeting or generic interest must not mask a clear buyer or seller intent.
    specific = [skill for skill in matched if skill.header.key != "general"]
    if len(specific) == 1:
        return specific[0]
    if len(matched) > 1:
        return skills["unknown"]
    return matched[0] if matched else skills["unknown"]
