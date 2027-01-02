from __future__ import annotations

import html
import json
import re


def neutralize_mentions(text: str, mode: str = "neutralize") -> str:
    return re.sub(r"@(?=[a-zA-Z0-9_-])", "" if mode == "strip" else "@\u200b", text)


def sanitize_output(text: str, mode: str = "neutralize") -> str:
    text = html.unescape(text)
    text = re.sub(r"<[^>]*>", "", text)
    # Disable Markdown images (including reference links), links and GFM autolinks.
    text = text.replace("[", "［").replace("]", "］")
    # Keep legitimate web links intact so issue comments and PR bodies stay clickable.
    # Neutralize executable or inline schemes, which must never become active links.
    text = re.sub(r"(?i)\b(javascript|vbscript|data|file):", r"\1：", text)
    return neutralize_mentions(text, mode)


def untrusted_data(text: str) -> str:
    data = json.dumps(text, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e")
    return f"<untrusted_data>{data}</untrusted_data>"
