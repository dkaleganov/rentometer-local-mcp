"""What leaves the server: an allowlist per operation.

A response from Rentometer is never passed on as it arrived. Each operation has
a spec here that names the fields a result may carry, and
:func:`project` keeps those and nothing else. A field the spec doesn't name is
dropped and counted, so a result says how much it left out and a new field
that Rentometer adds tomorrow cannot reach a model by default.

What is on no list, by design: ``links`` and ``poll_url`` (they can carry a
signed ``auth_key`` that works without the API key), ``account_email`` and
``user_id`` (identity), ``key_prefix`` (part of the credential).

Three rules apply to every value that is kept:

* **Numbers are never altered.** The allowlist is about names. A rent figure
  passes through exactly as Rentometer sent it. The one exception is a value
  that isn't a finite number (an overflowing ``1e999``): JSON can't carry it,
  so it is dropped and counted.
* **Text is escaped and bounded.** Control characters, invisible and
  direction-changing characters, and unpaired surrogates become visible
  ``\\uXXXX`` escapes, and a string over the limit is cut and counted. Text in a
  listing or a release note was written by someone else; escaping keeps it from
  hiding anything, though it can't stop a model from reading it as an
  instruction, which is why the server instructions call it data.
* **A URL must be plain HTTPS** with no user name, and any query parameter whose
  name suggests a signature or a credential is removed. Anything else is dropped.

Where Rentometer documents a map with open-ended keys (bedroom counts, data
sources), the keys must be short and plain. What each outside source holds
inside an area's facts has no fixed list of names, so it gets the generic safe
form: plain keys, scalar values, bounded depth, no link-like or identity-like
names. The Atlas screener's response is documented nowhere; its spec lists the
fields observed live, and anything else is dropped and counted.
"""

from __future__ import annotations

import itertools
import math
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Final
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .netpolicy import CREDENTIAL_PARAMETERS

TEXT_LIMIT: Final = 4_000
NODE_BUDGET: Final = 60_000
#: What one row of a long paid list may hold. Each batch row was paid for, so
#: rows don't share one budget: a big batch must stay readable to its last row.
ROW_BUDGET: Final = 2_000

_SAFE_KEY: Final = re.compile(r"[A-Za-z0-9_.+ -]{1,64}")

#: How a field name is read: split into words at punctuation and at a change
#: of letter case, so ``userId``, ``user_id`` and ``USER-ID`` are the same two
#: words. Names are judged by whole words. Judging by fragments would drop
#: ``accounting_jobs`` for holding "account" and ``smartphone_pct`` for
#: holding "phone".
_WORD: Final = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")

#: A name is dropped when any one of its words is one of these.
_DENIED_WORDS: Final = frozenset(
    {
        "links", "href", "pollurl", "apikey", "authkey", "keyprefix", "authorization",
        "token", "tokens", "secret", "secrets", "password", "passwd", "credential",
        "credentials", "email", "emails", "userid", "accountid", "username", "ipaddress",
        "firstname", "lastname", "fullname", "phonenumber", "ssn",
    }
)  # fmt: skip

#: Or when two words in a row are one of these pairs.
_DENIED_PAIRS: Final = frozenset(
    {
        ("poll", "url"), ("api", "key"), ("auth", "key"), ("key", "prefix"), ("access", "key"),
        ("user", "id"), ("user", "name"), ("user", "email"), ("account", "id"),
        ("account", "number"), ("account", "name"), ("account", "email"), ("account", "holder"),
        ("customer", "id"), ("customer", "number"), ("customer", "name"), ("member", "id"),
        ("member", "number"), ("member", "name"), ("contact", "name"), ("contact", "email"),
        ("contact", "phone"), ("contact", "info"), ("billing", "address"), ("billing", "name"),
        ("billing", "email"), ("card", "number"), ("ip", "address"), ("first", "name"),
        ("last", "name"), ("full", "name"), ("phone", "number"),
    }
)  # fmt: skip

#: Or when the whole name is one of these. They are too ordinary to deny as a
#: word inside a longer name: ``owner_occupied_pct`` is census data.
_DENIED_NAMES: Final = frozenset(
    {
        "link", "uid", "ip", "user", "owner", "login", "account", "contact", "member",
        "customer", "billing", "phone", "signature", "dob",
    }
)  # fmt: skip

#: Query parameters that sign or authorise a URL, by fragment of their name.
_SIGNING_FRAGMENTS: Final = (
    "key",
    "sig",
    "token",
    "auth",
    "secret",
    "password",
    "credential",
    "expires",
    "policy",
    "xamz",
    "xgoog",
)

