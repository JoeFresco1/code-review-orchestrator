"""Focused tests for deterministic diff/cold slicing (FR-001/002/003).

The partitioner is exercised with injected patch/source readers only; no test
reads, writes, or executes repository content.
"""

from __future__ import annotations

from collections.abc import Mapping

import pytest

from code_review_engine.git_reader import ChangedPath
from code_review_engine.schemas import ReviewSlice
from code_review_engine.slicing import (
    NoReviewableChanges,
    PatchReader,
    ScopeLimits,
    SlicingResult,
    SourceReader,
    _is_doc_path,
    _subsystem,
    exclusion_reason,
    partition_cold,
    partition_diff,
    partition_slices,
)


def _limits(
    *,
    target: int = 10,
    context: int = 10,
    patch: int = 10_000,
) -> ScopeLimits:
    return ScopeLimits(
        max_target_files=target,
        max_context_files=context,
        max_patch_bytes=patch,
    )


def _patch_text(path: str, body: str = "-old\n+new\n") -> str:
    return f"diff --git a/{path} b/{path}\n{body}"


def _patch_reader(patches: Mapping[str, str]) -> PatchReader:
    def read(path: str) -> str:
        return patches[path]

    return read


def _source_reader(sources: Mapping[str, str]) -> SourceReader:
    def read(path: str) -> str | None:
        return sources.get(path)

    return read


def _targets(result: SlicingResult) -> list[str]:
    return [path for review_slice in result.slices for path in review_slice.targetFiles]


def _context(result: SlicingResult) -> set[str]:
    return {path for review_slice in result.slices for path in review_slice.contextFiles}


def _slice_for(result: SlicingResult, target: str) -> ReviewSlice:
    matches = [review_slice for review_slice in result.slices if target in review_slice.targetFiles]
    assert len(matches) == 1, f"expected exactly one slice for {target}, got {len(matches)}"
    return matches[0]


def test_diff_slices_only_changed_reviewable_files_with_their_own_patch() -> None:
    inventory = ("src/billing/service.py", "src/billing/unrelated.py")
    changed = [
        ChangedPath("M", "src/billing/service.py"),
        ChangedPath("A", "src/billing/new.py"),
    ]
    patches = {
        "src/billing/service.py": _patch_text("src/billing/service.py"),
        "src/billing/new.py": _patch_text("src/billing/new.py", "+added\n"),
    }

    result = partition_diff(
        inventory=inventory,
        changed_paths=changed,
        patch_reader=_patch_reader(patches),
        limits=_limits(),
    )

    assert sorted(_targets(result)) == ["src/billing/new.py", "src/billing/service.py"]
    assert "src/billing/unrelated.py" not in _targets(result)
    for review_slice in result.slices:
        for path in review_slice.targetFiles:
            assert review_slice.diffPatch is not None
            assert path in review_slice.diffPatch
        for other in set(patches) - set(review_slice.targetFiles):
            assert other not in (review_slice.diffPatch or "")


def test_diff_attaches_python_one_hop_callers_callees_and_touched_schema() -> None:
    inventory = (
        "src/billing/service.py",
        "src/billing/refs.py",
        "src/billing/caller.py",
        "src/billing/two_hop.py",
        "db/schema.sql",
    )
    changed = [
        ChangedPath("M", "src/billing/service.py"),
        ChangedPath("M", "db/schema.sql"),
    ]
    patches = {
        "src/billing/service.py": _patch_text("service"),
        "db/schema.sql": _patch_text("schema"),
    }
    sources = {
        "src/billing/service.py": (
            "from src.billing.refs import helper\n\n\ndef run():\n    return helper()\n"
        ),
        "src/billing/refs.py": "def helper():\n    return 1\n",
        "src/billing/caller.py": (
            "from src.billing.service import run\n\n\ndef use():\n    return run()\n"
        ),
        "src/billing/two_hop.py": (
            "from src.billing.caller import use\n\n\ndef deep():\n    return use()\n"
        ),
    }

    result = partition_diff(
        inventory=inventory,
        changed_paths=changed,
        patch_reader=_patch_reader(patches),
        source_reader=_source_reader(sources),
        limits=_limits(),
    )

    service_context = set(_slice_for(result, "src/billing/service.py").contextFiles)
    assert "src/billing/refs.py" in service_context
    assert "src/billing/caller.py" in service_context
    assert "db/schema.sql" in service_context
    assert "src/billing/two_hop.py" not in service_context
    assert result.coverage_gaps == ()


