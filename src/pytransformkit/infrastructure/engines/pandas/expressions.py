"""Compilation of logical Expressions to Pandas values."""

import operator as operators
from collections.abc import Callable, Mapping
from typing import Any

import numpy as np
import pandas as pd

from pytransformkit.domain.expressions.base import Expression
from pytransformkit.domain.expressions.binary import BinaryExpression
from pytransformkit.domain.expressions.functions import FunctionCall
from pytransformkit.domain.expressions.literals import Literal
from pytransformkit.domain.expressions.operators import (
    BinaryOperator,
    UnaryOperator,
)
from pytransformkit.domain.expressions.predicates import (
    IsNotNullExpression,
    IsNullExpression,
)
from pytransformkit.domain.expressions.references import ColumnReference
from pytransformkit.domain.expressions.unary import UnaryExpression
from pytransformkit.errors.engine import AdapterError

_COMPARISONS: dict[BinaryOperator, Callable[[Any, Any], Any]] = {
    BinaryOperator.EQ: operators.eq,
    BinaryOperator.NE: operators.ne,
    BinaryOperator.LT: operators.lt,
    BinaryOperator.LE: operators.le,
    BinaryOperator.GT: operators.gt,
    BinaryOperator.GE: operators.ge,
}


class PandasExpressionCompiler:
    """Compile portable Expression trees to Pandas Series/scalars."""

    def compile(
        self,
        expression: Expression,
        dataframe: Any,
    ) -> Any:
        if isinstance(expression, ColumnReference):
            return _column_reference(dataframe, expression)

        if isinstance(expression, Literal):
            return expression.value

        if isinstance(expression, BinaryExpression):
            return self._compile_binary(expression, dataframe)

        if isinstance(expression, UnaryExpression):
            operand = self.compile(expression.operand, dataframe)
            if expression.operator is UnaryOperator.NOT:
                return _logical_not(operand)
            if expression.operator is UnaryOperator.NEGATE:
                return -operand
            raise AdapterError(
                f"Unsupported unary operator {expression.operator.value!r}."
            )

        if isinstance(expression, IsNullExpression):
            return self._is_null(self.compile(expression.operand, dataframe))

        if isinstance(expression, IsNotNullExpression):
            return _logical_not(
                self._is_null(self.compile(expression.operand, dataframe))
            )

        if isinstance(expression, FunctionCall):
            return self._compile_function(expression, dataframe)

        raise AdapterError(
            f"Unsupported Expression node {type(expression).__name__!r}."
        )

    def _compile_binary(
        self,
        expression: BinaryExpression,
        dataframe: Any,
    ) -> Any:
        left = self.compile(expression.left, dataframe)
        right = self.compile(expression.right, dataframe)
        operator = expression.operator

        if (_is_null_scalar(left) or _is_null_scalar(right)) and operator in (
            _COMPARISONS
        ):
            return pd.Series(
                pd.NA,
                index=dataframe.index,
                dtype="boolean",
            )

        if operator in _COMPARISONS:
            return _compare(left, right, _COMPARISONS[operator])
        if operator is BinaryOperator.ADD:
            return left + right
        if operator is BinaryOperator.SUB:
            return left - right
        if operator is BinaryOperator.MUL:
            return left * right
        if operator is BinaryOperator.DIV:
            return left / right
        if operator is BinaryOperator.AND:
            return _as_boolean(left) & _as_boolean(right)
        if operator is BinaryOperator.OR:
            return _as_boolean(left) | _as_boolean(right)

        raise AdapterError(f"Unsupported binary operator {operator.value!r}.")

    def _compile_function(
        self,
        expression: FunctionCall,
        dataframe: Any,
    ) -> Any:
        name = expression.function.value
        arguments = tuple(
            self.compile(argument, dataframe) for argument in expression.arguments
        )

        if name == "core.lower":
            return _string_unary(arguments[0], "lower")
        if name == "core.upper":
            return _string_unary(arguments[0], "upper")
        if name == "core.trim":
            return _string_unary(arguments[0], "strip")
        if name == "core.concat":
            return _concat(arguments)
        if name == "core.temporal.year":
            return _temporal_component(arguments[0], "year")
        if name == "core.temporal.month":
            return _temporal_component(arguments[0], "month")
        if name == "core.temporal.day":
            return _temporal_component(arguments[0], "day")
        if name == "core.temporal.hour":
            return _temporal_component(arguments[0], "hour")
        if name == "core.temporal.minute":
            return _temporal_component(arguments[0], "minute")
        if name == "core.temporal.second":
            return _temporal_component(arguments[0], "second")
        if name == "core.temporal.to_date":
            return _to_date(arguments[0])
        if name == "core.temporal.normalize_timestamp":
            return _normalize_timestamp(
                arguments[0],
                timezone=arguments[1],
            )
        if name == "core.temporal.convert_timezone":
            return _convert_timezone(
                arguments[0],
                timezone=arguments[1],
            )
        if name == "core.temporal.duration_between":
            return arguments[1] - arguments[0]

        raise AdapterError(f"Pandas does not compile logical function {name!r}.")

    @staticmethod
    def _is_null(value: Any) -> Any:
        if isinstance(value, pd.Series):
            return logical_null_mask(value).astype("boolean")
        return _logical_is_null_scalar(value)


