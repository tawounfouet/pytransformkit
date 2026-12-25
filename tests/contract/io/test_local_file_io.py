# ruff: noqa: E402

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

pa = pytest.importorskip("pyarrow")
pq = pytest.importorskip("pyarrow.parquet")

from pytransformkit import ResourceReference, RetrySafety, WriteMode
from pytransformkit.adapters.pyarrow import PyArrowDatasetHandle
from pytransformkit.domain.data.data_types import (
    BooleanType,
    DecimalType,
    FloatType,
    IntegerType,
    StringType,
)
from pytransformkit.domain.data.field import Field
from pytransformkit.domain.data.schema import Schema
from pytransformkit.errors import (
    ResourcePathViolationError,
    ResourceReadError,
    ResourceWriteError,
)
from pytransformkit.functions import col
from pytransformkit.infrastructure.engines.pyarrow.types import PyArrowSchemaInspector
from pytransformkit.readers import LocalFileReader, PushdownStatus, ReadRequest
from pytransformkit.writers import LocalFileWriter, WriteRequest, WriteStatus


@pytest.mark.parametrize(
    ("filename", "media_type"),
    [
        ("records.csv", "text/csv"),
        ("records.jsonl", "application/x-ndjson"),
        ("records.parquet", "application/vnd.apache.parquet"),
        ("records.arrow", "application/vnd.apache.arrow.file"),
    ],
)
def test_local_file_round_trip_supported_formats(
    tmp_path: Path,
    filename: str,
    media_type: str,
) -> None:
    table = pa.table(
        {
            "customer_id": [1, 2],
            "status": ["ACTIVE", "INACTIVE"],
        }
    )
    resource = ResourceReference(
        scheme="file",
        locator=filename,
        media_type=media_type,
    )
    writer = LocalFileWriter(tmp_path)

    written = writer.write(
        WriteRequest(
            resource=resource,
            handle=PyArrowDatasetHandle(table),
            schema=PyArrowSchemaInspector().inspect(table),
            mode=WriteMode.CREATE_NEW,
            retry_safety=RetrySafety.SAFE,
        )
    )

    assert written.status is WriteStatus.SUCCEEDED
    assert written.rows_written == 2

    read = LocalFileReader(tmp_path).read(ReadRequest(resource=resource))

    assert read.value.to_pylist() == table.to_pylist()


def test_parquet_pushdown_and_hive_partition_pruning_are_source_applied(
    tmp_path: Path,
) -> None:
    fr = tmp_path / "orders" / "country=FR"
    de = tmp_path / "orders" / "country=DE"
    fr.mkdir(parents=True)
    de.mkdir(parents=True)

    pq.write_table(
        pa.table({"order_id": [1, 2], "amount": [5, 20]}),
        fr / "part.parquet",
    )
    pq.write_table(
        pa.table({"order_id": [3], "amount": [50]}),
        de / "part.parquet",
    )

    result = LocalFileReader(tmp_path).read(
        ReadRequest(
            resource=ResourceReference(
                scheme="file",
                locator="orders",
                media_type="application/vnd.apache.parquet",
            ),
            projection=("order_id", "country"),
            predicate=col("amount") > 10,
            partition_filters=(("country", "FR"),),
        )
    )

    assert result.value.to_pylist() == [{"order_id": 2, "country": "FR"}]
    assert result.pushdown.projection is PushdownStatus.SOURCE
    assert result.pushdown.predicate is PushdownStatus.SOURCE
    assert result.pushdown.partition_pruning is PushdownStatus.SOURCE


def test_non_parquet_filter_and_projection_are_explicitly_post_scan(
    tmp_path: Path,
) -> None:
    path = tmp_path / "records.csv"
    path.write_text("id,status\n1,OPEN\n2,ACTIVE\n", encoding="utf-8")

    result = LocalFileReader(tmp_path).read(
        ReadRequest(
            resource=ResourceReference(scheme="file", locator="records.csv"),
            projection=("id",),
            predicate=col("status") == "ACTIVE",
        )
    )

    assert result.value.to_pylist() == [{"id": 2}]
    assert result.pushdown.projection is PushdownStatus.POST_SCAN
    assert result.pushdown.predicate is PushdownStatus.POST_SCAN


def test_local_root_blocks_path_traversal(tmp_path: Path) -> None:
    reader = LocalFileReader(tmp_path)

    with pytest.raises(ResourcePathViolationError):
        reader.read(
            ReadRequest(
                resource=ResourceReference(
                    scheme="file",
                    locator="../outside.csv",
                )
            )
        )


