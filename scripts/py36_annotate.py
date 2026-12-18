#!/usr/bin/env python3
"""One-shot helper: rewrite src/tests annotations for Python 3.6.8.

Not shipped in the offline package. Safe to re-run; skips _vendor.
"""

from __future__ import print_function

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TARGETS = [ROOT / "src" / "oar", ROOT / "tests", ROOT / "packaging"]

SKIP_PARTS = {"_vendor"}

TYPE_MAP = {
    "list": "List",
    "dict": "Dict",
    "tuple": "Tuple",
    "set": "Set",
    "frozenset": "FrozenSet",
    "type": "Type",
}


def split_top_level(expr):
    parts = []
    buf = []
    depth = 0
    for ch in expr:
        if ch in "[(":
            depth += 1
            buf.append(ch)
        elif ch in "])":
            depth -= 1
            buf.append(ch)
        elif ch == "|" and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    parts.append("".join(buf).strip())
    return parts


def rewrite_expr(expr):
    expr = expr.strip()
    if not expr:
        return expr
    # Unions first (top-level |).
    if "|" in expr:
        parts = split_top_level(expr)
        if len(parts) > 1:
            rewritten = [rewrite_expr(p) for p in parts]
            if "None" in rewritten:
                others = [p for p in rewritten if p != "None"]
                if len(others) == 1:
                    return "Optional[{0}]".format(others[0])
                return "Optional[Union[{0}]]".format(", ".join(others))
            return "Union[{0}]".format(", ".join(rewritten))
    # Builtin generics: list[...], dict[...], ...
    m = re.match(r"^(list|dict|tuple|set|frozenset|type)\[(.*)\]$", expr, re.S)
    if m:
        name = TYPE_MAP[m.group(1)]
        inner = m.group(2)
        args = []
        buf = []
        depth = 0
        for ch in inner:
            if ch in "[(":
                depth += 1
                buf.append(ch)
            elif ch in "])":
                depth -= 1
                buf.append(ch)
            elif ch == "," and depth == 0:
                args.append("".join(buf).strip())
                buf = []
            else:
                buf.append(ch)
        args.append("".join(buf).strip())
        return "{0}[{1}]".format(
            name, ", ".join(rewrite_expr(a) for a in args if a != "")
        )
    return expr

def collect_typing_names(text):
    names = set()
    for name in TYPE_MAP.values():
        if re.search(r"\b{0}\b".format(name), text):
            names.add(name)
    for name in ("Optional", "Union", "Any", "Mapping", "MutableMapping",
                 "Sequence", "Callable", "Tuple", "List", "Dict", "Set",
                 "FrozenSet", "Type", "Iterable", "Iterator", "Generator"):
        if re.search(r"\b{0}\b".format(name), text):
            names.add(name)
    return names


def ensure_typing_import(text, names):
    if not names:
        return text
    # Remove collections.abc imports of typing names (3.9+ style)
    text = re.sub(
        r"^from collections\.abc import \([^\)]*\)\n",
        "",
        text,
        flags=re.M | re.S,
    )
    text = re.sub(
        r"^from collections\.abc import .+\n",
        "",
        text,
        flags=re.M,
    )
    existing = set()
    m = re.search(r"^from typing import (.+)$", text, re.M)
    if m:
        existing = {p.strip() for p in m.group(1).split(",")}
        names = existing | names
        # Prefer Mapping/Sequence/Callable from typing on 3.6
        line = "from typing import {0}\n".format(
            ", ".join(sorted(names, key=lambda n: (n.lower(), n)))
        )
        text = re.sub(r"^from typing import .+$", line.rstrip(), text, count=1, flags=re.M)
        return text
    # Insert after module docstring / future / comments
    lines = text.splitlines(True)
    insert_at = 0
    if lines and (lines[0].startswith('"""') or lines[0].startswith("'''")):
        quote = lines[0][:3]
        if lines[0].count(quote) >= 2 and len(lines[0].strip()) > 3:
            insert_at = 1
        else:
            insert_at = 1
            while insert_at < len(lines) and quote not in lines[insert_at]:
                insert_at += 1
            insert_at += 1
    while insert_at < len(lines) and (
        lines[insert_at].startswith("from __future__")
        or lines[insert_at].startswith("#")
        or lines[insert_at].strip() == ""
    ):
        insert_at += 1
    line = "from typing import {0}\n".format(
        ", ".join(sorted(names, key=lambda n: (n.lower(), n)))
    )
    lines.insert(insert_at, line)
    if insert_at + 1 < len(lines) and lines[insert_at + 1].strip():
        lines.insert(insert_at + 1, "\n")
    return "".join(lines)


