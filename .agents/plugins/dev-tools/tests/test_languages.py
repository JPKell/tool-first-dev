"""
Purpose: Contract tests for multi-language parsing, headers, and cross-file resolution (incl. ABL + .df).
Role: test
Patterns: contract-first-test
Tests: none
Invariants: Deterministic temp repos only; ABL tests require the optional tree-sitter-abl grammar.
"""

from __future__ import annotations

import json
from pathlib import Path

from src.config import load_config
from src.graph_store import GraphStore
from src.headers import parse_and_validate_header
from src.indexer import reindex_project
from src.languages import language_for, supported_extensions
from src.navigation import affected_tests, outline
from src.parser import parse_file
from src.scaffolding import scaffold_module

FIELDS = ["Purpose", "Role", "Patterns", "Tests", "Invariants"]
EXTS = [
    ".py", ".js", ".ts", ".tsx", ".go", ".rs", ".java", ".sh", ".html", ".css",
    ".p", ".w", ".cls", ".i", ".df",
]


def _symbols(rel: str, src: str) -> dict[str, str]:
    return {s.qualified_name: s.kind for s in parse_file(Path(rel), src).symbols}


def _calls(rel: str, src: str) -> set[tuple[str, str]]:
    return {(e.source_symbol, e.target) for e in parse_file(Path(rel), src).edges if e.edge_type == "calls"}


def _imports(rel: str, src: str) -> list[str]:
    return parse_file(Path(rel), src).import_modules


def _write(repo: Path, rel: str, text: str) -> None:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _repo(tmp_path: Path) -> Path:
    agents = tmp_path / ".agents"
    agents.mkdir()
    (agents / "config.json").write_text(
        json.dumps(
            {
                "source_dirs": ["src", "tests", "db"],
                "header_required_dirs": ["src"],
                "extensions": EXTS,
                "roles": ["service", "repository", "util", "page", "component", "schema", "test"],
                "patterns": ["service-layer", "none"],
                "required_header_fields": FIELDS,
            }
        ),
        encoding="utf-8",
    )
    return tmp_path


def _header(style: str, role: str = "service", tests: str = "none") -> str:
    lines = [
        "Purpose: Example module.",
        f"Role: {role}",
        "Patterns: none",
        f"Tests: {tests}",
        "Invariants: none",
    ]
    if style == "c":
        return "/*\n" + "\n".join(f" * {ln}" for ln in lines) + "\n */\n"
    if style == "hash":
        return "#!/usr/bin/env bash\n" + "\n".join(f"# {ln}" for ln in lines) + "\n"
    if style == "html":
        return "<!--\n" + "\n".join(lines) + "\n-->\n"
    if style == "line":
        return "\n".join(f"// {ln}" for ln in lines) + "\n"
    raise ValueError(style)


# --- registry -------------------------------------------------------------------


def test_registry_maps_common_extensions() -> None:
    for ext, lang in {
        ".py": "python", ".js": "javascript", ".jsx": "javascript", ".ts": "typescript",
        ".tsx": "tsx", ".go": "go", ".rs": "rust", ".java": "java", ".sh": "bash",
        ".bash": "bash", ".html": "html", ".css": "css", ".p": "abl", ".w": "abl",
        ".cls": "abl", ".i": "abl", ".df": "df",
    }.items():
        assert language_for(Path(f"x{ext}")).name == lang, ext
    assert language_for(Path("x.unknownext")) is None
    assert {".py", ".ts", ".go", ".p", ".df"} <= set(supported_extensions())


def test_unknown_extension_parses_as_unknown() -> None:
    parsed = parse_file(Path("notes.xyz"), "hello\n")
    assert parsed.language == "unknown" and parsed.symbols == []


# --- per-language extraction ------------------------------------------------------


