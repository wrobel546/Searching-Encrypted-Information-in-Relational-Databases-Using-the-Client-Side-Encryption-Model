"""Database storage, load, and SQL plan measurements.

These metrics are collected separately from the end-to-end search benchmark.
"""

import json
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg

from .benchmark import (
    BenchmarkError,
    isolated_benchmark_schema,
    load_benchmark_manifest,
    load_verified_dataset,
)
from .crypto import surname_token
from .data import SearchQuery
from .db import (
    create_blind_index_schema,
    create_encrypted_scan_schema,
    create_plaintext_schema,
)
from .keys import KeySet
from .models import Contact
from .normalization import normalize_surname
from .strategies.blind_index import replace_blind_index_contacts
from .strategies.encrypted_scan import replace_encrypted_contacts
from .strategies.plaintext import replace_plaintext_contacts


TABLES = {
    "A_plaintext": "contacts_plaintext",
    "B_encrypted_scan": "contacts_encrypted_scan",
    "C_blind_index": "contacts_blind_index",
}

SEARCH_INDEXES = {
    "A_plaintext": "idx_contacts_plaintext_surname_normalized",
    "C_blind_index": "idx_contacts_blind_index_surname_token",
}


def load_and_measure(
    connection: psycopg.Connection,
    contacts: list[Contact],
    keys: KeySet,
    *,
    clock=time.perf_counter_ns,
) -> dict[str, int]:
    """Measure each initial load, including client-side crypto and DB writes."""
    with connection.transaction():
        create_plaintext_schema(connection)
        create_encrypted_scan_schema(connection)
        create_blind_index_schema(connection)

    operations = {
        "A_plaintext": lambda: replace_plaintext_contacts(
            connection, contacts
        ),
        "B_encrypted_scan": lambda: replace_encrypted_contacts(
            connection, contacts, keys.encryption_key
        ),
        "C_blind_index": lambda: replace_blind_index_contacts(
            connection, contacts, keys
        ),
    }

    loading_ns = {}
    for strategy, operation in operations.items():
        started_ns = clock()
        operation()
        loading_ns[strategy] = clock() - started_ns

    for table in TABLES.values():
        connection.execute(f"ANALYZE {table}")

    return loading_ns


def collect_storage(
    connection: psycopg.Connection,
) -> dict[str, dict[str, int]]:
    """Return physical table and index sizes in bytes after loading."""
    storage = {}
    for strategy, table in TABLES.items():
        row = connection.execute(
            """
            SELECT
                pg_table_size(%s::regclass),
                pg_indexes_size(%s::regclass),
                pg_total_relation_size(%s::regclass)
            """,
            (table, table, table),
        ).fetchone()

        if row is None:
            raise BenchmarkError(f"Brak rozmiaru tabeli: {table}")

        table_bytes, indexes_bytes, total_bytes = row
        result = {
            "table_bytes": table_bytes,
            "indexes_bytes": indexes_bytes,
            "total_bytes": total_bytes,
        }

        if strategy in SEARCH_INDEXES:
            index_name = SEARCH_INDEXES[strategy]
            index_row = connection.execute(
                "SELECT pg_relation_size(%s::regclass)",
                (index_name,),
            ).fetchone()
            if index_row is None:
                raise BenchmarkError(
                    f"Brak rozmiaru indeksu: {index_name}"
                )
            result["search_index_bytes"] = index_row[0]

        storage[strategy] = result

    return storage


def explain_query(
    connection: psycopg.Connection,
    statement: str,
    parameters: tuple[Any, ...] = (),
) -> dict[str, Any]:
    """Execute one SELECT under EXPLAIN; return its JSON plan document."""
    row = connection.execute(
        "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + statement,
        parameters,
    ).fetchone()
    if row is None:
        raise BenchmarkError("EXPLAIN nie zwrócił planu.")

    plan = row[0]
    if isinstance(plan, str):
        plan = json.loads(plan)

    if not isinstance(plan, list) or not plan:
        raise BenchmarkError("EXPLAIN zwrócił niepoprawny plan JSON.")

    return plan[0]


def collect_query_plans(
    connection: psycopg.Connection,
    queries: list[SearchQuery],
    keys: KeySet,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Collect SQL plans; B has one plan because its SQL has no filter."""
    plans: dict[str, dict[str, dict[str, Any]]] = {
        strategy: {} for strategy in TABLES
    }

    for query in queries:
        plans["A_plaintext"][query.category] = explain_query(
            connection,
            """
            SELECT id, surname, email
            FROM contacts_plaintext
            WHERE surname_normalized = %s
            """,
            (normalize_surname(query.surname),),
        )

        plans["C_blind_index"][query.category] = explain_query(
            connection,
            """
            SELECT id, surname_ciphertext, email_ciphertext
            FROM contacts_blind_index
            WHERE surname_token = %s
            """,
            (surname_token(query.surname, keys.index_key),),
        )

    plans["B_encrypted_scan"]["all_rows"] = explain_query(
        connection,
        """
        SELECT id, surname_ciphertext, email_ciphertext
        FROM contacts_encrypted_scan
        """,
    )
    return plans


def collect_database_metrics(
    connection: psycopg.Connection,
    keys: KeySet,
    manifest_path: Path,
    output_path: Path,
    *,
    selected_scenarios: set[str] | None = None,
) -> Path:
    """Write all requested metrics to a new JSON file."""
    version, scenarios = load_benchmark_manifest(manifest_path)
    if selected_scenarios:
        available = {scenario.name for scenario in scenarios}
        unknown = selected_scenarios - available
        if unknown:
            raise BenchmarkError(
                "Nieznane scenariusze: " + ", ".join(sorted(unknown))
            )
        scenarios = [
            scenario for scenario in scenarios
            if scenario.name in selected_scenarios
        ]

    if output_path.exists():
        raise FileExistsError(f"Plik metryk już istnieje: {output_path}")

    report = {
        "run_id": uuid4().hex,
        "scenario_version": version,
        "manifest": str(manifest_path),
        "loading_time_scope": (
            "client encryption/token creation, transfer and database write; "
            "excludes schema creation and ANALYZE"
        ),
        "plans_time_scope": (
            "PostgreSQL SQL execution only; excludes Python decryption, "
            "network transfer and result construction"
        ),
        "scenarios": [],
    }

    for scenario in scenarios:
        print(f"Metryki: {scenario.name}", flush=True)
        dataset = load_verified_dataset(scenario)
        with isolated_benchmark_schema(connection):
            loading_ns = load_and_measure(
                connection, dataset.contacts, keys
            )
            storage = collect_storage(connection)
            plans = collect_query_plans(
                connection, dataset.queries, keys
            )

        report["scenarios"].append({
            "name": scenario.name,
            "record_count": scenario.count,
            "distribution": scenario.distribution,
            "seed": scenario.seed,
            "dataset_sha256": scenario.sha256,
            "loading_ns": loading_ns,
            "storage": storage,
            "query_plans": plans,
        })

    serialized_report = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("x", encoding="utf-8") as file:
        file.write(serialized_report)

    return output_path
