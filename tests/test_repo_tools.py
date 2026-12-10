"""Tests for the bounded, read-only repository tools (FR-010, FR-013, FR-023)."""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest

from code_review_engine.repo_tools import (
    DEFAULT_MAX_OUTPUT_BYTES,
    DirectoryExpectedError,
    EntryNotFoundError,
    InvalidPathError,
    InvalidRootError,
    InvalidTextError,
    NotAFileError,
    PathOutsideRootError,
    RepositoryReader,
    RepositoryReaderError,
)

BUDGET = 64


def make_reader(root: Path, *, budget: int = BUDGET) -> RepositoryReader:
    return RepositoryReader(root, max_output_bytes=budget)


def make_symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks are not supported here: {exc}")


def snapshot(root: Path) -> dict[str, tuple[int, int, bytes]]:
    """Capture content and metadata for every non-symlink entry under root."""
    state: dict[str, tuple[int, int, bytes]] = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            state[path.relative_to(root).as_posix()] = (-1, -1, b"<symlink>")
            continue
        relative = path.relative_to(root).as_posix()
        info = path.stat()
        content = path.read_bytes() if path.is_file() else b""
        state[relative] = (info.st_size, info.st_mtime_ns, content)
    return state


# ---------------------------------------------------------------------------
# Valid reads
# ---------------------------------------------------------------------------


