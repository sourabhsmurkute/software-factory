"""Grounding for the coding agents, so a smaller model stops guessing APIs:
- related_files(): the local files a task's files import, plus a few neighbours (read-only examples of house style)
- library_exports(): what each imported npm package really exports, read from its installed type definitions."""
import json
import re
from pathlib import Path

import tools

IMPORT_RE = re.compile(r"""(?:from\s+|import\s*\(?\s*|require\s*\(\s*)["']([^"']+)["']""")
EXPORT_RE = re.compile(r"export\s+(?:declare\s+)?(?:default\s+)?(?:abstract\s+)?"
                       r"(?:function\*?|const|let|var|class|enum|type|interface|namespace)\s+(\w+)")
BRACE_RE = re.compile(r"export\s+(?:type\s+)?\{([^}]*)\}(?:\s*from\s*[\"']([^\"']+)[\"'])?")
STAR_RE = re.compile(r"export\s+\*\s+(?:as\s+(\w+)\s+)?from\s*[\"']([^\"']+)[\"']")
CODE_EXT = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")


def _imports(rel: str) -> list[str]:
    return IMPORT_RE.findall(tools.read_file(rel, 200000)) if rel.endswith(CODE_EXT) else []


def _resolve_local(base: str, spec: str) -> str | None:
    target = (tools.ROOT / Path(base).parent / spec).resolve()
    for cand in [target, *(target.with_name(target.name + e) for e in CODE_EXT),
                 *(target / f"index{e}" for e in CODE_EXT)]:
        if cand.is_file() and tools.ROOT in cand.parents:
            return cand.relative_to(tools.ROOT).as_posix()
    return None


def related_files(paths: list[str], limit: int = 6) -> list[str]:
    """Local imports of the given files first, then neighbouring source files in the same folders."""
    out: list[str] = []
    for p in paths:
        for spec in _imports(p):
            if spec.startswith(".") and (r := _resolve_local(p, spec)) and r not in paths and r not in out:
                out.append(r)
    for p in paths:
        folder = tools.ROOT / Path(p).parent
        if folder.is_dir():
            for f in sorted(folder.iterdir()):
                r = f.relative_to(tools.ROOT).as_posix()
                if f.suffix in CODE_EXT and f.is_file() and r not in paths and r not in out and "test" not in r:
                    out.append(r)
    return out[:limit]


def _package_dir(from_file: str, name: str) -> Path | None:
    d = (tools.ROOT / from_file).parent
    while True:
        cand = d / "node_modules" / name
        if (cand / "package.json").exists():
            return cand
        if d == tools.ROOT or tools.ROOT not in d.parents:
            return None
        d = d.parent


def _types_entry(pkg: Path, sub: str) -> Path | None:
    meta = json.loads((pkg / "package.json").read_text(encoding="utf-8", errors="replace"))
    exp = (meta.get("exports") or {}) if isinstance(meta.get("exports"), dict) else {}
    entry = exp.get("./" + sub if sub else ".")
    cands = []
    while isinstance(entry, dict):  # conditional exports: dig for a "types" entry
        cands += [entry[k] for k in ("types", "typings") if isinstance(entry.get(k), str)]
        entry = entry.get("import") or entry.get("default") or entry.get("require")
    if not sub:
        cands += [meta.get("types"), meta.get("typings"), "index.d.ts"]
    cands += [f"{sub}/index.d.ts", f"{sub}.d.ts"] if sub else []
    for c in cands:
        if isinstance(c, str) and (pkg / c).is_file():
            return pkg / c
    return None


def _dts_exports(entry: Path, seen: set, budget: list) -> set[str]:
    if entry in seen or budget[0] <= 0 or not entry.is_file():
        return set()
    seen.add(entry)
    budget[0] -= 1
    text = entry.read_text(encoding="utf-8", errors="replace")
    names = set(EXPORT_RE.findall(text))
    for body, _ in BRACE_RE.findall(text):
        names |= {part.split(" as ")[-1].strip().removeprefix("type ").strip() for part in body.split(",") if part.strip()}
    for alias, spec in STAR_RE.findall(text):
        if alias:
            names.add(alias)
        elif spec.startswith("."):
            base = (entry.parent / spec)
            stem = base.with_suffix("") if base.suffix in (".js", ".cjs", ".mjs") else base
            for cand in (stem.with_name(stem.name + ".d.ts"), stem.with_name(stem.name + ".d.cts"), stem / "index.d.ts"):
                if cand.is_file():
                    names |= _dts_exports(cand, seen, budget)
                    break
    return {n for n in names if n and n.isidentifier() and n != "default"}


def library_exports(paths: list[str], max_names: int = 120) -> str:
    """'package: name, name, ...' for every npm package the given files import (types read from node_modules)."""
    lines, done = [], set()
    for p in paths:
        for spec in _imports(p):
            if spec.startswith((".", "/", "node:")) or spec in done:
                continue
            done.add(spec)
            parts = spec.split("/")
            name, sub = ("/".join(parts[:2]), "/".join(parts[2:])) if spec.startswith("@") else (parts[0], "/".join(parts[1:]))
            pkg = _package_dir(p, name)
            entry = _types_entry(pkg, sub) if pkg else None
            if entry:
                found = _dts_exports(entry, set(), [80])
                names = sorted(n for n in found if n[0].islower()) + sorted(n for n in found if not n[0].islower())
                if names:  # functions/values first: those are what models get wrong
                    more = f" (+{len(names) - max_names} more)" if len(names) > max_names else ""
                    lines.append(f"- `{spec}` exports: {', '.join(names[:max_names])}{more}")
    if not lines:
        return ""
    return ("\n\nLIBRARY EXPORTS (read from the installed packages; use ONLY these names, never invent methods):\n"
            + "\n".join(lines))