_PLAIN: Final = re.compile(r"[^a-z0-9]")


def denied_name(name: str) -> bool:
    """Whether a field name looks like a link, a credential or an identity.

    This is a denylist, used only where Rentometer documents no fixed list of
    names. It can't be complete: a name nobody thought of passes.
    """
    words = [word.lower() for word in _WORD.findall(name)]
    if not words:
        return True
    if "".join(words) in _DENIED_NAMES or words[-1] == "signature":
        return True
    if any(word in _DENIED_WORDS for word in words):
        return True
    return any(pair in _DENIED_PAIRS for pair in itertools.pairwise(words))


def _signing_parameter(name: str) -> bool:
    plain = _PLAIN.sub("", name.lower())
    return name.lower() in CREDENTIAL_PARAMETERS or any(
        fragment in plain for fragment in _SIGNING_FRAGMENTS
    )


#: Code point ranges that would let text hide or reorder what a reader sees:
#: C0 and C1 controls other than tab and line feed, zero-width and
#: direction-changing characters, line and paragraph separators, the byte order
#: mark, unpaired surrogates, tag characters, variation selectors, and the
#: fillers and blanks that print as nothing (Hangul fillers, the braille blank).
#: Written as numbers so this source file holds none of them.
_UNSAFE_RANGES: Final = (
    (0x00, 0x08),
    (0x0B, 0x1F),
    (0x7F, 0x9F),
    (0xAD, 0xAD),
    (0x34F, 0x34F),
    (0x61C, 0x61C),
    (0x115F, 0x1160),
    (0x17B4, 0x17B5),
    (0x180B, 0x180F),
    (0x200B, 0x200F),
    (0x2028, 0x202E),
    (0x2060, 0x206F),
    (0x2800, 0x2800),
    (0x3164, 0x3164),
    (0xFE00, 0xFE0F),
    (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0),
    (0xFFF9, 0xFFFB),
    (0xD800, 0xDFFF),
    (0x1D173, 0x1D17A),
    (0xE0000, 0xE007F),
    (0xE0100, 0xE01EF),
)
_UNSAFE_CHAR: Final = re.compile(
    "["
    + "".join(f"{re.escape(chr(low))}-{re.escape(chr(high))}" for low, high in _UNSAFE_RANGES)
    + "]"
)


def _escape(match: re.Match[str]) -> str:
    code = ord(match.group())
    return f"\\u{code:04x}" if code <= 0xFFFF else f"\\U{code:08x}"


@dataclass
class Stats:
    """What a projection dropped or cut, so the result can say so."""

    omitted_fields: int = 0
    truncated_text: int = 0
    escaped_text: int = 0
    nodes: int = 0
    #: How many nodes the part being projected may hold.
    budget: int = NODE_BUDGET
    #: A function that removes credential-like text; set by the caller.
    guard: Callable[[str], str] = field(default=lambda text: text)


def clean_text(value: str, stats: Stats, *, limit: int = TEXT_LIMIT) -> str:
    """``value`` made safe to show: guarded, escaped and bounded."""
    text = stats.guard(value)
    escaped, count = _UNSAFE_CHAR.subn(_escape, text)
    if count:
        stats.escaped_text += 1
    if len(escaped) > limit:
        stats.truncated_text += 1
        escaped = escaped[:limit]
    return escaped


def clean_url(value: str, stats: Stats) -> str | None:
    """``value`` when it is a plain HTTPS URL, with credential parameters removed."""
    try:
        parts = urlsplit(value.strip())
        if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
            return None
        query = [
            (name, item)
            for name, item in parse_qsl(parts.query, keep_blank_values=True)
            if not _signing_parameter(name)
        ]
    except ValueError:
        return None
    rebuilt = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))
    return clean_text(rebuilt, stats, limit=2_000)


class Spec:
    """How one value is projected. Returns ``_DROP`` to leave the value out."""

    def apply(self, value: Any, stats: Stats) -> Any:  # pragma: no cover - interface
        raise NotImplementedError


_DROP: Final = object()


class _Leaf(Spec):
    """A scalar: number, string, boolean or null. Numbers pass untouched."""

    def apply(self, value: Any, stats: Stats) -> Any:
        stats.nodes += 1
        if isinstance(value, float) and not math.isfinite(value):
            # Not a number JSON can carry. Dropped and counted, never guessed.
            return _DROP
        if value is None or isinstance(value, bool | int | float):
            return value
        if isinstance(value, str):
            return clean_text(value, stats)
        return _DROP