@pytest.mark.parametrize("target", ["pkg/service.py", "pkg/service.pyi"])
def test_diff_attaches_caller_when_py_and_pyi_share_module_name(target: str) -> None:
    inventory = ("pkg/service.py", "pkg/service.pyi", "app.py")
    sources = {
        "pkg/service.py": "def run():\n    return 1\n",
        "pkg/service.pyi": "def run() -> int: ...\n",
        "app.py": "from pkg.service import run\n\n\ndef use():\n    return run()\n",
    }
    patches = {target: _patch_text(target)}

    result = partition_diff(
        inventory=inventory,
        changed_paths=[ChangedPath("M", target)],
        patch_reader=_patch_reader(patches),
        source_reader=_source_reader(sources),
        limits=_limits(),
    )

    assert "app.py" in _slice_for(result, target).contextFiles
    gaps = "\n".join(result.coverage_gaps)
    assert "ambiguous Python module name 'pkg.service'" in gaps
    assert "pkg/service.py" in gaps
    assert "pkg/service.pyi" in gaps
    assert "all candidates were attached" in gaps


@pytest.mark.parametrize("target", ["src/pkg.py", "src/pkg/__init__.py"])
def test_diff_attaches_caller_when_module_and_package_share_name(target: str) -> None:
    inventory = ("src/pkg.py", "src/pkg/__init__.py", "src/app.py")
    sources = {
        "src/pkg.py": "def helper():\n    return 1\n",
        "src/pkg/__init__.py": "VALUE = 2\n",
        "src/app.py": ("from src.pkg import helper\n\n\ndef use():\n    return helper()\n"),
    }
    patches = {target: _patch_text(target)}

    result = partition_diff(
        inventory=inventory,
        changed_paths=[ChangedPath("M", target)],
        patch_reader=_patch_reader(patches),
        source_reader=_source_reader(sources),
        limits=_limits(),
    )

    assert "src/app.py" in _slice_for(result, target).contextFiles
    gaps = "\n".join(result.coverage_gaps)
    assert "ambiguous Python module name 'src.pkg'" in gaps
    assert "src/pkg.py" in gaps
    assert "src/pkg/__init__.py" in gaps


@pytest.mark.parametrize("target", ["pkg/__init__.py", "pkg/sub.py"])
def test_from_pkg_import_sub_attaches_package_and_submodule(target: str) -> None:
    inventory = ("pkg/__init__.py", "pkg/sub.py", "app.py")
    sources = {
        "pkg/__init__.py": "VALUE = 1\n",
        "pkg/sub.py": "def run():\n    return 1\n",
        "app.py": "from pkg import sub\n\n\ndef use():\n    return sub.run()\n",
    }

    result = partition_diff(
        inventory=inventory,
        changed_paths=[ChangedPath("M", target)],
        patch_reader=_patch_reader({target: _patch_text(target)}),
        source_reader=_source_reader(sources),
        limits=_limits(),
    )

    assert "app.py" in _slice_for(result, target).contextFiles
    assert result.coverage_gaps == ()


def test_src_layout_package_import_still_resolves_without_suffix_guessing() -> None:
    inventory = ("src/pkg/__init__.py", "src/pkg/service.py", "app.py")
    sources = {
        "src/pkg/__init__.py": "VALUE = 1\n",
        "src/pkg/service.py": "def run():\n    return 1\n",
        "app.py": "import pkg.service\n\n\ndef use():\n    return pkg.service.run()\n",
    }

    result = partition_diff(
        inventory=inventory,
        changed_paths=[ChangedPath("M", "src/pkg/service.py")],
        patch_reader=_patch_reader({"src/pkg/service.py": _patch_text("src/pkg/service.py")}),
        source_reader=_source_reader(sources),
        limits=_limits(),
    )

    assert "app.py" in _slice_for(result, "src/pkg/service.py").contextFiles
    assert result.coverage_gaps == ()


