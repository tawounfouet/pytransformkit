# ruff: noqa: E402
"""Engines must agree on NULL handling for data the framework reads itself."""

from __future__ import annotations

import math
from itertools import product
from pathlib import Path

import pytest

duckdb = pytest.importorskip("duckdb")
pa = pytest.importorskip("pyarrow")
pq = pytest.importorskip("pyarrow.parquet")
pd = pytest.importorskip("pandas")
pl = pytest.importorskip("polars")

from pytransformkit import (
    InputBinding,
    ResourceReference,
    TransformationPlan,
    TransformationRuntime,
)
from pytransformkit.adapters.duckdb import DuckDBEngineAdapter
from pytransformkit.adapters.pandas import PandasEngineAdapter
from pytransformkit.adapters.polars import PolarsEngineAdapter
from pytransformkit.application.io import ResourceIORegistry
from pytransformkit.domain.data.data_types import (
    BooleanType,
    FloatType,
    IntegerType,
    StringType,
)
from pytransformkit.domain.data.field import Field
from pytransformkit.domain.data.schema import Schema
from pytransformkit.domain.expressions.base import Expression
from pytransformkit.domain.transformations.relational import NullJoinPolicy
from pytransformkit.engines import EngineRegistry
from pytransformkit.functions import col, lit
from pytransformkit.readers import LocalFileReader

ENGINES = {
    "pandas": PandasEngineAdapter,
    "polars": PolarsEngineAdapter,
    "duckdb": DuckDBEngineAdapter,
}

VALUES = pa.table(
    {
        "id": pa.array([1, None, 3, 4], pa.int64()),
        "v": pa.array([1.0, None, 3.0, float("nan")], pa.float64()),
        "s": pa.array(["a", None, "b", "a"], pa.string()),
        "b": pa.array([True, None, False, True], pa.bool_()),
    }
)
VALUES_SCHEMA = Schema(
    (
        Field("id", IntegerType()),
        Field("v", FloatType()),
        Field("s", StringType()),
        Field("b", BooleanType()),
    )
)


def _run(
    engine: str,
    plan: TransformationPlan,
    tables: dict[str, object],
    root: Path,
) -> object:
    """Execute a plan on Parquet inputs read by the framework."""
    engines = EngineRegistry()
    engines.register(ENGINES[engine]())
    resources = ResourceIORegistry()
    resources.register_reader(LocalFileReader(root))
    for name, table in tables.items():
        pq.write_table(table, root / f"{name}.parquet")
    result = TransformationRuntime(engines=engines, resources=resources).execute(
        plan,
        engine=engine,
        inputs={
            name: InputBinding.from_resource(
                name,
                ResourceReference(scheme="file", locator=f"{name}.parquet"),
            )
            for name in tables
        },
    )
    return result.output_handle.to_arrow_table()


def _rows(table: object) -> list[tuple[object, ...]]:
    def portable(value: object) -> object:
        if isinstance(value, float) and math.isnan(value):
            return "NaN"
        return value

    names = sorted(table.column_names)  # type: ignore[attr-defined]
    return sorted(
        (
            tuple((name, portable(row[name])) for name in names)
            for row in table.to_pylist()  # type: ignore[attr-defined]
        ),
        key=repr,
    )


@pytest.mark.parametrize("engine", sorted(ENGINES))
@pytest.mark.parametrize(
    ("condition", "expected_ids"),
    [
        pytest.param(col("v").is_not_null(), {1, 3, 4}, id="float-not-null"),
        pytest.param(col("v").is_null(), {None}, id="float-null"),
        pytest.param(col("id").is_not_null(), {1, 3, 4}, id="int-not-null"),
        pytest.param(col("id") != 1, {3, 4}, id="int-ne"),
        pytest.param(~(col("id") > 1), {1}, id="int-not-gt"),
        pytest.param(col("s").is_null(), {None}, id="str-null"),
        pytest.param(col("s") != "a", {3}, id="str-ne"),
        pytest.param(~(col("s") == "a"), {3}, id="str-not-eq"),
        pytest.param(~col("b"), {3}, id="bool-not"),
        pytest.param(~lit(True), set(), id="literal-not-true"),
        pytest.param(~lit(False), {1, None, 3, 4}, id="literal-not-false"),
    ],
)
def test_filters_on_parquet_drop_null_rows(
    engine: str,
    condition: Expression,
    expected_ids: set[int | None],
    tmp_path: Path,
) -> None:
    builder = TransformationPlan.builder("filters")
    source = builder.input("source", schema=VALUES_SCHEMA)
    kept = builder.filter("kept", source=source, where=condition)
    plan = builder.output("result", kept).build()

    result = _run(engine, plan, {"source": VALUES}, tmp_path)

    assert set(result.column("id").to_pylist()) == expected_ids  # type: ignore[attr-defined]