class _Url(Spec):
    def apply(self, value: Any, stats: Stats) -> Any:
        stats.nodes += 1
        if value is None:
            return None
        if not isinstance(value, str):
            return _DROP
        cleaned = clean_url(value, stats)
        return _DROP if cleaned is None else cleaned


LEAF: Final = _Leaf()
URL: Final = _Url()


class Obj(Spec):
    """An object with a fixed set of allowed names."""

    def __init__(self, leaves: Iterable[str] = (), **children: Spec) -> None:
        self.fields: dict[str, Spec] = dict.fromkeys(leaves, LEAF)
        self.fields.update(children)

    def apply(self, value: Any, stats: Stats) -> Any:
        stats.nodes += 1
        if value is None:
            return None
        if not isinstance(value, Mapping):
            return _DROP
        kept: dict[str, Any] = {}
        for name, item in value.items():
            spec = self.fields.get(name) if isinstance(name, str) else None
            if spec is None or stats.nodes > stats.budget:
                stats.omitted_fields += 1
                continue
            projected = spec.apply(item, stats)
            if projected is _DROP:
                stats.omitted_fields += 1
            else:
                kept[name] = projected
        return kept


class Items(Spec):
    """A list, each item projected by one spec, bounded in length.

    ``each`` gives every item a node budget of its own and counts the item as
    one node of its parent. Without it the items share the parent's budget,
    and a long list of large items stops partway.
    """

    def __init__(self, item: Spec, limit: int, *, each: int | None = None) -> None:
        self.item = item
        self.limit = limit
        self.each = each

    def _one(self, item: Any, stats: Stats) -> Any:
        if self.each is None:
            return self.item.apply(item, stats)
        outer_nodes, outer_budget = stats.nodes, stats.budget
        stats.nodes, stats.budget = 0, self.each
        try:
            return self.item.apply(item, stats)
        finally:
            stats.nodes, stats.budget = outer_nodes + 1, outer_budget

    def apply(self, value: Any, stats: Stats) -> Any:
        stats.nodes += 1
        if value is None:
            return None
        if not isinstance(value, list):
            return _DROP
        kept: list[Any] = []
        for item in value[: self.limit]:
            if item is None or stats.nodes > stats.budget:
                # A null row carries nothing, and code that reads rows must
                # never meet one.
                stats.omitted_fields += 1
                continue
            projected = self._one(item, stats)
            if projected is _DROP:
                stats.omitted_fields += 1
            else:
                kept.append(projected)
        stats.omitted_fields += max(0, len(value) - self.limit)
        return kept


class Keyed(Spec):
    """A map whose keys Rentometer chooses. Keys must be short and plain."""

    def __init__(self, item: Spec, limit: int = 200) -> None:
        self.item = item
        self.limit = limit

    def apply(self, value: Any, stats: Stats) -> Any:
        stats.nodes += 1
        if value is None:
            return None
        if not isinstance(value, Mapping):
            return _DROP
        kept: dict[str, Any] = {}
        for name, item in value.items():
            if (
                not isinstance(name, str)
                or not _SAFE_KEY.fullmatch(name)
                or denied_name(name)
                # A name that is, or holds, part of the credential.
                or stats.guard(name) != name
                or len(kept) >= self.limit
                or stats.nodes > stats.budget
            ):
                stats.omitted_fields += 1
                continue
            projected = self.item.apply(item, stats)
            if projected is _DROP:
                stats.omitted_fields += 1
            else:
                kept[name] = projected
        return kept


class Generic(Spec):
    """The safe form for data with no documented shape.

    Plain keys, scalars, lists and nested objects to a fixed depth. A name that
    looks like a link, a credential or an identity is dropped. A string that is
    a URL is kept only as plain HTTPS.
    """

    def __init__(self, depth: int = 5, list_limit: int = 200) -> None:
        self.depth = depth
        self.list_limit = list_limit

    def apply(self, value: Any, stats: Stats) -> Any:
        return self._walk(value, stats, self.depth)

    def _walk(self, value: Any, stats: Stats, depth: int) -> Any:
        stats.nodes += 1
        if isinstance(value, float) and not math.isfinite(value):
            return _DROP
        if value is None or isinstance(value, bool | int | float):
            return value
        if isinstance(value, str):
            if value.lstrip().lower().startswith(("http://", "https://")):
                cleaned = clean_url(value, stats)
                return _DROP if cleaned is None else cleaned
            return clean_text(value, stats)
        if depth <= 0 or stats.nodes > stats.budget:
            return _DROP
        if isinstance(value, list):
            kept_items: list[Any] = []
            for item in value[: self.list_limit]:
                projected = self._walk(item, stats, depth - 1)
                if projected is _DROP:
                    stats.omitted_fields += 1
                else:
                    kept_items.append(projected)
            stats.omitted_fields += max(0, len(value) - self.list_limit)
            return kept_items
        if isinstance(value, Mapping):
            kept: dict[str, Any] = {}
            for name, item in value.items():
                if (
                    not isinstance(name, str)
                    or not _SAFE_KEY.fullmatch(name)
                    or denied_name(name)
                    or stats.guard(name) != name
                ):
                    stats.omitted_fields += 1
                    continue
                projected = self._walk(item, stats, depth - 1)
                if projected is _DROP:
                    stats.omitted_fields += 1
                else:
                    kept[name] = projected
            return kept
        return _DROP


