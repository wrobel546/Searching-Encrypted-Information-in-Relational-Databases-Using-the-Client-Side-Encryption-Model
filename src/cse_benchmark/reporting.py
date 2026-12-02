"""Generate tables and charts from a completed search benchmark run."""

import csv
import json
import shutil
from collections import defaultdict
from dataclasses import dataclass
from operator import attrgetter
from pathlib import Path
from statistics import median, quantiles
from uuid import UUID, uuid4


STRATEGIES = {
    "A_plaintext": ("A · jawne", "#0072B2", "o"),
    "B_encrypted_scan": ("B · pełne skanowanie", "#D55E00", "s"),
    "C_blind_index": ("C · blind index", "#009E73", "^"),
}
LEGACY_STRATEGIES = {strategy[0]: strategy for strategy in STRATEGIES}
QUERY_LABELS = {
    "zero": "Brak wyników",
    "one": "Jeden wynik",
    "few": "Kilka wyników",
    "many": "Wiele wyników",
}
DISTRIBUTION_LABELS = {"uniform": "Równomierny", "skewed": "Nierównomierny"}


@dataclass(frozen=True, order=True)
class SampleGroup:
    distribution: str
    seed: int
    record_count: int
    scenario: str
    query_category: str
    query_value: str
    result_count: int
    strategy: str


@dataclass(frozen=True)
class Summary:
    group: SampleGroup
    samples: int
    median_ms: float
    q1_ms: float
    q3_ms: float
    min_ms: float
    max_ms: float

    @property
    def iqr_ms(self) -> float:
        return self.q3_ms - self.q1_ms


def summarize(group: SampleGroup, elapsed_ns: list[int]) -> Summary:
    times_ms = [value / 1_000_000 for value in elapsed_ns]
    if len(times_ms) == 1:
        q1 = q3 = times_ms[0]
    else:
        q1, _, q3 = quantiles(times_ms, n=4, method="inclusive")

    return Summary(
        group=group, samples=len(times_ms), median_ms=median(times_ms),
        q1_ms=q1, q3_ms=q3, min_ms=min(times_ms), max_ms=max(times_ms),
    )


def read_measurements(input_path: Path) -> tuple[str, list[Summary]]:
    metadata_path = input_path.with_suffix(".metadata.json")
    if input_path.name == "measurements.csv" and not metadata_path.exists():
        metadata_path = input_path.with_name("metadata.json")
    metadata = json.loads(metadata_path.read_text(encoding="utf-8-sig"))
    if not isinstance(metadata, dict) or metadata.get("completed") is not True:
        raise ValueError(f"Benchmark nie został ukończony: {metadata_path}")

    try:
        run_id = metadata["run_id"]
        report_id = UUID(run_id).hex
        repetitions = metadata["repetitions"]
        expected_rows = metadata["rows_written"]
        if type(repetitions) is not int or repetitions < 1:
            raise ValueError
        if type(expected_rows) is not int or expected_rows < 1:
            raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ValueError(f"Niepoprawne metadane benchmarku: {metadata_path}") from None

    groups: dict[SampleGroup, dict[int, int]] = defaultdict(dict)
    row_count = 0
    with input_path.open(encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file, strict=True)
        headers = set(reader.fieldnames or [])
        common = {"run_id", "scenario", "distribution", "strategy",
                  "query_category", "repetition", "elapsed_ns"}
        current = ("record_count", "seed", "query_value", "actual_count")
        legacy = ("dataset_count", "dataset_seed", "query_surname", "result_count")
        if common.union(current) <= headers:
            columns = current
        elif common.union(legacy) <= headers:
            columns = legacy
        else:
            raise ValueError(f"Nieznany format CSV: {input_path}")
        count_column, seed_column, query_column, result_column = columns

        for row in reader:
            try:
                strategy = LEGACY_STRATEGIES.get(row["strategy"], row["strategy"])
                group = SampleGroup(
                    distribution=row["distribution"],
                    seed=int(row[seed_column]),
                    record_count=int(row[count_column]),
                    scenario=row["scenario"],
                    query_category=row["query_category"],
                    query_value=row[query_column],
                    result_count=int(row[result_column]),
                    strategy=strategy,
                )
                repetition = int(row["repetition"])
                elapsed_ns = int(row["elapsed_ns"])
                if (
                    row["run_id"] != run_id or strategy not in STRATEGIES
                    or group.record_count < 1
                    or not 0 <= group.result_count <= group.record_count
                    or elapsed_ns < 0
                    or not 1 <= repetition <= repetitions
                    or repetition in groups[group]
                    or None in row or None in row.values()
                    or ("expected_count" in headers
                        and int(row["expected_count"]) != group.result_count)
                ):
                    raise ValueError
            except (TypeError, ValueError):
                raise ValueError(f"Niepoprawny pomiar w wierszu {reader.line_num} pliku CSV.") from None
            groups[group][repetition] = elapsed_ns
            row_count += 1

    if row_count != expected_rows or any(len(group) != repetitions for group in groups.values()):
        raise ValueError("CSV nie zawiera wszystkich powtórzeń zadeklarowanych w metadanych.")

    return report_id, [
        summarize(group, list(times.values())) for group, times in sorted(groups.items())
    ]


