"""Cypher in the graph query modules must parse on Neo4j.

Production regression: `/career-dna/profile/{id}` returned 500 with
`Neo.ClientError.Statement.SyntaxError` because a query used SQL's `NOT IN`
operator, which Cypher does not have — it spells the same thing `NOT x IN [...]`.
Every test around these functions monkeypatches `run_query`, so no existing test
executes the Cypher, and the error only surfaced against a live database.

This walks the module with `ast` (never a regex over source — the strings are
multi-line and contain quotes) and checks the operators Cypher rejects.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest


GRAPH_QUERY_DIR = (
    Path(__file__).resolve().parents[1] / "career_dna_service" / "graph"
)

# Operator sequences that are valid SQL and invalid Cypher, with the Cypher form.
CHECKED_OPERATORS = {"NOT IN": "NOT <expr> IN [...]", "!=": "<>"}


def _cypher_literals(path: Path) -> list[tuple[int, str]]:
    """Every string constant in the module that looks like a Cypher statement."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        text = node.value
        upper = text.upper()
        if "MATCH (" in upper or "MERGE (" in upper or "RETURN " in upper:
            found.append((node.lineno, text))
    return found


def _graph_modules() -> list[Path]:
    return sorted(GRAPH_QUERY_DIR.rglob("*.py"))


def test_graph_modules_expose_cypher_to_this_check():
    """Guard the guard: if the extraction stops finding queries, this test is dead."""
    total = sum(len(_cypher_literals(path)) for path in _graph_modules())
    assert total > 10, f"only {total} Cypher literals found — extraction is broken"


@pytest.mark.parametrize(
    "path", _graph_modules(), ids=lambda p: p.name
)
def test_cypher_uses_no_sql_only_operators(path: Path):
    offences: list[str] = []
    for lineno, query in _cypher_literals(path):
        upper = query.upper()
        for bad, correct in CHECKED_OPERATORS.items():
            if bad in upper:
                offences.append(
                    f"{path.name}:{lineno} uses {bad!r}; Cypher spells it {correct}"
                )
    assert not offences, "\n".join(offences)


def test_additional_evidence_filter_keeps_the_intended_exclusion():
    """The fix must preserve behaviour, not just parse.

    The clause exists to keep private discovery answers out of the profile
    response; a fix that dropped the exclusion would leak them.
    """
    source = (GRAPH_QUERY_DIR / "queries" / "profile.py").read_text(encoding="utf-8")

    assert "NOT coalesce(ap['source'], '') IN [" in source
    assert "'discovery_chat'" in source
    assert "'discovery_onboarding'" in source
