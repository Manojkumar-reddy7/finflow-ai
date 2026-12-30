"""Calculations for the dashboard and the reports, using saved runs only.

Runs and invoices are counted separately, because one invoice can be processed several
times. Every run belongs to one invoice, and every invoice has at most one current run,
which gives the invoice its decision and its value:

- the run that approved it, if there is one (a later duplicate does not undo that);
- otherwise its latest completed run;
- otherwise its latest incomplete run. Failed runs have no result, so they never count.

This is worked out from the whole history before any filter is applied. A filter can
therefore hide an invoice, but never change its decision or count it twice.
"""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Literal

from database.db_manager import Connection, get_processing_history, get_run_findings
from modules.duplicate_detector import number_parts
from modules.validator import normalise_code, normalise_company

DECISIONS = ("APPROVED", "REJECTED", "NEEDS MANUAL REVIEW")
STATUSES = ("COMPLETED", "INCOMPLETE", "FAILED")

DISCREPANCY_LABELS = {
    "VENDOR_NAME_MISMATCH": "Vendor name mismatch",
    "GSTIN_MISMATCH": "GSTIN mismatch",
    "PO_REFERENCE_MISMATCH": "PO number mismatch",
    "CURRENCY_MISMATCH": "Currency mismatch",
    "ITEM_NOT_ON_PO": "Item not on the PO",
    "QUANTITY_EXCEEDS_PO": "Quantity mismatch",
    "UNIT_MISMATCH": "Unit of measure mismatch",
    "UNIT_PRICE_MISMATCH": "Price mismatch",
    "TAX_RATE_MISMATCH": "Tax mismatch",
    "TAX_AMOUNT_MISMATCH": "Tax mismatch",
    "LINE_TOTAL_MISMATCH": "Total mismatch",
    "SUBTOTAL_MISMATCH": "Total mismatch",
    "GRAND_TOTAL_MISMATCH": "Total mismatch",
    "CALCULATION_ERROR": "Calculation error",
}
DUPLICATE_FINDINGS = {
    "CONFIRMED_DUPLICATE": "Duplicate invoice",
    "POSSIBLE_DUPLICATE": "Possible duplicate",
    "RESUBMISSION": "Resubmitted invoice",
    "INCONCLUSIVE": "Duplicate check not possible",
}
# Rules about something that the reconciliation does not list as a difference.
RULE_FINDINGS = {
    "R01": "Document not read completely",
    "R02": "Missing information",
    "R13": "Date problem",
}
# For the other rules, the differences that already explain why the rule was triggered.
RULE_DIFFERENCES = {
    "R03": {"PO number mismatch"},
    "R04": {"Vendor name mismatch"},
    "R05": {"GSTIN mismatch"},
    "R06": {"Currency mismatch"},
    "R07": {"Item not on the PO"},
    "R08": {"Quantity mismatch", "Unit of measure mismatch"},
    "R09": {"Price mismatch", "Unit of measure mismatch", "Currency mismatch"},
    "R10": {"Tax mismatch", "Currency mismatch"},
    "R11": {"Calculation error"},
}


@dataclass(frozen=True)
class RunFilter:
    """Which runs to include. An empty value means no restriction.

    In `currencies` and `vendors`, None stands for runs where it is not known.
    """

    start: date | None = None  # Days on this computer's calendar. Both are included.
    end: date | None = None
    decisions: tuple[str, ...] = ()  # From DECISIONS, or "FAILED" for runs without one.
    currencies: tuple[str | None, ...] = ()
    vendors: tuple[str | None, ...] = ()  # Vendor keys, see vendor_options().


@dataclass
class CurrencyValue:
    """The value of the invoices in one currency."""

    currency: str
    invoices: int = 0
    total: Decimal = Decimal(0)
    by_decision: dict[str, Decimal] = field(default_factory=dict)


