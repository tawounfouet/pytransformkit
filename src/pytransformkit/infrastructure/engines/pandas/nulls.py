"""NULL-preserving conversions into Pandas nullable dtypes.

NumPy integer, boolean and float columns cannot represent NULL. As soon as a row
is missing, Pandas stores IEEE NaN instead, which PyTransformKit deliberately
treats as a value. These helpers keep NULL and NaN apart at the points where the
framework itself builds a DataFrame.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from pytransformkit.domain.data.data_types import IntegerType
from pytransformkit.domain.data.schema import Schema


def arrow_to_pandas(table: Any) -> Any:
    """Convert an Arrow table to Pandas without collapsing NULL into NaN."""
    import pyarrow as pa

    dtypes = {
        pa.bool_(): pd.BooleanDtype(),
        pa.int8(): pd.Int8Dtype(),
        pa.int16(): pd.Int16Dtype(),
        pa.int32(): pd.Int32Dtype(),
        pa.int64(): pd.Int64Dtype(),
        pa.uint8(): pd.UInt8Dtype(),
        pa.uint16(): pd.UInt16Dtype(),
        pa.uint32(): pd.UInt32Dtype(),
        pa.uint64(): pd.UInt64Dtype(),
        pa.float32(): pd.Float32Dtype(),
        pa.float64(): pd.Float64Dtype(),
        pa.string(): pd.StringDtype(),
        pa.large_string(): pd.StringDtype(),
    }
    dataframe = table.to_pandas(types_mapper=dtypes.get)

    # Recent Pandas versions also turn a genuine NaN into NA on this path, so
    # float columns are rebuilt from the Arrow values and the Arrow NULL mask.
    for field in table.schema:
        if field.name not in dataframe.columns:
            continue
        if not (pa.types.is_float32(field.type) or pa.types.is_float64(field.type)):
            continue
        column = table.column(field.name)
        dataframe[field.name] = pd.Series(
            pd.arrays.FloatingArray(
                np.array(column.fill_null(0.0).to_numpy(), copy=True),
                np.array(column.is_null().to_numpy(), copy=True),
            ),
            index=dataframe.index,
        )
    return dataframe


def to_nullable(series: Any) -> Any:
    """Return an equivalent Series whose dtype can represent NULL.

    NaN in a NumPy float column stays NaN: only rows that become missing later,
    for instance through an outer join, will be NULL.
    """
    dtype = series.dtype
    if not isinstance(dtype, np.dtype):
        return series
    if dtype.kind in "iu":
        return series.astype(
            f"{'Int' if dtype.kind == 'i' else 'UInt'}{dtype.itemsize * 8}"
        )
    if dtype.kind == "b":
        return series.astype("boolean")
    if dtype.kind == "f" and dtype.itemsize in {4, 8}:
        return pd.Series(
            pd.arrays.FloatingArray(
                series.to_numpy(copy=True),
                np.zeros(len(series), dtype="bool"),
            ),
            index=series.index,
            name=series.name,
        )
    return series


def restore_integer_nulls(dataframe: Any, schema: Schema) -> Any:
    """Undo the float upcast Pandas applies to integer columns with gaps.

    A column declared integer cannot hold NaN, so NaN there can only be NULL.
    Columns with any other content are left untouched.
    """
    result = dataframe
    for field in schema.fields:
        if not isinstance(field.data_type, IntegerType):
            continue
        if field.name not in result.columns:
            continue
        series = result[field.name]
        if not isinstance(series.dtype, np.dtype) or series.dtype.kind != "f":
            continue
        values = series.to_numpy()
        missing = np.isnan(values)
        known = values[~missing]
        lower, upper = integer_bounds(field.data_type)
        if not missing.any() or not (
            np.isfinite(known).all()
            and (known == np.trunc(known)).all()
            and (known >= lower).all()
            and (known < upper + 1).all()
        ):
            continue
        prefix = "Int" if field.data_type.signed else "UInt"
        result = result.assign(
            **{field.name: series.astype(f"{prefix}{field.data_type.bits}")}
        )
    return result


def integer_bounds(data_type: IntegerType) -> tuple[int, int]:
    """Return the inclusive value range of a logical integer type."""
    if data_type.signed:
        limit = 1 << (data_type.bits - 1)
        return -limit, limit - 1
    return 0, (1 << data_type.bits) - 1


def integer_overflow_mask(series: Any, data_type: IntegerType) -> Any:
    """Return a NumPy mask of non-NULL values that do not fit the integer type."""
    lower, upper = integer_bounds(data_type)
    missing = series.isna().to_numpy(dtype="bool")
    dtype = getattr(series.dtype, "numpy_dtype", series.dtype)
    kind = getattr(dtype, "kind", "O")

    if kind == "b":
        return np.zeros(len(series), dtype="bool")

    if kind in "iu":
        values = series.to_numpy(dtype=dtype, na_value=0)
        source = np.iinfo(dtype)
        overflow = np.zeros(len(series), dtype="bool")
        # Compare only with bounds the source dtype can represent.
        if source.min < lower:
            overflow |= values < lower
        if source.max > upper:
            overflow |= values > upper
        return overflow & ~missing

    if kind == "f":
        values = np.trunc(series.to_numpy(dtype="float64", na_value=0.0))
        # ``upper + 1`` is a power of two, hence exact as a float; NaN fails both.
        fits = (values >= float(lower)) & (values < float(upper + 1))
        return ~fits & ~missing

    return np.fromiter(
        (
            not absent and not lower <= value <= upper
            for value, absent in zip(series, missing, strict=True)
        ),
        dtype="bool",
        count=len(series),
    )
