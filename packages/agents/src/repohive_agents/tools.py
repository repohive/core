from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, Field
from repohive_contracts.core import Contract
from repohive_contracts.reports import Upgrade
from repohive_llm.router import ToolSchema

DEFAULT_READ_LIMIT = 8000
MAX_READ_LIMIT = 16000
MAX_TOOL_OUTPUT = 12000


class ListFilesArgs(Contract):
    path_prefix: str = Field(
        default="",
        description="Optional relative directory prefix to filter tracked files (e.g. 'src/').",
    )
    limit: int = Field(
        default=200, ge=1, le=1000, description="Max number of file paths to return."
    )


class SearchFilesArgs(Contract):
    pattern: str = Field(
        min_length=1, description="Regex or literal text to search for via git grep."
    )
    path_prefix: str = Field(
        default="", description="Optional relative path or directory to narrow search."
    )
    max_results: int = Field(default=60, ge=1, le=200, description="Max matching lines to return.")


class ReadFileArgs(Contract):
    path: str = Field(min_length=1, description="Relative path to the file inside the repository.")
    offset: int = Field(default=0, ge=0, description="Character offset to start reading from.")
    limit: int = Field(
        default=DEFAULT_READ_LIMIT,
        ge=100,
        le=MAX_READ_LIMIT,
        description="Max characters to read in this call.",
    )


class ReplaceInFileArgs(Contract):
    path: str = Field(min_length=1, description="Relative path to the existing file to edit.")
    old_string: str = Field(min_length=1, description="Exact substring to locate in the file.")
    new_string: str = Field(description="Replacement text for old_string.")
    replace_all: bool = Field(
        default=False,
        description="Set true to replace every occurrence; false requires a unique match.",
    )


class WriteFileArgs(Contract):
    path: str = Field(min_length=1, description="Relative path to create or overwrite.")
    content: str = Field(description="Complete UTF-8 file contents to write.")


class ApplyPatchArgs(Contract):
    patch: str = Field(min_length=1, description="Unified diff patch to apply with git apply.")


class CommandArgs(Contract):
    command: str = Field(
        min_length=1,
        description="Shell command to run inside the sandbox (e.g. npm test, pytest, wc -c dist/bookmarklet.txt).",
    )


class DiffArgs(Contract):
    path: str = Field(default="", description="Optional relative path to narrow git diff output.")


class FinishArgs(Contract):
    summary: str = Field(
        min_length=1,
        description="Concise summary of the verified changes made and why they solve the task.",
    )
    confidence: float = Field(ge=0, le=1, description="Confidence score between 0 and 1.")
    criteria_evidence: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Mapping of acceptance criterion ID (e.g. 'C-1', 'C-VERIFY') to observed evidence "
            "(exact command output, file change, or test result)."
        ),
    )
    risk_notes: list[str] = Field(
        default_factory=list, description="Any residual risks, caveats, or follow-ups."
    )
    actions: list[str] = Field(default_factory=list, description="List of key actions performed.")
    citations: list[str] = Field(
        default_factory=list, description="Relevant file paths or symbols touched."
    )
    task_key: str | None = Field(
        default=None, description="Approved plan task key (required for build agent)."
    )
    conflict_resolutions: list[str] = Field(
        default_factory=list, description="Summary of resolved rebase conflicts (for rebase agent)."
    )
    upgrades: list[Upgrade] = Field(
        default_factory=list, description="Dependency upgrades applied (for bump_deps agent)."
    )
    breakages_fixed: list[str] = Field(
        default_factory=list, description="Compatibility fixes applied (for bump_deps agent)."
    )
    changelog_notes: list[str] = Field(
        default_factory=list, description="Notable upstream changelog items (for bump_deps agent)."
    )


