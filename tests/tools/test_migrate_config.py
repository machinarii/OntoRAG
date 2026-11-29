"""Offline configuration migration: strict copies, failure recovery, no services."""

import asyncio
import copy
import json

import pytest

from ontorag.configuration import FileLease
from ontorag.configuration_storage import ConfigurationError, read_json, write_json
from ontorag.tools import migrate_config as migration

UUID = "2d20180c-3b09-4d88-806d-c21030ff83d6"
IDENTITY = {"uuid": UUID}
ROWS = {
    "$identity": IDENTITY,
    'workspace:"alpha":embedding:chunks': {
        "schema": 1,
        "model": "synthetic-embedding",
        "dimension": 3,
        "input_policy": "plain-v1",
    },
    'workspace:"beta":embedding:entities': {
        "schema": 1,
        "model": "synthetic-embedding",
        "dimension": 3,
        "input_policy": "plain-v1",
    },
}


@pytest.fixture
def install_stores(tmp_path, monkeypatch):
    def install(source="JsonKVStorage", target="PGKVStorage", target_rows=None):
        anchor = {"schema": 1, "backend": source, "uuid": UUID}
        write_json(tmp_path / "config_storage_anchor.json", anchor)
        state = {source: copy.deepcopy(ROWS), target: copy.deepcopy(target_rows or {})}
        events = []

        class Store:
            def __init__(self, backend, working_dir):
                assert working_dir == str(tmp_path)
                self.backend = backend

            async def initialize(self):
                events.append((self.backend, "initialize"))

            async def finalize(self):
                events.append((self.backend, "finalize"))

            async def get(self, key):
                return copy.deepcopy(state[self.backend].get(key))

            async def all_rows(self):
                events.append((self.backend, "all_rows"))
                return copy.deepcopy(state[self.backend])

            async def put(self, key, value):
                events.append((self.backend, "put", key))
                state[self.backend][key] = copy.deepcopy(value)

        monkeypatch.setattr(migration, "ConfigurationStorage", Store)
        return anchor, state, events, Store

    return install


def run(tmp_path, target):
    return asyncio.run(migration.migrate_configuration(str(tmp_path), target))


@pytest.mark.parametrize(
    "database", ["PGKVStorage", "MongoKVStorage", "OpenSearchKVStorage"]
)
@pytest.mark.parametrize("reverse", [False, True])
def test_complete_copy_switches_anchor_last_and_preserves_source(
    tmp_path, install_stores, monkeypatch, database, reverse
):
    source, target = (
        (database, "JsonKVStorage") if reverse else ("JsonKVStorage", database)
    )
    anchor, state, events, _ = install_stores(source, target)
    original_write = migration.write_json

    def write(path, value):
        assert state[source] == state[target] == ROWS
        assert read_json(path) == anchor
        events.append(("anchor", "switch"))
        original_write(path, value)

    monkeypatch.setattr(migration, "write_json", write)
    assert run(tmp_path, target) == len(ROWS)
    assert state[source] == state[target] == ROWS
    assert read_json(tmp_path / "config_storage_anchor.json") == {
        **anchor,
        "backend": target,
    }
    assert (target, "put", "$identity") in events
    assert events[-2:] == [(target, "finalize"), (source, "finalize")]


@pytest.mark.parametrize(
    "target_rows",
    [
        {"$identity": {"uuid": "different"}},
        {**ROWS, "unexpected-row": {}},
        {**ROWS, 'workspace:"alpha":embedding:chunks': {"model": "different"}},
        {"unattributed-row": {}},
    ],
)
@pytest.mark.parametrize(
    "source,target",
    [
        ("JsonKVStorage", "PGKVStorage"),
        ("PGKVStorage", "JsonKVStorage"),
    ],
)
def test_refuses_unrelated_target_without_overwriting(
    tmp_path, install_stores, target_rows, source, target
):
    anchor, state, events, _ = install_stores(source, target, target_rows)
    before = copy.deepcopy(state)
    with pytest.raises(ConfigurationError, match="Target configuration contains"):
        run(tmp_path, target)
    assert state == before
    assert not any(event[1] == "put" for event in events)
    assert read_json(tmp_path / "config_storage_anchor.json") == anchor


@pytest.mark.parametrize("target_rows", [{"$identity": IDENTITY}, ROWS])
def test_resumes_only_exact_matching_rows(tmp_path, install_stores, target_rows):
    _, state, events, _ = install_stores(target_rows=target_rows)
    assert run(tmp_path, "PGKVStorage") == len(ROWS)
    assert state["PGKVStorage"] == ROWS
    assert not any(event[1] == "put" and event[2] in target_rows for event in events)


@pytest.mark.parametrize(
    "identity", [None, {"uuid": "wrong"}, {**IDENTITY, "extra": True}]
)
def test_bad_source_identity_refused_before_target_initialization(
    tmp_path, install_stores, identity
):
    anchor, state, events, _ = install_stores()
    if identity is None:
        del state["JsonKVStorage"]["$identity"]
    else:
        state["JsonKVStorage"]["$identity"] = identity
    with pytest.raises(ConfigurationError, match="Source identity"):
        run(tmp_path, "PGKVStorage")
    assert not any(event[0] == "PGKVStorage" for event in events)
    assert read_json(tmp_path / "config_storage_anchor.json") == anchor


def test_active_server_lock_refuses_migration(tmp_path, install_stores):
    anchor, _, events, _ = install_stores()
    running = FileLease(tmp_path / ".ontorag_configuration.lock", shared=True)
    running.acquire()
    try:
        with pytest.raises(ConfigurationError, match="in use"):
            run(tmp_path, "PGKVStorage")
        assert events == []
        assert read_json(tmp_path / "config_storage_anchor.json") == anchor
    finally:
        running.close()
    assert run(tmp_path, "PGKVStorage") == len(ROWS)


