"""The one cost table.

Everything this server says about cost comes from here: the cost sentence in
each tool's description, the server instructions, the ``cost`` block on every
result, the
``rentometer_get_costs`` tool and the tables in the README.
``tests/test_inventory.py`` and ``tests/test_second_review.py`` compare them, so
a price changed here changes everywhere or fails a test.

Two kinds of fact live in this file, and they age differently.

*Which credit a call uses* comes from Rentometer's developer documentation and
changes rarely. *What a credit costs in dollars* comes from Rentometer's API
pricing page, read on :data:`PRICING_AS_OF`, and changes whenever Rentometer
changes its prices. The dollar figures are therefore always reported with that
date and the page they came from, and an owner who knows their own price can
set it (see ``config.py``).

The dollar range is a replacement value: the price of one credit bought in an
add-on pack, cheapest pack to dearest. Credits that come with a subscription
are already paid for by the subscription, so the cash cost of a call can be
zero. This file does not guess how Rentometer orders included and purchased
credits when it spends them, and it never states an account-wide dollar figure.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Final

#: The day the prices below were read.
PRICING_AS_OF: Final = "2026-12-14"

#: Where they were read.
PRICING_SOURCE_URL: Final = "https://www.rentometer.com/rentometer-api-pricing"

#: Where the credit type of each operation is documented.
API_DOCS_URL: Final = "https://www.rentometer.com/developers/api_docs"


class CreditType(StrEnum):
    """Rentometer's three API credit wallets."""

    QUICKVIEW = "quickview"
    PREMIUM = "premium"
    PRO_REPORT = "pro_report"


@dataclass(frozen=True)
class CreditPrice:
    """What one credit type costs, as published."""

    credit_type: CreditType
    label: str
    included_per_year: int
    included_per_month: int
    #: Add-on packs as (price in whole US dollars, credits in the pack).
    packs: tuple[tuple[int, int], ...]

    @property
    def usd_low(self) -> float:
        """Price of one credit in the cheapest pack per credit."""
        return min(usd / credits for usd, credits in self.packs)

    @property
    def usd_high(self) -> float:
        """Price of one credit in the dearest pack per credit."""
        return max(usd / credits for usd, credits in self.packs)


PRICES: Final[dict[CreditType, CreditPrice]] = {
    CreditType.QUICKVIEW: CreditPrice(
        credit_type=CreditType.QUICKVIEW,
        label="QuickView",
        included_per_year=500,
        included_per_month=50,
        packs=((99, 1_000), (199, 2_500), (299, 5_000), (499, 10_000)),
    ),
    CreditType.PREMIUM: CreditPrice(
        credit_type=CreditType.PREMIUM,
        label="Premium",
        included_per_year=300,
        included_per_month=30,
        packs=((99, 250), (249, 1_000), (899, 5_000), (1_499, 12_500)),
    ),
    CreditType.PRO_REPORT: CreditPrice(
        credit_type=CreditType.PRO_REPORT,
        label="Pro Report",
        included_per_year=300,
        included_per_month=30,
        packs=((29, 10), (99, 100), (199, 250), (899, 1_500), (1_499, 3_000)),
    ),
}


@dataclass(frozen=True)
class ToolCost:
    """What one tool costs to call."""

    tool: str
    #: ``None`` for a tool that uses no credits.
    credit_type: CreditType | None = None
    #: Credits per unit. Zero for a free tool.
    credits: int = 0
    #: What one unit is: a call, or one property in a batch.
    unit: str = "call"
    #: When Rentometer takes the credit.
    charged: str = ""
    #: Anything a caller should know before spending.
    note: str = ""

    @property
    def is_paid(self) -> bool:
        return self.credit_type is not None


_ON_SUCCESS: Final = "only when Rentometer answers with a result"

