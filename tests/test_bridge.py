from __future__ import annotations

from pathlib import Path

import pytest

from glovebox.bridge import (
    DEFAULT_PROTECTED_PATHS,
    _glob_match,
    extract_patch_paths,
    verify_patch_scope,
)

MULTI_FILE_PATCH = """diff --git a/models/stg_orders.sql b/models/stg_orders.sql
index 1111111..2222222 100644
--- a/models/stg_orders.sql
+++ b/models/stg_orders.sql
@@ -1 +1 @@
-select 1
+select 2
diff --git a/tests/test_a.py b/tests/test_a.py
new file mode 100644
index 0000000..3333333
--- /dev/null
+++ b/tests/test_a.py
@@ -0,0 +1 @@
+def test_a(): pass
diff --git a/old.sql b/old.sql
deleted file mode 100644
index 4444444..0000000
--- a/old.sql
+++ /dev/null
@@ -1 +0,0 @@
-select 0
"""


def test_extract_patch_paths_handles_additions_deletions_and_multiple_files() -> None:
    assert extract_patch_paths(MULTI_FILE_PATCH) == [
        "models/stg_orders.sql",
        "old.sql",
        "tests/test_a.py",
    ]


def test_extract_patch_paths_handles_renames_and_copies() -> None:
    patch = """diff --git a/models/old_name.sql b/models/new_name.sql
similarity index 90%
rename from models/old_name.sql
rename to models/new_name.sql
diff --git a/models/base.sql b/models/copy.sql
similarity index 100%
copy from models/base.sql
copy to models/copy.sql
"""
    assert extract_patch_paths(patch) == [
        "models/base.sql",
        "models/copy.sql",
        "models/new_name.sql",
        "models/old_name.sql",
    ]


def test_extract_patch_paths_handles_quoted_paths() -> None:
    patch = 'diff --git "a/models/file with space.sql" "b/models/file with space.sql"\n'
    assert extract_patch_paths(patch) == ["models/file with space.sql"]


def test_extract_patch_paths_rejects_traversal() -> None:
    patch = """diff --git a/../etc/passwd b/../etc/passwd
--- a/../etc/passwd
+++ b/../etc/passwd
"""
    with pytest.raises(ValueError, match="traversal"):
        extract_patch_paths(patch)


def test_glob_match_recursive_and_segment_semantics() -> None:
    assert _glob_match(".github/workflows/ci.yml", ".github/workflows/**")
    assert _glob_match(".github/workflows/nested/a.yml", ".github/workflows/**")
    assert _glob_match("docker/Dockerfile", "docker/**")
    assert _glob_match("docker/sub/x.sh", "docker/**")
    assert _glob_match("models/stg_orders.sql", "models/**")
    assert _glob_match("models/marts/fct_orders.sql", "models/**")
    assert _glob_match("models/foo.sql", "models")
    assert _glob_match("models/a/b.sql", "models/")
    assert _glob_match("glovebox.yaml", "**/glovebox.yaml")
    assert _glob_match("nested/glovebox.yaml", "**/glovebox.yaml")
    assert _glob_match("a/b.txt", "**/b.txt")
    assert _glob_match("b.txt", "**/b.txt")
    assert _glob_match("x/ab.sql", "x/*.sql")
    assert not _glob_match("x/nested/ab.sql", "x/*.sql")
    assert _glob_match("x/a.sql", "x/?.sql")
    assert not _glob_match("x/ab.sql", "x/?.sql")


def test_default_protected_paths_block_sensitive_files() -> None:
    verdict = verify_patch_scope(
        [
            ".github/workflows/ci.yml",
            ".git/hooks/pre-commit",
            "glovebox.yaml",
            "docker/Dockerfile",
            "models/stg_orders.sql",
        ]
    )
    assert not verdict.passed
    assert verdict.protected_violations == [
        ".git/hooks/pre-commit",
        ".github/workflows/ci.yml",
        "docker/Dockerfile",
        "glovebox.yaml",
    ]
    assert DEFAULT_PROTECTED_PATHS == (
        ".github/workflows/**",
        ".git/hooks/**",
        "glovebox.yaml",
        "docker/**",
    )


def test_allow_protected_paths_overrides_only_matching_paths() -> None:
    verdict = verify_patch_scope(
        ["glovebox.yaml", ".github/workflows/ci.yml"],
        allow_protected_paths=["glovebox.yaml"],
    )
    assert not verdict.passed
    assert verdict.protected_violations == [".github/workflows/ci.yml"]
    assert "glovebox.yaml" not in verdict.protected_violations


def test_writable_paths_allow_matching_prefixes_and_globs() -> None:
    verdict = verify_patch_scope(
        ["models/stg_orders.sql", "tests/test_a.py", "scripts/deploy.sh"],
        writable_paths=["/workspace/models", "tests/**"],
    )
    assert not verdict.passed
    assert verdict.outside_writable_paths == ["scripts/deploy.sh"]

    allowed = verify_patch_scope(
        ["models/stg_orders.sql", "tests/test_a.py"],
        writable_paths=["/workspace/models", "tests/**"],
    )
    assert allowed.passed


def test_workspace_writable_still_blocks_default_protected_paths() -> None:
    verdict = verify_patch_scope(
        ["models/stg_orders.sql", ".github/workflows/ci.yml"],
        writable_paths=["/workspace"],
    )
    assert not verdict.passed
    assert verdict.outside_writable_paths == []
    assert verdict.protected_violations == [".github/workflows/ci.yml"]

    allowed = verify_patch_scope(["models/stg_orders.sql"], writable_paths=["/workspace"])
    assert allowed.passed


def test_custom_protected_paths_can_replace_defaults() -> None:
    verdict = verify_patch_scope(
        ["glovebox.yaml", "secrets/prod.env"],
        use_default_protected=False,
        protected_paths=["secrets/**"],
    )
    assert not verdict.passed
    assert verdict.protected_violations == ["secrets/prod.env"]

    allowed = verify_patch_scope(["glovebox.yaml"], use_default_protected=False)
    assert allowed.passed


def test_verify_patch_scope_accepts_patch_text_path_objects_and_single_paths(
    tmp_path: Path,
) -> None:
    from_text = verify_patch_scope(MULTI_FILE_PATCH, writable_paths=["/workspace"])
    assert from_text.passed
    assert from_text.changed_paths == [
        "models/stg_orders.sql",
        "old.sql",
        "tests/test_a.py",
    ]

    patch_file = tmp_path / "change.patch"
    patch_file.write_text(MULTI_FILE_PATCH, encoding="utf-8")
    from_path = verify_patch_scope(patch_file, writable_paths=["/workspace"])
    assert from_path.passed
    assert from_path.changed_paths == from_text.changed_paths

    single = verify_patch_scope("models/stg_orders.sql")
    assert single.passed
    assert single.changed_paths == ["models/stg_orders.sql"]

    missing = verify_patch_scope(tmp_path / "missing.patch")
    assert not missing.passed
    assert "Could not read patch file" in missing.errors[0]


def test_sequence_paths_report_unsafe_paths_as_errors() -> None:
    verdict = verify_patch_scope(["models/ok.sql", "../escape.sql"])
    assert not verdict.passed
    assert verdict.changed_paths == ["models/ok.sql"]
    assert any("traversal" in error for error in verdict.errors)