def test_stdlib_import_is_not_linked_to_nested_internal_file() -> None:
    inventory = ("src/json.py", "app.py")
    sources = {
        "src/json.py": "def dumps(value):\n    return str(value)\n",
        "app.py": "import json\n\n\ndef dump(value):\n    return json.dumps(value)\n",
    }

    result = partition_diff(
        inventory=inventory,
        changed_paths=[ChangedPath("M", "src/json.py")],
        patch_reader=_patch_reader({"src/json.py": _patch_text("src/json.py")}),
        source_reader=_source_reader(sources),
        limits=_limits(),
    )

    assert _slice_for(result, "src/json.py").contextFiles == []
    gaps = "\n".join(result.coverage_gaps)
    assert "standard-library Python import 'json'" in gaps
    assert "src/json.py" in gaps
    assert "standard-library module was assumed" in gaps


def test_third_party_import_is_not_linked_to_nested_internal_file() -> None:
    inventory = ("src/billing/requests.py", "app.py")
    sources = {
        "src/billing/requests.py": "TIMEOUT = 1\n",
        "app.py": "import requests\n\n\ndef get(url):\n    return requests.get(url)\n",
    }

    result = partition_diff(
        inventory=inventory,
        changed_paths=[ChangedPath("M", "src/billing/requests.py")],
        patch_reader=_patch_reader(
            {"src/billing/requests.py": _patch_text("src/billing/requests.py")}
        ),
        source_reader=_source_reader(sources),
        limits=_limits(),
    )

    assert _slice_for(result, "src/billing/requests.py").contextFiles == []
    gaps = "\n".join(result.coverage_gaps)
    assert "absolute Python import 'requests'" in gaps
    assert "src/billing/requests.py" in gaps
    assert "third-party or unrelated" in gaps


def test_fixture_shadow_does_not_create_a_false_edge() -> None:
    inventory = ("src/billing/service.py", "tests/fixtures/src/billing/util.py")
    sources = {
        "src/billing/service.py": "from src.billing import util\n\n\ndef run():\n    return util\n",
        "tests/fixtures/src/billing/util.py": "def helper():\n    return 1\n",
    }

    result = partition_diff(
        inventory=inventory,
        changed_paths=[ChangedPath("M", "src/billing/service.py")],
        patch_reader=_patch_reader(
            {"src/billing/service.py": _patch_text("src/billing/service.py")}
        ),
        source_reader=_source_reader(sources),
        limits=_limits(),
    )

    assert _slice_for(result, "src/billing/service.py").contextFiles == []
    gaps = "\n".join(result.coverage_gaps)
    assert "src.billing.util" in gaps
    assert "tests/fixtures/src/billing/util.py" in gaps
    assert "not linked by suffix" in gaps


def test_diff_indexes_root_init_as_a_python_caller() -> None:
    inventory = ("__init__.py", "src/app.py")
    sources = {
        "__init__.py": "from src.app import f\n",
        "src/app.py": "def f():\n    return 1\n",
    }

    result = partition_diff(
        inventory=inventory,
        changed_paths=[ChangedPath("M", "src/app.py")],
        patch_reader=_patch_reader({"src/app.py": _patch_text("src/app.py")}),
        source_reader=_source_reader(sources),
        limits=_limits(),
    )

    assert "__init__.py" in _slice_for(result, "src/app.py").contextFiles
    assert result.coverage_gaps == ()


def test_diff_root_init_target_resolves_absolute_callees() -> None:
    inventory = ("__init__.py", "src/app.py")
    sources = {
        "__init__.py": "from src.app import f\n",
        "src/app.py": "def f():\n    return 1\n",
    }

    result = partition_diff(
        inventory=inventory,
        changed_paths=[ChangedPath("M", "__init__.py")],
        patch_reader=_patch_reader({"__init__.py": _patch_text("__init__.py")}),
        source_reader=_source_reader(sources),
        limits=_limits(),
    )

    assert "src/app.py" in _slice_for(result, "__init__.py").contextFiles
    gaps = "\n".join(result.coverage_gaps)
    assert "source was unavailable" not in gaps
    assert "could not be parsed" not in gaps