def test_typescript_and_tsx() -> None:
    src = (
        "import { Repo } from './repo';\n"
        "export interface Order { id: number }\n"
        "export type Id = string;\n"
        "export enum Status { Open }\n"
        "export class OrderService {\n  total(): number { return helper(); }\n}\n"
        "export function helper(): number { return new Repo().count(); }\n"
        "export const fmt = (n: number): string => String(n);\n"
    )
    syms = _symbols("src/order.ts", src)
    assert syms["Order"] == "interface" and syms["Id"] == "type" and syms["Status"] == "enum"
    assert syms["OrderService"] == "class" and syms["OrderService.total"] == "method"
    assert syms["helper"] == "function" and syms["fmt"] == "function"
    assert ("OrderService.total", "helper") in _calls("src/order.ts", src)
    assert _imports("src/order.ts", src) == ["./repo"]

    tsx = "export function Badge(props: { n: number }) {\n  return <span>{fmt(props.n)}</span>;\n}\n"
    assert _symbols("src/Badge.tsx", tsx) == {"Badge": "function"}
    assert ("Badge", "fmt") in _calls("src/Badge.tsx", tsx)


def test_go() -> None:
    src = (
        'package svc\n\nimport (\n\t"fmt"\n\tdb "example.com/app/internal/db"\n)\n\n'
        "type OrderService struct{}\n\ntype Store interface{}\n\n"
        "func (s *OrderService) Total() int { fmt.Println(); return helper() }\n\n"
        "func helper() int { return db.Count() }\n"
    )
    syms = _symbols("src/svc/order.go", src)
    assert syms["OrderService"] == "struct" and syms["Store"] == "interface"
    assert syms["OrderService.Total"] == "method" and syms["helper"] == "function"
    calls = _calls("src/svc/order.go", src)
    assert ("OrderService.Total", "helper") in calls and ("helper", "db.Count") in calls
    assert ("OrderService.Total", "fmt.Println") in calls
    assert _imports("src/svc/order.go", src) == ["fmt", "example.com/app/internal/db"]


def test_rust() -> None:
    src = (
        "use crate::db::{Repo, Pool};\nmod util;\n\n"
        "pub struct OrderService;\npub enum Status { Open }\n"
        "pub trait Priced { fn price(&self) -> u32; }\n"
        "impl OrderService {\n    pub fn total(&self) -> u32 { helper(); Repo::new(); 1 }\n}\n"
        'fn helper() { println!("x"); }\n'
    )
    syms = _symbols("src/order.rs", src)
    assert syms["OrderService"] == "struct" and syms["Status"] == "enum" and syms["Priced"] == "trait"
    assert syms["OrderService.total"] == "method" and syms["helper"] == "function"
    assert "Priced.price" in syms
    calls = _calls("src/order.rs", src)
    assert ("OrderService.total", "helper") in calls and ("OrderService.total", "Repo.new") in calls
    assert all("println" not in t for _, t in calls)
    assert _imports("src/order.rs", src) == ["crate::db::Repo", "crate::db::Pool", "util"]


def test_java() -> None:
    src = (
        "package app.svc;\n\nimport app.repo.OrderRepo;\n\n"
        "public class OrderService extends Base {\n"
        "  public OrderService() {}\n"
        "  public int total() { helper(); return repo.count(new OrderRepo()); }\n"
        "  private void helper() {}\n}\n"
        "interface Priced {}\nenum Status { OPEN }\nrecord Line(int qty) {}\n"
    )
    syms = _symbols("src/OrderService.java", src)
    assert syms["OrderService"] == "class" and syms["Priced"] == "interface"
    assert syms["Status"] == "enum" and syms["Line"] == "class"
    assert syms["OrderService.OrderService"] == "constructor" and syms["OrderService.total"] == "method"
    calls = _calls("src/OrderService.java", src)
    assert {("OrderService.total", "helper"), ("OrderService.total", "repo.count"),
            ("OrderService.total", "OrderRepo")} <= calls
    assert _imports("src/OrderService.java", src) == ["app.repo.OrderRepo"]


def test_bash() -> None:
    src = (
        "#!/usr/bin/env bash\nset -eu\nsource ./lib/common.sh\n. other.sh\n\n"
        "build() {\n  echo building\n  compile_all 1\n}\n\nfunction deploy {\n  build\n}\n\ndeploy\n"
    )
    syms = _symbols("src/run.sh", src)
    assert syms == {"build": "function", "deploy": "function"}
    calls = _calls("src/run.sh", src)
    assert ("build", "compile_all") in calls and ("deploy", "build") in calls and ("<module>", "deploy") in calls
    assert all(t not in {"echo", "set"} for _, t in calls)
    assert _imports("src/run.sh", src) == ["./lib/common.sh", "other.sh"]