@pytest.mark.parametrize(
    "failure", [RuntimeError("synthetic failure"), asyncio.CancelledError()]
)
def test_failure_and_cancellation_keep_anchor_and_allow_resuming(
    tmp_path, install_stores, monkeypatch, failure
):
    anchor, state, events, store = install_stores()
    original = store.put

    async def fail_after_identity(self, key, value):
        if key != "$identity":
            raise failure
        await original(self, key, value)

    monkeypatch.setattr(store, "put", fail_after_identity)
    with pytest.raises(type(failure)):
        run(tmp_path, "PGKVStorage")
    assert state["JsonKVStorage"] == ROWS
    assert state["PGKVStorage"] == {"$identity": IDENTITY}
    assert read_json(tmp_path / "config_storage_anchor.json") == anchor
    assert events[-2:] == [("PGKVStorage", "finalize"), ("JsonKVStorage", "finalize")]
    monkeypatch.setattr(store, "put", original)
    assert run(tmp_path, "PGKVStorage") == len(ROWS)


def test_incomplete_target_verification_never_switches_anchor(
    tmp_path, install_stores, monkeypatch
):
    anchor, state, _, store = install_stores()
    original = store.put

    async def lose_data(self, key, value):
        if key == "$identity":
            await original(self, key, value)

    monkeypatch.setattr(store, "put", lose_data)
    with pytest.raises(ConfigurationError, match="verification failed"):
        run(tmp_path, "PGKVStorage")
    assert state["JsonKVStorage"] == ROWS
    assert read_json(tmp_path / "config_storage_anchor.json") == anchor


def test_source_change_during_copy_refuses_switch(
    tmp_path, install_stores, monkeypatch
):
    anchor, state, _, store = install_stores()
    original = store.put

    async def change_source(self, key, value):
        await original(self, key, value)
        state["JsonKVStorage"]["concurrent-row"] = {}

    monkeypatch.setattr(store, "put", change_source)
    with pytest.raises(ConfigurationError, match="Source configuration changed"):
        run(tmp_path, "PGKVStorage")
    assert read_json(tmp_path / "config_storage_anchor.json") == anchor


@pytest.mark.parametrize(
    "anchor",
    [
        {},
        {"schema": 1, "backend": "RedisKVStorage", "uuid": UUID},
        {"schema": True, "backend": "JsonKVStorage", "uuid": UUID},
        {"schema": 1, "backend": "JsonKVStorage", "uuid": UUID, "extra": True},
    ],
)
def test_malformed_anchor_refused_before_any_backend_access(
    tmp_path, install_stores, anchor
):
    _, _, events, _ = install_stores()
    (tmp_path / "config_storage_anchor.json").write_text(json.dumps(anchor))
    with pytest.raises(ConfigurationError):
        run(tmp_path, "PGKVStorage")
    assert events == []


def test_cleanup_failure_does_not_hide_original_failure_or_leak_lock(
    tmp_path, install_stores, monkeypatch
):
    _, state, events, store = install_stores()
    state["JsonKVStorage"].pop("$identity")

    async def bad_finalize(self):
        events.append((self.backend, "finalize"))
        raise RuntimeError("cleanup unavailable")

    monkeypatch.setattr(store, "finalize", bad_finalize)
    with pytest.raises(ConfigurationError, match="Source identity"):
        run(tmp_path, "PGKVStorage")
    lease = FileLease(tmp_path / ".ontorag_configuration.lock", reuse=False)
    lease.acquire()
    lease.close()


def test_cli_does_not_print_backend_exception_details(tmp_path, monkeypatch, capsys):
    async def failed(*_args):
        raise RuntimeError("synthetic private connection details")

    monkeypatch.setattr(migration, "migrate_configuration", failed)
    assert (
        migration.main(
            ["--working-dir", str(tmp_path), "--target-backend", "PGKVStorage"]
        )
        == 1
    )
    assert "synthetic private" not in capsys.readouterr().err


def test_boolean_value_cannot_impersonate_numeric_configuration(
    tmp_path, install_stores
):
    anchor, state, events, _ = install_stores(target_rows=ROWS)
    key = 'workspace:"alpha":embedding:chunks'
    state["JsonKVStorage"][key]["dimension"] = 1
    state["PGKVStorage"][key]["dimension"] = True
    with pytest.raises(ConfigurationError, match="Target configuration contains"):
        run(tmp_path, "PGKVStorage")
    assert not any(event[1] == "put" for event in events)
    assert read_json(tmp_path / "config_storage_anchor.json") == anchor


def test_export_failure_never_initializes_target(tmp_path, install_stores, monkeypatch):
    anchor, _, events, store = install_stores()

    async def incomplete(self):
        raise ConfigurationError("Incomplete configuration export")

    monkeypatch.setattr(store, "all_rows", incomplete)
    with pytest.raises(ConfigurationError, match="Incomplete"):
        run(tmp_path, "PGKVStorage")
    assert not any(event[0] == "PGKVStorage" for event in events)
    assert read_json(tmp_path / "config_storage_anchor.json") == anchor


def test_anchor_write_failure_keeps_source_and_verified_copy(
    tmp_path, install_stores, monkeypatch
):
    anchor, state, _, _ = install_stores()

    def fail_write(*_args):
        raise OSError("synthetic disk failure before replace")

    monkeypatch.setattr(migration, "write_json", fail_write)
    with pytest.raises(OSError):
        run(tmp_path, "PGKVStorage")
    assert read_json(tmp_path / "config_storage_anchor.json") == anchor
    assert state["JsonKVStorage"] == state["PGKVStorage"] == ROWS
