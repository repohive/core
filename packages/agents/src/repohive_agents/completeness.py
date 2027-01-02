from __future__ import annotations

import json
import posixpath
import re
import shlex
from collections.abc import Awaitable, Callable, Mapping

from pydantic import Field
from repohive_contracts.core import Contract
from repohive_sandbox.runner import SandboxRunner

from .contract import TaskContract

# --------------------------------------------------------------------------------------
# Placeholder / stub detection
# --------------------------------------------------------------------------------------

_MARKER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("placeholder marker", re.compile(r"(?i)\bplaceholder\b")),
    (
        "unfinished-work marker",
        re.compile(
            r"(?i)\bnot[\s_-]+yet[\s_-]+(?:implemented|published|built|available|written|added|done|created|generated)\b"
        ),
    ),
    (
        "not-implemented marker",
        re.compile(r"(?i)\bnot[\s_-]+implemented\b|\bNotImplemented(?:Error)?\b"),
    ),
    ("coming-soon marker", re.compile(r"(?i)\bcoming soon\b")),
    ("TODO/FIXME marker", re.compile(r"\b(?:TODO|FIXME|XXX)\b")),
    ("stub marker", re.compile(r"(?i)\bstub(?:bed|s)?\b")),
    (
        "to-be-implemented marker",
        re.compile(
            r"(?i)\bto be (?:implemented|added|done|written)\b|\bimplement me\b|\byour code here\b"
        ),
    ),
)

_DOC_SUFFIXES = (".md", ".mdx", ".rst", ".adoc")


def _is_doc(path: str) -> bool:
    return path.lower().endswith(_DOC_SUFFIXES) or posixpath.basename(path).lower().startswith(
        ("readme", "changelog")
    )


def added_lines_by_file(patch: str) -> dict[str, list[str]]:
    """Map each file in a unified diff to the lines it adds."""
    result: dict[str, list[str]] = {}
    current: str | None = None
    for line in patch.splitlines():
        if line.startswith("+++ "):
            target = line[4:].strip()
            if target == "/dev/null":
                current = None
            else:
                current = target[2:] if target.startswith("b/") else target
                result.setdefault(current, [])
            continue
        if line.startswith("--- ") or line.startswith("diff "):
            continue
        if current is not None and line.startswith("+"):
            result[current].append(line[1:])
    return result


def find_placeholder_markers(patch: str, base_contents: Mapping[str, str | None]) -> list[str]:
    """Reasons for placeholder/stub/TODO content newly added to deliverable files.

    A marker that already existed in the base version of the same file is not new work.
    Documentation may legitimately mention TODOs, so only explicit placeholder or
    not-yet-published markers count there.
    """
    reasons: list[str] = []
    for path, lines in added_lines_by_file(patch).items():
        before = base_contents.get(path) or ""
        doc = _is_doc(path)
        for label, pattern in _MARKER_PATTERNS:
            if doc and label in {"TODO/FIXME marker", "stub marker"}:
                continue
            hits = [ln for ln in lines if pattern.search(ln)]
            if not hits:
                continue
            if len(pattern.findall(before)) >= len(hits):
                continue
            sample = hits[0].strip()
            if len(sample) > 160:
                sample = sample[:160] + "…"
            reasons.append(
                f"`{path}` adds a {label}: {sample!r}. Deliverables must contain the real, "
                "finished implementation, not placeholders, stubs or unfinished markers."
            )
    return reasons


# --------------------------------------------------------------------------------------
# Generated artifacts and referenced deliverables
# --------------------------------------------------------------------------------------

_PATH_RE = re.compile(
    r"(?<![\w./-])((?:[\w.-]+/)*[\w.-]+\.(?:m?js|cjs|css|json|txt|html|wasm|py|ts|svg))\b"
)
_OUTPUT_HINT = re.compile(r"(?i)(^|/)(dist|build|out|public|generated)/|\.bundle\.|\.min\.")
_BUILD_SCRIPT = re.compile(
    r"(?i)(^|/)(scripts?/|build[\w.-]*\.[mc]?js$|gulpfile|rollup\.|vite\.config|webpack\.)"
)
_BUILD_WORDS = re.compile(
    r"(?i)\b(build|bundle|loader|hosted|generated|artifact|dist/|compiles?|compiled|injects?)\b"
)


def task_involves_build(contract: TaskContract) -> bool:
    text = (
        contract.objective + "\n" + "\n".join(c.description for c in contract.acceptance_criteria)
    )
    return bool(_BUILD_WORDS.search(text))


def _comment_or_blank(line: str) -> bool:
    s = line.strip()
    return not s or s.startswith(("//", "#", "/*", "*", "*/", "<!--", "-->"))


async def _tracked(runner: SandboxRunner) -> set[str]:
    out = (await runner.exec("git ls-files -z")).check().stdout
    return {p.decode() for p in out.rstrip(b"\0").split(b"\0") if p}