def write_summary(path: Path, summaries: list[Summary]) -> None:
    with path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        writer.writerow([
            "scenario", "distribution", "seed", "record_count", "query_category",
            "query_value", "result_count", "strategy", "samples", "median_ms",
            "q1_ms", "q3_ms", "iqr_ms", "min_ms", "max_ms",
        ])
        for item in summaries:
            group = item.group
            writer.writerow([
                group.scenario, group.distribution, group.seed, group.record_count,
                group.query_category, group.query_value, group.result_count,
                group.strategy, item.samples, f"{item.median_ms:.6f}",
                f"{item.q1_ms:.6f}", f"{item.q3_ms:.6f}", f"{item.iqr_ms:.6f}",
                f"{item.min_ms:.6f}", f"{item.max_ms:.6f}",
            ])


def write_chart(path: Path, summaries: list[Summary], *, by_records: bool) -> None:
    try:
        from matplotlib.figure import Figure
        from matplotlib.lines import Line2D
        from matplotlib.ticker import FixedLocator, NullLocator, StrMethodFormatter
    except ModuleNotFoundError as error:
        if error.name != "matplotlib":
            raise
        raise ValueError('Zainstaluj obsługę wykresów poleceniem python -m pip install -e ".[reports]".') from error

    panel_key = attrgetter("query_category" if by_records else "record_count")
    x_value = attrgetter("record_count" if by_records else "result_count")
    datasets = sorted({(item.group.distribution, item.group.seed) for item in summaries})
    panel_values = {panel_key(item.group) for item in summaries}
    if by_records:
        columns = [category for category in QUERY_LABELS if category in panel_values]
        columns.extend(sorted(panel_values - QUERY_LABELS.keys()))
    else:
        columns = sorted(panel_values)

    log_time = all(item.q1_ms > 0 for item in summaries)
    figure = Figure(figsize=(3.25 * len(columns) + 1, 2.45 * len(datasets) + 1.4),
                    layout="constrained")
    axes = figure.subplots(len(datasets), len(columns), sharey=True, squeeze=False)
    for (distribution, seed), row in zip(datasets, axes):
        for panel, axis in zip(columns, row):
            points = [
                item for item in summaries
                if (item.group.distribution, item.group.seed) == (distribution, seed)
                and panel_key(item.group) == panel
            ]
            if not points:
                axis.set_visible(False)
                continue

            dataset_label = DISTRIBUTION_LABELS.get(distribution, distribution)
            panel_title = QUERY_LABELS.get(panel, panel) if by_records else f"{panel:,} rekordów"
            axis.set_title(f"{panel_title}\n{dataset_label} · seed {seed}", fontsize=10)
            if by_records:
                axis.set_xscale("log")
            else:
                axis.set_xscale("symlog", linthresh=3)
            axis.xaxis.set_major_locator(FixedLocator(sorted({x_value(p.group) for p in points})))
            axis.xaxis.set_major_formatter(StrMethodFormatter("{x:,.0f}"))
            axis.xaxis.set_minor_locator(NullLocator())
            axis.grid(axis="y", alpha=0.25)

            for strategy, (_, color, marker) in STRATEGIES.items():
                series = sorted(
                    (item for item in points if item.group.strategy == strategy),
                    key=lambda item: x_value(item.group),
                )
                if not series:
                    continue
                x = [x_value(item.group) for item in series]
                axis.errorbar(
                    x, [item.median_ms for item in series],
                    yerr=[[item.median_ms - item.q1_ms for item in series],
                          [item.q3_ms - item.median_ms for item in series]],
                    fmt=marker, linestyle="-" if by_records else "none",
                    color=color, capsize=3, markersize=5,
                )

    if log_time:
        axes[0, 0].set_yscale("log")
    figure.suptitle("Czas wyszukiwania · mediana i zakres Q1–Q3", fontsize=14)
    figure.supylabel("Czas (ms, skala logarytmiczna)" if log_time else "Czas (ms)")
    figure.supxlabel("Liczba rekordów w tabeli" if by_records else "Liczba zwróconych rekordów")
    present = {item.group.strategy for item in summaries}
    figure.legend(
        handles=[
            Line2D([], [], color=color, marker=marker, linestyle="none", label=label)
            for strategy, (label, color, marker) in STRATEGIES.items()
            if strategy in present
        ],
        loc="outside lower center", ncols=len(present), frameon=False,
    )
    figure.savefig(path)


def generate_report(input_path: Path, output_path: Path | None = None) -> Path:
    run_id, summaries = read_measurements(input_path)
    if output_path is None:
        output_path = Path("results/reports") / run_id
    if output_path.exists():
        raise FileExistsError(f"Katalog raportu już istnieje: {output_path}")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    # A regular sibling directory inherits the report directory's permissions.
    staging = output_path.parent / f".report-{uuid4().hex}"
    staging.mkdir()
    try:
        write_summary(staging / "summary.csv", summaries)
        write_chart(staging / "time_vs_records.svg", summaries, by_records=True)
        write_chart(staging / "time_vs_results.svg", summaries, by_records=False)
        staging.rename(output_path)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise

    return output_path
