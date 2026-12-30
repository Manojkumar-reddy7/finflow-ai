"""Check an invoice against invoices that were processed earlier.

The earlier invoices are passed in as a list, so this module does not need to
know where they are stored. It only ever reports records from that list.

Two things about an earlier run matter, and they are kept apart: whether processing
worked (processing_status) and what was decided (final_decision). Only a completed,
approved run makes the same invoice a confirmed duplicate.
"""

import re
from collections.abc import Sequence
from difflib import SequenceMatcher

from pydantic import ValidationError

from modules.business_rules import DEFAULT_POLICY, DecisionPolicy
from modules.schemas import DuplicateCheckResult, DuplicateMatch, HistoricalInvoice, Invoice
from modules.validator import (
    DEFAULT_CONFIG,
    ReconciliationConfig,
    normalise_code,
    normalise_company,
    parse_document_date,
)

# Most important first, with the overall result each kind of match leads to.
RESULT_STATUSES = {
    "CONFIRMED": "CONFIRMED_DUPLICATE",
    "RESUBMISSION": "RESUBMISSION",
    "POSSIBLE": "POSSIBLE_DUPLICATE",
    "RETRY": "NO_DUPLICATE",
}
# Characters that are easily confused when a number is typed or read.
LOOKALIKES = str.maketrans("OIL", "011")


def check_duplicates(
    invoice: Invoice,
    historical_records: Sequence[HistoricalInvoice | dict] | None = None,
    policy: DecisionPolicy = DEFAULT_POLICY,
    config: ReconciliationConfig = DEFAULT_CONFIG,
) -> DuplicateCheckResult:
    """Look for the same invoice, or a suspiciously similar one, among earlier records."""
    if not number_parts(invoice.invoice_number) or not (
        normalise_code(invoice.vendor_gstin) or normalise_company(invoice.vendor_name)
    ):
        return DuplicateCheckResult(
            status="INCONCLUSIVE", records_checked=0,
            explanation="Duplicates cannot be checked without an invoice number and a vendor.",
        )

    matches, unreadable = [], 0
    records = list(historical_records or [])
    for data in records:
        try:
            record = HistoricalInvoice.model_validate(data)
        except ValidationError:
            unreadable += 1
            continue
        match = _compare(invoice, record, policy, config)
        if match:
            matches.append(match)
    # The most important kind first and, within a kind, the latest run first.
    matches.sort(key=lambda match: match.record.processed_at or "", reverse=True)
    matches.sort(key=lambda match: list(RESULT_STATUSES).index(match.match_type))

    status = RESULT_STATUSES[matches[0].match_type] if matches else "NO_DUPLICATE"
    if status != "NO_DUPLICATE":
        explanation = matches[0].reason
    elif unreadable:
        status = "INCONCLUSIVE"
        explanation = f"{unreadable} earlier record(s) could not be read, so the check is incomplete."
    elif matches:
        explanation = matches[0].reason
    elif records:
        explanation = f"No duplicate was found among {len(records)} earlier invoice(s)."
    else:
        explanation = "There were no earlier invoices to compare with."
    return DuplicateCheckResult(
        status=status, records_checked=len(records) - unreadable, matches=matches,
        previous_run_id=matches[0].record.processing_run_id if matches else None,
        explanation=explanation,
    )


