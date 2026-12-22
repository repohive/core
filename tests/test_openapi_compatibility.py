"""Require additive contracts during rolling web and mobile deployments."""

import json
import os
import subprocess
from pathlib import Path
from unittest import TestCase, skipUnless

SCHEMA = "packages/contracts/openapi.json"
ROOT = Path(__file__).resolve().parents[1]


def check_additive(before, after):
    """Conservative check. Changed operations or existing fields need explicit review."""
    for key in ("openapi", "security", "servers"):
        assert before.get(key) == after.get(key), key
    for path, operations in before["paths"].items():
        for verb, operation in operations.items():
            assert after["paths"].get(path, {}).get(verb) == operation, (path, verb)
    old_components = before["components"]
    for section, entries in old_components.items():
        for name, old in entries.items():
            new = after["components"].get(section, {}).get(name)
            assert new is not None, (section, name)
            if section == "schemas" and "properties" in old:
                # Allow new optional properties, but retain required fields, constraints
                # and the full definition of every field understood by older consumers.
                for field, schema in old["properties"].items():
                    assert new.get("properties", {}).get(field) == schema, (name, field)
                old = {k: v for k, v in old.items() if k != "properties"}
                new = {k: v for k, v in new.items() if k != "properties"}
            assert new == old, (section, name)


class OpenAPICompatibilityTest(TestCase):
    @skipUnless(os.environ.get("OPENAPI_BASE_SHA"), "Supply a PR base to compare revisions")
    def test_contract_against_pr_base(self):
        base = os.environ["OPENAPI_BASE_SHA"]
        assert len(base) == 40 and all(c in "0123456789abcdef" for c in base)
        previous = subprocess.check_output(["git", "show", f"{base}:{SCHEMA}"], cwd=ROOT)
        check_additive(json.loads(previous), json.loads((ROOT / SCHEMA).read_text()))

    def test_only_additive_changes_are_accepted(self):
        data = json.loads((ROOT / SCHEMA).read_text())
        candidate = json.loads(json.dumps(data))
        candidate["paths"]["/fixture"] = {}
        repo = candidate["components"]["schemas"]["RepositoryDTO"]
        repo["properties"]["optional_fixture"] = {"type": "string"}
        check_additive(data, candidate)
        repo["required"].append("optional_fixture")
        with self.assertRaises(AssertionError):
            check_additive(data, candidate)
        repo["required"].pop()
        saved = repo["properties"].pop("enabled")
        with self.assertRaises(AssertionError):
            check_additive(data, candidate)
        repo["properties"]["enabled"] = saved
        candidate["paths"].pop("/api/v1/repos")
        with self.assertRaises(AssertionError):
            check_additive(data, candidate)