TOOL_SPECS: dict[str, tuple[type[BaseModel], str]] = {
    "list_files": (
        ListFilesArgs,
        "List tracked files in the repository, optionally filtered by path_prefix.",
    ),
    "search_files": (
        SearchFilesArgs,
        "Search tracked repository files with git grep -n to locate symbols, strings, or config.",
    ),
    "read_file": (
        ReadFileArgs,
        "Read a repository file in paginated chunks using offset and limit.",
    ),
    "replace_in_file": (
        ReplaceInFileArgs,
        "Make a targeted edit by replacing an exact substring in an existing file. Prefer this over write_file for edits.",
    ),
    "write_file": (
        WriteFileArgs,
        "Create a new file or completely replace an existing file's contents.",
    ),
    "apply_patch": (
        ApplyPatchArgs,
        "Apply a unified diff patch cleanly to one or more files using git apply.",
    ),
    "run_command": (
        CommandArgs,
        "Execute a build, test, or verification command in the sandbox and observe stdout, stderr, and exit code.",
    ),
    "diff": (
        DiffArgs,
        "Inspect the current workspace git diff (including staged and newly created files).",
    ),
    "finish": (
        FinishArgs,
        (
            "Submit your completed work to the Completion Gate. The gate verifies your diff is non-empty "
            "and substantive, runs repository verify commands on the modified tree, and checks evidence "
            "for every acceptance criterion. If any check fails, finish is rejected with reasons so you can repair."
        ),
    ),
}

TOOLS: dict[str, type[BaseModel]] = {name: spec[0] for name, spec in TOOL_SPECS.items()}


def build_tool_schemas(tool_names: tuple[str, ...]) -> list[ToolSchema]:
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": TOOL_SPECS[name][1],
                "parameters": TOOL_SPECS[name][0].model_json_schema(),
            },
        }
        for name in tool_names
    ]


_PATCH_PATH_RE = re.compile(r"^(?:\+\+\+|---)\s+(?:[ab]/)?(.+?)(?:\t.*)?$")


def extract_patch_paths(patch: str) -> list[str]:
    """Extract relative file paths referenced by a unified diff patch."""
    paths: list[str] = []
    seen: set[str] = set()
    for line in patch.splitlines():
        m = _PATCH_PATH_RE.match(line)
        if not m:
            continue
        raw = m.group(1).strip().strip('"')
        if raw == "/dev/null" or raw.startswith("/dev/null"):
            continue
        if raw not in seen:
            seen.add(raw)
            paths.append(raw)
    return paths


def summarize_tool_args(name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Return a compact, UI-friendly summary of tool arguments for the run journal."""
    if name in {"read_file", "write_file", "replace_in_file"}:
        out: dict[str, Any] = {"path": args.get("path", "")}
        if name == "read_file" and args.get("offset"):
            out["offset"] = args.get("offset")
        if name == "write_file":
            out["chars"] = len(str(args.get("content") or ""))
        if name == "replace_in_file":
            out["replace_all"] = bool(args.get("replace_all", False))
        return out
    if name == "run_command":
        return {"command": str(args.get("command") or "")[:300]}
    if name == "search_files":
        return {
            "pattern": str(args.get("pattern") or "")[:120],
            "path_prefix": args.get("path_prefix", ""),
        }
    if name == "list_files":
        return {"path_prefix": args.get("path_prefix", "")}
    if name == "apply_patch":
        return {"paths": extract_patch_paths(str(args.get("patch") or ""))[:10]}
    if name == "diff":
        return {"path": args.get("path", "")}
    if name == "finish":
        return {
            "summary": str(args.get("summary") or "")[:200],
            "criteria_keys": sorted((args.get("criteria_evidence") or {}).keys()),
        }
    return {}


_ARG_ALIASES: dict[str, dict[str, str]] = {
    "apply_patch": {"diff": "patch", "patch_text": "patch", "unified_diff": "patch"},
    "read_file": {"file": "path", "file_path": "path", "filepath": "path"},
    "write_file": {
        "file": "path",
        "file_path": "path",
        "filepath": "path",
        "contents": "content",
        "text": "content",
    },
    "replace_in_file": {
        "file": "path",
        "file_path": "path",
        "old_str": "old_string",
        "old": "old_string",
        "new_str": "new_string",
        "new": "new_string",
    },
    "run_command": {"cmd": "command", "shell_command": "command"},
    "search_files": {"query": "pattern", "regex": "pattern", "path": "path_prefix"},
    "list_files": {"path": "path_prefix", "directory": "path_prefix"},
}


def normalize_tool_args(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Map common argument aliases and drop unknown keys so a harmless extra field
    (e.g. `path` alongside `patch`) does not abort the run."""
    model = TOOLS.get(name)
    if model is None or not isinstance(arguments, dict):
        return arguments
    fields = set(model.model_fields)
    aliases = _ARG_ALIASES.get(name, {})
    out: dict[str, Any] = {}
    for key, value in arguments.items():
        target = key if key in fields else aliases.get(key)
        if target is None or target not in fields or target in out:
            continue
        out[target] = value
    return out
