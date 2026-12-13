"""
Purpose: OpenEdge ABL extraction rules (procedures, classes, RUN, includes, table usage) and a .df schema parser.
Role: util
Patterns: none
Tests: tests/test_languages.py
Invariants: Static only (no compiler/XREF): RUN VALUE(...) and non-literal DYNAMIC-FUNCTION are counted, not guessed.
"""

from __future__ import annotations

import re
from pathlib import Path

from tree_sitter import Node

from .lang_generic import DefRule, LangSpec, field_targets, field_text, words
from .parse_model import ExtractedSymbol, ParsedFile, node_text

PROGRAM_SUFFIXES = (".p", ".w")
DYNAMIC_FUNCTION_RE = re.compile(r"^\s*DYNAMIC-FUNCTION\s*\(\s*['\"]([\w-]+)['\"]", re.IGNORECASE)

# Built-in ABL functions that would otherwise show up as unresolved calls
ABL_BUILTINS = words(
    """
    ABSOLUTE ADD-INTERVAL ASC AVAILABLE AVAIL CAN-DO CAN-FIND CAN-QUERY CAN-SET CAPS CHR
    CODEPAGE-CONVERT COMPARE CONNECTED COUNT-OF CURRENT-CHANGED CURRENT-VALUE DATE DATE-TIME
    DATETIME DATETIME-TZ DAY DECIMAL DYNAMIC-CAST ENCODE ENTRY ETIME EXP EXTENT FILL FIRST
    FIRST-OF FRAME-VALUE GET-BITS GET-BYTE GET-CLASS GET-SIZE GUID HANDLE HEX-ENCODE INDEX INPUT
    INT64 INTEGER INTERVAL IS-LEAD-BYTE ISO-DATE KEYWORD LAST LAST-OF LC LEFT-TRIM LENGTH LOCKED
    LOG LOGICAL LOOKUP LOWER MAXIMUM MD5-DIGEST MEMBER MINIMUM MONTH MTIME NEW NOW NUM-ENTRIES
    OPSYS PROGRAM-NAME PROPATH QUERY-OFF-END RANDOM RECID R-INDEX REPLACE RETRY RETURN-VALUE
    RIGHT-TRIM ROUND ROWID SEARCH SET-SIZE SHA1-DIGEST SQRT STRING SUBSTITUTE SUBSTRING TIME
    TIMEZONE TODAY TO-ROWID TRANSACTION TRIM TRUNCATE TYPE-OF UPPER USERID VALID-EVENT
    VALID-HANDLE VALID-OBJECT WEEKDAY YEAR
    """
)


def _last_segment(text: str | None) -> str | None:
    if not text:
        return None
    return text.strip().rsplit(".", 1)[-1] or None


def _class_name(node: Node, src: bytes) -> str | None:
    return _last_segment(field_text("name")(node, src))  # type: ignore[arg-type]


def _run_targets(node: Node, src: bytes) -> list[str]:
    proc = node.child_by_field_name("procedure")
    if proc is None or proc.type == "value_expression":
        return []
    return [node_text(proc, src).strip().strip("'\"")]


def _run_imports(node: Node, src: bytes) -> list[str]:
    """`RUN lib/pricing.p` depends on that program file (internal `RUN calcTotal` does not)."""
    proc = node.child_by_field_name("procedure")
    if proc is None or proc.type == "value_expression":
        return []
    target = node_text(proc, src).strip().strip("'\"")
    return [target] if target.lower().endswith(PROGRAM_SUFFIXES) or "/" in target else []


def _function_call_targets(node: Node, src: bytes) -> list[str]:
    fn = node.child_by_field_name("function")
    if fn is None:
        return []
    if fn.type == "object_access":
        left = fn.child_by_field_name("left")
        right = fn.child_by_field_name("right")
        if left is None or right is None:
            return []
        return [f"{node_text(left, src)}.{node_text(right, src)}"]
    name = node_text(fn, src).strip()
    if name.upper() == "DYNAMIC-FUNCTION":
        m = DYNAMIC_FUNCTION_RE.match(node_text(node, src))
        return [m.group(1)] if m else []
    return [name]


def _new_targets(node: Node, src: bytes) -> list[str]:
    t = node.child_by_field_name("type")
    return [node_text(t, src).strip()] if t is not None else []


def _is_dynamic(node: Node, src: bytes) -> bool:
    if node.type == "run_statement":
        proc = node.child_by_field_name("procedure")
        return proc is not None and proc.type == "value_expression"
    if node.type == "function_call":
        fn = node.child_by_field_name("function")
        return (
            fn is not None
            and node_text(fn, src).strip().upper() == "DYNAMIC-FUNCTION"
            and DYNAMIC_FUNCTION_RE.match(node_text(node, src)) is None
        )
    return False