def test_diff_root_init_relative_import_records_a_coverage_gap() -> None:
    inventory = ("__init__.py", "src/app.py")
    sources = {
        "__init__.py": "from .missing import f\n",
        "src/app.py": "def f():\n    return 1\n",
    }

    result = partition_diff(
        inventory=inventory,
        changed_paths=[ChangedPath("M", "src/app.py")],
        patch_reader=_patch_reader({"src/app.py": _patch_text("src/app.py")}),
        source_reader=_source_reader(sources),
        limits=_limits(),
    )

    gaps = "\n".join(result.coverage_gaps)
    assert "__init__.py" in gaps
    assert "unresolved relative Python import" in gaps
    assert "escapes the repository package" in gaps


def test_surrogateescaped_latin1_source_is_decoded_with_pep263() -> None:
    raw = b"# coding: latin-1\nname = 'caf\xe9'\n"
    decoded = raw.decode("utf-8", errors="surrogateescape")
    inventory = ("src/latin.py", "app.py")
    sources = {
        "src/latin.py": decoded,
        "app.py": "from src.latin import name\n",
    }

    result = partition_diff(
        inventory=inventory,
        changed_paths=[ChangedPath("M", "src/latin.py")],
        patch_reader=_patch_reader({"src/latin.py": _patch_text("src/latin.py")}),
        source_reader=_source_reader(sources),
        limits=_limits(),
    )

    assert "app.py" in _slice_for(result, "src/latin.py").contextFiles
    assert result.coverage_gaps == ()


def test_undecodable_python_source_records_a_gap_instead_of_crashing() -> None:
    raw = b"name = '\xff'\n"
    decoded = raw.decode("utf-8", errors="surrogateescape")
    inventory = ("src/broken.py",)

    result = partition_diff(
        inventory=inventory,
        changed_paths=[ChangedPath("M", "src/broken.py")],
        patch_reader=_patch_reader({"src/broken.py": _patch_text("src/broken.py")}),
        source_reader=_source_reader({"src/broken.py": decoded}),
        limits=_limits(),
    )

    gaps = "\n".join(result.coverage_gaps)
    assert "src/broken.py" in gaps
    assert "could not be decoded using its declared encoding" in gaps
    assert result.slices[0].contextFiles == []


def test_unrecoverable_surrogate_source_records_a_gap() -> None:
    inventory = ("src/broken.py",)

    result = partition_diff(
        inventory=inventory,
        changed_paths=[ChangedPath("M", "src/broken.py")],
        patch_reader=_patch_reader({"src/broken.py": _patch_text("src/broken.py")}),
        source_reader=_source_reader({"src/broken.py": "name = '\ud800'\n"}),
        limits=_limits(),
    )

    gaps = "\n".join(result.coverage_gaps)
    assert "unrecoverable surrogate escapes" in gaps
    assert result.slices[0].contextFiles == []


def test_utf8_bom_source_still_contributes_caller_context() -> None:
    inventory = ("src/bom.py", "src/app.py")
    sources = {
        "src/bom.py": "\ufefffrom src.app import f\n",
        "src/app.py": "def f():\n    return 1\n",
    }

    result = partition_diff(
        inventory=inventory,
        changed_paths=[ChangedPath("M", "src/app.py")],
        patch_reader=_patch_reader({"src/app.py": _patch_text("src/app.py")}),
        source_reader=_source_reader(sources),
        limits=_limits(),
    )

    assert "src/bom.py" in _slice_for(result, "src/app.py").contextFiles
    assert result.coverage_gaps == ()


