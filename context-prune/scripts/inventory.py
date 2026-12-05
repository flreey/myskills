#!/usr/bin/env python3
"""Read-only inventory of candidate unstructured agent-facing text and markdown docs in a repo."""

from __future__ import annotations

import argparse
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

ROOT_INSTRUCTION_NAMES = {
    "AGENTS.md",
    "CLAUDE.md",
    "GEMINI.md",
    "CODEX.md",
    ".cursorrules",
    ".windsurfrules",
    ".clinerules",
}
ROOT_INSTRUCTION_PATHS = {
    ".github/copilot-instructions.md",
}
NESTED_INSTRUCTION_NAMES = {"AGENTS.md", "CLAUDE.md", "GEMINI.md", "CODEX.md"}
RULE_PREFIXES = (
    ".cursor/rules/",
    ".github/instructions/",
    ".claude/rules/",
    ".codex/rules/",
    ".gemini/rules/",
)
SKILL_PREFIXES = (
    ".claude/skills/",
    ".codex/skills/",
    ".agents/skills/",
    ".gemini/skills/",
    "skills/",
)
DOC_EXTENSIONS = {".md", ".mdx", ".mdc"}
RULE_TEXT_EXTENSIONS = {".md", ".mdx", ".mdc", ".txt", ".rules"}
SKIP_DIRS = {
    ".git",
    "node_modules",
    "dist",
    "build",
    ".next",
    ".nuxt",
    ".output",
    ".venv",
    "venv",
    "target",
    "vendor",
    "__pycache__",
    ".t3",
    ".serena",
}


class InventoryError(RuntimeError):
    """Raised on invalid --root or fatal git invocation failure."""


def safe_text(value: str) -> tuple[str, str | None]:
    """Return valid UTF-8 display text and optional raw hex if non-UTF-8 bytes were present."""
    raw = os.fsencode(value)
    try:
        return raw.decode("utf-8"), None
    except UnicodeDecodeError:
        pass
    out: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        try:
            ch = raw[i : i + 4].decode("utf-8")
            out.append(ch)
            i += len(ch.encode("utf-8"))
        except UnicodeDecodeError as exc:
            if exc.start > 0:
                out.append(raw[i : i + exc.start].decode("utf-8"))
                i += exc.start
            else:
                out.append(f"\\x{raw[i]:02x}")
                i += 1
    return "".join(out), raw.hex()


def escape_md_cell(value: str) -> str:
    cleaned, _ = safe_text(value)
    out: list[str] = []
    for ch in cleaned:
        code = ord(ch)
        if ch == "|":
            out.append("\\|")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif code < 32 or code == 127:
            out.append(f"\\x{code:02x}")
        else:
            out.append(ch)
    return "".join(out)


def md_code(value: str) -> str:
    escaped = escape_md_cell(value)
    ticks = "`"
    while ticks in escaped:
        ticks += "`"
    pad = " " if escaped.startswith("`") or escaped.endswith("`") else ""
    return f"{ticks}{pad}{escaped}{pad}{ticks}"


def run_git_readonly(root: Path, git_args: list[str]) -> subprocess.CompletedProcess[bytes]:
    env = os.environ.copy()
    env["GIT_OPTIONAL_LOCKS"] = "0"
    cmd = [
        "git",
        "-C",
        str(root),
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.untrackedCache=false",
        *git_args,
    ]
    return subprocess.run(cmd, env=env, capture_output=True)


