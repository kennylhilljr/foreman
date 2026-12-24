"""Prompt text. Issue and repository text is always fenced and labeled as data."""

import re
import secrets
from pathlib import Path

DIR = Path(__file__).resolve().parent.parent / "prompts"


def fence(label, text, limit=None):
    """The tag is random, so the text inside can't contain its end. Long text is cut here, before the tags go
    around it, so the closing tag is never lost."""
    if limit and len(text or "") > limit:
        text = text[:limit] + "\n[cut here]"
    tag = "data-" + secrets.token_hex(6)
    label = re.sub(r"[^\w .#-]", "", str(label))
    return f'<{tag} source="{label}">\n{text or ""}\n</{tag}>'


def render(name, folder=DIR, /, **parts):
    """Fill every field in one pass, so text put into one field is never read as another field."""
    return re.sub(
        r"\{(\w+)\}",
        lambda m: str(parts[m[1]]) if m[1] in parts else m[0],
        (Path(folder) / f"{name}.md").read_text(),
    )
