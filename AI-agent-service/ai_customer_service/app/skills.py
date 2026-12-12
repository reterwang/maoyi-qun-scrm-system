from pathlib import Path
from typing import Any

import yaml


class SkillRegistry:
    def __init__(self, skills_dir: Path):
        self.skills: dict[str, dict[str, Any]] = {}
        for path in sorted(skills_dir.glob("*/skill.yaml")):
            skill = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            skill_id = str(skill.get("id") or "").strip()
            if skill_id:
                self.skills[skill_id] = skill

    def get(self, skill_id: str) -> dict[str, Any]:
        return self.skills.get(skill_id) or self.skills["human_handoff"]

    def descriptions(self) -> list[dict[str, Any]]:
        return [
            {
                "id": skill_id,
                "version": skill.get("version"),
                "description": skill.get("description"),
                "include": skill.get("intent", {}).get("include", []),
                "exclude": skill.get("intent", {}).get("exclude", []),
            }
            for skill_id, skill in self.skills.items()
        ]