def test_bom_with_conflicting_non_utf8_cookie_records_a_gap() -> None:
    raw = b"\xef\xbb\xbf# coding: latin-1\nname = '\xe9'\n"
    decoded = raw.decode("utf-8", errors="surrogateescape")
    inventory = ("src/bom_conflict.py",)

    result = partition_diff(
        inventory=inventory,
        changed_paths=[ChangedPath("M", "src/bom_conflict.py")],
        patch_reader=_patch_reader({"src/bom_conflict.py": _patch_text("src/bom_conflict.py")}),
        source_reader=_source_reader({"src/bom_conflict.py": decoded}),
        limits=_limits(),
    )

    gaps = "\n".join(result.coverage_gaps)
    assert "src/bom_conflict.py" in gaps
    assert "could not be decoded using its declared encoding" in gaps


@pytest.mark.parametrize("root", ["src", "lib"])
@pytest.mark.parametrize(
    ("statement", "missing"),
    [
        ("from app.missing import run\n", "app.missing"),
        ("from app.sub.missing import run\n", "app.sub.missing"),
        ("import app.missing\n", "app.missing"),
    ],
)
def test_missing_source_root_internal_import_records_a_gap(
    root: str, statement: str, missing: str
) -> None:
    path = f"{root}/app/api.py"

    result = partition_diff(
        inventory=(path,),
        changed_paths=[ChangedPath("M", path)],
        patch_reader=_patch_reader({path: _patch_text(path)}),
        source_reader=_source_reader({path: statement}),
        limits=_limits(),
    )

    gaps = "\n".join(result.coverage_gaps)
    assert path in gaps
    assert missing in gaps
    assert "unresolved Python import" in gaps
    assert result.slices[0].contextFiles == []


def test_existing_source_root_sibling_import_resolves() -> None:
    inventory = ("src/app/api.py", "src/app/services.py")
    sources = {
        "src/app/api.py": "from app.services import run\n\n\ndef use():\n    return run()\n",
        "src/app/services.py": "def run():\n    return 1\n",
    }

    result = partition_diff(
        inventory=inventory,
        changed_paths=[ChangedPath("M", "src/app/api.py")],
        patch_reader=_patch_reader({"src/app/api.py": _patch_text("src/app/api.py")}),
        source_reader=_source_reader(sources),
        limits=_limits(),
    )

    assert "src/app/services.py" in _slice_for(result, "src/app/api.py").contextFiles
    assert result.coverage_gaps == ()


def test_context_budget_prioritizes_callers_over_changed_json_and_yaml() -> None:
    inventory = (
        "src/app/main.py",
        "src/app/a.py",
        "src/app/b.py",
        "src/app/c.py",
        "config/settings.yaml",
        "data/options.json",
    )
    changed = [
        ChangedPath("M", "src/app/main.py"),
        ChangedPath("M", "config/settings.yaml"),
        ChangedPath("M", "data/options.json"),
    ]
    patches = {entry.path: _patch_text(entry.path) for entry in changed}
    sources = {
        "src/app/main.py": (
            "from src.app.a import one\nfrom src.app.b import two\nfrom src.app.c import three\n"
        ),
        "src/app/a.py": "def one():\n    return 1\n",
        "src/app/b.py": "def two():\n    return 2\n",
        "src/app/c.py": "def three():\n    return 3\n",
    }

    result = partition_diff(
        inventory=inventory,
        changed_paths=changed,
        patch_reader=_patch_reader(patches),
        source_reader=_source_reader(sources),
        limits=_limits(context=2),
    )

    main_slice = _slice_for(result, "src/app/main.py")
    assert set(main_slice.contextFiles) == {"src/app/a.py", "src/app/b.py"}
    gaps = "\n".join(result.coverage_gaps)
    assert "context scope limit" in gaps
    assert "config/settings.yaml" in gaps
    assert "data/options.json" in gaps
    assert "One-hop callers/callees are attached before changed schema/config files" in gaps


def test_diff_records_unsupported_language_and_unresolved_python_edge_gaps() -> None:
    inventory = ("web/app.ts", "src/pkg/main.py")
    changed = [
        ChangedPath("M", "web/app.ts"),
        ChangedPath("M", "src/pkg/main.py"),
    ]
    patches = {
        "web/app.ts": _patch_text("web/app.ts"),
        "src/pkg/main.py": _patch_text("src/pkg/main.py"),
    }
    sources = {"src/pkg/main.py": "from .missing import helper\n"}

    result = partition_diff(
        inventory=inventory,
        changed_paths=changed,
        patch_reader=_patch_reader(patches),
        source_reader=_source_reader(sources),
        limits=_limits(),
    )

    gaps = "\n".join(result.coverage_gaps)
    assert "web/app.ts" in gaps
    assert "unsupported language" in gaps
    assert "src/pkg/main.py" in gaps
    assert "unresolved relative Python import" in gaps
    assert "src.pkg.missing" in gaps
    assert result.compliant is True