@pytest.mark.parametrize("engine", sorted(ENGINES))
def test_parquet_types_survive_binding(engine: str, tmp_path: Path) -> None:
    builder = TransformationPlan.builder("identity")
    source = builder.input("source", schema=VALUES_SCHEMA)
    plan = builder.output("result", source).build()

    result = _run(engine, plan, {"source": VALUES}, tmp_path)

    assert result.schema.field("id").type == pa.int64()  # type: ignore[attr-defined]
    assert _rows(result) == _rows(VALUES)


LEFT = pa.table(
    {
        "k": pa.array([1, 2, 2, None], pa.int64()),
        "x": pa.array([10, 20, 21, 30], pa.int64()),
        "name": pa.array(["l1", "l2", "l3", "l4"], pa.string()),
    }
)
RIGHT = pa.table(
    {
        "k": pa.array([2, 3, None], pa.int64()),
        "w": pa.array([1.5, float("nan"), 3.5], pa.float64()),
        "ok": pa.array([True, False, True], pa.bool_()),
        "name": pa.array(["r2", "r3", "r4"], pa.string()),
    }
)


@pytest.mark.parametrize(
    ("how", "nulls", "right_key"),
    list(
        product(
            ("inner", "left", "right", "full", "semi", "anti"),
            tuple(NullJoinPolicy),
            # Same name, different name, and a name colliding with a left column.
            ("k", "rk", "x"),
        )
    ),
)
def test_joins_agree_across_engines(
    how: str,
    nulls: NullJoinPolicy,
    right_key: str,
    tmp_path: Path,
) -> None:
    right = RIGHT.rename_columns([right_key, "w", "ok", "name"])
    builder = TransformationPlan.builder("joins")
    left_input = builder.input(
        "left",
        schema=Schema(
            (
                Field("k", IntegerType()),
                Field("x", IntegerType()),
                Field("name", StringType()),
            )
        ),
    )
    right_input = builder.input(
        "right",
        schema=Schema(
            (
                Field(right_key, IntegerType()),
                Field("w", FloatType()),
                Field("ok", BooleanType()),
                Field("name", StringType()),
            )
        ),
    )
    joined = builder.join(
        "joined",
        left=left_input,
        right=right_input,
        on=(("k", right_key),),
        how=how,
        nulls=nulls,
    )
    plan = builder.output("result", joined).build()

    results = {
        engine: _rows(_run(engine, plan, {"left": LEFT, "right": right}, tmp_path))
        for engine in ENGINES
    }

    assert results["pandas"] == results["duckdb"]
    assert results["polars"] == results["duckdb"]


@pytest.mark.parametrize("engine", sorted(ENGINES))
@pytest.mark.parametrize("field", ["w", "ok", "name_right"])
def test_unmatched_rows_of_a_left_join_are_null(
    engine: str,
    field: str,
    tmp_path: Path,
) -> None:
    builder = TransformationPlan.builder("anti_join_by_filter")
    left_input = builder.input(
        "left",
        schema=Schema(
            (
                Field("k", IntegerType()),
                Field("x", IntegerType()),
                Field("name", StringType()),
            )
        ),
    )
    right_input = builder.input(
        "right",
        schema=Schema(
            (
                Field("k", IntegerType()),
                Field("w", FloatType()),
                Field("ok", BooleanType()),
                Field("name", StringType()),
            )
        ),
    )
    joined = builder.join(
        "joined", left=left_input, right=right_input, on=(("k", "k"),), how="left"
    )
    unmatched = builder.filter("unmatched", source=joined, where=col(field).is_null())
    plan = builder.output("result", unmatched).build()

    result = _run(engine, plan, {"left": LEFT, "right": RIGHT}, tmp_path)

    # The NULL key of the left row 30 matches the right one: MATCH is the default.
    assert result.column("x").to_pylist() == [10]  # type: ignore[attr-defined]


@pytest.mark.parametrize("how", ["inner", "left", "right", "full"])
def test_joins_on_crossed_key_names_agree(how: str, tmp_path: Path) -> None:
    schema = Schema((Field("a", IntegerType()), Field("b", IntegerType())))
    builder = TransformationPlan.builder("crossed_keys")
    left_input = builder.input("left", schema=schema)
    right_input = builder.input("right", schema=schema)
    joined = builder.join(
        "joined",
        left=left_input,
        right=right_input,
        on=(("a", "b"), ("b", "a")),
        how=how,
    )
    plan = builder.output("result", joined).build()
    tables = {
        "left": pa.table({"a": [1, 2], "b": [5, 6]}),
        "right": pa.table({"a": [5, 8], "b": [1, 9]}),
    }

    results = {
        engine: _rows(_run(engine, plan, tables, tmp_path)) for engine in ENGINES
    }

    assert results["pandas"] == results["duckdb"]
    assert results["polars"] == results["duckdb"]
