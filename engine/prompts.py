from __future__ import annotations

from pathlib import Path


def load_markdown_doc(path: Path, label: str) -> str:
    if not path.exists():
        raise FileNotFoundError(f"{label} file not found: {path}")
    return path.read_text(encoding="utf-8").strip()


def compose_agent_prompt(role_path: Path, skill_path: Path) -> str:
    """에이전트 Role 정의(roles/*.md)와 도메인 Skill(skills/*.md)을 결합해 시스템 프롬프트를 구성한다."""
    role_text = load_markdown_doc(role_path, "Role")
    skill_text = load_markdown_doc(skill_path, "Skill")
    return (
        "=== AGENT ROLE ===\n"
        f"{role_text}\n\n"
        "=== DOMAIN SKILL ===\n"
        f"{skill_text}"
    )
