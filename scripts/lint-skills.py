#!/usr/bin/env python3
"""Read-only linter enforcing myskills repository conventions."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", re.S)
README_LINK_RE = re.compile(r"\|\s*\[([^\]]+)\]\(\./([^/\)]+)\)\s*\|")


def parse_frontmatter(text: str) -> dict[str, str] | None:
    m = FRONTMATTER_RE.match(text)
    if not m:
        return None
    fields: dict[str, str] = {}
    current_key: str | None = None
    for raw_line in m.group(1).splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        if raw_line[0].isspace() and current_key is not None:
            fields[current_key] = (fields[current_key] + " " + raw_line.strip()).strip()
            continue
        if ":" in raw_line:
            key, val = raw_line.split(":", 1)
            key = key.strip()
            val = val.strip()
            if val in (">", "|", ">-", "|-"):
                val = ""
            elif len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                val = val[1:-1]
            fields[key] = val
            current_key = key
    return fields


def lint_repo(root: Path) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []

    skill_dirs = sorted(p.parent for p in root.glob("*/SKILL.md") if p.is_file())
    skill_names = {d.name for d in skill_dirs}

    readme_path = root / "README.md"
    readme_text = readme_path.read_text(encoding="utf-8") if readme_path.is_file() else ""

    for label, target in README_LINK_RE.findall(readme_text):
        if not (root / target / "SKILL.md").is_file():
            errors.append(f"README.md: dead skill link [{label}](./{target})")

    for d in skill_dirs:
        skill_md = d / "SKILL.md"
        text = skill_md.read_text(encoding="utf-8")
        fm = parse_frontmatter(text)
        if fm is None:
            errors.append(f"{d.name}/SKILL.md: missing or unclosed YAML frontmatter")
            continue

        name = fm.get("name", "")
        if name != d.name:
            errors.append(f"{d.name}/SKILL.md: frontmatter name {name!r} != directory {d.name!r}")

        desc = fm.get("description", "")
        if not desc:
            errors.append(f"{d.name}/SKILL.md: missing description")
        elif len(desc) > 1024:
            errors.append(f"{d.name}/SKILL.md: description exceeds 1024 chars ({len(desc)})")

        if (d / "AGENTS.md").exists():
            errors.append(
                f"{d.name}/AGENTS.md: redundant nested AGENTS.md inside skill dir "
                "(keep guidance in SKILL.md or references/)"
            )

        disable_implicit = fm.get("disable-model-invocation", "").lower() == "true"
        openai_yaml = d / "agents" / "openai.yaml"
        openai_text = openai_yaml.read_text(encoding="utf-8") if openai_yaml.is_file() else ""

        if disable_implicit and not re.search(r"^\s*allow_implicit_invocation:\s*false\b", openai_text, re.M):
            warnings.append(
                f"{d.name}: disable-model-invocation: true without agents/openai.yaml "
                "policy.allow_implicit_invocation: false"
            )

        if openai_text:
            sd_m = re.search(r'^\s*short_description:\s*"?(.*?)"?\s*$', openai_text, re.M)
            if sd_m:
                sd_len = len(sd_m.group(1))
                if not (25 <= sd_len <= 64):
                    warnings.append(
                        f"{d.name}/agents/openai.yaml: short_description length {sd_len} outside 25-64"
                    )

        if readme_text and f"[{d.name}](./{d.name})" not in readme_text and f"`/{d.name}" not in readme_text:
            warnings.append(f"{d.name}: not indexed in README.md")

    if not skill_names:
        errors.append("no */SKILL.md directories found")

    return errors, warnings


def main() -> int:
    parser = argparse.ArgumentParser(description="Lint myskills repository conventions.")
    parser.add_argument("--root", default=".", help="Repository root directory (default: .)")
    parser.add_argument("--strict", action="store_true", help="Treat warnings as errors")
    args = parser.parse_args()

    root = Path(args.root).resolve()
    if not root.is_dir():
        print(f"error: not a directory: {root}", file=sys.stderr)
        return 2

    errors, warnings = lint_repo(root)
    for err in errors:
        print(f"ERROR: {err}")
    for warn in warnings:
        print(f"WARN:  {warn}")

    print(f"\nSummary: {len(errors)} error(s), {len(warnings)} warning(s)")
    if errors or (args.strict and warnings):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
