"""Skill discovery from ~/.hermes/skills/<category>/<slug>/SKILL.md."""
import os
from pathlib import Path

import frontmatter

from app.agent_context import path_for
from app.cache import ttl_cache
from app.config import SKILLS_DIR, listable_dir
from app.markdown import render_markdown

# The folders Hermes's own skill scan skips anywhere (agent/skill_utils.py
# EXCLUDED_SKILL_DIRS): hub and curator copies, VCS, dependency and cache
# folders, and the backups a profile-distribution install sets aside in
# .hermes-dist. A SKILL.md in a vendored node_modules or a dist-swap backup
# was listed as one more skill.
EXCLUDED_DIRS = frozenset((
    ".git", ".github", ".hub", ".archive", ".curator_backups", ".locks", ".hermes-dist",
    ".venv", "venv", "node_modules", "site-packages", "__pycache__",
    ".tox", ".nox", ".pytest_cache", ".mypy_cache", ".ruff_cache",
))
IGNORED_PARTS = {".curator_state", ".usage.json", *EXCLUDED_DIRS}
# A skill's own support folders (SKILL_SUPPORT_DIRS): Hermes loads what is in
# them on request, never as skills of their own.
SUPPORT_DIRS = frozenset(("references", "templates", "assets", "scripts"))
UNCATEGORIZED = "uncategorized"


def skills_dir() -> Path:
    """The skills folder of the agent being read (agent_context)."""
    return path_for(SKILLS_DIR, "skills")


def _is_support_path(rel: Path) -> bool:
    """Whether a path below SKILLS_DIR is inside a skill's support folder:
    one of SUPPORT_DIRS right inside a folder with a SKILL.md (Hermes's
    is_skill_support_path; a top-level skills/scripts/ isn't one)."""
    parts = rel.parts
    return any(
        part in SUPPORT_DIRS and (skills_dir().joinpath(*parts[:index]) / "SKILL.md").exists()
        for index, part in enumerate(parts[:-1])
        if index > 0
    )


def _is_ignored(path) -> bool:
    return any(part in IGNORED_PARTS for part in path.parts) or _is_support_path(Path(path))


def _is_readable(skill_md: Path) -> bool:
    """A SKILL.md that can be opened: not a dangling or looping symlink, a
    directory or a file without read permission, which the card listed as
    "(no description)" and whose modal said "Skill not found." (or failed)."""
    return skill_md.is_file() and os.access(skill_md, os.R_OK)


def skill_files() -> list[Path]:
    """Every SKILL.md the Skills card lists (Activity picks its "Skill updated"
    rows from the same set). Skills live at varying depths: skills/<slug>/,
    skills/<cat>/<slug>/, and occasionally one level deeper, so recurse,
    skipping what Hermes's scan skips (iter_skill_index_files): the
    EXCLUDED_DIRS anywhere, and the support folders of a folder with a
    SKILL.md. As before, a folder linked in by a symlink isn't entered.
    A skills folder that can't be read raises PermissionError: the card said
    "No skills installed yet." instead of showing its error card."""
    if not listable_dir(skills_dir()):
        return []
    found = []
    for root, dirs, files in os.walk(skills_dir()):
        is_skill = "SKILL.md" in files
        dirs[:] = [d for d in dirs if d not in IGNORED_PARTS and not (is_skill and d in SUPPORT_DIRS)]
        if is_skill and _is_readable(skill_md := Path(root) / "SKILL.md"):
            found.append(skill_md)
    return sorted(found)


def skill_category(rel: Path) -> str:
    """The first segment of a SKILL.md path below SKILLS_DIR, or
    "uncategorized" for a top-level skill."""
    return rel.parts[0] if len(rel.parts) > 2 else UNCATEGORIZED


def _card_order(skill: dict) -> tuple:
    """Cards grouped by the category they show, A to Z with the top-level
    ("uncategorized") skills last, then by name: in path order a top-level
    skill fell among the categories (github, uncategorized, mcp)."""
    category = skill["category"]
    return (category == UNCATEGORIZED, category.casefold(), skill["name"].casefold(), skill["path"])


@ttl_cache(60)
def _scan_skills() -> list[dict]:
    skills = []
    for skill_md in skill_files():
        rel = skill_md.relative_to(skills_dir())
        category = skill_category(rel)
        slug = skill_md.parent.name
        try:
            post = frontmatter.load(skill_md)
            name = post.get("name") or slug
            description = (post.get("description") or "").strip()
        except Exception:
            name, description = slug, ""
        if not description:
            description = "(no description)"
        skills.append({
            "name": str(name),
            "slug": slug,
            "category": category,
            "path": rel.parent.as_posix(),
            "description": str(description),
        })
    return sorted(skills, key=_card_order)


def list_skills(query: str = "") -> list[dict]:
    skills = _scan_skills()
    q = query.strip().lower()
    if not q:
        return skills
    return [
        s for s in skills
        if q in s["name"].lower() or q in s["description"].lower() or q in s["category"].lower()
    ]


def get_skill_detail(skill_path: str) -> dict | None:
    skill_dir = (skills_dir() / skill_path).resolve()
    if not skill_dir.is_relative_to(skills_dir().resolve()):
        return None  # path traversal guard
    skill_md = skill_dir / "SKILL.md"
    if not _is_readable(skill_md) or _is_ignored(skill_md.relative_to(skills_dir().resolve())):
        return None
    try:
        post = frontmatter.load(skill_md)
        meta, body = post.metadata, post.content
    except Exception:
        # The list already tolerates bad frontmatter; show the raw file here
        # instead of a 500 so the skill can still be read.
        meta, body = {}, skill_md.read_text(encoding="utf-8", errors="replace")
    references_dir = skill_dir / "references"
    references = (
        sorted(p.name for p in references_dir.iterdir() if p.is_file())
        if references_dir.is_dir() else []
    )
    slug = skill_dir.name
    rel = skill_md.relative_to(skills_dir().resolve())
    return {
        "name": str(meta.get("name") or slug),
        "slug": slug,
        "category": skill_category(rel),
        "description": str(meta.get("description") or ""),
        "rendered_html": render_markdown(body),
        "references": references,
    }
