"""
Purpose: Plain data types shared by every language extractor (symbols, edges, parsed files).
Role: schema
Patterns: none
Tests: tests/test_toolkit.py, tests/test_languages.py
Invariants: Pure data; no parsing or I/O.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from tree_sitter import Node


@dataclass
class ExtractedSymbol:
    name: str
    qualified_name: str
    kind: str  # class | function | method | procedure | interface | struct | table | ...
    start_line: int
    end_line: int
    signature: str
    docstring: str = ""
    top_level: bool = True  # False for closures/members and defs inside `if __name__ == "__main__"`


@dataclass
class ExtractedEdge:
    source_symbol: str
    target: str
    edge_type: str  # imports | calls | uses_table
    line_number: int


@dataclass
class ParsedFile:
    language: str
    line_count: int
    symbols: list[ExtractedSymbol] = field(default_factory=list)
    edges: list[ExtractedEdge] = field(default_factory=list)
    import_modules: list[str] = field(default_factory=list)  # module/file specs, in source order
    has_errors: bool = False  # Tree-sitter reported syntax errors (results may be partial)
    dynamic_calls: int = 0  # calls whose target is computed at runtime (e.g. ABL RUN VALUE(...))
    note: str = ""


def node_text(node: Node, src_bytes: bytes) -> str:
    return src_bytes[node.start_byte : node.end_byte].decode("utf-8", errors="ignore")


def first_line_signature(node: Node, src_bytes: bytes, stop: str = "{") -> str:
    """Collapse a definition's first line (cut at `stop`) into a one-line signature."""
    first = node_text(node, src_bytes).split("\n", 1)[0]
    if stop and stop in first:
        first = first.split(stop, 1)[0]
    return " ".join(first.split())[:240]