#: Every tool this server can register, in the order the README lists them.
TOOL_COSTS: Final[tuple[ToolCost, ...]] = (
    ToolCost("rentometer_get_costs", note="Answered locally; no request is sent."),
    ToolCost("rentometer_get_account"),
    ToolCost("rentometer_get_rate_limit"),
    ToolCost("rentometer_list_release_notes"),
    ToolCost("rentometer_search_areas"),
    ToolCost("rentometer_list_area_metrics"),
    ToolCost("rentometer_get_batch", note="Polling a batch is free."),
    ToolCost("rentometer_get_pro_report_status", note="Polling a report is free."),
    ToolCost(
        "rentometer_get_rent_summary",
        CreditType.QUICKVIEW,
        1,
        charged=_ON_SUCCESS,
        note="A historical search (end_date) costs the same.",
    ),
    ToolCost(
        "rentometer_get_area_facts",
        CreditType.QUICKVIEW,
        1,
        charged=_ON_SUCCESS,
        note="An ambiguous geoid is refused without a charge.",
    ),
    ToolCost(
        "rentometer_rank_areas",
        CreditType.QUICKVIEW,
        1,
        charged=_ON_SUCCESS,
        note="Flat per request: the same for 1 row or 100. Each further page is a new "
        "request and a new credit.",
    ),
    ToolCost(
        "rentometer_screen_areas",
        CreditType.QUICKVIEW,
        1,
        charged=_ON_SUCCESS,
        note="Flat per request: the same for 1 filter or 6. Each further page is a new "
        "request and a new credit.",
    ),
    ToolCost(
        "rentometer_list_nearby_comps",
        CreditType.PREMIUM,
        1,
        charged=_ON_SUCCESS,
        note="Costs the same with a token from an earlier summary as with a new search.",
    ),
    ToolCost(
        "rentometer_get_property_rents",
        CreditType.PREMIUM,
        1,
        charged=_ON_SUCCESS,
        note="Often finds no listings for an address, and the credit is still spent.",
    ),
    ToolCost(
        "rentometer_submit_batch",
        CreditType.QUICKVIEW,
        1,
        unit="property",
        charged="when Rentometer finishes the batch",
        note="A batch of N properties costs N credits. Rentometer refuses a batch the "
        "wallet can't cover.",
    ),
    ToolCost(
        "rentometer_request_pro_report",
        CreditType.PRO_REPORT,
        1,
        charged="at once when the report is queued",
        note="The dearest credit. It needs the token of an earlier rent summary, which "
        "cost 1 QuickView credit of its own. One request per search is enough.",
    ),
    ToolCost("rentometer_save_pro_report", note="Saving a ready report spends nothing."),
)

_BY_TOOL: Final[dict[str, ToolCost]] = {entry.tool: entry for entry in TOOL_COSTS}


def cost_of(tool: str) -> ToolCost:
    """The cost entry for ``tool``. A tool without one is a programming error."""
    return _BY_TOOL[tool]


def tools_charging(credit_type: CreditType) -> tuple[str, ...]:
    """Names of the tools that spend ``credit_type``."""
    return tuple(entry.tool for entry in TOOL_COSTS if entry.credit_type is credit_type)


def format_usd(amount: float) -> str:
    """Dollars for a reader, to the cent.

    ``0.0499`` reads ``$0.05``; ``0.396`` reads ``$0.40``; ``2.9`` reads ``$2.90``.
    Rounding happens here and only here: sums are taken on the unrounded
    per-credit prices first (see :func:`estimate_usd`).
    """
    return f"${amount:,.2f}"


def estimate_usd(credit_type: CreditType, credits: int) -> tuple[float, float]:
    """Replacement value of ``credits``, as (low, high) unrounded dollars."""
    price = PRICES[credit_type]
    return credits * price.usd_low, credits * price.usd_high


def usd_range_text(credit_type: CreditType) -> str:
    """The published per-credit range, for a sentence."""
    price = PRICES[credit_type]
    return f"{format_usd(price.usd_low)} to {format_usd(price.usd_high)}"


def cost_line(tool: str) -> str:
    """The cost sentence of a tool description, the second sentence of each.

    Self-contained: a model that reads only this sentence knows whether the
    call is free, which credit it spends, how many, when the credit is taken,
    and roughly what that is worth in dollars and as of when.
    """
    entry = cost_of(tool)
    if entry.credit_type is None:
        return "Free: uses no Rentometer credits."
    price = PRICES[entry.credit_type]
    amount = "1 credit" if entry.credits == 1 else f"{entry.credits} credits"
    amount = amount.replace("credit", f"{price.label} credit", 1)
    per = "" if entry.unit == "call" else f" per {entry.unit}"
    each = "" if entry.unit == "call" else "each "
    return (
        f"Paid: spends {amount}{per}, charged {entry.charged} "
        f"(worth about {usd_range_text(entry.credit_type)} {each}at add-on pack prices "
        f"of {PRICING_AS_OF})."
    )
