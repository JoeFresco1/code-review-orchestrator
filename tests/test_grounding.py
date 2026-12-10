"""Tests for bounded candidate location grounding (FR-010, FR-011, FR-015)."""

from __future__ import annotations

from collections.abc import Mapping

import pytest

from code_review_engine.grounding import (
    GroundingReadError,
    RejectionRecord,
    ground_candidate,
    ground_candidates,
)
from code_review_engine.schemas import CandidateFinding


def location(
    file_path: object = "src/app.py",
    start_line: object = 1,
    end_line: object = 1,
) -> dict[str, object]:
    return {"filePath": file_path, "startLine": start_line, "endLine": end_line}


def candidate(
    candidate_id: object = "cand-1",
    **location_overrides: object,
) -> dict[str, object]:
    return {
        "id": candidate_id,
        "sliceId": "slice-01",
        "lens": "correctness_domain",
        "dimension": "business_logic",
        "proposedSeverity": "ship_blocker",
        "title": "A concrete defect",
        "location": location(**location_overrides),
        "failureScenario": "A request reaches the branch and the value is lost.",
        "evidence": "src/app.py assigns the value twice.",
        "suggestedFix": "Preserve the first value.",
        "verificationCheck": "pytest tests/test_app.py::test_value",
    }


def source(files: Mapping[str, bytes]):
    return files.__getitem__


def test_valid_candidate_is_accepted_unchanged() -> None:
    item = candidate(start_line=1, end_line=2)
    calls: list[str] = []

    def read_source(path: str) -> bytes:
        calls.append(path)
        return b"first line\nsecond line\n"

    result = ground_candidates([item], read_source)

    assert result.accepted == (item,)
    assert result.accepted[0] is item
    assert result.rejected == ()
    assert result.read_errors == ()
    assert result.disprovenCandidatesCount == 0
    assert result.is_complete is True
    assert calls == ["src/app.py"]


def test_nonexistent_path_is_rejected_as_missing_content() -> None:
    item = candidate(start_line=1, end_line=1)

    result = ground_candidates([item], source({"other.py": b"line\n"}))

    assert result.accepted == ()
    assert result.rejected_count == 1
    assert result.rejected[0].candidateId == "cand-1"
    assert result.rejected[0].stage == "grounding"
    assert result.rejected[0].code == "nonexistent_path"
    assert "does not exist" in result.rejected[0].rationale
    assert result.disproven_candidates_count == 1


def test_file_not_found_error_also_means_missing_content() -> None:
    def read_source(path: str) -> bytes:
        raise FileNotFoundError(path)

    result = ground_candidates([candidate()], read_source)

    assert result.rejected[0].code == "nonexistent_path"
    assert result.read_errors == ()


@pytest.mark.parametrize(
    ("path", "code"),
    [
        ("../outside.py", "path_traversal"),
        ("..\\outside.py", "path_traversal"),
        ("src/../../outside.py", "path_traversal"),
        ("src/.. /outside.py", "path_traversal"),
        ("/etc/passwd", "absolute_path"),
        ("\\server\\share\\file.py", "absolute_path"),
        ("//server/share/file.py", "absolute_path"),
        ("C:\\repo\\app.py", "drive_path"),
        ("C:app.py", "drive_path"),
        ("src/app.py:stream", "invalid_path"),
        ("", "invalid_path"),
        ("   ", "invalid_path"),
        ("nul\x00byte.py", "invalid_path"),
    ],
)
def test_unsafe_paths_are_rejected_before_reading(path: str, code: str) -> None:
    calls: list[str] = []

    def read_source(called_path: str) -> bytes:
        calls.append(called_path)
        return b"line\n"

    result = ground_candidates([candidate(file_path=path)], read_source)

    assert result.accepted == ()
    assert result.rejected[0].code == code
    assert result.rejected[0].rationale.strip()
    assert calls == [], "unsafe paths must never reach the pinned source callback"


def test_relative_separators_and_dot_segments_are_normalized_for_lookup() -> None:
    item = candidate(file_path="./src\\app.py")

    result = ground_candidates([item], source({"src/app.py": b"line\n"}))

    assert result.accepted == (item,)
    assert result.read_errors == ()


def test_binary_and_non_utf8_files_are_rejected() -> None:
    binary = ground_candidates(
        [candidate()],
        source({"src/app.py": b"text\x00more"}),
    )
    non_text = ground_candidates(
        [candidate()],
        source({"src/app.py": b"\xff\xfe\xfa"}),
    )

    assert binary.rejected[0].code == "binary_file"
    assert "binary" in binary.rejected[0].rationale
    assert non_text.rejected[0].code == "non_text_file"
    assert "UTF-8" in non_text.rejected[0].rationale


@pytest.mark.parametrize(
    ("data", "start_line", "end_line", "expected_code"),
    [
        (b"", 1, 1, "line_out_of_range"),
        (b"only line", 1, 1, None),
        (b"only line", 1, 2, "line_out_of_range"),
        (b"only line\n", 1, 1, None),
        (b"only line\n", 1, 2, "line_out_of_range"),
        (b"one\ntwo", 2, 2, None),
        (b"one\ntwo", 2, 3, "line_out_of_range"),
        (b"one\r\ntwo\r\n", 2, 2, None),
        (b"one\r\ntwo\r\n", 2, 3, "line_out_of_range"),
        (b"\n", 1, 1, None),
        (b"\n", 1, 2, "line_out_of_range"),
        (b"a\n\n", 2, 2, None),
        (b"a\n\n", 2, 3, "line_out_of_range"),
        ("caf\u00e9\n\u00fcber".encode(), 2, 2, None),
        ("caf\u00e9\n\u00fcber".encode(), 2, 3, "line_out_of_range"),
    ],
)
def test_line_boundaries_include_empty_multibyte_and_no_final_newline(
    data: bytes,
    start_line: int,
    end_line: int,
    expected_code: str | None,
) -> None:
    item = candidate(start_line=start_line, end_line=end_line)

    result = ground_candidates([item], source({"src/app.py": data}))

    if expected_code is None:
        assert result.accepted == (item,)
        assert result.rejected == ()
    else:
        assert result.accepted == ()
        assert result.rejected[0].code == expected_code


