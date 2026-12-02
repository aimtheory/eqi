"""Guard tests: scoring is detangled from filing_events versioning (Kata apzx wave 1).

compute_dilution_rating and its score-loop callers must read filing_events
(SELECT live rows) and write only dilution_scores/issuer_state; the versioning
write path (insert_filing_event_version and friends) must be unreachable from
the scoring call graph, directly or transitively.
"""

import ast
from pathlib import Path

from eqi.dilution_schema import DilutionSchema
from eqi.dilution_scoring import DilutionScoringEngine

_EQI_SRC = Path(__file__).resolve().parents[1] / "src" / "eqi"

_SCORING_ENTRY_MODULE = "dilution_scoring"

_FORBIDDEN_VERSIONING_FUNCTIONS = frozenset(
    {
        "insert_filing_event_version",
        "insert_filing_event_shares_version",
        "insert_filing_event_extracted_facts_version",
        "update_filing_event_shares",
        "update_filing_event_extracted_facts",
    }
)


def _parse_module(module_name: str) -> ast.Module:
    path = _EQI_SRC / f"{module_name}.py"
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _eqi_imports(tree: ast.Module) -> set[str]:
    """Return eqi-internal module names imported by this module."""
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("eqi."):
            found.add(node.module.removeprefix("eqi."))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("eqi."):
                    found.add(alias.name.removeprefix("eqi."))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for inner in ast.walk(node):
                if isinstance(inner, ast.ImportFrom) and inner.module and inner.module.startswith("eqi."):
                    found.add(inner.module.removeprefix("eqi."))
                elif isinstance(inner, ast.Import):
                    for alias in inner.names:
                        if alias.name.startswith("eqi."):
                            found.add(alias.name.removeprefix("eqi."))
    return found


def _reachable_eqi_modules(entry: str) -> set[str]:
    seen: set[str] = set()
    stack = [entry]
    while stack:
        module = stack.pop()
        if module in seen:
            continue
        seen.add(module)
        path = _EQI_SRC / f"{module}.py"
        if not path.exists():
            continue
        for imported in _eqi_imports(_parse_module(module)):
            if imported not in seen:
                stack.append(imported)
    return seen


def _defined_function_names(module_name: str) -> set[str]:
    tree = _parse_module(module_name)
    return {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _referenced_names(module_name: str, function_name: str) -> set[str]:
    """Names referenced (called or loaded) inside one function's body."""
    tree = _parse_module(module_name)
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == function_name:
            for inner in ast.walk(node):
                if isinstance(inner, ast.Call):
                    func = inner.func
                    if isinstance(func, ast.Name):
                        names.add(func.id)
                    elif isinstance(func, ast.Attribute):
                        names.add(func.attr)
                elif isinstance(inner, ast.Attribute):
                    names.add(inner.attr)
    return names


def test_scoring_call_graph_never_versions_filing_events() -> None:
    reachable = _reachable_eqi_modules(_SCORING_ENTRY_MODULE)
    assert "dilution_scoring" in reachable
    assert "dilution_schema" in reachable

    offenders: dict[str, set[str]] = {}
    for module in sorted(reachable):
        defined = _defined_function_names(module) & _FORBIDDEN_VERSIONING_FUNCTIONS
        if defined:
            offenders[module] = defined
    assert not offenders, f"filing_events versioning reachable from scoring via {offenders}"

    entry_names = _referenced_names(_SCORING_ENTRY_MODULE, "compute_dilution_rating")
    leaked = entry_names & _FORBIDDEN_VERSIONING_FUNCTIONS
    assert not leaked, f"compute_dilution_rating references versioning functions: {leaked}"


def test_compute_dilution_rating_writes_only_dilution_scores(tmp_path: Path) -> None:
    schema = DilutionSchema(str(tmp_path / "eqi.sqlite"))
    engine = DilutionScoringEngine(schema)

    result = engine.compute_dilution_rating("0000123456", "ACME", "v1.0")
    assert result is not None

    row = schema._conn.execute(
        "SELECT score_version_id, composite_score, rating FROM dilution_scores WHERE cik = ?",
        ("0000123456",),
    ).fetchone()
    assert row is not None
    assert row["score_version_id"] == "v1.0"
    assert row["score_version_id"] != ""
    assert "eqi_naming" not in str(row["score_version_id"])

    schema.close()


def test_score_version_id_defaults_to_spec_revision_v1_0(tmp_path: Path) -> None:
    schema = DilutionSchema(str(tmp_path / "eqi.sqlite"))
    engine = DilutionScoringEngine(schema)

    version = engine.get_score_version(None)
    assert version["version_id"] == "v1.0"
    assert version["weights"]

    result = engine.compute_dilution_rating("0000123456", "ACME", None)
    assert result["score_version_id"] == "v1.0"

    schema.close()