def _column_reference(
    dataframe: Any,
    expression: ColumnReference,
) -> Any:
    parts = expression.path.parts
    value = dataframe[parts[0]]
    for part in parts[1:]:
        value = value.map(lambda item, key=part: _nested_value(item, key))
    return value


def _nested_value(value: object, key: str) -> object:
    if value is None or value is pd.NA:
        return pd.NA
    if isinstance(value, Mapping):
        return value.get(key, pd.NA)
    try:
        return getattr(value, key)
    except AttributeError as error:
        raise AdapterError(
            f"Pandas nested value does not expose field {key!r}."
        ) from error


def _temporal_component(value: Any, component: str) -> Any:
    if isinstance(value, pd.Series):
        converted = pd.to_datetime(value)
        return getattr(converted.dt, component).astype("Int32")
    if _is_null_scalar(value):
        return pd.NA
    converted = pd.Timestamp(value)
    return int(getattr(converted, component))


def _to_date(value: Any) -> Any:
    if isinstance(value, pd.Series):
        return pd.to_datetime(value).dt.date
    if _is_null_scalar(value):
        return pd.NA
    return pd.Timestamp(value).date()


def _normalize_timestamp(
    value: Any,
    *,
    timezone: object,
) -> Any:
    target = str(timezone)
    if isinstance(value, pd.Series):
        converted = pd.to_datetime(value)
        current = converted.dt.tz
        if current is not None:
            converted = converted.dt.tz_localize(None)
        return converted.dt.tz_localize(target)
    if _is_null_scalar(value):
        return pd.NaT
    converted = pd.Timestamp(value)
    if converted.tzinfo is not None:
        converted = converted.tz_localize(None)
    return converted.tz_localize(target)


def _convert_timezone(
    value: Any,
    *,
    timezone: object,
) -> Any:
    target = str(timezone)
    if isinstance(value, pd.Series):
        return pd.to_datetime(value).dt.tz_convert(target)
    if _is_null_scalar(value):
        return pd.NaT
    return pd.Timestamp(value).tz_convert(target)


def logical_null_mask(series: Any) -> Any:
    """Return which rows are logically NULL, keeping IEEE NaN distinct from NULL."""
    dtype = series.dtype
    if dtype == "object":
        return series.map(_logical_is_null_scalar).astype("bool")
    if isinstance(dtype, np.dtype) and dtype.kind == "f":
        # A NumPy float column has no NULL representation: NaN is a value.
        return pd.Series(False, index=series.index, dtype="bool")
    return series.isna()


def _compare(
    left: Any,
    right: Any,
    comparison: Callable[[Any, Any], Any],
) -> Any:
    """Compare with SQL three-valued logic: a NULL operand yields NULL.

    Pandas only does this for its nullable dtypes. For object, str and datetime
    columns a missing value compares unequal to everything, or raises.
    """
    operands = [item for item in (left, right) if isinstance(item, pd.Series)]
    nulls = None
    for operand in operands:
        mask = logical_null_mask(operand).to_numpy(dtype="bool", copy=True)
        nulls = mask if nulls is None else nulls | mask
    if nulls is None or not nulls.any():
        return comparison(left, right)

    known = ~nulls
    compared = comparison(
        left.iloc[known] if isinstance(left, pd.Series) else left,
        right.iloc[known] if isinstance(right, pd.Series) else right,
    )
    values = np.zeros(len(nulls), dtype="bool")
    values[known] = compared.to_numpy(dtype="bool", na_value=False)
    return pd.Series(
        pd.arrays.BooleanArray(values, nulls),
        index=operands[0].index,
    )


def _as_boolean(value: Any) -> Any:
    """Give object boolean columns NULL-aware logical operators."""
    if isinstance(value, pd.Series) and value.dtype == "object":
        return value.astype("boolean")
    return pd.NA if value is None else value


def _logical_not(value: Any) -> Any:
    if isinstance(value, pd.Series):
        return ~_as_boolean(value)
    if _is_null_scalar(value):
        return pd.NA
    # ``~True`` is the truthy integer -2 for a Python bool.
    return not value


def _is_null_scalar(value: Any) -> bool:
    if isinstance(value, pd.Series):
        return False
    return value is None or value is pd.NA


def _logical_is_null_scalar(value: Any) -> bool:
    if value is None or value is pd.NA or value is pd.NaT:
        return True
    try:
        unequal_to_self = value != value
    except Exception:
        unequal_to_self = False
    if isinstance(unequal_to_self, bool) and unequal_to_self:
        return False
    try:
        result = pd.isna(value)
    except (TypeError, ValueError):
        return False
    return bool(result) if isinstance(result, bool) else False


def _string_unary(value: Any, method: str) -> Any:
    if isinstance(value, pd.Series):
        accessor = value.astype("string").str
        return getattr(accessor, method)()

    if _is_null_scalar(value):
        return pd.NA

    return getattr(str(value), method)()


def _concat(values: tuple[Any, ...]) -> Any:
    if not values:
        raise AdapterError("Pandas concat requires at least one value.")

    normalized = tuple(_as_string(value) for value in values)
    result = normalized[0]

    for value in normalized[1:]:
        result = result + value

    return result


def _as_string(value: Any) -> Any:
    if isinstance(value, pd.Series):
        return value.astype("string")
    if _is_null_scalar(value):
        return pd.NA
    return str(value)