def test_diff_excludes_documented_binary_vendor_generated_and_lock_paths() -> None:
    inventory = ("src/app.py", "assets/logo.png", "vendor/lib.py", "dist/bundle.js")
    changed = [
        ChangedPath("M", "src/app.py"),
        ChangedPath("M", "assets/logo.png"),
        ChangedPath("M", "vendor/lib.py"),
        ChangedPath("M", "dist/bundle.js"),
        ChangedPath("M", "uv.lock"),
    ]
    patches = {
        "src/app.py": _patch_text("src/app.py"),
        "assets/logo.png": "",
        "vendor/lib.py": _patch_text("vendor/lib.py"),
        "dist/bundle.js": _patch_text("dist/bundle.js"),
        "uv.lock": _patch_text("uv.lock"),
    }

    result = partition_diff(
        inventory=inventory,
        changed_paths=changed,
        patch_reader=_patch_reader(patches),
        limits=_limits(),
    )

    assert _targets(result) == ["src/app.py"]
    rules = {item.path: item.rule for item in result.exclusions}
    assert rules["assets/logo.png"] == "binary"
    assert rules["vendor/lib.py"] == "vendor"
    assert rules["dist/bundle.js"] == "generated"
    assert rules["uv.lock"] == "lockfile"
    assert exclusion_reason("node_modules/pkg/index.js") == "vendor"
    assert exclusion_reason("src/app.py") is None


@pytest.mark.parametrize(
    "path",
    [
        "src/security.py",
        "src/changes.py",
        "src/authors.py",
        "src/user.mapping.py",
        "src/mapping.py",
        "src/roadmap.py",
        "src/user_mapper.py",
    ],
)
def test_source_files_are_not_misclassified_as_docs_or_generated(path: str) -> None:
    assert exclusion_reason(path) is None
    assert _is_doc_path(path) is False
    assert _subsystem(path)[0] == "domain"


def test_documentation_and_generated_classification_stays_conservative() -> None:
    assert _is_doc_path("README.md") is True
    assert _is_doc_path("security") is True
    assert _is_doc_path("docs/security.py") is True
    assert exclusion_reason("src/app.js.map") == "generated"
    assert exclusion_reason("src/feature.generated.py") == "generated"
    assert exclusion_reason("src/user.mapping.py") is None


def test_diff_no_changed_or_only_excluded_files_fails_explicitly() -> None:
    with pytest.raises(NoReviewableChanges):
        partition_diff(
            inventory=("src/app.py",),
            changed_paths=[],
            patch_reader=_patch_reader({}),
            limits=_limits(),
        )

    with pytest.raises(NoReviewableChanges):
        partition_diff(
            inventory=("src/app.py",),
            changed_paths=[ChangedPath("M", "assets/logo.png")],
            patch_reader=_patch_reader({"assets/logo.png": ""}),
            limits=_limits(),
        )


def test_diff_preserves_deleted_and_mode_only_changes() -> None:
    inventory = ("src/app/current.py",)
    changed = [
        ChangedPath("D", "src/app/removed.py"),
        ChangedPath("M", "scripts/tool.sh"),
    ]
    patches = {
        "src/app/removed.py": _patch_text("src/app/removed.py", "deleted file mode 100644\n-old\n"),
        "scripts/tool.sh": "",
    }

    result = partition_diff(
        inventory=inventory,
        changed_paths=changed,
        patch_reader=_patch_reader(patches),
        source_reader=_source_reader({}),
        limits=_limits(),
    )

    assert sorted(_targets(result)) == ["scripts/tool.sh", "src/app/removed.py"]
    assert _slice_for(result, "src/app/removed.py").diffPatch == patches["src/app/removed.py"]
    assert _slice_for(result, "scripts/tool.sh").diffPatch == ""
    assert "src/app/removed.py" in "\n".join(result.coverage_gaps)
    assert "source was unavailable" in "\n".join(result.coverage_gaps)