@pytest.mark.parametrize(
    ("start_line", "end_line"),
    [(0, 1), (-1, 1), (2, 1), (5, 4), ("1", 1), (1, True), (1.0, 2)],
)
def test_invalid_ordering_and_non_integer_lines_are_rejected_before_reading(
    start_line: object,
    end_line: object,
) -> None:
    calls: list[str] = []

    def read_source(path: str) -> bytes:
        calls.append(path)
        return b"one\ntwo\n"

    result = ground_candidates(
        [candidate(start_line=start_line, end_line=end_line)],
        read_source,
    )

    assert result.accepted == ()
    assert result.rejected[0].code == "invalid_line_range"
    assert calls == []


def test_end_line_beyond_line_count_is_rejected_after_reading() -> None:
    result = ground_candidates(
        [candidate(start_line=1, end_line=3)],
        source({"src/app.py": b"one\ntwo\n"}),
    )

    assert result.rejected[0].code == "line_out_of_range"
    assert "2 lines" in result.rejected[0].rationale


def test_malformed_location_is_rejected() -> None:
    no_location: dict[str, object] = {"id": "cand-no-location"}

    result = ground_candidates([no_location], source({}))

    assert result.rejected[0].candidateId == "cand-no-location"
    assert result.rejected[0].code == "invalid_location"


def test_callback_failure_is_a_read_error_not_a_rejection() -> None:
    def read_source(path: str) -> bytes:
        raise RuntimeError("pinned snapshot unavailable")

    result = ground_candidates([candidate()], read_source)

    assert result.accepted == ()
    assert result.rejected == ()
    assert result.rejected_count == 0
    assert result.disprovenCandidatesCount == 0
    assert result.is_complete is False
    assert len(result.read_errors) == 1
    error = result.read_errors[0]
    assert isinstance(error, GroundingReadError)
    assert error.candidateId == "cand-1"
    assert error.path == "src/app.py"
    assert error.errorType == "RuntimeError"
    assert "pinned snapshot unavailable" in error.rationale
    assert error.code == "source_read_error"


def test_non_bytes_source_result_is_reported_as_an_infrastructure_error() -> None:
    def read_source(path: str) -> object:
        return "not bytes"

    result = ground_candidates([candidate()], read_source)  # type: ignore[arg-type]

    assert result.rejected == ()
    assert result.read_errors[0].code == "invalid_source_result"
    assert result.read_errors[0].errorType == "InvalidSourceResult"


def test_mixed_candidates_report_accepts_rejections_and_counts() -> None:
    valid = candidate("cand-valid", file_path="src/app.py", start_line=1, end_line=2)
    missing = candidate("cand-missing", file_path="src/missing.py")
    traversal = candidate("cand-traversal", file_path="../outside.py")
    out_of_range = candidate("cand-range", file_path="src/app.py", start_line=3, end_line=3)
    binary = candidate("cand-binary", file_path="src/blob.bin")

    result = ground_candidates(
        [valid, missing, traversal, out_of_range, binary],
        source(
            {
                "src/app.py": b"one\ntwo\n",
                "src/blob.bin": b"one\x00two",
            }
        ),
    )

    assert result.accepted == (valid,)
    assert [record.candidateId for record in result.rejected] == [
        "cand-missing",
        "cand-traversal",
        "cand-range",
        "cand-binary",
    ]
    assert [record.code for record in result.rejected] == [
        "nonexistent_path",
        "path_traversal",
        "line_out_of_range",
        "binary_file",
    ]
    assert result.rejected_count == 4
    assert result.disprovenCandidatesCount == 4
    assert result.read_errors == ()
    assert result.is_complete is True
    assert all(isinstance(record, RejectionRecord) for record in result.rejected)
    assert all(record.rationale.strip() for record in result.rejected)


def test_read_error_does_not_hide_other_grounded_candidates() -> None:
    valid = candidate("cand-valid", file_path="src/app.py")
    unavailable = candidate("cand-unavailable", file_path="src/private.py")

    def read_source(path: str) -> bytes:
        if path == "src/private.py":
            raise PermissionError("snapshot is not readable")
        return b"line\n"

    result = ground_candidates([valid, unavailable], read_source)

    assert result.accepted == (valid,)
    assert result.rejected == ()
    assert result.read_errors[0].candidateId == "cand-unavailable"
    assert result.is_complete is False


def test_schema_candidate_is_accepted_and_preserved() -> None:
    item = CandidateFinding(**candidate(start_line=1, end_line=2))

    result = ground_candidates([item], source({"src/app.py": b"one\ntwo"}))

    assert result.accepted == (item,)
    assert result.accepted[0] is item


def test_ground_candidate_uses_index_for_missing_candidate_id() -> None:
    item = {"location": location()}

    result = ground_candidate(item, source({}), index=7)

    assert result.rejected[0].candidateId == "candidate-7"
    assert result.rejected[0].candidate_id == "candidate-7"
    assert result.rejected[0].reason == result.rejected[0].rationale


def test_reader_must_be_callable_and_index_start_must_be_non_negative() -> None:
    with pytest.raises(TypeError):
        ground_candidates([candidate()], object())  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ground_candidates([candidate()], source({}), index_start=-1)
