# ruff: noqa: E402
"""Native Pandas inputs: NULL detection and lossless integer casts."""

from __future__ import annotations

import pytest

pd = pytest.importorskip("pandas")

from pytransformkit import InputBinding, TransformationPlan, TransformationRuntime
from pytransformkit.adapters.pandas import PandasEngineAdapter
from pytransformkit.domain.data.data_types import (
    BooleanType,
    DataType,
    IntegerType,
    StringType,
    TimestampType,
)
from pytransformkit.domain.data.field import Field
from pytransformkit.domain.data.schema import Schema
from pytransformkit.domain.expressions.base import Expression
from pytransformkit.domain.transformations.casting import CastPolicy
from pytransformkit.engines import EngineRegistry
from pytransformkit.errors.engine import AdapterError
from pytransformkit.functions import col

INTEGER_TYPES = [
    IntegerType(bits=bits, signed=signed)
    for signed in (True, False)
    for bits in (8, 16, 32, 64)
]


def _bounds(data_type: IntegerType) -> tuple[int, int]:
    if data_type.signed:
        return -(2 ** (data_type.bits - 1)), 2 ** (data_type.bits - 1) - 1
    return 0, 2**data_type.bits - 1


def _execute(plan: TransformationPlan, dataframe: object) -> object:
    registry = EngineRegistry()
    registry.register(PandasEngineAdapter())
    result = TransformationRuntime(engines=registry).execute(
        plan,
        engine="pandas",
        inputs={
            "source": InputBinding.from_native("source", dataframe, engine="pandas")
        },
    )
    return result.output_handle.dataframe


def _filter_ids(
    dataframe: object, data_type: DataType, condition: Expression
) -> list[int]:
    builder = TransformationPlan.builder("filter")
    source = builder.input(
        "source",
        schema=Schema((Field("id", IntegerType()), Field("value", data_type))),
    )
    kept = builder.filter("kept", source=source, where=condition)
    plan = builder.output("result", kept).build()
    return _execute(plan, dataframe)["id"].tolist()  # type: ignore[index]


def _cast(series: object, target: DataType, policy: CastPolicy) -> object:
    builder = TransformationPlan.builder("cast")
    source = builder.input("source", schema=Schema((Field("value", IntegerType()),)))
    cast = builder.cast(
        "cast", source=source, field="value", target_type=target, policy=policy
    )
    plan = builder.output("result", cast).build()
    return _execute(plan, pd.DataFrame({"value": series}))["value"]  # type: ignore[index]


@pytest.mark.parametrize(
    ("values", "data_type", "other"),
    [
        pytest.param([1, 2, None], IntegerType(), 1, id="integer-with-gap"),
        pytest.param(["a", "b", None], StringType(), "a", id="default-string"),
        pytest.param(
            pd.Series(["a", "b", None], dtype="object"),
            StringType(),
            "a",
            id="object-string",
        ),
        pytest.param([True, False, None], BooleanType(), True, id="object-boolean"),
        pytest.param(
            pd.to_datetime(["2024-01-01", "2024-01-02", None]),
            TimestampType(),
            pd.Timestamp("2024-01-01").to_pydatetime(),
            id="datetime",
        ),
    ],
)
def test_native_missing_values_are_null(
    values: object, data_type: DataType, other: object
) -> None:
    dataframe = pd.DataFrame({"id": [1, 2, 3], "value": values})

    def ids(condition: Expression) -> list[int]:
        return _filter_ids(dataframe, data_type, condition)

    assert ids(col("value").is_not_null()) == [1, 2]
    assert ids(col("value").is_null()) == [3]
    assert ids(col("value") == other) == [1]
    assert ids(col("value") != other) == [2]
    assert ids(~(col("value") == other)) == [2]


@pytest.mark.parametrize("dtype", ["object", "boolean"])
def test_logical_operators_follow_three_valued_logic(dtype: str) -> None:
    dataframe = pd.DataFrame(
        {"id": [1, 2, 3], "value": pd.Series([True, False, None], dtype=dtype)}
    )

    kept = _filter_ids(dataframe, BooleanType(), ~(col("value") & (col("id") > 0)))

    assert kept == [2]


@pytest.mark.parametrize("target", INTEGER_TYPES, ids=str)
@pytest.mark.parametrize("nullable", [True, False], ids=["nullable", "numpy"])
def test_integer_cast_checks_the_target_range(
    target: IntegerType, nullable: bool
) -> None:
    lower, upper = _bounds(target)
    source = "UInt64" if upper > 2**63 - 1 else "Int64"
    inside = [upper] if source == "UInt64" else [lower, upper]
    dtype = source if nullable else source.lower()

    kept = _cast(pd.Series(inside, dtype=dtype), target, CastPolicy.RAISE)
    assert kept.tolist() == inside  # type: ignore[attr-defined]

    outside = [
        value for value in (lower - 1, upper + 1) if -(2**63) <= value <= 2**63 - 1
    ]
    for value in outside:
        series = pd.Series([1, value], dtype="Int64" if nullable else "int64")
        with pytest.raises(AdapterError, match="out of range"):
            _cast(series, target, CastPolicy.RAISE)
        converted = _cast(series, target, CastPolicy.NULL)
        assert converted.isna().tolist() == [False, True]  # type: ignore[attr-defined]
        assert converted.iloc[0] == 1  # type: ignore[attr-defined]


def test_integer_cast_keeps_existing_nulls() -> None:
    series = pd.Series([1, None], dtype="Int64")

    converted = _cast(series, IntegerType(bits=8), CastPolicy.RAISE)

    assert converted.isna().tolist() == [False, True]  # type: ignore[attr-defined]


@pytest.mark.parametrize("value", [2.0**63, -(2.0**64), float("inf")])
def test_float_out_of_range_is_not_wrapped(value: float) -> None:
    series = pd.Series([1.0, value], dtype="Float64")

    with pytest.raises(AdapterError, match="out of range"):
        _cast(series, IntegerType(), CastPolicy.RAISE)

    assert _cast(series, IntegerType(), CastPolicy.NULL).isna().tolist() == [  # type: ignore[attr-defined]
        False,
        True,
    ]


def test_unmatched_object_cells_are_null_after_a_left_join() -> None:
    builder = TransformationPlan.builder("join")
    left = builder.input("left", schema=Schema((Field("k", IntegerType()),)))
    right = builder.input(
        "right", schema=Schema((Field("k", IntegerType()), Field("s", StringType())))
    )
    joined = builder.join("joined", left=left, right=right, on=("k",), how="left")
    missing = builder.filter("missing", source=joined, where=col("s").is_null())
    plan = builder.output("result", missing).build()
    registry = EngineRegistry()
    registry.register(PandasEngineAdapter())

    result = TransformationRuntime(engines=registry).execute(
        plan,
        engine="pandas",
        inputs={
            "left": InputBinding.from_native(
                "left", pd.DataFrame({"k": [1, 2]}), engine="pandas"
            ),
            "right": InputBinding.from_native(
                "right",
                pd.DataFrame({"k": [1], "s": pd.Series(["x"], dtype="object")}),
                engine="pandas",
            ),
        },
    )

    assert result.output_handle.dataframe["k"].tolist() == [2]  # type: ignore[attr-defined]