def test_diff_splits_slices_by_target_and_patch_limits() -> None:
    paths = [f"src/domain/file{index}.py" for index in range(5)]
    patches = {path: _patch_text(path) for path in paths}

    by_target = partition_diff(
        inventory=tuple(paths),
        changed_paths=[ChangedPath("M", path) for path in paths],
        patch_reader=_patch_reader(patches),
        limits=_limits(target=2),
    )
    assert [len(review_slice.targetFiles) for review_slice in by_target.slices] == [2, 2, 1]
    assert sorted(_targets(by_target)) == sorted(paths)
    for review_slice in by_target.slices:
        expected_patch = "".join(patches[path] for path in review_slice.targetFiles)
        assert review_slice.diffPatch == expected_patch

    small_patches = {path: "0123456789" for path in paths}
    by_patch = partition_diff(
        inventory=tuple(paths),
        changed_paths=[ChangedPath("M", path) for path in paths],
        patch_reader=_patch_reader(small_patches),
        limits=_limits(target=5, patch=12),
    )
    assert [len(review_slice.targetFiles) for review_slice in by_patch.slices] == [1, 1, 1, 1, 1]
    assert by_patch.compliant is True


def test_diff_oversized_single_file_is_reported_not_claimed_compliant() -> None:
    path = "src/very/large.py"
    patch = "diff --git a/large b/large\n" + ("+line\n" * 20)

    result = partition_diff(
        inventory=(path,),
        changed_paths=[ChangedPath("M", path)],
        patch_reader=_patch_reader({path: patch}),
        limits=_limits(patch=10),
    )

    assert result.oversized_files == (path,)
    assert result.compliant is False
    assert len(result.slices) == 1
    assert result.slices[0].targetFiles == [path]
    assert "oversized single-file patch" in "\n".join(result.coverage_gaps)
    assert "not claimed compliant" in "\n".join(result.coverage_gaps)


def test_diff_context_limit_is_enforced_and_reported() -> None:
    inventory = (
        "src/app/main.py",
        "src/app/a.py",
        "src/app/b.py",
        "src/app/c.py",
    )
    sources = {
        "src/app/main.py": (
            "from src.app.a import one\nfrom src.app.b import two\nfrom src.app.c import three\n"
        ),
        "src/app/a.py": "def one():\n    return 1\n",
        "src/app/b.py": "def two():\n    return 2\n",
        "src/app/c.py": "def three():\n    return 3\n",
    }

    result = partition_diff(
        inventory=inventory,
        changed_paths=[ChangedPath("M", "src/app/main.py")],
        patch_reader=_patch_reader({"src/app/main.py": "diff --git a/main b/main\n-old\n+new\n"}),
        source_reader=_source_reader(sources),
        limits=_limits(context=2),
    )

    assert len(result.slices) == 1
    assert len(result.slices[0].contextFiles) == 2
    gaps = "\n".join(result.coverage_gaps)
    assert "context scope limit" in gaps
    assert "src/app/c.py" in gaps


def test_diff_preserves_spaces_and_unicode_in_paths_and_patches() -> None:
    path = "src/dir with space/naïve file.py"
    patch = f"diff --git a/{path} b/{path}\n-old\n+new\n"

    result = partition_diff(
        inventory=(path,),
        changed_paths=[ChangedPath("M", path)],
        patch_reader=_patch_reader({path: patch}),
        limits=_limits(),
    )

    assert result.slices[0].targetFiles == [path]
    assert result.slices[0].diffPatch == patch


