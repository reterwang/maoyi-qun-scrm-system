import json
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, StrictUndefined


class PromptRegistry:
    def __init__(self, prompts_dir: Path):
        self.prompts_dir = prompts_dir
        self.environment = Environment(
            loader=FileSystemLoader(str(prompts_dir)),
            undefined=StrictUndefined,
            autoescape=False,
        )
        self.versions = json.loads((prompts_dir / "versions.json").read_text(encoding="utf-8"))

    def render(self, prompt_id: str, **context: Any) -> str:
        template = self.environment.get_template(f"{prompt_id}.jinja2")
        return template.render(**context)

    def version(self, prompt_id: str) -> str:
        return str(self.versions.get(prompt_id, "0.0.0"))