def _compare(
    invoice: Invoice, record: HistoricalInvoice, policy: DecisionPolicy, config: ReconciliationConfig
) -> DuplicateMatch | None:
    """Return a match if the record is, or may be, the same invoice."""
    vendor = _vendor_relation(invoice, record)
    if vendor is None or not number_parts(record.invoice_number):
        return None

    unfinished = record.processing_status in ("FAILED", "INCOMPLETE")
    same_date = _same_date(invoice, record)
    same_amount = _same_amount(invoice, record, config)
    same_number = number_parts(invoice.invoice_number) == number_parts(record.invoice_number)

    def match(match_type: str, reason: str) -> DuplicateMatch:
        # Say what else differs, so that an unusual match can be judged properly.
        differences = [
            name for name, same in (("date", same_date), ("amount or currency", same_amount))
            if same is False
        ]
        if differences:
            reason += f" The {' and the '.join(differences)} differ(s) from the earlier record."
        return DuplicateMatch(record=record, match_type=match_type, reason=reason)

    if same_number and vendor != "different GSTIN":
        text = f"Invoice {record.invoice_number} from this vendor (same {vendor})"
        if unfinished:
            return match("RETRY", f"{text} was not processed successfully before, so this is a retry.")
        if record.processing_status == "COMPLETED" and record.final_decision == "APPROVED":
            return match("CONFIRMED", f"{text} was already approved.")
        earlier = {
            "REJECTED": "was rejected before. Check what has been corrected.",
            "NEEDS MANUAL REVIEW": "was sent to manual review before. Check it together with that run.",
        }.get(record.final_decision, "was processed before, but the result is not known.")
        return match("RESUBMISSION", f"{text} {earlier}")

    # From here on the evidence is weaker, and an unfinished run is not worth a warning.
    if unfinished:
        return None
    if same_number:
        if same_amount or same_date:
            return match(
                "POSSIBLE", f"Invoice {record.invoice_number} was already processed for a vendor with the "
                "same name but a different GSTIN.",
            )
        return None

    # The number differs. Other details must agree before this is worth mentioning.
    if vendor == "different GSTIN":
        return None
    if _written_alike(invoice.invoice_number, record.invoice_number):
        strong = bool(same_amount or same_date)
    else:
        strong = bool(
            _similarity(invoice.invoice_number, record.invoice_number)
            >= policy.similar_number_threshold
            and same_amount and same_date
        )
    if not strong:
        return None
    return match(
        "POSSIBLE", f"Invoice {record.invoice_number} from the same vendor has a similar number and "
        "other matching details.",
    )


def _vendor_relation(invoice: Invoice, record: HistoricalInvoice) -> str | None:
    """Return "GSTIN", "name", "different GSTIN" (same name), or None for another vendor."""
    gstins = normalise_code(invoice.vendor_gstin), normalise_code(record.vendor_gstin)
    names = normalise_company(invoice.vendor_name), normalise_company(record.vendor_name)
    same_name = bool(names[0]) and names[0] == names[1]
    if all(gstins):
        if gstins[0] == gstins[1]:
            return "GSTIN"
        return "different GSTIN" if same_name else None
    return "name" if same_name else None


def number_parts(number: str | None) -> list[str]:
    """Split into letters and digits: "inv/001" and "INV-001" agree, INV-1-11 and INV-11-1 do not."""
    return re.findall(r"[^\W\d_]+|\d+", (number or "").upper())


def _written_alike(first: str, second: str) -> bool:
    """True if the numbers differ only by separators, leading zeros or lookalike characters."""

    def simplify(number: str) -> tuple[str, str]:
        text = normalise_code(number)
        without_zeros = "".join(part.lstrip("0") for part in number_parts(number))
        return text.translate(LOOKALIKES), without_zeros

    return any(a == b and a for a, b in zip(simplify(first), simplify(second)))


def _similarity(first: str, second: str) -> float:
    return SequenceMatcher(None, normalise_code(first), normalise_code(second)).ratio()


def _same_date(invoice: Invoice, record: HistoricalInvoice) -> bool | None:
    """None when either date is missing or unclear."""
    dates = parse_document_date(invoice.invoice_date), parse_document_date(record.invoice_date)
    return None if None in dates else dates[0] == dates[1]


def _same_amount(
    invoice: Invoice, record: HistoricalInvoice, config: ReconciliationConfig
) -> bool | None:
    """None when an amount or currency is missing. 100 INR and 100 USD are different."""
    currencies = normalise_code(invoice.currency), normalise_code(record.currency)
    amounts = invoice.grand_total, record.grand_total
    if all(currencies) and currencies[0] != currencies[1]:
        return False
    if None in amounts or not all(currencies):
        return None
    return abs(amounts[0] - amounts[1]) <= config.for_currency(currencies[0]).line_amount
