import json
from pathlib import Path

from jsonschema import Draft202012Validator

from cleanroom.manifest import validate_manifest_dict

ROOT = Path(__file__).resolve().parents[1]

VALID_MANIFEST = {
    "specVersion": "v1alpha1",
    "name": "schema-test",
    "profiles": {
        "local": {
            "engine": "duckdb",
            "mode": "hermetic",
            "network": "none",
            "auth": "none",
        }
    },
}


def test_packaged_schema_matches_spec_byte_for_byte() -> None:
    spec = ROOT / "spec" / "cleanroom.schema.json"
    packaged = ROOT / "src" / "cleanroom" / "cleanroom.schema.json"
    assert packaged.read_bytes() == spec.read_bytes()


def test_schema_is_valid_draft_2020_12() -> None:
    schema = json.loads((ROOT / "spec" / "cleanroom.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)


def test_inline_valid_manifest_passes_schema() -> None:
    assert validate_manifest_dict(VALID_MANIFEST) == []


def test_inline_invalid_manifest_reports_structured_errors() -> None:
    invalid = {
        "specVersion": "v1alpha1",
        "name": "INVALID NAME",
        "unexpected": True,
        "profiles": {"local": {"engine": "not-an-engine", "mode": "hermetic"}},
    }
    errors = validate_manifest_dict(invalid)
    assert any(error.startswith("$.name:") for error in errors)
    assert any(error.startswith("$.unexpected:") for error in errors)
    assert any(error.startswith("$.profiles.local.engine:") for error in errors)


def test_example_manifests_validate_when_present() -> None:
    import yaml

    for example in sorted((ROOT / "examples").glob("*/cleanroom.yaml")):
        data = yaml.safe_load(example.read_text(encoding="utf-8"))
        assert validate_manifest_dict(data) == [], str(example)