def test_html_and_css() -> None:
    html = (
        '<html><head><link rel="stylesheet" href="app.css"><script src="app.js"></script></head>'
        '<body><div id="main"><form id="login"></form></div></body></html>'
    )
    assert _symbols("src/index.html", html) == {"#main": "element", "#login": "element"}
    assert _imports("src/index.html", html) == ["app.css", "app.js"]

    css = "@import 'base.css';\n.btn, #main > a { color: red; }\n.btn:hover { }\n@media (x) { .card { } }\n"
    assert _symbols("src/app.css", css) == {".btn": "selector", "#main": "selector", ".card": "selector"}
    assert _imports("src/app.css", css) == ["base.css"]


# --- headers ------------------------------------------------------------------------


def test_headers_in_every_comment_style(tmp_path: Path) -> None:
    cfg = load_config(_repo(tmp_path))
    cases = {
        "src/a.ts": _header("c") + "export function a(): void {}\n",
        "src/a.go": _header("line") + "package a\n\nfunc A() {}\n",
        "src/a.rs": _header("line") + "pub fn a() {}\n",
        "src/A.java": _header("c") + "public class A {}\n",
        "src/a.sh": _header("hash") + "a() { :; }\n",
        "src/a.html": _header("html") + "<div id=\"x\"></div>\n",
        "src/a.css": _header("c") + ".x { }\n",
        "src/a.p": _header("c") + "PROCEDURE a:\nEND PROCEDURE.\n",
    }
    for rel, src in cases.items():
        h = parse_and_validate_header(Path(rel), src, cfg, parsed=parse_file(Path(rel), src))
        assert h.is_valid, (rel, h.errors)
        assert h.role == "service" and h.purpose == "Example module.", rel


def test_df_schema_files_do_not_need_headers(tmp_path: Path) -> None:
    cfg = load_config(_repo(tmp_path))
    rel = Path("src/schema.df")
    src = 'ADD TABLE "Customer"\n  AREA "Data"\n'
    assert parse_and_validate_header(rel, src, cfg, parsed=parse_file(rel, src)).is_valid


# --- ABL ----------------------------------------------------------------------------