def _using_targets(node: Node, src: bytes) -> list[str]:
    text = " ".join(node_text(node, src).split())
    text = re.sub(r"^USING\s+", "", text, flags=re.IGNORECASE).rstrip(".")
    text = re.split(r"\s+FROM\s+", text, flags=re.IGNORECASE)[0]
    return [text.removesuffix(".*")] if text else []


def _record_phrase_tables(node: Node, src: bytes) -> list[str]:
    out = []
    for name in ("record", "of"):
        child = node.child_by_field_name(name)
        if child is not None:
            out.append(node_text(child, src).strip())
    return out


ABL = LangSpec(
    defs={
        "procedure_definition": DefRule(field_text("name"), kind="procedure", signature_stop=":"),
        "function_definition": DefRule(field_text("name"), kind="function", signature_stop=":"),
        "class_definition": DefRule(_class_name, kind="class", container=True, signature_stop=":"),
        "interface_definition": DefRule(_class_name, kind="interface", container=True, signature_stop=":"),
        "method_definition": DefRule(field_text("name"), kind="method", signature_stop=":"),
        "constructor_definition": DefRule(field_text("name"), kind="constructor", signature_stop=":"),
        "destructor_definition": DefRule(field_text("name"), kind="destructor", signature_stop=":"),
        "temp_table_definition": DefRule(field_text("name"), kind="table", owns_calls=False, signature_stop=""),
    },
    calls={
        "run_statement": _run_targets,
        "function_call": _function_call_targets,
        "new_expression": _new_targets,
    },
    imports={
        "include_file_reference": field_targets("file"),
        "using_statement": _using_targets,
        "run_statement": _run_imports,
    },
    tables={
        "find_statement": field_targets("table"),
        "can_find_expression": field_targets("table"),
        "buffer_definition": field_targets("table"),
        "create_statement": field_targets("table"),
        "delete_statement": field_targets("record"),
        "record_phrase": _record_phrase_tables,
    },
    dynamic=_is_dynamic,
    noise_calls=ABL_BUILTINS,
    case_insensitive_noise=True,
)


def add_program_symbol(parsed: ParsedFile, rel_path: Path) -> None:
    """External procedures (.p/.w) are themselves RUN targets: index the file as a `program` symbol."""
    if rel_path.suffix.lower() not in PROGRAM_SUFFIXES:
        return
    parsed.symbols.insert(
        0,
        ExtractedSymbol(
            name=rel_path.name,
            qualified_name=rel_path.as_posix(),
            kind="program",
            start_line=1,
            end_line=max(1, parsed.line_count),
            signature=f"RUN {rel_path.as_posix()}",
            top_level=False,
        ),
    )


# --------------------------------------------------------------------------- .df schema dumps

DF_ADD_RE = re.compile(
    r'^ADD\s+(?P<what>TABLE|FIELD|INDEX|SEQUENCE)\s+"(?P<name>[^"]+)"'
    r'(?:\s+(?:OF|ON)\s+"(?P<table>[^"]+)")?(?:\s+AS\s+(?P<type>\S+))?',
    re.IGNORECASE,
)
DF_DESCRIPTION_RE = re.compile(r'^\s+DESCRIPTION\s+"(?P<text>(?:[^"]|"")*)"', re.IGNORECASE)


def parse_df(source: str) -> ParsedFile:
    """Parse an OpenEdge .df dump into table/field/index/sequence symbols (no grammar needed)."""
    lines = source.splitlines()
    result = ParsedFile(language="df", line_count=len(lines))
    current: ExtractedSymbol | None = None

    def _close(end: int) -> None:
        if current is not None:
            current.end_line = max(current.start_line, end)

    for i, raw in enumerate(lines, start=1):
        m = DF_ADD_RE.match(raw)
        if m:
            _close(i - 1)
            what = m.group("what").upper()
            name, table = m.group("name"), m.group("table")
            if what == "TABLE":
                qname, kind = name, "table"
            elif what == "FIELD":
                qname, kind = f"{table}.{name}", "field"
            elif what == "INDEX":
                qname, kind = f"{table}.{name}#index", "index"
            else:
                qname, kind = name, "sequence"
            current = ExtractedSymbol(
                name=name,
                qualified_name=qname,
                kind=kind,
                start_line=i,
                end_line=i,
                signature=" ".join(raw.split()),
                top_level=kind in {"table", "sequence"},
            )
            result.symbols.append(current)
            continue
        if current is not None:
            d = DF_DESCRIPTION_RE.match(raw)
            if d and not current.docstring:
                current.docstring = d.group("text").replace('""', '"')[:400]
            if raw.strip() and not raw.strip().startswith(".") and raw[:1].isspace():
                current.end_line = i
            elif raw.strip() in {".", "PSC"}:
                _close(current.end_line)
                current = None
    return result
