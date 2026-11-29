import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Dict, Any, Optional
from .config import PROJECTS_ROOT
from .projects import resolve_project_doc_slug

logger = logging.getLogger(__name__)


def sanitize_slug(name: str) -> str:
    """Converts a project name to a filesystem-friendly slug."""
    s = name.lower().strip()
    s = re.sub(r"[^\w\s-]", "", s)
    s = re.sub(r"[\s_]+", "-", s)
    return s.strip("-") or "ogolne"


def save_project_note(
    project_slug: str,
    project_title: str,
    note_content: str,
    task_url: Optional[str] = None
) -> Dict[str, Any]:
    """Appends note or initializes project README in brain/doc/projects/<registry slug>/README.md."""
    requested = sanitize_slug(project_slug)
    slug, known = resolve_project_doc_slug(requested, PROJECTS_ROOT)
    if not known:
        logger.warning(f"Unknown project slug '{requested}' (not in config/projects.yaml); note goes to '{slug}'")
        note_content = f"> ⚠️ Router zwrócił nieznany slug `{requested}`; notatka trafiła do `{slug}`.\n\n{note_content}"
    project_dir = PROJECTS_ROOT / slug
    project_dir.mkdir(parents=True, exist_ok=True)

    readme_path = project_dir / "README.md"
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    today_str = datetime.now().strftime("%Y-%m-%d")

    is_new = not readme_path.exists()

    if is_new:
        initial_header = f"""# 🚀 Projekt: {project_title or slug.capitalize()}

> **Status:** Aktywny  
> **Inicjalizacja:** {today_str}  

---

## 🎯 Wizja & Zakres

TBD — do doprecyzowania podczas sesji strategicznej.

---

## 📝 Dziennik Notatek & Decyzji

"""
        readme_path.write_text(initial_header, encoding="utf-8")

    # Format the append entry
    entry_lines = [
        f"\n### 📌 Wpis: {now_str}\n"
    ]
    if task_url:
        entry_lines.append(f"🔗 **Zadanie w ClickUp:** [{task_url}]({task_url})\n\n")

    entry_lines.append(note_content.strip())
    entry_lines.append("\n\n---\n")

    with open(readme_path, "a", encoding="utf-8") as f:
        f.writelines(entry_lines)

    logger.info(f"Persisted note to Markdown: {readme_path}")
    return {
        "status": "persisted",
        "file_path": str(readme_path),
        "is_new_project": is_new,
        "project_slug": slug
    }
