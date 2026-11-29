"""Progressive Skill Loader (menu at startup, full SKILL.md on demand)."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re

from pydantic import BaseModel, ConfigDict, Field

from .registry import ToolRegistry, ToolSpec
from .schemas import Observation

FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n(.*)$", re.S)


@dataclass(frozen=True)
class SkillMeta:
    name: str
    description: str
    path: Path


class LoadSkillInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=80)


class SkillLoader:
    """Two-tier progressive disclosure: compact menu upfront, full SOP via load_skill."""

    def __init__(self, skills_dir: str | Path):
        self.skills_dir = Path(skills_dir).resolve()
        self._skills: dict[str, SkillMeta] = {}
        self.loaded_history: list[str] = []
        self.scan()

    def scan(self) -> None:
        self._skills.clear()
        if not self.skills_dir.exists():
            return
        for skill_file in sorted(self.skills_dir.glob("*/SKILL.md")):
            meta = self._parse_meta(skill_file)
            if meta is not None:
                self._skills[meta.name] = meta

    @staticmethod
    def _parse_meta(skill_file: Path) -> SkillMeta | None:
        text = skill_file.read_text(encoding="utf-8")
        match = FRONTMATTER_RE.match(text)
        name = skill_file.parent.name
        description = ""
        if match:
            for line in match.group(1).splitlines():
                if ":" not in line:
                    continue
                key, value = line.split(":", 1)
                key = key.strip().lower()
                value = value.strip().strip("\"'")
                if key == "name" and value:
                    name = value
                elif key == "description" and value:
                    description = value
        if not description:
            body_lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]
            description = body_lines[0][:120] if body_lines else name
        return SkillMeta(name=name, description=description, path=skill_file.resolve())

    def available_names(self) -> list[str]:
        return list(self._skills)

    def render_menu(self) -> str:
        """Tier 1: lightweight skill menu injected into system prompt."""
        if not self._skills:
            return ""
        lines = ["可用领域技能（按需调用 load_skill 获取完整规范）："]
        for meta in self._skills.values():
            lines.append(f"- {meta.name}: {meta.description}")
        return "\n".join(lines)

    def load(self, name: str) -> Observation:
        """Tier 2: load full SKILL.md content safely within skills_dir fence."""
        if "/" in name or "\\" in name or ".." in name:
            return Observation(
                ok=False,
                status="fatal_error",
                summary=f"Invalid skill name '{name}': path traversal rejected.",
                error="skill_fence_violation",
            )
        meta = self._skills.get(name)
        if meta is None:
            return Observation(
                ok=False,
                status="empty",
                summary=f"Skill '{name}' not found. Available: {', '.join(self._skills) or 'none'}.",
                error=f"unknown_skill:{name}",
            )
        resolved = meta.path.resolve()
        if self.skills_dir not in resolved.parents:
            return Observation(
                ok=False,
                status="fatal_error",
                summary="Skill path escaped skills directory.",
                error="skill_fence_violation",
            )
        content = resolved.read_text(encoding="utf-8")
        self.loaded_history.append(name)
        return Observation(
            ok=True,
            status="ok",
            summary=f"Loaded skill '{name}' ({len(content)} chars).",
            data={"name": name, "content": content},
        )

    def register_tools(self, registry: ToolRegistry) -> None:
        registry.register(
            ToolSpec(
                name="load_skill",
                description="Load the full procedural SOP (SKILL.md) for a named domain skill on demand.",
                input_model=LoadSkillInput,
                handler=lambda name: self.load(name),
                risk_level="readonly",
                idempotent=True,
                when_to_use="Before executing specialized domain steps listed in the skill menu",
            )
        )