ORDER_P = _header("c", tests="none") + (
    "{src/inc/globals.i}\n"
    "&SCOPED-DEFINE TBL Customer\n"
    "DEFINE VARIABLE hLib AS HANDLE NO-UNDO.\n"
    "DEFINE TEMP-TABLE ttOrder NO-UNDO\n    FIELD OrderNum AS INTEGER.\n"
    "DEFINE BUFFER bCust FOR Customer.\n\n"
    "RUN src/lib/pricing.p PERSISTENT SET hLib.\n"
    "RUN calcTotal (INPUT 5, OUTPUT dTotal).\n"
    "RUN applyDiscount IN hLib (INPUT dTotal).\n"
    "RUN VALUE(cProg).\n\n"
    "PROCEDURE calcTotal:\n"
    "    DEFINE INPUT PARAMETER piQty AS INTEGER NO-UNDO.\n"
    "    DEFINE OUTPUT PARAMETER pdTotal AS DECIMAL NO-UNDO.\n"
    "    FIND FIRST Customer WHERE Customer.CustNum = 1 NO-LOCK NO-ERROR.\n"
    "    FOR EACH Order OF Customer NO-LOCK:\n"
    "        pdTotal = pdTotal + getPrice(Order.OrderNum).\n"
    "    END.\n"
    "    FIND FIRST ttOrder NO-ERROR.\n"
    "END PROCEDURE.\n\n"
    "FUNCTION getPrice RETURNS DECIMAL (INPUT piNum AS INTEGER):\n"
    "    RETURN DYNAMIC-FUNCTION('lookupPrice' IN hLib, piNum).\n"
    "END FUNCTION.\n"
)
PRICING_P = _header("c", tests="none") + (
    "PROCEDURE applyDiscount:\n    DEFINE INPUT PARAMETER pd AS DECIMAL NO-UNDO.\nEND PROCEDURE.\n\n"
    "FUNCTION lookupPrice RETURNS DECIMAL (INPUT piNum AS INTEGER):\n    RETURN 1.0.\nEND FUNCTION.\n"
)
REPO_CLS = _header("c", role="repository") + (
    "CLASS src.repo.OrderRepo:\n"
    "    METHOD PUBLIC DECIMAL FindTotal(INPUT piOrder AS INTEGER):\n"
    "        FIND FIRST Order WHERE Order.OrderNum = piOrder NO-LOCK NO-ERROR.\n"
    "        RETURN 1.0.\n"
    "    END METHOD.\nEND CLASS.\n"
)
SERVICE_CLS = _header("c") + (
    "USING Progress.Lang.*.\nUSING src.repo.OrderRepo.\n\n"
    "CLASS src.svc.OrderService INHERITS Progress.Lang.Object:\n"
    "    DEFINE PRIVATE VARIABLE oRepo AS OrderRepo NO-UNDO.\n"
    "    CONSTRUCTOR PUBLIC OrderService():\n        oRepo = NEW OrderRepo().\n    END CONSTRUCTOR.\n"
    "    METHOD PUBLIC DECIMAL Total(INPUT piOrder AS INTEGER):\n"
    "        RETURN oRepo:FindTotal(piOrder).\n    END METHOD.\nEND CLASS.\n"
)
SCHEMA_DF = (
    'ADD TABLE "Customer"\n  AREA "Data"\n  DESCRIPTION "Customer master"\n  DUMP-NAME "customer"\n\n'
    'ADD FIELD "CustNum" OF "Customer" AS integer\n  FORMAT ">>>>9"\n  ORDER 10\n\n'
    'ADD FIELD "Name" OF "Customer" AS character\n  ORDER 20\n\n'
    'ADD INDEX "CustNum" ON "Customer"\n  PRIMARY\n  INDEX-FIELD "CustNum" ASCENDING\n\n'
    'ADD TABLE "Order"\n  AREA "Data"\n\n'
    'ADD FIELD "OrderNum" OF "Order" AS integer\n\n'
    'ADD SEQUENCE "NextCustNum"\n  INITIAL 1\n\n'
    ".\nPSC\ncpstream=ISO8859-1\n.\n0000001234\n"
)


def _abl_repo(tmp_path: Path):
    import pytest

    pytest.importorskip("tree_sitter_abl", reason="optional ABL grammar (setup.sh --extra abl)")
    repo = _repo(tmp_path)
    _write(repo, "src/order.p", ORDER_P)
    _write(repo, "src/lib/pricing.p", PRICING_P)
    _write(repo, "src/inc/globals.i", _header("c", role="util") + "DEFINE VARIABLE gUser AS CHARACTER NO-UNDO.\n")
    _write(repo, "src/repo/OrderRepo.cls", REPO_CLS)
    _write(repo, "src/svc/OrderService.cls", SERVICE_CLS)
    _write(repo, "db/schema.df", SCHEMA_DF)
    cfg = load_config(repo)
    res = reindex_project(config=cfg, full=True, sync_remote=False, trigger="test")
    return repo, cfg, GraphStore(cfg.db_path), res


def test_abl_procedural_symbols_calls_and_tables(tmp_path: Path) -> None:
    _, _, _, res = _abl_repo(tmp_path)
    assert res["invalid_headers"] == [], res["invalid_headers"]
    parsed = parse_file(Path("src/order.p"), ORDER_P)
    assert not parsed.has_errors
    syms = {s.qualified_name: s.kind for s in parsed.symbols}
    assert syms["calcTotal"] == "procedure" and syms["getPrice"] == "function"
    assert syms["ttOrder"] == "table"
    calls = {(e.source_symbol, e.target) for e in parsed.edges if e.edge_type == "calls"}
    assert {("<module>", "src/lib/pricing.p"), ("<module>", "calcTotal"), ("<module>", "applyDiscount"),
            ("calcTotal", "getPrice"), ("getPrice", "lookupPrice")} <= calls
    tables = {(e.source_symbol, e.target) for e in parsed.edges if e.edge_type == "uses_table"}
    assert {("calcTotal", "Customer"), ("calcTotal", "Order"), ("<module>", "Customer"),
            ("calcTotal", "ttOrder")} <= tables
    assert parsed.import_modules == ["src/inc/globals.i", "src/lib/pricing.p"]
    assert parsed.dynamic_calls == 1  # RUN VALUE(cProg) cannot be resolved statically