async def check_referenced_artifacts(
    runner: SandboxRunner,
    contract: TaskContract,
    changes: Mapping[str, str | None],
) -> list[str]:
    """Generated or hosted files that the change points at must exist with real content,
    and a changed build script must actually produce them."""
    reasons: list[str] = []
    tracked = await _tracked(runner)
    build_task = task_involves_build(contract)
    referenced: dict[str, set[str]] = {}
    for path, content in changes.items():
        if content is None:
            continue
        for match in _PATH_RE.finditer(content):
            ref = match.group(1)
            if ref == path or "/" not in ref:
                continue
            candidates = [ref, posixpath.normpath(posixpath.join(posixpath.dirname(path), ref))]
            hit = next((c for c in candidates if c in tracked), None)
            if hit is None:
                if _OUTPUT_HINT.search(ref) and not ref.startswith("node_modules/"):
                    reasons.append(
                        f"`{path}` references `{ref}`, but that file does not exist in the "
                        "changed tree. Generate it and make the build produce it."
                    )
                continue
            if hit != path and (
                _OUTPUT_HINT.search(hit) or (build_task and _OUTPUT_HINT.search(ref))
            ):
                referenced.setdefault(hit, set()).add(path)

    if build_task:
        build_scripts = [p for p, c in changes.items() if c is not None and _BUILD_SCRIPT.search(p)]
        for out_path, sources in referenced.items():
            if out_path in build_scripts:
                continue
            for script in build_scripts:
                body = changes[script] or ""
                if out_path not in body and posixpath.basename(out_path) not in body:
                    reasons.append(
                        f"`{script}` was changed but never writes `{out_path}`, which "
                        f"{', '.join(sorted(sources))} depends on. The build must generate every "
                        "delivered artifact."
                    )

    for artifact, sources in referenced.items():
        if artifact in changes and changes[artifact] is None:
            reasons.append(f"Referenced artifact `{artifact}` is deleted in the change.")
            continue
        body = changes.get(artifact)
        if body is None:
            try:
                body = await runner.read_file(artifact)
            except Exception:
                reasons.append(
                    f"Referenced artifact `{artifact}` cannot be read from the changed tree."
                )
                continue
        code_lines = [ln for ln in body.splitlines() if not _comment_or_blank(ln)]
        code_chars = sum(len(ln.strip()) for ln in code_lines)
        if code_chars < 40:
            reasons.append(
                f"Referenced artifact `{artifact}` (loaded by {', '.join(sorted(sources))}) has no "
                f"real content ({code_chars} chars of code). "
                "It must be the real built output."
            )
            continue
        for label, pattern in _MARKER_PATTERNS:
            if pattern.search(body):
                reasons.append(
                    f"Referenced artifact `{artifact}` contains a {label}; it is not the real built output."
                )
                break
    return list(dict.fromkeys(reasons))


# --------------------------------------------------------------------------------------
# Deterministic acceptance-criterion checks
# --------------------------------------------------------------------------------------

_LIMIT_RE = re.compile(
    r"(?i)(?:under|below|less than|fewer than|at most|no more than|max(?:imum)?(?: of)?|<=?)\s*"
    r"([\d][\d,_]*)\s*(k)?\s*(chars?|characters|bytes|kb)\b"
)
_TEST_REQUIRED = re.compile(
    r"(?i)\b(?:add|adds|include|includes|including|with)\b[^.\n]*\btests?\b|\btest asserting\b|\btests? asserting\b"
)
_TEST_PATH = re.compile(
    r"(?i)(^|/)(tests?|__tests__|spec)/|(^|[._-])(test|spec)[._-]|[._-](test|spec)\."
)


def check_criteria_deterministically(
    contract: TaskContract, changes: Mapping[str, str | None]
) -> list[str]:
    reasons: list[str] = []
    files = {p: c for p, c in changes.items() if c is not None}
    for crit in contract.acceptance_criteria:
        if not crit.required:
            continue
        desc = crit.description
        for m in _LIMIT_RE.finditer(desc):
            limit = int(re.sub(r"[,_]", "", m.group(1)))
            unit = m.group(3).lower()
            if m.group(2) or unit == "kb":
                limit *= 1000
            named = [p for p in files if posixpath.basename(p).lower() in desc.lower()]
            if not named:
                words = {w for w in re.findall(r"[a-z]+", desc.lower()) if len(w) > 5}
                named = [
                    p
                    for p in files
                    if any(w in posixpath.basename(p).lower() for w in words)
                    and not _TEST_PATH.search(p)
                ]
            for p in named:
                by_bytes = unit in {"bytes", "kb"}
                size = len(files[p].encode()) if by_bytes else len(files[p].strip())
                if size >= limit:
                    reasons.append(
                        f"[{crit.id}] `{p}` is {size} {'bytes' if by_bytes else 'chars'}, "
                        f"not under {limit}."
                    )
        if _TEST_REQUIRED.search(desc) and not any(_TEST_PATH.search(p) for p in files):
            reasons.append(f"[{crit.id}] requires a test, but no test file was added or changed.")
    return list(dict.fromkeys(reasons))