def list_repo_entries(root: Path) -> tuple[list[Path], list[Path], list[dict], bool]:
    """Return (candidate_paths, dir_symlinks, enum_errors, used_git)."""
    enum_errors: list[dict] = []
    dir_symlinks: list[Path] = []

    try:
        inside = run_git_readonly(root, ["rev-parse", "--is-inside-work-tree"])
    except FileNotFoundError:
        inside = None

    if inside is not None:
        if inside.returncode == 0 and inside.stdout == b"true\n":
            prefix_proc = run_git_readonly(root, ["rev-parse", "--show-prefix"])
            if prefix_proc.returncode != 0:
                err_txt, _ = safe_text(os.fsdecode(prefix_proc.stderr).strip())
                raise InventoryError(f"git rev-parse --show-prefix failed: {err_txt}")
            prefix = prefix_proc.stdout[:-1] if prefix_proc.stdout.endswith(b"\n") else prefix_proc.stdout
            if prefix:
                top_proc = run_git_readonly(root, ["rev-parse", "--show-toplevel"])
                top_raw = top_proc.stdout[:-1] if top_proc.stdout.endswith(b"\n") else top_proc.stdout
                top_disp, _ = safe_text(os.fsdecode(top_raw))
                raise InventoryError(
                    f"--root must point to the git repository root, not a subdirectory (repo root: {top_disp})"
                )

            ls_proc = run_git_readonly(
                root,
                ["ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            )
            if ls_proc.returncode != 0:
                err_txt, _ = safe_text(os.fsdecode(ls_proc.stderr).strip())
                raise InventoryError(f"git ls-files failed: {err_txt}")

            unique_raw = list(dict.fromkeys(item for item in ls_proc.stdout.split(b"\0") if item))
            entries = [root / os.fsdecode(item) for item in unique_raw]
            return entries, dir_symlinks, enum_errors, True

        stderr_lower = inside.stderr.decode("utf-8", errors="replace").lower()
        if "not a git repository" not in stderr_lower and inside.stdout != b"false\n":
            err_txt, _ = safe_text(os.fsdecode(inside.stderr).strip())
            raise InventoryError(f"git rev-parse failed: {err_txt or f'exit {inside.returncode}'}")

    def on_walk_error(exc: OSError) -> None:
        raw_p = getattr(exc, "filename", None) or str(root)
        try:
            rel_s = Path(raw_p).relative_to(root).as_posix()
        except ValueError:
            rel_s = str(raw_p)
        disp, raw_hex = safe_text(rel_s)
        rec = {"path": disp, "error": f"{type(exc).__name__}: {exc}"}
        if raw_hex is not None:
            rec["path_raw_hex"] = raw_hex
        enum_errors.append(rec)

    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=on_walk_error):
        kept_dirs: list[str] = []
        for d in dirnames:
            if d in SKIP_DIRS:
                continue
            dp = Path(dirpath) / d
            try:
                st = os.lstat(dp)
            except OSError as exc:
                on_walk_error(exc)
                continue
            if stat.S_ISLNK(st.st_mode):
                dir_symlinks.append(dp)
            else:
                kept_dirs.append(d)
        dirnames[:] = kept_dirs
        for fn in filenames:
            found.append(Path(dirpath) / fn)
    return found, dir_symlinks, enum_errors, False


def find_skill_dirs(rel_paths: list[str]) -> tuple[set[str], bool]:
    skill_dirs: set[str] = set()
    root_is_skill = False
    for rel in rel_paths:
        if rel == "SKILL.md":
            root_is_skill = True
        elif rel.endswith("/SKILL.md"):
            skill_dirs.add(rel.rsplit("/", 1)[0] + "/")
    return skill_dirs, root_is_skill


def classify(rel: str, skill_dirs: set[str], root_is_skill: bool) -> tuple[str, str] | None:
    parts = rel.split("/")
    name = parts[-1]
    ext = Path(name).suffix.lower()

    if (len(parts) == 1 and name in ROOT_INSTRUCTION_NAMES) or rel in ROOT_INSTRUCTION_PATHS:
        return ("root-instruction", "always")
    if len(parts) > 1 and name in NESTED_INSTRUCTION_NAMES:
        return ("nested-instruction", "conditional")
    if any(rel.startswith(p) for p in RULE_PREFIXES):
        return ("rule", "conditional") if ext in RULE_TEXT_EXTENSIONS else None
    if name == "SKILL.md" or any(rel.startswith(p) for p in SKILL_PREFIXES):
        return ("skill", "on-demand") if (ext in DOC_EXTENSIONS or name == "SKILL.md") else None
    if root_is_skill and rel.startswith("references/") and ext in DOC_EXTENSIONS:
        return ("skill", "on-demand")
    if any(rel.startswith(sd) for sd in skill_dirs) and ext in DOC_EXTENSIONS:
        return ("skill", "on-demand")
    if ext in DOC_EXTENSIONS:
        return ("doc", "manual-doc")
    return None


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    ascii_chars = sum(1 for ch in text if ord(ch) < 128)
    non_ascii = len(text) - ascii_chars
    return max(1, round(ascii_chars / 4.0 + non_ascii / 1.5))


def inspect_symlink_target(link_path: Path, root_resolved: Path) -> tuple[str, str]:
    target_disp, _ = safe_text(os.readlink(link_path))
    if not link_path.exists():
        return ("broken", target_disp)
    resolved = link_path.resolve(strict=True)
    try:
        resolved.relative_to(root_resolved)
    except ValueError:
        return ("external", target_disp)
    if resolved.is_file():
        return ("internal", target_disp)
    return ("internal-nonfile", target_disp)


def check_symlink_in_chain(rel: str, root: Path, root_resolved: Path) -> tuple[str, str] | None:
    """Inspect every path component under root; return (status, target) if any component is a symlink."""
    parts = rel.split("/")
    cur = root
    for idx, part in enumerate(parts):
        cur = cur / part
        st = os.lstat(cur)
        if stat.S_ISLNK(st.st_mode):
            status, target = inspect_symlink_target(cur, root_resolved)
            if idx < len(parts) - 1:
                anc_disp, _ = safe_text("/".join(parts[: idx + 1]))
                return (f"via-symlink-dir({status})", f"{anc_disp} -> {target}")
            return (status, target)
    return None


def build_inventory(root: Path, agent_only: bool = False) -> dict:
    root_resolved = root.resolve()
    paths, dir_symlinks, errors, used_git = list_repo_entries(root)

    rel_items = sorted(
        ((p.relative_to(root).as_posix(), p) for p in paths),
        key=lambda item: safe_text(item[0])[0],
    )
    skill_dirs, root_is_skill = find_skill_dirs([rel for rel, _ in rel_items])

    entries: list[dict] = []
    symlinks: list[dict] = []
    skipped_binary: list[dict] = []

    for dp in sorted(dir_symlinks, key=lambda p: safe_text(p.relative_to(root).as_posix())[0]):
        rel_d = dp.relative_to(root).as_posix()
        rel_disp, raw_hex = safe_text(rel_d)
        try:
            status, target_disp = inspect_symlink_target(dp, root_resolved)
            rec = {
                "path": rel_disp,
                "category": "symlink-dir",
                "auto_load": "unwalked",
                "status": status,
                "target": target_disp,
            }
            if raw_hex is not None:
                rec["path_raw_hex"] = raw_hex
            symlinks.append(rec)
        except OSError as exc:
            rec = {"path": rel_disp, "error": f"{type(exc).__name__}: {exc}"}
            if raw_hex is not None:
                rec["path_raw_hex"] = raw_hex
            errors.append(rec)

    for rel, path in rel_items:
        result = classify(rel, skill_dirs, root_is_skill)
        if result is None:
            continue
        category, auto_load = result
        if agent_only and category == "doc":
            continue

        rel_disp, raw_hex = safe_text(rel)
        try:
            sym_info = check_symlink_in_chain(rel, root, root_resolved)
        except OSError as exc:
            rec = {"path": rel_disp, "error": f"{type(exc).__name__}: {exc}"}
            if raw_hex is not None:
                rec["path_raw_hex"] = raw_hex
            errors.append(rec)
            continue

        if sym_info is not None:
            status, target_disp = sym_info
            rec = {
                "path": rel_disp,
                "category": category,
                "auto_load": auto_load,
                "status": status,
                "target": target_disp,
            }
            if raw_hex is not None:
                rec["path_raw_hex"] = raw_hex
            symlinks.append(rec)
            continue

        try:
            st = os.lstat(path)
            if not stat.S_ISREG(st.st_mode):
                continue
            raw = path.read_bytes()
        except OSError as exc:
            rec = {"path": rel_disp, "error": f"{type(exc).__name__}: {exc}"}
            if raw_hex is not None:
                rec["path_raw_hex"] = raw_hex
            errors.append(rec)
            continue

        if b"\x00" in raw[:8192]:
            rec = {"path": rel_disp, "category": category, "bytes": len(raw), "reason": "binary-nul-byte"}
            if raw_hex is not None:
                rec["path_raw_hex"] = raw_hex
            skipped_binary.append(rec)
            continue

        text = raw.decode("utf-8", errors="replace")
        rec = {
            "path": rel_disp,
            "category": category,
            "auto_load": auto_load,
            "bytes": len(raw),
            "lines": text.count("\n") + (1 if text and not text.endswith("\n") else 0),
            "est_tokens": estimate_tokens(text),
        }
        if raw_hex is not None:
            rec["path_raw_hex"] = raw_hex
        entries.append(rec)

    entries.sort(key=lambda e: (-e["bytes"], e["path"]))

    by_category: dict[str, dict[str, int]] = {}
    candidate_autoload_bytes = 0
    total_bytes = 0
    total_tokens = 0
    for e in entries:
        total_bytes += e["bytes"]
        total_tokens += e["est_tokens"]
        if e["auto_load"] in ("always", "conditional"):
            candidate_autoload_bytes += e["bytes"]
        bucket = by_category.setdefault(e["category"], {"files": 0, "bytes": 0, "est_tokens": 0})
        bucket["files"] += 1
        bucket["bytes"] += e["bytes"]
        bucket["est_tokens"] += e["est_tokens"]

    root_disp, root_hex = safe_text(str(root_resolved))
    out = {
        "root": root_disp,
        "enumeration": "git-ls-files (gitignored untracked files excluded)" if used_git else "fs-walk",
        "incomplete": bool(errors),
        "total_files": len(entries),
        "total_bytes": total_bytes,
        "total_est_tokens": total_tokens,
        "candidate_autoload_bytes": candidate_autoload_bytes,
        "by_category": by_category,
        "files": entries,
        "symlinks": symlinks,
        "skipped_binary": skipped_binary,
        "errors": errors,
    }
    if root_hex is not None:
        out["root_raw_hex"] = root_hex
    return out


def render_markdown(data: dict, top: int | None) -> str:
    lines = [
        f"Root: {md_code(data['root'])} | Enumeration: `{data['enumeration']}`",
        (
            f"Total: **{data['total_files']} regular text files**, **{data['total_bytes']:,} bytes** "
            f"(~{data['total_est_tokens']:,} tokens) | "
            f"Path-based candidate auto-load (`always`+`conditional`): **{data['candidate_autoload_bytes']:,} bytes** "
            f"(verify actual host injection separately)"
        ),
    ]
    if data["incomplete"]:
        lines.append(
            f"**WARNING: INCOMPLETE REPORT** — {len(data['errors'])} path(s) failed; "
            f"do not use as an exact pruning baseline."
        )

    lines.extend(["", "| Category | Files | Bytes | Est. Tokens |", "| --- | ---: | ---: | ---: |"])
    for cat in ("root-instruction", "nested-instruction", "rule", "skill", "doc"):
        if cat in data["by_category"]:
            b = data["by_category"][cat]
            lines.append(f"| {cat} | {b['files']} | {b['bytes']:,} | {b['est_tokens']:,} |")

    shown = data["files"][:top] if top else data["files"]
    lines.extend(
        [
            "",
            "| File | Category | Candidate Load | Bytes | Lines | Est. Tokens |",
            "| --- | --- | --- | ---: | ---: | ---: |",
        ]
    )
    for e in shown:
        lines.append(
            f"| {md_code(e['path'])} | {e['category']} | {e['auto_load']} | "
            f"{e['bytes']:,} | {e['lines']} | {e['est_tokens']:,} |"
        )
    if top and len(data["files"]) > top:
        lines.append(f"\n... ({len(data['files']) - top} more files omitted; pass `--top 0` to list all)")

    if data["symlinks"]:
        lines.extend(
            [
                "",
                "### Symlinks & Blocked Symlink Chains (not counted in byte totals)",
                "",
                "| Path | Category | Candidate Load | Status | Target |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for s in data["symlinks"]:
            lines.append(
                f"| {md_code(s['path'])} | {s['category']} | {s['auto_load']} | "
                f"{md_code(s['status'])} | {md_code(s['target'])} |"
            )

    if data["skipped_binary"]:
        lines.extend(
            [
                "",
                "### Skipped Binary Files (not counted in byte totals)",
                "",
                "| Path | Category | Bytes | Reason |",
                "| --- | --- | ---: | --- |",
            ]
        )
        for sb in data["skipped_binary"]:
            lines.append(f"| {md_code(sb['path'])} | {sb['category']} | {sb['bytes']:,} | `{sb['reason']}` |")

    if data["errors"]:
        lines.extend(
            [
                "",
                "### Unreadable Paths",
                "",
                "| Path | Error |",
                "| --- | --- |",
            ]
        )
        for err in data["errors"]:
            lines.append(f"| {md_code(err['path'])} | {md_code(err['error'])} |")

    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Inventory path-based candidate agent-facing prose and markdown docs in a repository."
    )
    parser.add_argument("--root", default=".", help="Repository root directory (default: current directory)")
    parser.add_argument("--agent-only", action="store_true", help="Exclude general markdown docs outside agent/skill paths")
    parser.add_argument("--json", action="store_true", help="Output structured JSON")
    parser.add_argument("--top", type=int, default=50, help="Max rows in markdown output (0 for all, default: 50)")
    args = parser.parse_args()

    root = Path(args.root)
    if not root.is_dir():
        disp, _ = safe_text(str(root))
        print(f"error: not a directory: {disp}", file=sys.stderr)
        return 2

    try:
        data = build_inventory(root, agent_only=args.agent_only)
    except InventoryError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        print(render_markdown(data, None if args.top <= 0 else args.top))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