def test_read_file_returns_bounded_utf8_text(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    source = root / "src" / "main.py"
    source.parent.mkdir(parents=True)
    source.write_text("print('héllo')\nsecond line\n", encoding="utf-8")

    result = make_reader(root).read_file("src/main.py")

    assert result.path == "src/main.py"
    assert result.text == "print('héllo')\nsecond line\n"
    assert result.truncated is False


def test_read_file_accepts_path_objects_and_dot_paths(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.txt").write_text("a", encoding="utf-8")

    reader = make_reader(root)

    assert reader.read_file(Path("a.txt")).text == "a"
    assert reader.read_file("./a.txt").text == "a"
    assert reader.read_file("a.txt").text == "a"


def test_read_file_returns_empty_text_for_empty_file(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "empty.txt").write_text("", encoding="utf-8")

    result = make_reader(root).read_file("empty.txt")

    assert result.text == ""
    assert result.truncated is False


def test_reading_python_source_never_executes_it(tmp_path: Path) -> None:
    marker = tmp_path / "executed"
    root = tmp_path / "repo"
    root.mkdir()
    (root / "payload.py").write_text(
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('executed')\n"
        "raise RuntimeError('repository code must not run')\n",
        encoding="utf-8",
    )

    result = make_reader(root, budget=512).read_file("payload.py")

    assert "repository code must not run" in result.text
    assert marker.exists() is False


def test_list_dir_is_sorted_and_marks_entries(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "sub").mkdir(parents=True)
    (root / "b.txt").write_text("b", encoding="utf-8")
    (root / "A.txt").write_text("a", encoding="utf-8")

    listing = make_reader(root).list_dir()

    assert listing.path == "."
    assert [entry.path for entry in listing.entries] == ["A.txt", "b.txt", "sub"]
    assert listing.entries[0].is_dir is False
    assert listing.entries[2].is_dir is True
    assert listing.entries[2].is_symlink is False
    assert listing.truncated is False


def test_list_dir_returns_root_relative_paths_for_subdirectories(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "x.txt").write_text("x", encoding="utf-8")

    listing = make_reader(root).list_dir("sub")

    assert listing.path == "sub"
    assert [entry.path for entry in listing.entries] == ["sub/x.txt"]


# ---------------------------------------------------------------------------
# Path rejection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_path",
    [
        "../outside.txt",
        "sub/../../outside.txt",
        "sub\\..\\..\\outside.txt",
        "..",
        ".. ",
        "sub/.. /outside.txt",
        "...",
    ],
)
def test_traversal_is_rejected(tmp_path: Path, bad_path: str) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (tmp_path / "outside.txt").write_text("secret", encoding="utf-8")

    with pytest.raises(InvalidPathError, match="traversal|parent-directory"):
        make_reader(root).read_file(bad_path)


@pytest.mark.parametrize(
    "bad_path",
    [
        "/etc/passwd",
        "C:\\Windows\\win.ini",
        "C:/Windows/win.ini",
        "\\\\server\\share\\file.txt",
        "//server/share/file.txt",
    ],
)
def test_absolute_and_drive_paths_are_rejected(tmp_path: Path, bad_path: str) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.txt").write_text("a", encoding="utf-8")

    with pytest.raises(InvalidPathError, match="absolute|drive"):
        make_reader(root).read_file(bad_path)


def test_absolute_path_inside_root_is_still_rejected(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    target = root / "a.txt"
    target.write_text("a", encoding="utf-8")

    with pytest.raises(InvalidPathError, match="absolute"):
        make_reader(root).read_file(target)


def test_windows_device_names_are_rejected(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()

    with pytest.raises(InvalidPathError, match="device name"):
        make_reader(root).read_file("NUL")


def test_nul_bytes_in_path_are_rejected(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()

    with pytest.raises(InvalidPathError, match="NUL"):
        make_reader(root).read_file("a\x00b")


def test_symlink_escaping_root_is_rejected(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("TOP SECRET", encoding="utf-8")
    root = tmp_path / "repo"
    root.mkdir()
    make_symlink(root / "escape.txt", outside / "secret.txt")

    with pytest.raises(PathOutsideRootError):
        make_reader(root).read_file("escape.txt")


def test_directory_symlink_escaping_root_is_rejected(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("TOP SECRET", encoding="utf-8")
    root = tmp_path / "repo"
    root.mkdir()
    make_symlink(root / "escape", outside)

    reader = make_reader(root)
    with pytest.raises(PathOutsideRootError):
        reader.list_dir("escape")
    with pytest.raises(PathOutsideRootError):
        reader.read_file("escape/secret.txt")
    with pytest.raises(PathOutsideRootError):
        reader.search_text("TOP SECRET", "escape")


def test_symlink_inside_root_can_be_read(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "real.txt").write_text("inside", encoding="utf-8")
    make_symlink(root / "alias.txt", root / "real.txt")

    result = make_reader(root).read_file("alias.txt")

    assert result.path == "real.txt"
    assert result.text == "inside"


def test_missing_entries_fail_clearly(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    reader = make_reader(root)

    with pytest.raises(EntryNotFoundError):
        reader.read_file("missing.txt")
    with pytest.raises(EntryNotFoundError):
        reader.list_dir("missing")


def test_reading_a_directory_as_a_file_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "sub").mkdir(parents=True)
    reader = make_reader(root)

    with pytest.raises(NotAFileError, match="directory"):
        reader.read_file("sub")
    with pytest.raises(NotAFileError, match="directory"):
        reader.read_file(".")


def test_listing_a_file_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.txt").write_text("a", encoding="utf-8")

    with pytest.raises(DirectoryExpectedError):
        make_reader(root).list_dir("a.txt")


# ---------------------------------------------------------------------------
# Bounds and truncation
# ---------------------------------------------------------------------------


def test_read_file_truncates_at_the_byte_budget(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "big.txt").write_text("abcdefghij", encoding="utf-8")

    result = make_reader(root, budget=8).read_file("big.txt")

    assert result.text == "abcdefgh"
    assert result.truncated is True
    assert len(result.text.encode("utf-8")) <= 8


def test_read_file_not_truncated_when_exactly_at_budget(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "exact.txt").write_text("12345678", encoding="utf-8")

    result = make_reader(root, budget=8).read_file("exact.txt")

    assert result.text == "12345678"
    assert result.truncated is False


def test_read_file_truncation_never_splits_utf8(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "unicode.txt").write_text("ééééé", encoding="utf-8")

    result = make_reader(root, budget=5).read_file("unicode.txt")

    assert result.truncated is True
    assert result.text == "éé"
    assert len(result.text.encode("utf-8")) <= 5


def test_invalid_utf8_file_fails_clearly(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "binary.bin").write_bytes(b"\xff\xfe")

    with pytest.raises(InvalidTextError, match="UTF-8"):
        make_reader(root).read_file("binary.bin")


def test_nul_containing_file_fails_clearly(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "binary.bin").write_bytes(b"text\x00text")

    with pytest.raises(InvalidTextError, match="NUL"):
        make_reader(root).read_file("binary.bin")


def test_list_dir_truncates_and_sets_flag(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    for name in ("a", "b", "c"):
        (root / name).write_text(name, encoding="utf-8")

    listing = make_reader(root, budget=4).list_dir()

    assert [entry.path for entry in listing.entries] == ["a", "b"]
    assert listing.truncated is True
    payload = "".join(f"{entry.path}\n" for entry in listing.entries)
    assert len(payload.encode("utf-8")) <= 4


# ---------------------------------------------------------------------------
# Literal search
# ---------------------------------------------------------------------------


def test_search_is_literal_and_sorted_by_path_then_line(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "sub").mkdir(parents=True)
    (root / "z.txt").write_text("alpha\n", encoding="utf-8")
    (root / "a.txt").write_text("alpha\nbeta alpha\n", encoding="utf-8")
    (root / "sub" / "c.txt").write_text("alpha\n", encoding="utf-8")

    result = make_reader(root, budget=128).search_text("alpha")

    assert result.query == "alpha"
    assert result.truncated is False
    assert [match.path for match in result.matches] == [
        "a.txt",
        "a.txt",
        "sub/c.txt",
        "z.txt",
    ]
    assert [match.line_number for match in result.matches] == [1, 2, 1, 1]
    assert result.matches[1].column == 6


def test_search_does_not_interpret_regular_expressions(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.txt").write_text("axb\n", encoding="utf-8")

    result = make_reader(root).search_text("a.b")

    assert result.matches == ()


def test_search_can_be_scoped_to_a_file_or_subdirectory(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "sub").mkdir(parents=True)
    (root / "root.txt").write_text("needle\n", encoding="utf-8")
    (root / "sub" / "nested.txt").write_text("needle\n", encoding="utf-8")
    reader = make_reader(root)

    assert [m.path for m in reader.search_text("needle", "root.txt").matches] == ["root.txt"]
    assert [m.path for m in reader.search_text("needle", "sub").matches] == ["sub/nested.txt"]


def test_search_is_deterministic(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "b.txt").write_text("hit\n", encoding="utf-8")
    (root / "a.txt").write_text("hit\n", encoding="utf-8")
    reader = make_reader(root)

    first = reader.search_text("hit")
    second = reader.search_text("hit")

    assert first == second
    assert [m.path for m in first.matches] == ["a.txt", "b.txt"]


def test_search_does_not_leak_outside_symlink_content(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("TOPSECRET\n", encoding="utf-8")
    root = tmp_path / "repo"
    root.mkdir()
    (root / "safe.txt").write_text("nothing here\n", encoding="utf-8")
    make_symlink(root / "escape.txt", outside / "secret.txt")
    make_symlink(root / "escape_dir", outside)

    result = make_reader(root).search_text("TOPSECRET")

    assert result.matches == ()
    assert result.truncated is False


def test_search_skips_binary_files(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "binary.bin").write_bytes(b"\xffneedle\xfe")
    (root / "text.txt").write_text("needle\n", encoding="utf-8")

    result = make_reader(root).search_text("needle")

    assert [match.path for match in result.matches] == ["text.txt"]


def test_search_propagates_read_errors_instead_of_hiding_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.txt").write_text("needle\n", encoding="utf-8")
    (root / "b.txt").write_text("needle\n", encoding="utf-8")
    reader = make_reader(root)
    original_open_regular = RepositoryReader._open_regular

    def fail_on_b(self: RepositoryReader, path: Path, *, display: str) -> int:
        if display == "b.txt":
            raise RepositoryReaderError("cannot open file 'b.txt': permission denied")
        return original_open_regular(self, path, display=display)

    monkeypatch.setattr(RepositoryReader, "_open_regular", fail_on_b)

    with pytest.raises(RepositoryReaderError, match="permission denied"):
        reader.search_text("needle")


def test_search_truncates_output_within_budget(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.txt").write_text("x" * 200 + "\n", encoding="utf-8")

    result = make_reader(root, budget=20).search_text("x")

    assert result.truncated is True
    assert len(result.matches) == 1
    payload = "".join(f"{m.path}:{m.line_number}:{m.column}:{m.line}" for m in result.matches)
    assert len(payload.encode("utf-8")) <= 20


def test_search_stops_when_budget_cannot_hold_a_match(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.txt").write_text("needle\n", encoding="utf-8")

    result = make_reader(root, budget=2).search_text("needle")

    assert result.matches == ()
    assert result.truncated is True


# ---------------------------------------------------------------------------
# Invalid input and immutability
# ---------------------------------------------------------------------------


def test_invalid_root_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(InvalidRootError):
        RepositoryReader(tmp_path / "missing", max_output_bytes=10)

    file_root = tmp_path / "file.txt"
    file_root.write_text("x", encoding="utf-8")
    with pytest.raises(InvalidRootError):
        RepositoryReader(file_root, max_output_bytes=10)


@pytest.mark.parametrize("budget", [0, -1])
def test_non_positive_budget_is_rejected(tmp_path: Path, budget: int) -> None:
    with pytest.raises(ValueError, match="positive"):
        RepositoryReader(tmp_path, max_output_bytes=budget)


@pytest.mark.parametrize("budget", [True, 1.5, "10"])
def test_non_integer_budget_is_rejected(tmp_path: Path, budget: object) -> None:
    with pytest.raises(TypeError, match="int"):
        RepositoryReader(tmp_path, max_output_bytes=budget)  # type: ignore[arg-type]


def test_non_string_paths_are_rejected(tmp_path: Path) -> None:
    reader = make_reader(tmp_path)

    with pytest.raises(TypeError, match="str or os.PathLike"):
        reader.read_file(123)  # type: ignore[arg-type]


@pytest.mark.parametrize("query", ["", "a\nb", "a\rb", "a\x00b"])
def test_invalid_search_queries_are_rejected(tmp_path: Path, query: str) -> None:
    with pytest.raises(ValueError):
        make_reader(tmp_path).search_text(query)


def test_non_string_search_query_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(TypeError, match="string"):
        make_reader(tmp_path).search_text(123)  # type: ignore[arg-type]


def test_reader_surface_has_no_mutating_operations() -> None:
    public = {
        name
        for name, value in vars(RepositoryReader).items()
        if not name.startswith("_") and inspect.isfunction(value)
    }

    assert public == {"list_dir", "read_file", "search_text"}


def test_tools_leave_the_filesystem_unchanged(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "sub").mkdir(parents=True)
    (root / "a.txt").write_text("alpha\nbeta\n", encoding="utf-8")
    (root / "sub" / "b.txt").write_text("alpha\n", encoding="utf-8")
    before = snapshot(root)
    reader = make_reader(root, budget=32)

    reader.read_file("a.txt")
    reader.list_dir(".")
    reader.list_dir("sub")
    reader.search_text("alpha")
    reader.search_text("alpha", "sub")

    assert snapshot(root) == before


def test_default_budget_is_positive() -> None:
    assert DEFAULT_MAX_OUTPUT_BYTES > 0
