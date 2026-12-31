"""Standalone field coercion functions for direct use in PANTHER configuration code.

This module provides pure validation/coercion functions that accept a value and field name,
then return the validated/converted result or raise ``ValueError``. They are intended
for imperative call-sites where you need to validate a single value outside of a
Pydantic model context.

Contrast with ``panther.config.core.validators.pydantic_factories``, which provides
*factory functions* that return Pydantic-compatible validator callables.

Typical usage::

    from panther.config.core.components.field_coercion import validate_integer_field

    port = validate_integer_field(raw_value, "port")
"""

import logging
import math
from decimal import Decimal, InvalidOperation
from typing import Any


def refuse_boolean(value: Any, field_name: str) -> Any:
    """Refuse true or false as a number, before it could be read as 1 or 0.

    Args:
        value: The configured value, as given.
        field_name: Name of the field for the error message.

    Returns:
        The value, unchanged.

    Raises:
        ValueError: If the value is True or False.
    """
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be a number, got {value}")
    return value


def validate_integer_field(value: Any, field_name: str) -> int:
    """Convert various input types to integer with clear error messages.

    A string first has its surrounding whitespace dropped, of any script, so
    4443 after a no-break space loads as 4443; what is left is read in ASCII
    digits only, with an optional sign, and a character outside ASCII inside
    the number is refused. A string holding a dot is read exactly as a decimal
    number, so ``"4443.0"`` and ``"1.5e3"`` load as 4443 and 1500, with a
    warning. A refused value is logged once at ERROR, with the message of the
    ValueError, whatever the reason.

    Args:
        value: Input value to convert
        field_name: Name of the field for error messages

    Returns:
        Integer value

    Raises:
        ValueError: If conversion is not possible: the value is True or
            False, is of another type, a float that is not finite or has a
            fractional part, or a string that, once its surrounding
            whitespace is dropped, is not a number (``"1e3"`` without a dot
            and ``"nan"`` included), holds an underscore or a character
            outside ASCII (such as other scripts' digits), is a plain
            integer longer than 4300 digits (``int()``'s limit from Python
            3.10.7; 3.10.0 to 3.10.6 have none), is a decimal string with a
            fractional part (``"0.5"``, ``"1.0e-999"``), or is a decimal
            string too large for a float (``"1.5e400"``).
    """
    try:
        return _read_integer(value, field_name)
    except ValueError as error:
        logging.getLogger(__name__).error(str(error))
        raise


def _read_integer(value: Any, field_name: str) -> int:
    """Read an integer as validate_integer_field does, without logging a refusal.

    Args:
        value: Input value to convert.
        field_name: Name of the field for the messages.

    Returns:
        Integer value.

    Raises:
        ValueError: If conversion is not possible, for the reasons
            validate_integer_field names.
    """
    logger = logging.getLogger(__name__)

    refuse_boolean(value, field_name)
    if isinstance(value, int):
        return value
    elif isinstance(value, str):
        text = value.strip()
        try:
            # int() and Decimal() would also read underscores and other
            # scripts' digits, which are not read as a number here.
            if not text.isascii() or "_" in text:
                raise ValueError(value)
            if "." not in text:
                return int(text)
            # A decimal string is read exactly, not through a float, so that
            # a fractional part is seen and refused rather than truncated.
            number = Decimal(text)
            if not number.is_finite():
                raise ValueError(value)
        except (ValueError, InvalidOperation):
            raise ValueError(
                f"Invalid integer value '{value}' for field '{field_name}'. Expected integer or numeric string"
            )
        if number != number.to_integral_value():
            raise ValueError(
                f"Cannot convert decimal string '{value}' with fractional part "
                f"to integer for field '{field_name}'"
            )
        # Checked before int(), so that a huge exponent never builds a huge int.
        if math.isinf(float(number)):
            raise ValueError(
                f"Decimal string '{value}' is out of range for field '{field_name}'"
            )
        integer = int(number)
        logger.warning(
            f"Converting decimal string '{value}' to integer {integer} "
            f"for field '{field_name}'"
        )
        return integer
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(
                f"Cannot convert float {value} to integer for field '{field_name}'"
            )
        if value.is_integer():
            logger.warning(
                f"Converting float {value} to integer {int(value)} for field '{field_name}'"
            )
            return int(value)
        else:
            raise ValueError(
                f"Cannot convert float {value} with fractional part to integer for field '{field_name}'"
            )
    else:
        raise ValueError(
            f"Invalid type {type(value)} for field '{field_name}'. Expected integer, string, or float"
        )