def project(value: Any, spec: Spec, stats: Stats) -> dict[str, Any]:
    """Project a response body. A body that is not an object projects to nothing."""
    projected = spec.apply(value, stats)
    return projected if isinstance(projected, dict) else {}


# --------------------------------------------------------------------- specs
#
# Field names below are the ones Rentometer's API documentation gives for each
# response. They are facts about an interface, written out here so that every
# name a result can carry is visible in one file.

AREA: Final = Obj(["slug", "name", "type", "area_type", "geoid", "parent_slug"])

_FACT: Final = Obj(["value", "source_level", "source_slug", "bedrooms", "as_of"])

SUMMARY: Final = Obj(
    [
        "address", "latitude", "longitude", "bedrooms", "baths", "building_type",
        "look_back_days", "end_date", "min_price", "max_price", "min_sqft", "max_sqft",
        "mean", "median", "min", "max", "percentile_5", "percentile_10", "percentile_20",
        "percentile_25", "percentile_50", "percentile_75", "percentile_80", "percentile_90",
        "percentile_95", "std_dev", "samples", "radius_miles", "credits_remaining", "token",
    ],
    area=AREA,
    atlas=Items(AREA, 20),
    facts=Keyed(_FACT, 40),
    quickview_url=URL,
)  # fmt: skip

_COMP: Final = Obj(
    [
        "address", "latitude", "longitude", "distance", "price", "sqft", "dollar_sqft",
        "bedrooms", "baths", "property_type", "last_seen", "outlier",
    ]
)  # fmt: skip

NEARBY_COMPS: Final = Obj(
    [
        "search_address", "search_latitude", "search_longitude", "count",
        "credits_remaining", "end_date",
    ],
    nearby_properties=Items(_COMP, 50),
)  # fmt: skip

_LISTING: Final = Obj(["id", "bedrooms", "baths", "price", "sqft", "price_per_sqft", "last_seen"])

PROPERTY_RENTS: Final = Obj(
    [
        "formatted_address", "latitude", "longitude", "count", "average_update_days",
        "premium_credits_remaining",
    ],
    property_listings=Items(_LISTING, 200),
)  # fmt: skip

BATCH_ACCEPTED: Final = Obj(["batch_id", "status", "properties_count"])

_BATCH_INPUT: Final = Obj(
    [
        "address", "latitude", "longitude", "bedrooms", "baths", "building_type",
        "look_back_days", "end_date", "min_price", "max_price", "min_sqft", "max_sqft",
        "radius_miles",
    ]
)  # fmt: skip

#: A row's rent statistics arrive under ``data`` (observed live 2026-12-14).
#: The documentation names the field ``summary``; both are accepted. ``index``
#: is the row's position, from 0, in the properties that were submitted.
_BATCH_ROW: Final = Obj(
    ["status", "error", "index"], input=_BATCH_INPUT, data=SUMMARY, summary=SUMMARY
)

BATCH_STATUS: Final = Obj(
    [
        "batch_id", "status", "total_requested", "total_successful", "total_failed",
        "credits_charged", "credits_remaining", "processing_time_ms",
    ],
    progress=Obj(["completed", "total", "percent"]),
    results=Items(_BATCH_ROW, 1_000, each=ROW_BUDGET),
)  # fmt: skip

PRO_REPORT: Final = Obj(["status", "token", "retry_after", "pro_report_credits_remaining"])

ATLAS_SEARCH: Final = Obj(
    results=Items(
        # has_rental_data is not in the documentation; observed live 2026-12-14.
        Obj(
            [
                "slug",
                "name",
                "type",
                "area_type",
                "land_area_sq_mi",
                "record_density",
                "has_rental_data",
            ]
        ),
        50,
    )
)

_STATS: Final = Obj(["min", "max", "mean", "median", "count"])
_GROUPED: Final = Obj(["avg", "median", "min", "max", "percentile_25", "percentile_75"])
_BUILDING: Final = Obj(["median", "yoy_pct"], by_bedroom=Keyed(Obj(["median", "yoy_pct"]), 12))

