"""
Purpose: Registry of supported languages: file extensions, Tree-sitter grammars, and comment styles.
Role: util
Patterns: none
Tests: tests/test_languages.py
Invariants: Grammars load lazily; a missing optional grammar degrades that language to "unknown".
"""

from __future__ import annotations

import importlib
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from tree_sitter import Language


@dataclass(frozen=True)
class LanguageInfo:
    """Static facts about one language.

    name: Stable identifier stored in the index (e.g. "abl").
    module / function: Python grammar package and its language() factory ("" = no grammar).
    comment_style: How the module header is written: python | c | hash | html | none.
    case_insensitive: Identifiers compare case-insensitively (ABL, .df).
    header_expected: False for generated/data files that never carry a module header.
    package: pip requirement hint shown when the grammar is missing.
    """

    name: str
    module: str
    function: str = "language"
    comment_style: str = "c"
    case_insensitive: bool = False
    header_expected: bool = True
    package: str = ""


LANGUAGES: dict[str, LanguageInfo] = {
    "python": LanguageInfo("python", "tree_sitter_python", comment_style="python", package="tree-sitter-python"),
    "javascript": LanguageInfo("javascript", "tree_sitter_javascript", package="tree-sitter-javascript"),
    "typescript": LanguageInfo(
        "typescript", "tree_sitter_typescript", "language_typescript", package="tree-sitter-typescript"
    ),
    "tsx": LanguageInfo("tsx", "tree_sitter_typescript", "language_tsx", package="tree-sitter-typescript"),
    "go": LanguageInfo("go", "tree_sitter_go", package="tree-sitter-go"),
    "rust": LanguageInfo("rust", "tree_sitter_rust", package="tree-sitter-rust"),
    "java": LanguageInfo("java", "tree_sitter_java", package="tree-sitter-java"),
    "bash": LanguageInfo("bash", "tree_sitter_bash", comment_style="hash", package="tree-sitter-bash"),
    "html": LanguageInfo("html", "tree_sitter_html", comment_style="html", package="tree-sitter-html"),
    "css": LanguageInfo("css", "tree_sitter_css", package="tree-sitter-css"),
    "abl": LanguageInfo(
        "abl", "tree_sitter_abl", case_insensitive=True, package="tree-sitter-abl (setup.sh installs it)"
    ),
    # OpenEdge .df dumps have a trivial line format; parsed without a grammar (see lang_abl.py)
    "df": LanguageInfo("df", "", comment_style="none", case_insensitive=True, header_expected=False),
}

EXTENSIONS: dict[str, str] = {
    ".py": "python",
    ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript", ".jsx": "javascript",
    ".ts": "typescript", ".mts": "typescript", ".cts": "typescript",
    ".tsx": "tsx",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".sh": "bash", ".bash": "bash",
    ".html": "html", ".htm": "html",
    ".css": "css",
    ".p": "abl", ".w": "abl", ".cls": "abl", ".i": "abl",
    ".df": "df",
}

# Extensions stripped when turning an import/RUN/include path into a dotted module name
MODULE_EXTENSIONS = tuple(sorted(EXTENSIONS, key=len, reverse=True))
CASE_INSENSITIVE = frozenset(name for name, info in LANGUAGES.items() if info.case_insensitive)


def language_for(rel_path: Path | str) -> LanguageInfo | None:
    """Return the LanguageInfo for a file path by extension (case-insensitive), or None."""
    name = EXTENSIONS.get(Path(rel_path).suffix.lower())
    return LANGUAGES.get(name) if name else None


def supported_extensions() -> list[str]:
    return sorted(EXTENSIONS)


@cache
def load_grammar(name: str) -> Language | None:
    """Load (once) the Tree-sitter Language for a registered language; None if not installed."""
    info = LANGUAGES.get(name)
    if info is None or not info.module:
        return None
    try:
        module = importlib.import_module(info.module)
    except ImportError:
        return None
    return Language(getattr(module, info.function)())


def grammar_status() -> dict[str, str]:
    """Map each grammar-backed language to "ok" or an install hint (for index_status)."""
    out: dict[str, str] = {}
    for name, info in LANGUAGES.items():
        if not info.module:
            out[name] = "ok (built-in parser)"
        else:
            out[name] = "ok" if load_grammar(name) is not None else f"missing: pip install {info.package}"
    return out