@dataclass
class DashboardMetrics:
    runs: int
    failed_runs: int
    # Invoices, each counted once by its current run.
    invoices: int
    decisions: dict[str, int]
    unidentified: int  # Without a number or vendor, so each run counts as an invoice.
    evaluated: int  # Invoices whose current run was completed.
    approval_rate: Decimal | None  # A percentage. None if nothing was evaluated.
    values: list[CurrencyValue]
    without_value: int  # Invoices whose amount or currency is not known.


def local_time(timestamp: str) -> datetime:
    """Convert a saved UTC time to this computer's time zone."""
    return datetime.fromisoformat(timestamp).astimezone()


def format_money(value: Decimal) -> str:
    """Write 1180.5 as 1,180.50, without rounding anything away."""
    whole, _, decimals = f"{value:,f}".partition(".")
    return f"{whole}.{decimals.rstrip('0').ljust(2, '0')}"


# ---------------------------------------------------------------------------
# Loading and filtering
# ---------------------------------------------------------------------------


def load_runs(connection: Connection) -> list[dict]:
    """Return every saved run, newest first, prepared for the functions below."""
    runs = get_processing_history(connection)
    findings = get_run_findings(connection)
    for run in runs:
        run["currency"] = (run["currency"] or "").strip().upper() or None
        run["vendor_key"] = normalise_company(run["vendor_name"]) or None
        run["outcome"] = run["final_decision"] or "FAILED"
        run["findings"] = describe_findings(run, findings.get(run["run_id"], {}))
    _mark_current_runs(runs)
    return runs


def _mark_current_runs(runs: list[dict]) -> None:
    """Set `identified` and `is_current`. Expects the newest run first."""
    # A run without a GSTIN belongs with the vendor of the same name, if there is only one.
    gstins = defaultdict(set)
    for run in runs:
        if run["vendor_gstin"]:
            gstins[run["vendor_key"]].add(normalise_code(run["vendor_gstin"]))

    invoices = defaultdict(list)
    for run in runs:
        number = tuple(number_parts(run["invoice_number"]))
        gstin, name = normalise_code(run["vendor_gstin"]), run["vendor_key"]
        if not gstin and name and len(gstins[name]) == 1:
            [gstin] = gstins[name]
        run["identified"] = bool(number and (gstin or name))
        key = (number, gstin or f"name: {name}") if run["identified"] else run["run_id"]
        invoices[key].append(run)

    def rank(run: dict) -> int:
        if run["final_decision"] == "APPROVED":
            return 0
        return 1 if run["processing_status"] == "COMPLETED" else 2

    for attempts in invoices.values():
        decided = [run for run in attempts if run["final_decision"]]
        current = min(decided, key=rank, default=None)  # The newest of the best rank.
        for run in attempts:
            run["is_current"] = run is current


def filter_runs(runs: list[dict], selection: RunFilter) -> list[dict]:
    """Return the runs that meet every condition."""

    def included(run: dict) -> bool:
        day = local_time(run["processing_timestamp"]).date()
        return (
            (selection.start is None or day >= selection.start)
            and (selection.end is None or day <= selection.end)
            and (not selection.decisions or run["outcome"] in selection.decisions)
            and (not selection.currencies or run["currency"] in selection.currencies)
            and (not selection.vendors or run["vendor_key"] in selection.vendors)
        )

    return [run for run in runs if included(run)]


def vendor_options(runs: list[dict]) -> dict[str | None, str]:
    """Return vendor key -> name. "Pvt Ltd" and "Private Limited" are one vendor."""
    names = {}
    for run in runs:  # Newest first, so the latest spelling is shown.
        names.setdefault(run["vendor_key"], run["vendor_name"] or "Not known")
    return dict(sorted(names.items(), key=lambda entry: (entry[0] is None, entry[0])))


def currency_options(runs: list[dict]) -> list[str | None]:
    return sorted({run["currency"] for run in runs}, key=lambda code: (code is None, code))


# ---------------------------------------------------------------------------
# Calculations
# ---------------------------------------------------------------------------