def test_abl_cross_file_resolution(tmp_path: Path) -> None:
    _, _, store, _ = _abl_repo(tmp_path)

    # Internal procedure resolves to the same file; external RUN resolves to the program file
    calc = store.lookup_symbol("calcTotal")
    assert [c["source_symbol"] for c in calc["callers"]] == ["<module>"]
    prog = store.lookup_symbol("src/lib/pricing.p")
    assert prog["definitions"][0]["kind"] == "program"
    assert [c["source_file"] for c in prog["callers"]] == ["src/order.p"]
    assert store.lookup_symbol("pricing.p")["definitions"][0]["file_path"] == "src/lib/pricing.p"

    # Include files are dependencies: importers of the .i are found
    assert store.files_importing("src/inc/globals.i") == ["src/order.p"]

    # USING + NEW + obj:Method() resolve across .cls files, case-insensitively
    repo_cls = store.lookup_symbol("ORDERREPO")
    assert repo_cls["definitions"][0]["file_path"] == "src/repo/OrderRepo.cls"
    assert any(c["source_file"] == "src/svc/OrderService.cls" for c in repo_cls["callers"])
    find_total = store.lookup_symbol("OrderRepo.FindTotal")
    assert [c["source_symbol"] for c in find_total["callers"]] == ["OrderService.Total"]
    assert [i["source_file"] for i in repo_cls["importers"]] == ["src/svc/OrderService.cls"]


def test_df_schema_and_table_users(tmp_path: Path) -> None:
    _, _, store, _ = _abl_repo(tmp_path)
    parsed = parse_file(Path("db/schema.df"), SCHEMA_DF)
    syms = {s.qualified_name: s.kind for s in parsed.symbols}
    assert syms == {
        "Customer": "table", "Customer.CustNum": "field", "Customer.Name": "field",
        "Customer.CustNum#index": "index", "Order": "table", "Order.OrderNum": "field",
        "NextCustNum": "sequence",
    }
    cust = next(s for s in parsed.symbols if s.qualified_name == "Customer")
    assert cust.docstring == "Customer master" and cust.start_line == 1

    users = store.lookup_symbol("customer")["table_users"]
    assert {(u["source_file"], u["source_symbol"]) for u in users} == {
        ("src/order.p", "<module>"), ("src/order.p", "calcTotal"),
    }
    order_users = {u["source_file"] for u in store.lookup_symbol("Order", path="db/schema.df")["table_users"]}
    assert order_users == {"src/order.p", "src/repo/OrderRepo.cls"}
    # Temp-tables are file-local: only users in the defining file count
    tt = store.lookup_symbol("ttOrder")
    assert {u["source_file"] for u in tt["table_users"]} == {"src/order.p"}


def test_abl_outline_and_affected_files(tmp_path: Path) -> None:
    _, cfg, _, _ = _abl_repo(tmp_path)
    out = outline(cfg, "src/svc/OrderService.cls")
    names = {s["name"]: s["kind"] for s in out["symbols"]}
    assert names["OrderService"] == "class" and names["OrderService.Total"] == "method"
    assert "parse_errors" not in out
    # A change to the include reaches the program that includes it (no tests -> empty list, no crash)
    assert affected_tests(cfg, paths=["src/inc/globals.i"])["tests"] == []