def test_create_new_refuses_existing_target(tmp_path: Path) -> None:
    table = pa.table({"id": [1]})
    handle = PyArrowDatasetHandle(table)
    resource = ResourceReference(scheme="file", locator="records.parquet")
    writer = LocalFileWriter(tmp_path)
    logical_schema = PyArrowSchemaInspector().inspect(table)
    request = WriteRequest(
        resource=resource,
        handle=handle,
        schema=logical_schema,
        retry_safety=RetrySafety.SAFE,
    )

    writer.write(request)

    with pytest.raises(ResourceWriteError):
        writer.write(request)


def test_csv_append_is_not_allowed_to_claim_safe_retry(tmp_path: Path) -> None:
    table = pa.table({"id": [1]})
    with pytest.raises(ResourceWriteError):
        LocalFileWriter(tmp_path).write(
            WriteRequest(
                resource=ResourceReference(scheme="file", locator="records.csv"),
                handle=PyArrowDatasetHandle(table),
                schema=PyArrowSchemaInspector().inspect(table),
                mode=WriteMode.APPEND,
                retry_safety=RetrySafety.SAFE,
            )
        )


def _append(tmp_path: Path, table: pa.Table, locator: str = "people.csv") -> object:
    return LocalFileWriter(tmp_path).write(
        WriteRequest(
            resource=ResourceReference(scheme="file", locator=locator),
            handle=PyArrowDatasetHandle(table),
            schema=PyArrowSchemaInspector().inspect(table),
            mode=WriteMode.APPEND,
        )
    )


def test_csv_append_follows_the_existing_header_order(tmp_path: Path) -> None:
    path = tmp_path / "people.csv"
    path.write_text("nom,montant\nAda,10\n", encoding="utf-8")

    _append(tmp_path, pa.table({"montant": [99], "nom": ["Bob"]}))

    assert path.read_text(encoding="utf-8").splitlines() == [
        "nom,montant",
        "Ada,10",
        "Bob,99",
    ]


@pytest.mark.parametrize(
    "table",
    [
        pa.table({"nom": ["Bob"], "montant": [99], "extra": [1]}),
        pa.table({"nom": ["Bob"]}),
        pa.table({"nom": ["Bob"], "total": [99]}),
    ],
    ids=["extra-column", "missing-column", "renamed-column"],
)
def test_csv_append_refuses_another_header_without_writing(
    tmp_path: Path,
    table: pa.Table,
) -> None:
    path = tmp_path / "people.csv"
    path.write_text("nom,montant\nAda,10\n", encoding="utf-8")
    before = path.read_bytes()

    with pytest.raises(ResourceWriteError, match="does not match"):
        _append(tmp_path, table)

    assert path.read_bytes() == before


def test_append_does_not_merge_into_an_unterminated_last_line(tmp_path: Path) -> None:
    csv_path = tmp_path / "people.csv"
    csv_path.write_text("nom,montant\nAda,10", encoding="utf-8")
    jsonl_path = tmp_path / "people.jsonl"
    jsonl_path.write_text('{"nom": "Ada"}', encoding="utf-8")

    _append(tmp_path, pa.table({"nom": ["Bob"], "montant": [99]}))
    _append(tmp_path, pa.table({"nom": ["Bob"]}), "people.jsonl")

    assert csv_path.read_text(encoding="utf-8").splitlines()[1:] == ["Ada,10", "Bob,99"]
    assert jsonl_path.read_text(encoding="utf-8").splitlines() == [
        '{"nom": "Ada"}',
        '{"nom": "Bob"}',
    ]


def test_csv_read_applies_the_declared_scalar_types(tmp_path: Path) -> None:
    (tmp_path / "codes.csv").write_text(
        "code,amount,price,active\n00123,1,10.50,true\n00456,,2.25,false\n",
        encoding="utf-8",
    )
    schema = Schema(
        (
            Field("code", StringType()),
            Field("amount", FloatType()),
            Field("price", DecimalType(precision=10, scale=2)),
            Field("active", BooleanType()),
            Field("absent", IntegerType()),
        )
    )

    result = LocalFileReader(tmp_path).read(
        ReadRequest(
            resource=ResourceReference(scheme="file", locator="codes.csv"),
            expected_schema=schema,
        )
    )

    assert result.value.to_pylist() == [
        {"code": "00123", "amount": 1.0, "price": Decimal("10.50"), "active": True},
        {"code": "00456", "amount": None, "price": Decimal("2.25"), "active": False},
    ]


def test_csv_read_refuses_values_outside_the_declared_type(tmp_path: Path) -> None:
    (tmp_path / "ids.csv").write_text("id\n1\nabc\n", encoding="utf-8")

    with pytest.raises(ResourceReadError):
        LocalFileReader(tmp_path).read(
            ReadRequest(
                resource=ResourceReference(scheme="file", locator="ids.csv"),
                expected_schema=Schema((Field("id", IntegerType()),)),
            )
        )
