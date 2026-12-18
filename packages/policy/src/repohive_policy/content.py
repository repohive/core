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
    text = re.sub(r"(?i)\b(https?|ftp|mailto|data):", r"\1：", text)
    text = re.sub(r"(?i)\bwww\.", "www．", text)
    return neutralize_mentions(text, mode)


def untrusted_data(text: str) -> str:
    data = json.dumps(text, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e")
    return f"<untrusted_data>{data}</untrusted_data>"