def test_scaffold_abl_module_without_test_runner(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    tmpl_src = Path(__file__).resolve().parents[4] / ".agents" / "templates"
    (repo / ".agents" / "templates").mkdir()
    for t in tmpl_src.glob("*.tmpl"):
        (repo / ".agents" / "templates" / t.name).write_text(t.read_text())
    cfg = load_config(repo)
    res = scaffold_module(cfg, path="src/billing.p", role="service", purpose="Bill customers.")
    assert res["created"] == ["src/billing.p"] and res["header_valid"] is True
    assert res["notes"]
    text = (repo / "src/billing.p").read_text()
    assert text.startswith("/*") and "Role: service" in text and "Tests: none" in text

    sh = scaffold_module(cfg, path="src/tools/deploy.sh", role="util", purpose="Deploy.", with_test=False)
    assert sh["header_valid"] is True
    assert (repo / "src/tools/deploy.sh").read_text().startswith("#!/usr/bin/env bash\n# Purpose:")


def test_non_python_tests_route_to_configured_command(tmp_path: Path) -> None:
    from src.test_runner import run_compact_tests

    repo = _repo(tmp_path)
    _write(repo, "tests/order_test.go", "package svc\n")
    _write(repo, "tests/order.test.ts", "test('x', () => {});\n")
    cfg = load_config(repo)
    res = run_compact_tests("tests/order_test.go", config=cfg)
    assert res["status"] == "not_configured" and '".go"' in res["note"]

    cfg_json = json.loads((repo / ".agents/config.json").read_text())
    cfg_json["tests"] = {"commands": {".go": ["true"]}, "js_command": ["false"]}
    (repo / ".agents/config.json").write_text(json.dumps(cfg_json))
    cfg = load_config(repo)
    assert run_compact_tests("tests/order_test.go", config=cfg)["ok"] is True
    assert run_compact_tests("tests/order.test.ts", config=cfg)["ok"] is False  # legacy js_command still used


def test_test_file_detection_across_languages() -> None:
    from src.config import is_test_path

    for p in ["src/svc/order_test.go", "src/OrderTest.java", "src/order.test.ts", "src/order.spec.tsx",
              "src/run.bats", "src/test/order.p", "tests/OrderService.cls"]:
        assert is_test_path(p), p
    for p in ["src/test_runner.py", "src/contest.go", "src/Testing.java", "src/latest.p"]:
        assert not is_test_path(p), p


def test_missing_grammar_degrades_gracefully(tmp_path: Path, monkeypatch) -> None:
    import src.parser as parser_mod
    from src.indexer import get_index_status

    repo = _repo(tmp_path)
    _write(repo, "src/svc.go", _header("line") + "package svc\n\nfunc A() {}\n")
    _write(repo, "src/broken.ts", _header("c") + "export function a( {\n")
    cfg = load_config(repo)
    out = outline(cfg, "src/broken.ts")
    assert out["parse_errors"] is True

    monkeypatch.setattr(parser_mod, "_parser", lambda name: None)
    parsed = parse_file(Path("src/svc.go"), "package svc\n")
    assert parsed.language == "unknown" and "tree-sitter-go" in parsed.note
    assert "tree-sitter-go" in outline(cfg, "src/svc.go")["note"]
    monkeypatch.undo()
    assert get_index_status(cfg)["grammars"]["go"] == "ok"


def test_run_tests_reports_and_honours_configured_python(tmp_path: Path) -> None:
    import sys

    from src.test_runner import run_compact_tests

    repo = _repo(tmp_path)
    _write(repo, "tests/test_ok.py", "def test_ok():\n    assert True\n")
    cfg_json = json.loads((repo / ".agents/config.json").read_text())
    cfg_json["tests"] = {"python": sys.executable}
    (repo / ".agents/config.json").write_text(json.dumps(cfg_json))
    res = run_compact_tests("tests/test_ok.py", config=load_config(repo))
    assert res["ok"] is True and res["python"] == sys.executable


def test_run_tests_explains_missing_module(tmp_path: Path) -> None:
    from src.test_runner import run_compact_tests

    repo = _repo(tmp_path)
    _write(repo, "tests/test_dep.py", "import not_a_real_pkg_xyz\n\ndef test_x():\n    pass\n")
    res = run_compact_tests("tests/test_dep.py", config=load_config(repo))
    assert res["ok"] is False and "not_a_real_pkg_xyz" in res["note"] and res["python"] in res["note"]
