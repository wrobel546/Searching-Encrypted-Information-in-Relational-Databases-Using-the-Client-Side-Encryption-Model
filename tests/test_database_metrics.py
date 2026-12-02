import hashlib
import json
import os
from contextlib import nullcontext
from itertools import count

import pytest

from cse_benchmark import database_metrics
from cse_benchmark.benchmark import BenchmarkError, isolated_benchmark_schema
from cse_benchmark.data import (
    SearchQuery,
    SyntheticDataset,
    generate_dataset,
    save_dataset,
)
from cse_benchmark.db import connect
from cse_benchmark.keys import KeySet
from cse_benchmark.models import Contact


KEYS = KeySet(encryption_key=b"a" * 32, index_key=b"b" * 32)


def test_loading_clock_excludes_schema_creation_and_analyze(monkeypatch):
    events = []

    class FakeConnection:
        def transaction(self):
            return nullcontext()

        def execute(self, statement):
            events.append(statement)

    for name in (
        "create_plaintext_schema",
        "create_encrypted_scan_schema",
        "create_blind_index_schema",
        "replace_plaintext_contacts",
        "replace_encrypted_contacts",
        "replace_blind_index_contacts",
    ):
        monkeypatch.setattr(
            database_metrics,
            name,
            lambda *args, name=name: events.append(name),
        )

    def clock():
        events.append("clock")
        return next(ticks)

    ticks = count(start=0, step=10)
    result = database_metrics.load_and_measure(
        FakeConnection(), [], KEYS, clock=clock
    )

    assert result == {
        "A_plaintext": 10,
        "B_encrypted_scan": 10,
        "C_blind_index": 10,
    }
    assert events[:3] == [
        "create_plaintext_schema",
        "create_encrypted_scan_schema",
        "create_blind_index_schema",
    ]
    assert events[3:12] == [
        "clock", "replace_plaintext_contacts", "clock",
        "clock", "replace_encrypted_contacts", "clock",
        "clock", "replace_blind_index_contacts", "clock",
    ]
    assert events[12:] == [
        "ANALYZE contacts_plaintext",
        "ANALYZE contacts_encrypted_scan",
        "ANALYZE contacts_blind_index",
    ]


def test_query_plans_use_search_predicates_and_one_full_scan(monkeypatch):
    calls = []

    def fake_explain(connection, statement, parameters=()):
        calls.append((statement, parameters))
        return {"Plan": {"Node Type": "Seq Scan"}}

    monkeypatch.setattr(database_metrics, "explain_query", fake_explain)
    queries = [
        SearchQuery(category="zero", surname="Nieobecny", expected_ids=[]),
        SearchQuery(category="many", surname="  NOWAK  ", expected_ids=[1]),
    ]

    plans = database_metrics.collect_query_plans(object(), queries, KEYS)

    assert set(plans["A_plaintext"]) == {"zero", "many"}
    assert set(plans["C_blind_index"]) == {"zero", "many"}
    assert set(plans["B_encrypted_scan"]) == {"all_rows"}
    assert len(calls) == 5
    assert "surname_normalized = %s" in calls[2][0]
    assert calls[2][1] == ("nowak",)
    assert "surname_token = %s" in calls[3][0]
    assert isinstance(calls[3][1][0], bytes)
    assert "WHERE" not in calls[4][0]


def test_report_uses_verified_scenario_and_does_not_overwrite(
    tmp_path, monkeypatch
):
    dataset = SyntheticDataset(
        seed=42,
        distribution="uniform",
        contacts=[Contact(id=1, surname="Nowak", email="a@example.com")],
        queries=[SearchQuery("one", "Nowak", [1])],
    )
    dataset_path = tmp_path / "uniform_1_seed42.json"
    save_dataset(dataset, dataset_path)
    digest = hashlib.sha256(dataset_path.read_bytes()).hexdigest()
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps({
        "scenario_version": 1,
        "scenarios": [{
            "name": "uniform_1_seed42",
            "count": 1,
            "distribution": "uniform",
            "seed": 42,
            "file": dataset_path.name,
            "sha256": digest,
        }],
    }), encoding="utf-8")

    seen = []
    monkeypatch.setattr(
        database_metrics, "isolated_benchmark_schema",
        lambda connection: nullcontext("test_schema"),
    )
    monkeypatch.setattr(
        database_metrics, "load_and_measure",
        lambda connection, contacts, keys: seen.append(contacts) or {"A_plaintext": 12},
    )
    monkeypatch.setattr(
        database_metrics, "collect_storage",
        lambda connection: {"A_plaintext": {"total_bytes": 8192}},
    )
    monkeypatch.setattr(
        database_metrics, "collect_query_plans",
        lambda connection, queries, keys: {"A_plaintext": {"one": {"Plan": {}}}},
    )

    output_path = tmp_path / "results" / "metrics.json"
    database_metrics.collect_database_metrics(
        object(), KEYS, manifest_path, output_path,
        selected_scenarios={"uniform_1_seed42"},
    )
    report = json.loads(output_path.read_text(encoding="utf-8"))

    assert seen == [dataset.contacts]
    assert report["scenario_version"] == 1
    assert report["scenarios"][0]["dataset_sha256"] == digest
    assert report["scenarios"][0]["loading_ns"] == {"A_plaintext": 12}
    assert report["scenarios"][0]["storage"]["A_plaintext"]["total_bytes"] == 8192

    with pytest.raises(FileExistsError):
        database_metrics.collect_database_metrics(
            object(), KEYS, manifest_path, output_path,
        )
    with pytest.raises(BenchmarkError, match="Nieznane scenariusze"):
        database_metrics.collect_database_metrics(
            object(), KEYS, manifest_path, tmp_path / "new.json",
            selected_scenarios={"missing"},
        )


@pytest.mark.integration
@pytest.mark.skipif(
    os.environ.get("CSE_TEST_DB") != "1",
    reason="Set CSE_TEST_DB=1 to test a running PostgreSQL database",
)
def test_postgresql_storage_and_explain_plans():
    dataset = generate_dataset(count=100, seed=42, distribution="uniform")

    with connect() as connection:
        connection.autocommit = True
        with isolated_benchmark_schema(connection):
            loading = database_metrics.load_and_measure(
                connection, dataset.contacts, KEYS
            )
            storage = database_metrics.collect_storage(connection)
            plans = database_metrics.collect_query_plans(
                connection, dataset.queries, KEYS
            )

    assert all(value > 0 for value in loading.values())
    assert set(storage) == set(database_metrics.TABLES)
    assert all(value["total_bytes"] > 0 for value in storage.values())
    assert all("Plan" in plan for group in plans.values() for plan in group.values())