def test_diff_ordering_and_ids_are_deterministic() -> None:
    changed = [
        ChangedPath("M", "src/zeta/z.py"),
        ChangedPath("M", "src/alpha/a.py"),
    ]
    patches = {entry.path: _patch_text(entry.path) for entry in changed}

    first = partition_diff(
        inventory=tuple(entry.path for entry in changed),
        changed_paths=changed,
        patch_reader=_patch_reader(patches),
        limits=_limits(),
    )
    second = partition_diff(
        inventory=tuple(entry.path for entry in changed),
        changed_paths=list(reversed(changed)),
        patch_reader=_patch_reader(patches),
        limits=_limits(),
    )

    assert [review_slice.sliceId for review_slice in first.slices] == [
        review_slice.sliceId for review_slice in second.slices
    ]
    assert [review_slice.targetFiles for review_slice in first.slices] == [
        review_slice.targetFiles for review_slice in second.slices
    ]
    assert first.slices[0].targetFiles == ["src/alpha/a.py"]


def test_cold_partition_is_non_overlapping_and_covers_every_reviewable_file() -> None:
    inventory = (
        "src/billing/service.py",
        "src/billing/refs.py",
        "src/users/service.py",
        "db/migrations/001.sql",
        "jobs/worker.py",
        "infra/main.tf",
        "tests/test_billing.py",
        "docs/readme.md",
        "assets/logo.png",
        "vendor/lib.py",
        "dist/bundle.js",
        "uv.lock",
    )

    result = partition_cold(inventory=inventory, limits=_limits(target=1))

    expected = {
        "src/billing/service.py",
        "src/billing/refs.py",
        "src/users/service.py",
        "db/migrations/001.sql",
        "jobs/worker.py",
        "infra/main.tf",
        "tests/test_billing.py",
        "docs/readme.md",
    }
    assert set(_targets(result)) == expected
    assert len(_targets(result)) == len(set(_targets(result)))
    assert result.target_files == tuple(sorted(expected, key=lambda path: path.encode("utf-8")))
    assert all(len(review_slice.targetFiles) <= 1 for review_slice in result.slices)
    assert {item.rule for item in result.exclusions} == {
        "binary",
        "vendor",
        "generated",
        "lockfile",
    }
    assert result.coverage_gaps == ()
    assert result.oversized_files == ()
    assert result.compliant is True


def test_cold_partition_splits_large_subsystems_and_is_deterministic() -> None:
    inventory = tuple(f"src/domain/file{index}.py" for index in range(5))
    limits = _limits(target=2)

    first = partition_cold(inventory=inventory, limits=limits)
    second = partition_cold(inventory=inventory, limits=limits)

    assert [len(review_slice.targetFiles) for review_slice in first.slices] == [2, 2, 1]
    assert [review_slice.to_contract_dict() for review_slice in first.slices] == [
        review_slice.to_contract_dict() for review_slice in second.slices
    ]
    assert first.slices[0].sliceId == "slice-01-domain-domain"
    assert first.slices[-1].sliceId == "slice-03-domain-domain"
    assert all(review_slice.diffPatch is None for review_slice in first.slices)
    assert all(review_slice.contextFiles == [] for review_slice in first.slices)


def test_cold_no_reviewable_files_fails_explicitly() -> None:
    with pytest.raises(NoReviewableChanges):
        partition_cold(inventory=(), limits=_limits())
    with pytest.raises(NoReviewableChanges):
        partition_cold(inventory=("assets/logo.png", "uv.lock"), limits=_limits())


def test_partition_dispatches_by_mode_and_rejects_cross_mode_inputs() -> None:
    changed = [ChangedPath("M", "src/app.py")]
    patch_reader = _patch_reader({"src/app.py": "diff --git a/app b/app\n-old\n+new\n"})

    with pytest.raises(ValueError):
        partition_slices(mode="diff", inventory=("src/app.py",), limits=_limits())
    with pytest.raises(ValueError):
        partition_slices(
            mode="cold_repo",
            inventory=("src/app.py",),
            limits=_limits(),
            changed_paths=changed,
        )

    diff = partition_slices(
        mode="diff",
        inventory=("src/app.py",),
        limits=_limits(),
        changed_paths=changed,
        patch_reader=patch_reader,
    )
    cold = partition_slices(mode="cold_repo", inventory=("src/app.py",), limits=_limits())
    assert diff.mode == "diff"
    assert cold.mode == "cold_repo"
