"""
Purpose: Rule-driven Tree-sitter extractor plus rule sets for Go, Rust, Java, Bash, HTML, and CSS.
Role: util
Patterns: none
Tests: tests/test_languages.py
Invariants: Pure parsing; a language is added by declaring a LangSpec, not by writing a new walker.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field

from tree_sitter import Node, Parser

from .parse_model import ExtractedEdge, ExtractedSymbol, ParsedFile, first_line_signature, node_text

NameFn = Callable[[Node, bytes], "str | tuple[str, str] | None"]
TargetsFn = Callable[[Node, bytes], list[str]]


@dataclass(frozen=True)
class DefRule:
    """How one definition node type becomes a symbol.

    name: Returns the symbol name, or (qualifier, name) to override the parent prefix
        (e.g. a Go method's receiver type), or None to skip.
    kind / kind_fn: Static kind, or a function computing it from the node.
    member_kind: Kind used instead when the def sits inside a container (function -> method).
    container: Nested defs are qualified with this symbol's name (classes, impls, traits).
    emit: False for pure containers that are not symbols themselves (Rust `impl`).
    qualify: False to keep names flat even when nested (HTML ids, CSS selectors).
    owns_calls: Calls inside are attributed to this symbol (False: to the enclosing owner).
    unique: Emit at most once per file per qualified name (CSS selectors).
    when: Optional predicate; the node is treated as a definition only if it returns True.
    """

    name: NameFn
    kind: str = "function"
    kind_fn: Callable[[Node, bytes], str] | None = None
    member_kind: str | None = None
    container: bool = False
    emit: bool = True
    qualify: bool = True
    owns_calls: bool = True
    unique: bool = False
    when: Callable[[Node, bytes], bool] | None = None
    signature_stop: str = "{"


@dataclass(frozen=True)
class LangSpec:
    """Declarative description of what to extract from one language's syntax tree."""

    defs: dict[str, DefRule] = field(default_factory=dict)
    calls: dict[str, TargetsFn] = field(default_factory=dict)
    imports: dict[str, TargetsFn] = field(default_factory=dict)
    tables: dict[str, TargetsFn] = field(default_factory=dict)
    dynamic: Callable[[Node, bytes], bool] | None = None
    noise_calls: frozenset[str] = frozenset()
    case_insensitive_noise: bool = False


# --------------------------------------------------------------------------- helpers


def words(text: str) -> frozenset[str]:
    """Whitespace-separated word list -> frozenset (keeps long keyword lists readable)."""
    return frozenset(text.split())


def field_text(name: str) -> NameFn:
    def _get(node: Node, src: bytes) -> str | None:
        child = node.child_by_field_name(name)
        return node_text(child, src).strip() if child is not None else None

    return _get


def field_targets(name: str, transform: Callable[[str], str] = lambda s: s) -> TargetsFn:
    def _get(node: Node, src: bytes) -> list[str]:
        child = node.child_by_field_name(name)
        if child is None:
            return []
        text = transform(node_text(child, src).strip())
        return [text] if text else []

    return _get


def strip_quotes(text: str) -> str:
    return text.strip().strip("'\"`")


def strip_generics(text: str) -> str:
    return re.sub(r"<[^<>]*>", "", re.sub(r"::<[^<>]*>", "", text)).strip()


def _first_descendant(node: Node, types: set[str]) -> Node | None:
    for child in node.named_children:
        if child.type in types:
            return child
        found = _first_descendant(child, types)
        if found is not None:
            return found
    return None


def _leading_comment(node: Node, src: bytes) -> str:
    """Doc comment directly above a definition (Go/Rust/Java style), first sentence only."""
    prev = node.prev_named_sibling
    if prev is None or "comment" not in prev.type or prev.end_point.row + 1 < node.start_point.row:
        return ""
    raw = node_text(prev, src)
    lines = [re.sub(r"^\s*(/\*\*?|\*/|\*|///?|//!|#)\s?", "", ln).strip() for ln in raw.splitlines()]
    text = " ".join(ln for ln in lines if ln and ln != "*/")
    return re.split(r"(?<=[.!?])\s", text, maxsplit=1)[0][:400]


# --------------------------------------------------------------------------- walker


def extract(spec: LangSpec, language: str, src_bytes: bytes, parser: Parser) -> ParsedFile:
    """Walk a syntax tree applying a LangSpec; returns symbols, edges, and import specs."""
    tree = parser.parse(src_bytes)
    result = ParsedFile(
        language=language,
        line_count=len(src_bytes.splitlines()),
        has_errors=tree.root_node.has_error,
    )
    seen_unique: set[str] = set()
    noise = {n.lower() for n in spec.noise_calls} if spec.case_insensitive_noise else spec.noise_calls

    def _is_noise(target: str) -> bool:
        key = target.lower() if spec.case_insensitive_noise else target
        return not target or key in noise or "\n" in target or len(target) > 120

    def walk(node: Node, prefix: str, owner: str, in_container: bool) -> None:
        ntype = node.type
        line = node.start_point.row + 1

        if spec.dynamic is not None and spec.dynamic(node, src_bytes):
            result.dynamic_calls += 1
        if ntype in spec.imports:
            for target in spec.imports[ntype](node, src_bytes):
                result.import_modules.append(target)
                result.edges.append(ExtractedEdge("<module>", target, "imports", line))
        if ntype in spec.calls:
            for target in spec.calls[ntype](node, src_bytes):
                if not _is_noise(target):
                    result.edges.append(ExtractedEdge(owner, target, "calls", line))
        if ntype in spec.tables:
            for target in spec.tables[ntype](node, src_bytes):
                result.edges.append(ExtractedEdge(owner, target, "uses_table", line))

        rule = spec.defs.get(ntype)
        if rule is not None and (rule.when is None or rule.when(node, src_bytes)):
            named = rule.name(node, src_bytes)
            if named:
                qualifier, name = named if isinstance(named, tuple) else (prefix if rule.qualify else "", named)
                qname = f"{qualifier}.{name}" if qualifier else name
                kind = rule.kind_fn(node, src_bytes) if rule.kind_fn else rule.kind
                if in_container and rule.member_kind:
                    kind = rule.member_kind
                if rule.emit and not (rule.unique and qname in seen_unique):
                    seen_unique.add(qname)
                    result.symbols.append(
                        ExtractedSymbol(
                            name=name,
                            qualified_name=qname,
                            kind=kind,
                            start_line=line,
                            end_line=node.end_point.row + 1,
                            signature=first_line_signature(node, src_bytes, rule.signature_stop),
                            docstring=_leading_comment(node, src_bytes),
                            top_level=not prefix and not isinstance(named, tuple),
                        )
                    )
                child_prefix = qname if rule.qualify else prefix
                child_owner = qname if rule.owns_calls else owner
                for child in node.named_children:
                    walk(child, child_prefix, child_owner, rule.container)
                return

        for child in node.named_children:
            walk(child, prefix, owner, in_container)

    walk(tree.root_node, "", "<module>", False)
    return result


# --------------------------------------------------------------------------- Go


def _go_method_name(node: Node, src: bytes) -> tuple[str, str] | None:
    name = field_text("name")(node, src)
    receiver = node.child_by_field_name("receiver")
    rtype = _first_descendant(receiver, {"type_identifier"}) if receiver is not None else None
    if not isinstance(name, str):
        return None
    return (node_text(rtype, src), name) if rtype is not None else ("", name)


def _go_type_kind(node: Node, src: bytes) -> str:
    t = node.child_by_field_name("type")
    return {"struct_type": "struct", "interface_type": "interface"}.get(t.type if t else "", "type")


GO = LangSpec(
    defs={
        "function_declaration": DefRule(field_text("name")),
        "method_declaration": DefRule(_go_method_name, kind="method"),
        "type_spec": DefRule(field_text("name"), kind_fn=_go_type_kind),
    },
    calls={"call_expression": field_targets("function", strip_generics)},
    imports={"import_spec": field_targets("path", strip_quotes)},
    noise_calls=words(
        "append cap clear close complex copy delete imag len make max min new panic print println "
        "real recover"
    ),
)


# --------------------------------------------------------------------------- Rust


def _rust_use_targets(node: Node, src: bytes) -> list[str]:
    arg = node.child_by_field_name("argument")
    if arg is None:
        return []
    text = " ".join(node_text(arg, src).split())
    m = re.match(r"^(.*?)::\{(.*)\}$", text)
    if not m:
        return [text]
    base, items = m.groups()
    return [f"{base}::{item.strip()}" for item in items.split(",") if item.strip() and "{" not in item]


def _rust_impl_name(node: Node, src: bytes) -> str | None:
    t = node.child_by_field_name("type")
    return strip_generics(node_text(t, src)) if t is not None else None


def _rust_call_target(node: Node, src: bytes) -> list[str]:
    fn = node.child_by_field_name("function")
    if fn is None:
        return []
    return [strip_generics(node_text(fn, src)).replace("::", ".")]


def _has_body(node: Node, src: bytes) -> bool:
    return node.child_by_field_name("body") is not None


def _rust_mod_import(node: Node, src: bytes) -> list[str]:
    if _has_body(node, src):
        return []
    name = field_text("name")(node, src)
    return [name] if isinstance(name, str) else []


RUST = LangSpec(
    defs={
        "function_item": DefRule(field_text("name"), member_kind="method"),
        "function_signature_item": DefRule(field_text("name"), member_kind="method"),
        "struct_item": DefRule(field_text("name"), kind="struct"),
        "enum_item": DefRule(field_text("name"), kind="enum"),
        "trait_item": DefRule(field_text("name"), kind="trait", container=True),
        "impl_item": DefRule(_rust_impl_name, container=True, emit=False),
        "mod_item": DefRule(field_text("name"), kind="module", container=True, when=_has_body),
    },
    calls={"call_expression": _rust_call_target},
    imports={"use_declaration": _rust_use_targets, "mod_item": _rust_mod_import},
)


# --------------------------------------------------------------------------- Java


def _java_method_call(node: Node, src: bytes) -> list[str]:
    name = node.child_by_field_name("name")
    obj = node.child_by_field_name("object")
    if name is None:
        return []
    n = node_text(name, src)
    return [f"{node_text(obj, src)}.{n}" if obj is not None else n]


def _java_import(node: Node, src: bytes) -> list[str]:
    text = node_text(node, src).strip().rstrip(";")
    text = re.sub(r"^import\s+(static\s+)?", "", text).strip()
    return [text.removesuffix(".*")] if text else []


JAVA = LangSpec(
    defs={
        "class_declaration": DefRule(field_text("name"), kind="class", container=True),
        "record_declaration": DefRule(field_text("name"), kind="class", container=True),
        "interface_declaration": DefRule(field_text("name"), kind="interface", container=True),
        "enum_declaration": DefRule(field_text("name"), kind="enum", container=True),
        "method_declaration": DefRule(field_text("name"), kind="method"),
        "constructor_declaration": DefRule(field_text("name"), kind="constructor"),
    },
    calls={
        "method_invocation": _java_method_call,
        "object_creation_expression": field_targets("type", strip_generics),
    },
    imports={"import_declaration": _java_import},
)


# --------------------------------------------------------------------------- Bash

BASH_SOURCE_CMDS = frozenset({"source", "."})
BASH_NOISE = words(
    "alias awk basename bg break cat cd chmod chown command continue cp cut date declare dirname "
    "echo eval exec exit export false fg find getopts grep hash head jobs kill let local ls mkdir "
    "mktemp mv popd printf pushd pwd read readonly return rm rmdir sed set shift sleep sort tail "
    "tee test touch tr trap true type ulimit umask unalias unset wait wc xargs [ [["
)


def _bash_command_name(node: Node, src: bytes) -> str:
    name = node.child_by_field_name("name")
    return node_text(name, src).strip() if name is not None else ""


def _bash_calls(node: Node, src: bytes) -> list[str]:
    name = _bash_command_name(node, src)
    if not name or name in BASH_SOURCE_CMDS or name.startswith(("$", "/", ".")) or "=" in name:
        return []
    return [name]


def _bash_imports(node: Node, src: bytes) -> list[str]:
    if _bash_command_name(node, src) not in BASH_SOURCE_CMDS:
        return []
    arg = node.child_by_field_name("argument")
    return [strip_quotes(node_text(arg, src))] if arg is not None else []


BASH = LangSpec(
    defs={"function_definition": DefRule(field_text("name"))},
    calls={"command": _bash_calls},
    imports={"command": _bash_imports},
    noise_calls=BASH_NOISE,
)


# --------------------------------------------------------------------------- HTML


def _html_attrs(tag: Node, src: bytes) -> tuple[str, dict[str, str]]:
    tag_name = ""
    attrs: dict[str, str] = {}
    for child in tag.named_children:
        if child.type == "tag_name":
            tag_name = node_text(child, src).lower()
        elif child.type == "attribute":
            key = ""
            value = ""
            for part in child.named_children:
                if part.type == "attribute_name":
                    key = node_text(part, src).lower()
                elif part.type in {"attribute_value", "quoted_attribute_value"}:
                    value = strip_quotes(node_text(part, src))
            if key:
                attrs[key] = value
    return tag_name, attrs


def _html_start_tag(node: Node) -> Node | None:
    for child in node.named_children:
        if child.type in {"start_tag", "self_closing_tag"}:
            return child
    return None


def _html_element_id(node: Node, src: bytes) -> str | None:
    tag = _html_start_tag(node)
    if tag is None:
        return None
    ident = _html_attrs(tag, src)[1].get("id")
    return f"#{ident}" if ident else None


def _html_imports(node: Node, src: bytes) -> list[str]:
    tag_name, attrs = _html_attrs(node, src)
    if tag_name == "script" and attrs.get("src"):
        return [attrs["src"]]
    if tag_name == "link" and attrs.get("href") and "stylesheet" in attrs.get("rel", ""):
        return [attrs["href"]]
    return []


HTML = LangSpec(
    defs={
        "element": DefRule(_html_element_id, kind="element", qualify=False, owns_calls=False),
        "script_element": DefRule(_html_element_id, kind="element", qualify=False, owns_calls=False),
    },
    imports={"start_tag": _html_imports, "self_closing_tag": _html_imports},
)


# --------------------------------------------------------------------------- CSS


def _css_selector_name(node: Node, src: bytes) -> str | None:
    for child in node.named_children:
        if child.type in {"class_name", "id_name"}:
            return ("." if node.type == "class_selector" else "#") + node_text(child, src)
    return None


def _css_import(node: Node, src: bytes) -> list[str]:
    for child in node.named_children:
        if child.type in {"string_value", "call_expression"}:
            text = node_text(child, src)
            m = re.match(r"url\((.*)\)", text)
            return [strip_quotes(m.group(1) if m else text)]
    return []


CSS = LangSpec(
    defs={
        "class_selector": DefRule(_css_selector_name, kind="selector", qualify=False, unique=True),
        "id_selector": DefRule(_css_selector_name, kind="selector", qualify=False, unique=True),
    },
    imports={"import_statement": _css_import},
)

SPECS: dict[str, LangSpec] = {
    "go": GO,
    "rust": RUST,
    "java": JAVA,
    "bash": BASH,
    "html": HTML,
    "css": CSS,
}