_RENT_BREAKDOWN: Final = Obj(
    ["samples", "mean", "median", "min", "max", "percentile_25", "percentile_75"],
    bedroom_stats=Keyed(_STATS, 12),
    grouped_breakdown_stats=Keyed(Keyed(_GROUPED, 12), 12),
    derived=Obj(
        [
            "yoy_pct", "yoy_basis", "gross_yield_pct", "rent_to_income_pct",
            "vs_acs_gross_rent_pct", "acs_vintage", "computed_at",
        ]
    ),
    building_types=Obj(["yoy_basis", "computed_at"], house=_BUILDING, apartment=_BUILDING),
)  # fmt: skip

_PROVENANCE: Final = Obj(
    ["name", "vintage", "geoid", "summary_level"],
    methodology_url=URL,
    metrics=Items(
        Obj(["key", "label", "description", "derivation"], tables=Items(LEAF, 20), deep_link=URL),
        200,
    ),
)

#: The outside sources Rentometer documents for an area. A source it adds
#: later is dropped and counted until it is added here.
FACT_SOURCES: Final = (
    "acs", "hud_fmr", "hud_chas", "bls_laus", "bls_qcew", "census_bps", "nces_ccd",
    "nces_ccd_finance", "pep", "fhfa_hpi", "osm", "fema_nri", "irs_soi_migration",
)  # fmt: skip

ATLAS_FACTS: Final = Obj(
    ["calculated_at", "credits_remaining", "token"],
    area=AREA,
    rent_breakdown=_RENT_BREAKDOWN,
    # The sources are a fixed list. What each one holds is documented as
    # open-ended, so inside a source the generic safe form applies: plain
    # names and values, without link, credential or identity names.
    facts=Obj((), **dict.fromkeys(FACT_SOURCES, Generic(depth=4))),
    sources=Obj((), **dict.fromkeys(FACT_SOURCES, _PROVENANCE)),
)

ATLAS_RANKINGS: Final = Obj(
    ["area_type", "order", "total_candidates", "credits_remaining", "generated_at"],
    metric=Obj(["key", "label", "unit", "family"]),
    within=Obj(["slug", "display_name"]),
    rankings=Items(
        Obj(
            ["rank", "slug", "display_name", "area_type", "type", "value"],
            context=Obj(["record_density"]),
        ),
        100,
    ),
)

#: Rentometer documents no shape for this response. These are the fields
#: observed live on 2026-12-14; anything else is dropped and counted, as for
#: every other operation. ``values`` is keyed by the metric keys of the rules.
ATLAS_SCREENER: Final = Obj(
    ["area_type", "total_matches", "credits_remaining", "generated_at"],
    filters=Items(Obj(["metric", "label", "unit", "min", "max"]), 10),
    sort=Obj(["metric", "order"]),
    within=Obj(["slug", "display_name"]),
    results=Items(
        Obj(
            ["rank", "slug", "display_name", "area_type", "type"],
            context=Obj(["record_density"]),
            values=Keyed(LEAF, 20),
        ),
        100,
    ),
)

ATLAS_METRICS: Final = Obj(
    metrics=Items(
        Obj(
            [
                "key", "label", "unit", "family", "default_order", "requires_flag", "entitled",
                "description", "source", "derivation",
            ],
            area_types=Items(LEAF, 20),
            source_url=URL,
            methodology_url=URL,
        ),
        5_000,
    )
)  # fmt: skip

_WINDOW: Final = Obj(["limit", "used", "remaining", "reset_at"])

RATE_LIMIT: Final = Obj(
    ["dimension", "tier"], windows=Obj(minute=_WINDOW, hour=_WINDOW, day=_WINDOW)
)

ACCOUNT: Final = Obj(
    [
        "authorized", "user_tier", "plan_id", "plan_name", "subscription_expires_at",
        "credits_remaining", "quickview_credits_remaining", "premium_credits_remaining",
        "pro_report_credits_remaining",
    ]
)  # fmt: skip

RELEASE_NOTES: Final = Obj(
    categories=Keyed(LEAF, 20),
    release_notes=Items(
        Obj(
            ["slug", "title", "category", "category_label", "blurb", "featured", "published_at"],
            url=URL,
        ),
        100,
    ),
)

#: Rentometer's error body. Its prose goes through ``envelopes.provider_text``.
ERROR_BODY: Final = Obj(
    ["error_type"],
    errors=Items(LEAF, 20),
    candidates=Items(Obj(["slug", "area_type"]), 20),
)