def rewrite_file(path):
    text = path.read_text(encoding="utf-8")
    original = text
    # Drop postponed-evaluation future (3.7+).
    text = re.sub(r"^from __future__ import annotations\n", "", text, flags=re.M)

    # dataclasses -> oar.compat (keep vendor path files alone)
    if "oar/_vendor" not in str(path).replace("\\", "/"):
        text = re.sub(
            r"^from dataclasses import (.+)$",
            r"from oar.compat import \1",
            text,
            flags=re.M,
        )
        text = re.sub(
            r"^from typing import ([^\n]*Protocol[^\n]*)$",
            lambda m: "from oar.compat import Protocol\nfrom typing import "
            + ", ".join(p.strip() for p in m.group(1).split(",") if p.strip() != "Protocol"),
            text,
            flags=re.M,
        )
        # Protocol-only import
        text = re.sub(
            r"^from typing import Protocol\n",
            "from oar.compat import Protocol\n",
            text,
            flags=re.M,
        )

    # Rewrite annotations in function/variable contexts: naive but effective.
    # Match `: <type>` and `-> <type>` outside strings approximately.
    def repl_ann(match):
        prefix, expr, suffix = match.group(1), match.group(2), match.group(3)
        return prefix + rewrite_expr(expr) + suffix

    # Careful patterns for common annotation sites
    text = re.sub(
        r"(:\s*)([A-Za-z0-9_\[\],\s\|\.]+)(\s*[=,\)])",
        lambda m: m.group(1) + rewrite_expr(m.group(2).strip()) + m.group(3)
        if ("|" in m.group(2) or re.search(r"\b(list|dict|tuple|set|frozenset|type)\[", m.group(2)))
        else m.group(0),
        text,
    )
    text = re.sub(
        r"(->\s*)([A-Za-z0-9_\[\],\s\|\.]+)(\s*:)",
        lambda m: m.group(1) + rewrite_expr(m.group(2).strip()) + m.group(3)
        if ("|" in m.group(2) or re.search(r"\b(list|dict|tuple|set|frozenset|type)\[", m.group(2)))
        else m.group(0),
        text,
    )
    # Alias assignments: Foo = Bar | None / list[...]
    text = re.sub(
        r"^([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([A-Za-z0-9_\[\],\s\|\.]+)$",
        lambda m: (
            m.group(1)
            + " = "
            + rewrite_expr(m.group(2).strip())
            if ("|" in m.group(2) or re.search(r"\b(list|dict|tuple|set|frozenset|type)\[", m.group(2)))
            else m.group(0)
        ),
        text,
        flags=re.M,
    )
    # subprocess capture_output / text=
    text = text.replace("capture_output=True", "stdout=subprocess.PIPE, stderr=subprocess.PIPE")
    text = re.sub(r",\s*text=True", ", universal_newlines=True", text)
    text = re.sub(r"text=True,\s*", "universal_newlines=True, ", text)

    names = collect_typing_names(text)
    # Always pull Optional/Union/List etc. if rewrite introduced them
    for token in ("Optional[", "Union[", "List[", "Dict[", "Tuple[", "Set[", "FrozenSet[", "Type["):
        if token in text:
            names.add(token[:-1])
    text = ensure_typing_import(text, names)

    # Clean empty "from typing import" leftovers from Protocol strip
    text = re.sub(r"^from typing import\s*\n", "", text, flags=re.M)

    if text != original:
        path.write_text(text, encoding="utf-8")
        return True
    return False


def main():
    changed = 0
    for base in TARGETS:
        if not base.exists():
            continue
        for path in sorted(base.rglob("*.py")):
            if any(part in SKIP_PARTS for part in path.parts):
                continue
            if path.name in ("compat.py", "http.py", "py36_annotate.py"):
                continue
            if rewrite_file(path):
                print("updated", path.relative_to(ROOT))
                changed += 1
    print("changed", changed, "files")
    return 0


if __name__ == "__main__":
    sys.exit(main())
