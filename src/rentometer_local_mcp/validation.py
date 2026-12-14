"""Rules that span more than one argument, and the identity of a call.

Single-argument rules (a range, a pattern, a list of allowed values) live on
the tool parameters in ``tools.py``, where they also appear in each tool's
published schema. This module holds what a schema can't say: exactly one kind
of location, a filter that needs a bedroom count, a minimum that must not
exceed its maximum.

Every refusal here is an :class:`InputError` that names the argument and the
rule. It never repeats the value: whatever was typed into the wrong argument
stays out of the error, the log and the transcript.

The second job is :func:`identity`: one canonical text for a call's *effective*
request. Two calls that would send the same search get the same identity, so
the second is recognised as a repeat. Spelling out a default, different letter
case or spacing do not make a new call. Two spellings of one address still do:
only Rentometer's geocoder can say they are the same place.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from typing import Any, Final

from .netpolicy import Scalar

DEFAULT_LOOK_BACK_DAYS: Final = 365

_CONTROL: Final = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_DATE: Final = re.compile(r"\d{4}-\d{2}-\d{2}")

#: The filters a search may carry besides its location and bedroom count.
FILTER_NAMES: Final = (
    "baths",
    "building_type",
    "look_back_days",
    "end_date",
    "min_price",
    "max_price",
    "min_sqft",
    "max_sqft",
)


class InputError(Exception):
    """An argument broke a rule. ``field`` is a published argument name.

    ``rule`` finishes the sentence the argument's name starts: "bedrooms" and
    "is required for an address or point search." A rule about several
    arguments at once doesn't read that way, so it is passed as a sentence of
    its own with ``whole=True``. Neither ever repeats a value.
    """

    def __init__(self, field: str, rule: str, *, whole: bool = False) -> None:
        self.text = rule if whole else f"{field} {rule}"
        super().__init__(self.text)
        self.field = field
        self.rule = rule


def clean_line(field: str, value: str, *, low: int, high: int) -> str:
    """One line of text, trimmed, within length bounds, with no control characters."""
    text = value.strip()
    if _CONTROL.search(text):
        raise InputError(field, "must not contain control characters or line breaks.")
    if not low <= len(text) <= high:
        raise InputError(field, f"must be {low} to {high} characters.")
    return text


def _finite(field: str, value: float) -> float:
    if not math.isfinite(value):
        raise InputError(field, "must be a finite number.")
    return value


def check_end_date(value: str, *, today: date) -> str:
    """A historical search's end date: a real date, not in the future."""
    text = value.strip()
    if not _DATE.fullmatch(text):
        raise InputError("end_date", "must be a date written YYYY-MM-DD.")
    try:
        parsed = date.fromisoformat(text)
    except ValueError:
        raise InputError("end_date", "must be a real calendar date.") from None
    # One day of slack either way: the caller's "today" and Rentometer's can
    # differ by a time zone.
    if parsed > today + timedelta(days=1):
        raise InputError("end_date", "must not be in the future.")
    if parsed < today - timedelta(days=5 * 366 + 1):
        raise InputError("end_date", "must be within the last 5 years.")
    return text


def search_query(
    *,
    address: str | None,
    latitude: float | None,
    longitude: float | None,
    slug: str | None,
    bedrooms: int | None,
    filters: Mapping[str, Scalar | None],
    radius_miles: float | None,
    allow_slug: bool,
    today: date,
) -> dict[str, Scalar]:
    """The query for a rent search, after every cross-argument rule has passed."""
    by_address = address is not None and address.strip() != ""
    by_point = latitude is not None or longitude is not None
    by_slug = slug is not None and slug.strip() != ""
    if by_slug and not allow_slug:
        raise InputError("slug", "is not accepted by this tool.")
    chosen = sum((by_address, by_point, by_slug))
    if chosen == 0:
        names = (
            "address, latitude with longitude, or slug"
            if allow_slug
            else ("address, or latitude with longitude")
        )
        raise InputError("address", f"Give exactly one location: {names}.", whole=True)
    if chosen > 1:
        raise InputError("address", "Give exactly one kind of location, not several.", whole=True)

    query: dict[str, Scalar] = {}
    if by_address:
        query["address"] = clean_line("address", address or "", low=3, high=300)
    elif by_point:
        if latitude is None or longitude is None:
            raise InputError("latitude", "Give latitude and longitude together.", whole=True)
        query["latitude"] = _finite("latitude", latitude)
        query["longitude"] = _finite("longitude", longitude)
    else:
        query["slug"] = clean_line("slug", slug or "", low=1, high=200)

    given = {name: value for name, value in filters.items() if value is not None}
    if by_slug:
        if radius_miles is not None:
            raise InputError("radius_miles", "can't be combined with slug.")
        if given and bedrooms is None:
            raise InputError("bedrooms", "is required once any filter is set on an area search.")
    elif bedrooms is None:
        raise InputError("bedrooms", "is required for an address or point search.")

    if bedrooms is not None:
        query["bedrooms"] = bedrooms
    for name in FILTER_NAMES:
        value = given.get(name)
        if value is None:
            continue
        if name == "end_date":
            query[name] = check_end_date(str(value), today=today)
        else:
            query[name] = value
    if radius_miles is not None:
        query["radius_miles"] = _finite("radius_miles", radius_miles)

    _ordered("min_price", "max_price", query)
    _ordered("min_sqft", "max_sqft", query)
    return query


def _ordered(low_name: str, high_name: str, query: Mapping[str, Scalar]) -> None:
    low, high = query.get(low_name), query.get(high_name)
    if isinstance(low, int | float) and isinstance(high, int | float) and low > high:
        raise InputError(low_name, f"must not exceed {high_name}.")


#: Arguments whose text is free-form, where letter case and spacing carry no
#: meaning. Everything else (a token, a slug, a metric key, a batch id) is an
#: identifier and is compared exactly: two tokens that differ only in case are
#: two searches.
_FREE_TEXT: Final = frozenset({"address", "q"})


def _normal(value: Any, key: str | None = None) -> Any:
    """A value in the form identities compare."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        if key in _FREE_TEXT:
            return " ".join(value.split()).casefold()
        return value.strip()
    if isinstance(value, float):
        # 3 and 3.0 are one number. Nothing else is rounded: two bounds that
        # differ in the seventh place are two requests.
        return int(value) if value.is_integer() else value
    if isinstance(value, Mapping):
        return {str(k): _normal(v, str(k)) for k, v in sorted(value.items()) if v is not None}
    if isinstance(value, Sequence):
        return [_normal(item, key) for item in value]
    return value


def normal_search(query: Mapping[str, Scalar]) -> dict[str, Any]:
    """A search's parameters with defaults folded away, for comparing."""
    normal: dict[str, Any] = dict(_normal(dict(query)))
    if normal.get("look_back_days") == DEFAULT_LOOK_BACK_DAYS:
        del normal["look_back_days"]
    return normal


def identity(operation: str, parameters: Any) -> str:
    """Canonical text for one effective request. Equal text means the same call."""
    return json.dumps([operation, _normal(parameters)], sort_keys=True, separators=(",", ":"))
