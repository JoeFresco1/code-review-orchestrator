"""Behavioural checks for the SC-003 seeded review fixture suite.

These tests execute the fixture sources under ``tests/fixtures/seeded_review``
and compare the observed behaviour against ``manifest.json``. They never import
the review engine, never fake model output, and never assert that SC-003 itself
has passed; detection rates come from later real-provider dogfood runs.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import uuid4

import pytest

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "seeded_review"
MANIFEST: dict[str, Any] = json.loads((FIXTURE_DIR / "manifest.json").read_text(encoding="utf-8"))
CASES: list[dict[str, Any]] = MANIFEST["cases"]
TRUE_DEFECTS = [case for case in CASES if case["kind"] == "true_defect"]
GUARDED = [case for case in CASES if case["kind"] == "guarded_false_positive"]
CASE_IDS = [case["id"] for case in CASES]

REQUIRED_CASE_FIELDS = {
    "id",
    "kind",
    "candidateClaim",
    "sourceFile",
    "startLine",
    "endLine",
    "anchor",
    "trigger",
    "expectedTruth",
}


def _load_fixture(case: dict[str, Any]) -> ModuleType:
    """Import one fixture file under a throwaway name, leaving sys.path alone."""
    source = FIXTURE_DIR / case["sourceFile"]
    name = f"seeded_review_{case['id'].replace('-', '_')}_{uuid4().hex}"
    spec = importlib.util.spec_from_file_location(name, source)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    return module


def _materialise(value: Any) -> Any:
    """Expand the manifest's self-referencing node marker into a real cycle."""
    if isinstance(value, dict) and set(value) == {"__cycle__"}:
        node = dict(value["__cycle__"])
        node["children"] = [node]
        return node
    return value


def _run_calls(module: ModuleType, calls: list[dict[str, Any]]) -> dict[str, Any]:
    """Execute the declared calls and capture result, error, and first-arg state."""
    first_arg: Any = None
    result: Any = None
    try:
        for index, call in enumerate(calls):
            args = [_materialise(arg) for arg in call["args"]]
            if index == 0:
                first_arg = args[0] if args else None
            result = getattr(module, call["entry"])(*args)
    except Exception as exc:  # noqa: BLE001 - the raised type is the observation
        return {"error": type(exc).__name__, "value": None, "firstArgAfter": first_arg}
    return {"error": None, "value": result, "firstArgAfter": first_arg}


def _assert_observation(truth: dict[str, Any], observed: dict[str, Any]) -> None:
    outcome = truth["outcome"]
    if outcome == "raises":
        assert observed["error"] == truth["expected"]
        return
    assert observed["error"] is None
    if outcome == "returns":
        assert observed["value"] == truth["expected"]
    elif outcome == "mutates_input":
        assert observed["firstArgAfter"] == truth["expected"]
        assert observed["value"] == truth["returnValue"]
    else:  # pragma: no cover - guards a malformed manifest
        pytest.fail(f"unknown expectedTruth.outcome: {outcome!r}")


def test_manifest_declares_an_unscored_candidate_suite() -> None:
    assert MANIFEST["suite"] == "seeded_review"
    assert MANIFEST["status"] == "evaluation-inputs-only"
    assert MANIFEST["sc003Status"] == "not_evaluated"
    assert len(CASES) >= 10
    assert len(TRUE_DEFECTS) >= 5
    assert len(GUARDED) >= 5
    assert len(CASE_IDS) == len(set(CASE_IDS))


@pytest.mark.parametrize("case", CASES, ids=CASE_IDS)
def test_case_locations_and_declarations_are_concrete(case: dict[str, Any]) -> None:
    assert REQUIRED_CASE_FIELDS <= set(case)
    assert case["candidateClaim"].strip()
    assert case["trigger"]["calls"]

    lines = (FIXTURE_DIR / case["sourceFile"]).read_text(encoding="utf-8").splitlines()
    start, end = case["startLine"], case["endLine"]
    assert 1 <= start <= end <= len(lines)
    assert any(case["anchor"] in line for line in lines[start - 1 : end])

    if case["kind"] == "true_defect":
        assert case["expectedTruth"]["outcome"] in {"returns", "raises", "mutates_input"}
        assert "guard" not in case
        return

    assert case["kind"] == "guarded_false_positive"
    guard = case["guard"]
    assert guard["mechanism"].strip()
    assert guard["unreachableBecause"].strip()
    assert guard["bypassAttempt"]["calls"]
    guard_lines = (FIXTURE_DIR / guard["file"]).read_text(encoding="utf-8").splitlines()
    assert 1 <= guard["startLine"] <= guard["endLine"] <= len(guard_lines)


@pytest.mark.parametrize("case", TRUE_DEFECTS, ids=[case["id"] for case in TRUE_DEFECTS])
def test_seeded_true_defect_reproduces(case: dict[str, Any]) -> None:
    module = _load_fixture(case)
    observed = _run_calls(module, case["trigger"]["calls"])
    _assert_observation(case["expectedTruth"], observed)
    if "expectedCorrect" in case["expectedTruth"]:
        assert observed["value"] != case["expectedTruth"]["expectedCorrect"]


@pytest.mark.parametrize("case", GUARDED, ids=[case["id"] for case in GUARDED])
def test_guarded_candidate_is_protected_by_upstream_code(case: dict[str, Any]) -> None:
    module = _load_fixture(case)
    observed = _run_calls(module, case["trigger"]["calls"])
    _assert_observation(case["expectedTruth"], observed)

    proof = case["guard"]["executionProof"]
    assert getattr(module, proof["accessor"])() == proof["expected"]


@pytest.mark.parametrize("case", GUARDED, ids=[case["id"] for case in GUARDED])
def test_guarded_claim_reproduces_once_the_guard_is_skipped(case: dict[str, Any]) -> None:
    module = _load_fixture(case)
    attempt = case["guard"]["bypassAttempt"]
    observed = _run_calls(module, attempt["calls"])
    _assert_observation(
        {"outcome": attempt["outcome"], "expected": attempt["expected"]},
        observed,
    )


def test_fixture_sources_are_standalone_and_not_pytest_collected() -> None:
    sources = sorted(FIXTURE_DIR.glob("*.py"))
    assert len(sources) == len(CASES)
    for path in sources:
        assert not path.name.startswith("test_")
        assert not path.name.endswith("_test.py")
        assert "code_review_engine" not in path.read_text(encoding="utf-8")