def calculate_metrics(runs: list[dict]) -> DashboardMetrics:
    invoices = [run for run in runs if run["is_current"]]
    decisions = Counter(run["final_decision"] for run in invoices)
    evaluated = sum(run["processing_status"] == "COMPLETED" for run in invoices)

    values = {}
    for run in invoices:
        if run["currency"] is None or run["grand_total"] is None:
            continue  # An unknown amount is not zero, so it is counted separately.
        value = values.setdefault(run["currency"], CurrencyValue(run["currency"]))
        amount, decision = Decimal(run["grand_total"]), run["final_decision"]
        value.invoices += 1
        value.total += amount
        value.by_decision[decision] = value.by_decision.get(decision, Decimal(0)) + amount

    return DashboardMetrics(
        runs=len(runs),
        failed_runs=sum(run["processing_status"] == "FAILED" for run in runs),
        invoices=len(invoices),
        decisions={decision: decisions[decision] for decision in DECISIONS},
        unidentified=sum(not run["identified"] for run in invoices),
        evaluated=evaluated,
        # Only a completed run can approve an invoice, so this never exceeds 100.
        approval_rate=Decimal(decisions["APPROVED"] * 100) / evaluated if evaluated else None,
        values=[values[currency] for currency in sorted(values)],
        without_value=len(invoices) - sum(value.invoices for value in values.values()),
    )


def count_statuses(runs: list[dict]) -> dict[str, int]:
    """Count runs by how processing went."""
    counts = Counter(run["processing_status"] for run in runs)
    return {status: counts[status] for status in STATUSES}


def count_by_period(
    runs: list[dict], period: Literal["Daily", "Monthly"],
    start: date | None = None, end: date | None = None,
) -> list[tuple[date, int]]:
    """Count runs per day, or per month (given as its first day), including zeros.

    `start` and `end` are the chosen date filter. Without a start, some earlier
    periods are added so that a short history is still readable as a trend.
    """
    if not runs:
        return []
    days = [local_time(run["processing_timestamp"]).date() for run in runs]
    monthly = period == "Monthly"
    last = max(days + [min(end, date.today())] if end else days)
    first = min(days + [start or last - timedelta(days=150 if monthly else 13)])

    if monthly:
        counts = Counter(day.replace(day=1) for day in days)
        months = range(first.year * 12 + first.month - 1, last.year * 12 + last.month)
        periods = [date(month // 12, month % 12 + 1, 1) for month in months]
    else:
        counts = Counter(days)
        periods = [first + timedelta(days=number) for number in range((last - first).days + 1)]
    return [(day, counts[day]) for day in periods]


def describe_findings(run: dict, details: dict[str, list]) -> list[str]:
    """Return the kinds of problem found in a run, each once.

    INFO entries, such as an item that is not invoiced yet, are not problems.
    """
    found = [
        DISCREPANCY_LABELS.get(
            item["discrepancy_type"], item["discrepancy_type"].replace("_", " ").capitalize()
        )
        for item in details.get("discrepancies", [])
        if item["severity"] != "INFO"
    ]
    if any(item["required"] for item in details.get("missing_fields", [])):
        found.append("Missing information")
    rules = [rule["rule_id"] for rule in details.get("triggered_rules", [])]
    found += [RULE_FINDINGS[rule] for rule in rules if rule in RULE_FINDINGS]
    if run["duplicate_status"] in DUPLICATE_FINDINGS:
        found.append(DUPLICATE_FINDINGS[run["duplicate_status"]])
    # A rule can also be triggered because something was uncertain, such as which lines
    # belong together. That is not a difference, but it must not go unmentioned.
    unexplained = any(
        not RULE_DIFFERENCES[rule] & set(found) if rule in RULE_DIFFERENCES else not found
        for rule in rules
    )
    if unexplained and "Missing information" not in found:
        found.append("Could not be verified")
    return list(dict.fromkeys(found))


def count_findings(runs: list[dict]) -> list[tuple[str, int]]:
    """Return each kind of problem with the number of runs that have it, most frequent first."""
    counts = Counter(finding for run in runs for finding in run["findings"])
    return sorted(counts.items(), key=lambda entry: (-entry[1], entry[0]))