def check_criteria_evidence(contract: TaskContract, evidence: Mapping[str, str]) -> list[str]:
    """Every required criterion needs concrete observed evidence, not a bare assertion."""
    problems: list[str] = []
    vague = re.compile(
        r"(?i)^\s*(done|ok|yes|fixed|passed|pass|complete[d]?|implemented|verified|n/?a|see above)\W*$"
    )
    for c in contract.acceptance_criteria:
        if not c.required or c.source == "policy":
            continue
        text = str(evidence.get(c.id) or "").strip()
        if not text:
            problems.append(f"{c.id} ({c.description})")
        elif len(text) < 12 or vague.match(text):
            problems.append(f"{c.id} (evidence is not concrete: {text!r})")
    if not problems:
        return []
    return [
        "Missing or non-concrete observed evidence in criteria_evidence for required criteria: "
        + "; ".join(problems)
    ]


# --------------------------------------------------------------------------------------
# Independent model review
# --------------------------------------------------------------------------------------


class CriterionReview(Contract):
    id: str
    met: bool
    reason: str = ""


class DiffReview(Contract):
    verdicts: list[CriterionReview] = Field(default_factory=list)
    incomplete_or_placeholder: bool = False
    problems: list[str] = Field(default_factory=list)


Reviewer = Callable[[TaskContract, str, Mapping[str, str | None], str], Awaitable[DiffReview]]

REVIEW_MARKER = "INDEPENDENT COMPLETION REVIEW"


def review_messages(
    contract: TaskContract, patch: str, changes: Mapping[str, str | None], verify_text: str
) -> list[dict[str, str]]:
    criteria = "\n".join(
        f"- [{c.id}] ({'required' if c.required else 'optional'}) {c.description}"
        for c in contract.acceptance_criteria
    )
    files: list[str] = []
    budget = 60_000
    for path, content in sorted(changes.items()):
        if content is None:
            files.append(f"### {path} (deleted)")
            continue
        body = content if len(content) <= 20_000 else content[:20_000] + "\n…[truncated]"
        body = body[:budget]
        budget -= len(body)
        files.append(f"### {path}\n{body}")
        if budget <= 0:
            break
    diff = patch if len(patch) <= 40_000 else patch[:40_000] + "\n…[truncated]"
    schema = json.dumps(DiffReview.model_json_schema(), separators=(",", ":"))
    return [
        {
            "role": "system",
            "content": (
                f"{REVIEW_MARKER}. You are a strict, independent code reviewer. You did not write "
                "this change. Decide, for EACH acceptance criterion, whether the changed files "
                "actually satisfy it. Judge only from the file contents, diff and verification "
                "output; ignore claims made in comments or summaries. Mark a criterion unmet if the "
                "implementation is a placeholder, stub, mock or partial, if a generated or hosted "
                "artifact is missing or not produced by the build, or if the criterion cannot be "
                "confirmed from the evidence. Set incomplete_or_placeholder=true if any delivered "
                "file is a placeholder or stub. Include a verdict for every criterion id. "
                "Reply with JSON matching: " + schema
            ),
        },
        {
            "role": "user",
            "content": (
                f"Objective: {contract.objective}\n\nAcceptance criteria:\n{criteria}\n\n"
                f"Verification output:\n{verify_text[-6000:] or '(none)'}\n\n"
                "Changed files (final content):\n" + "\n\n".join(files) + f"\n\nDiff:\n{diff}"
            ),
        },
    ]


def review_reasons(contract: TaskContract, review: DiffReview) -> list[str]:
    reasons: list[str] = []
    verdicts = {v.id: v for v in review.verdicts}
    for c in contract.acceptance_criteria:
        if not c.required:
            continue
        v = verdicts.get(c.id)
        if v is None:
            reasons.append(f"Independent review did not confirm criterion [{c.id}] {c.description}")
        elif not v.met:
            reasons.append(
                f"Independent review: criterion [{c.id}] not met: {c.description}"
                + (f" — {v.reason}" if v.reason else "")
            )
    if review.incomplete_or_placeholder:
        reasons.append(
            "Independent review found placeholder, stub or incomplete work: "
            + ("; ".join(review.problems) or "no details")
        )
    return reasons


async def base_contents(
    runner: SandboxRunner, base_sha: str, paths: list[str]
) -> dict[str, str | None]:
    result: dict[str, str | None] = {}
    for p in paths:
        try:
            res = await runner.exec(f"git show {shlex.quote(base_sha + ':' + p)} 2>/dev/null")
        except Exception:
            result[p] = None
            continue
        result[p] = res.stdout.decode(errors="replace") if res.returncode == 0 else None
    return result
