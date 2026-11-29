"""Corrupt success markers must cause a cache miss, not a permanent parse failure."""

import json

import pytest

from ontorag.parser.external._manifest import load_manifest, MANIFEST_FILENAME


@pytest.mark.parametrize(
    "field,value",
    [
        ("critical_file", "not an object"),
        ("critical_file", [1]),
        ("source_size_bytes", float("inf")),
        ("total_size_bytes", float("-inf")),
        ("critical_file", {"path": "x", "size": float("inf")}),
        ("files", [{"path": "x", "size": float("inf")}]),
    ],
)
def test_malformed_manifest_is_stale(tmp_path, field, value):
    payload = {"version": "1.0", "engine": "docling", field: value}
    (tmp_path / MANIFEST_FILENAME).write_text(json.dumps(payload))
    assert load_manifest(tmp_path, expected_engine="docling") is None


def test_invalid_utf8_manifest_is_stale(tmp_path):
    (tmp_path / MANIFEST_FILENAME).write_bytes(b"\xff")
    assert load_manifest(tmp_path, expected_engine="docling") is None
