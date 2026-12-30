"""Decide whether an invoice is approved, rejected or needs manual review.

Every decision comes from the fixed rules below and the policy in
business_rules.py. AI is not involved. Precedence: one REJECT makes the decision
REJECTED; otherwise one REVIEW makes it NEEDS MANUAL REVIEW; otherwise APPROVED.
"""

import re
from collections.abc import Sequence
from datetime import datetime, timezone
from decimal import ROUND_DOWN, Decimal

from pydantic import ValidationError

from modules.business_rules import (
    DEFAULT_POLICY,
    ROUTINE_EXTRACTION_WARNINGS,
    RULES,
    DecisionPolicy,
)
from modules.duplicate_detector import check_duplicates
from modules.schemas import (
    DecisionResult,
    Discrepancy,
    DuplicateCheckResult,
    ExtractionResult,
    FieldComparison,
    HistoricalInvoice,
    Invoice,
    PurchaseOrder,
    ReconciliationReport,
    RuleResult,
)
from modules.validator import (
    DEFAULT_CONFIG,
    GSTIN_PATTERN,
    ReconciliationConfig,
    find_date_problems,
    format_number,
    item_amount,
    normalise_code,
    sum_all,
    total_tax_basis,
)

SEVERITIES = {"REJECT": "HIGH", "REVIEW": "MEDIUM", "PASS": "INFO", "NOT_APPLICABLE": "INFO"}


def evaluate_invoice(
    reconciliation_result: ReconciliationReport | None,
    invoice_data: ExtractionResult | Invoice | dict | None,
    po_data: ExtractionResult | PurchaseOrder | dict | None,
    historical_records: Sequence[HistoricalInvoice | dict] | None = None,
    policy: DecisionPolicy = DEFAULT_POLICY,
    config: ReconciliationConfig = DEFAULT_CONFIG,
    document_problems: Sequence[str] = (),
    history_available: bool = True,
) -> DecisionResult:
    """Apply every business rule and return the decision with its reasons.

    Pass None for anything that could not be read or compared, and describe why in
    `document_problems`. The result is then a manual review, never an approval.
    Set `history_available` to False if earlier invoices could not be loaded: duplicates
    then count as unchecked, which is different from an empty history.
    Pass an ExtractionResult, not just its document, so extraction warnings count.
    """
    invoice, invoice_warnings = _unpack(invoice_data, Invoice)
    po, po_warnings = _unpack(po_data, PurchaseOrder)
    problems = list(document_problems)
    problems += [f"Invoice: {text}" for text in invoice_warnings]
    problems += [f"PO: {text}" for text in po_warnings]

    if invoice is None:
        duplicates = DuplicateCheckResult(
            status="INCONCLUSIVE", records_checked=0,
            explanation="Duplicates cannot be checked because the invoice could not be read.",
        )
    elif not history_available:
        duplicates = DuplicateCheckResult(
            status="INCONCLUSIVE", records_checked=0,
            explanation="Duplicates could not be checked because the saved history is unavailable.",
        )
    else:
        duplicates = check_duplicates(invoice, historical_records, policy, config)

    rules = _Rules(policy)
    if reconciliation_result is None or invoice is None or po is None:
        # Nothing else can be judged, so do not claim that other rules passed.
        for problem in problems or ["The documents could not be read or compared completely."]:
            rules.uncertain("R01", problem)
        if invoice is not None:
            _check_duplicate(rules, duplicates)
        rules.finish(passed="Not checked, because the documents could not be compared.",
                     outcome="NOT_APPLICABLE")
    else:
        for problem in problems:
            rules.uncertain("R01", problem)
        _ReportRules(rules, reconciliation_result, invoice, po, config).check_all()
        _check_duplicate(rules, duplicates)
        rules.finish(passed="Checked, with nothing to report.", outcome="PASS")

    return _decide(rules, duplicates, policy)


def _unpack(data: object, document_type: type) -> tuple[Invoice | PurchaseOrder | None, list[str]]:
    """Return the document and the extraction warnings that still need attention."""
    warnings = []
    if isinstance(data, ExtractionResult):
        warnings = [
            text for text in data.metadata.warnings
            if not any(re.fullmatch(pattern, text, re.DOTALL) for pattern in ROUTINE_EXTRACTION_WARNINGS)
        ]
        data = data.document
    if isinstance(data, dict) and data:
        try:
            data = document_type.model_validate(data)
        except ValidationError:
            return None, ["The extracted data contains invalid values."]
    return (data if isinstance(data, document_type) else None), warnings


def _decide(
    rules: "_Rules", duplicates: DuplicateCheckResult, policy: DecisionPolicy
) -> DecisionResult:
    evaluated = sorted(rules.results, key=lambda result: result.rule_id)
    rejected = [result for result in evaluated if result.outcome == "REJECT"]
    review = [result for result in evaluated if result.outcome == "REVIEW"]
    triggered = rejected + review

    if rejected:
        decision, risk = "REJECTED", "HIGH"
    elif review:
        decision = "NEEDS MANUAL REVIEW"
        high_risk = any(result.rule_id in policy.high_risk_rules for result in review)
        risk = "HIGH" if high_risk else "MEDIUM"
    else:
        decision, risk = "APPROVED", "LOW"

    reasons = [result.explanation for result in triggered]
    if not triggered:
        reasons = [
            "The invoice agrees with the purchase order and no business rule was triggered.",
            duplicates.explanation,
        ]
    return DecisionResult(
        final_decision=decision,
        decision_timestamp=datetime.now(timezone.utc),
        rules_evaluated=evaluated,
        triggered_rules=triggered,
        decision_reasons=reasons,
        duplicate_check_result=duplicates,
        risk_level=risk,
        manual_review_required=decision == "NEEDS MANUAL REVIEW",
    )


def _check_duplicate(rules: "_Rules", duplicates: DuplicateCheckResult) -> None:
    if duplicates.status == "CONFIRMED_DUPLICATE":
        rules.definite("R14", "CONFIRMED_DUPLICATE", duplicates.explanation)
    elif duplicates.status in ("POSSIBLE_DUPLICATE", "INCONCLUSIVE"):
        rules.uncertain("R14", duplicates.explanation)
    elif duplicates.status == "RESUBMISSION":
        rules.passed("R14", "No approved invoice from this vendor has this number.")
        rules.uncertain("R16", duplicates.explanation)
    else:
        rules.passed("R14", duplicates.explanation)


class _Rules:
    """Collects rule results. A rule can be triggered several times, once per finding."""

    def __init__(self, policy: DecisionPolicy):
        self.policy = policy
        self.results: list[RuleResult] = []

    def _add(self, rule_id: str, outcome: str, explanation: str) -> None:
        name, relevant_field = RULES[rule_id]
        self.results.append(
            RuleResult(rule_id=rule_id, rule_name=name, severity=SEVERITIES[outcome],
                       outcome=outcome, explanation=explanation, relevant_field=relevant_field)
        )

    def definite(self, rule_id: str, finding: str, explanation: str) -> None:
        """A clear violation: the policy decides between REJECT and REVIEW."""
        self._add(rule_id, self.policy.consequence(finding), explanation)

    def uncertain(self, rule_id: str, explanation: str) -> None:
        """Something that could not be established. Never a reason to reject."""
        self._add(rule_id, "REVIEW", explanation)

    def passed(self, rule_id: str, explanation: str) -> None:
        self._add(rule_id, "PASS", explanation)

    def not_applicable(self, rule_id: str, explanation: str) -> None:
        self._add(rule_id, "NOT_APPLICABLE", explanation)

    def finish(self, passed: str, outcome: str) -> None:
        """Record a result for every rule that has reported nothing."""
        reported = {result.rule_id for result in self.results}
        for rule_id in RULES.keys() - reported:
            self._add(rule_id, outcome, passed)


class _ReportRules:
    """The rules that read the reconciliation report."""

    # Every discrepancy type that a rule below deals with. R15 catches any other.
    HANDLED = {
        "PO_REFERENCE_MISMATCH", "VENDOR_NAME_MISMATCH", "GSTIN_MISMATCH", "CURRENCY_MISMATCH",
        "ITEM_NOT_ON_PO", "QUANTITY_EXCEEDS_PO", "UNIT_MISMATCH", "UNIT_PRICE_MISMATCH",
        "TAX_RATE_MISMATCH", "TAX_AMOUNT_MISMATCH", "LINE_TOTAL_MISMATCH", "SUBTOTAL_MISMATCH",
        "GRAND_TOTAL_MISMATCH", "CALCULATION_ERROR",
    }

    def __init__(
        self, rules: _Rules, report: ReconciliationReport, invoice: Invoice, po: PurchaseOrder,
        config: ReconciliationConfig,
    ):
        self.config = config
        self.rules = rules
        self.policy = rules.policy
        self.report = report
        self.invoice = invoice
        self.po = po
        self.currency = invoice.currency or po.currency

    def check_all(self) -> None:
        self._required_information()
        self._po_reference()
        self._vendor()
        self._currency()
        self._line_matching()
        self._quantities()
        self._unit_prices()
        self._tax()
        self._calculations()
        self._total()
        for problem in find_date_problems(self.invoice, self.po):
            self.rules.uncertain("R13", problem)
        self._anything_else()

    def _found(self, *kinds: str) -> list[Discrepancy]:
        return [found for found in self.report.discrepancies if found.discrepancy_type in kinds]

    def _field(self, name: str) -> FieldComparison:
        return next(field for field in self.report.field_comparisons if field.field_name == name)

    def _line_fields(self, name: str) -> list[tuple[str, FieldComparison]]:
        """Return (item description, comparison) for every matched line."""
        return [
            (line.description, field)
            for line in self.report.line_item_comparisons
            for field in line.field_comparisons
            if field.field_name == name
        ]

    def _required_information(self) -> None:
        for missing in self.report.missing_fields:
            if missing.required:
                place = "invoice" if missing.document == "invoice" else "PO"
                line = f", line {missing.line_number}" if missing.line_number else ""
                name = missing.field_name.replace("_", " ").replace("po ", "PO ")
                self.rules.uncertain("R02", f"The {name} is missing from the {place}{line}.")

    def _po_reference(self) -> None:
        field = self._field("purchase_order_number")
        if field.status == "MISMATCH":
            self.rules.definite(
                "R03", "PO_REFERENCE_MISMATCH",
                f"The invoice refers to PO {field.invoice_value}, but the PO supplied is {field.po_value}.",
            )
        elif field.status != "MATCH":
            self.rules.uncertain("R03", "It could not be confirmed that the invoice belongs to this PO.")

    def _vendor(self) -> None:
        name, gstin = self._field("vendor_name"), self._field("vendor_gstin")
        if name.status == "MISMATCH":
            self.rules.definite(
                "R04", "VENDOR_NAME_MISMATCH",
                f'The invoice is from "{name.invoice_value}", but the PO names "{name.po_value}".',
            )
        elif name.status != "MATCH":
            self.rules.uncertain("R04", "The vendor name could not be compared.")

        if gstin.status == "MISMATCH":
            text = f"The invoice GSTIN {gstin.invoice_value} differs from the PO GSTIN {gstin.po_value}."
            valid = all(
                GSTIN_PATTERN.fullmatch(normalise_code(value))
                for value in (gstin.invoice_value, gstin.po_value)
            )
            if valid:
                self.rules.definite("R05", "GSTIN_MISMATCH", text)
            else:
                self.rules.uncertain("R05", f"{text} One has an unusual format and may be misread.")
        elif gstin.status == "MISSING":
            if gstin.po_value is not None:
                self.rules.uncertain("R05", "The PO shows a vendor GSTIN, but the invoice does not.")
            else:
                self.rules.not_applicable(
                    "R05", "The PO shows no GSTIN, so the vendor was compared by name only."
                )

    def _currency(self) -> None:
        field = self._field("currency")
        if field.status == "MISMATCH":
            self.rules.definite(
                "R06", "CURRENCY_MISMATCH",
                f"The invoice is in {field.invoice_value} but the PO is in {field.po_value}, "
                "so amounts could not be compared.",
            )
        elif field.status != "MATCH":
            self.rules.uncertain("R06", "The currency is not shown on both documents.")

    def _line_matching(self) -> None:
        if not self.report.line_item_comparisons:
            self.rules.uncertain("R07", "There are no line items to compare.")
        for line in self.report.line_item_comparisons:
            if line.match.status == "NOT_ON_PO":
                self.rules.definite(
                    "R07", "ITEM_NOT_ON_PO", f"{line.description}: {line.match.explanation}"
                )
            elif line.match.status == "AMBIGUOUS":
                self.rules.uncertain("R07", f"{line.description}: {line.match.explanation}")
        for item, field in self._line_fields("description"):
            if field.status == "MISMATCH":
                self.rules.uncertain(
                    "R07", f'{item}: the item code matches, but the PO describes it as "{field.po_value}".'
                )

    def _quantities(self) -> None:
        for item, field in self._line_fields("quantity"):
            if field.status == "MISMATCH" and field.invoice_value > field.po_value:
                self.rules.definite(
                    "R08", "QUANTITY_EXCEEDS_PO",
                    f"{item}: {format_number(field.invoice_value)} billed, but only "
                    f"{format_number(field.po_value)} ordered.",
                )
            elif field.status in ("MISSING", "NOT_COMPARABLE"):
                self.rules.uncertain("R08", f"{item}: the quantity was not checked. {field.explanation}")
        # Too many in total, but it is not certain which lines belong together.
        confirmed = [
            field for _, field in self._line_fields("quantity")
            if field.status == "MISMATCH" and field.invoice_value > field.po_value
        ]
        if len(self._found("QUANTITY_EXCEEDS_PO")) > len(confirmed):
            self.rules.uncertain(
                "R08", "Lines that could not be paired with certainty bill more in total than was ordered."
            )

    def _unit_prices(self) -> None:
        quantities = [field.invoice_value for _, field in self._line_fields("quantity")]
        for (item, field), quantity in zip(self._line_fields("unit_price"), quantities):
            if field.status in ("MISSING", "NOT_COMPARABLE"):
                self.rules.uncertain("R09", f"{item}: the unit price was not checked. {field.explanation}")
            if field.status != "MISMATCH":
                continue
            prices = (
                f"{item}: the unit price is {format_number(field.invoice_value)}, but the PO "
                f"price is {format_number(field.po_value)}."
            )
            difference = field.invoice_value - field.po_value
            if difference < 0:
                self.rules.definite("R09", "PRICE_BELOW_PO", prices)
            elif quantity is None:
                self.rules.uncertain("R09", f"{prices} The overcharge cannot be worked out.")
            else:
                self._overcharge("R09", "PRICE_ABOVE_PO", prices, difference * quantity)

    def _overcharge(self, rule_id: str, finding: str, text: str, amount: Decimal) -> None:
        """Apply the policy if the amount is above the limit. Otherwise ask for a review."""
        text += f" That is {format_number(amount)} too much."
        limit = self.policy.overcharge_limit(self.currency, self._po_value())
        if limit is None:
            self.rules.uncertain(
                rule_id, f"{text} No overcharge limit is set for {self.currency or 'this currency'}."
            )
            return
        # Round down, so the text never shows a limit higher than the one applied.
        shown = format_number(limit.quantize(Decimal("0.01"), rounding=ROUND_DOWN))
        if amount > limit:
            self.rules.definite(
                rule_id, finding, f"{text} The limit for automatic rejection is {shown}."
            )
        else:
            self.rules.uncertain(
                rule_id, f"{text} This is within the limit of {shown} for a manual review."
            )

    def _po_value(self) -> Decimal | None:
        """The PO's total, or the sum of its lines if no total is printed."""
        if self.po.grand_total is not None:
            return self.po.grand_total
        return sum_all([item_amount(item) for item in self.po.line_items])

    def _tax(self) -> None:
        for found in self._found("TAX_RATE_MISMATCH", "TAX_AMOUNT_MISMATCH"):
            self.rules.definite(
                "R10", "TAX_MISMATCH",
                f"{found.description} PO: {format_number(found.expected_value)}, "
                f"invoice: {format_number(found.actual_value)}.",
            )
        calculated = next(
            result for result in self.report.financial_summary.calculations
            if (result.document, result.name) == ("invoice", "Tax amount")
        )
        if (
            self.invoice.tax_amount
            and calculated.status == "NOT_VERIFIABLE"
            and self._field("tax_amount").status in ("MISSING", "NOT_COMPARABLE")
        ):
            self.rules.uncertain("R10", "The invoice's tax could not be verified in any way.")

    def _calculations(self) -> None:
        if self.invoice.grand_total is not None and self.invoice.grand_total <= 0:
            self.rules.uncertain("R11", "The invoice total is zero or negative. It may be a credit note.")
        if any(
            value is not None and value < 0
            for item in self.invoice.line_items for value in (item.quantity, item.unit_price)
        ):
            self.rules.uncertain("R11", "The invoice contains a negative quantity or unit price.")
        for result in self.report.financial_summary.calculations:
            place = "Invoice" if result.document == "invoice" else "PO"
            text = f"{place}, {result.name}: {result.explanation}"
            if result.status == "MISMATCH":
                excess = result.printed_value - result.calculated_value
                if place == "PO":
                    self.rules.uncertain("R11", text)
                elif result.name in ("Subtotal", "Grand total") and excess > 0:
                    self._overcharge("R11", "TOTAL_OVERSTATED", text, excess)
                else:
                    self.rules.definite("R11", "CALCULATION_ERROR", text)
            elif (
                result.status == "NOT_VERIFIABLE"
                and place == "Invoice"
                and result.name in ("Subtotal", "Grand total")
            ):
                self.rules.uncertain("R11", text)

    def _total(self) -> None:
        field = self._field("grand_total")
        coverage = self.report.financial_summary.invoice_coverage
        if field.status == "MISMATCH":
            text = (
                f"The invoice total is {format_number(field.invoice_value)}, but the PO total "
                f"is {format_number(field.po_value)}."
            )
            excess = field.invoice_value - field.po_value
            before_tax = self.invoice.subtotal
            if excess > 0 and before_tax is not None and (
                total_tax_basis(self.po, self.config) != "INCLUDED"
            ):
                # The PO total may be before tax, so only count what is certainly too much.
                excess = before_tax - field.po_value
            if excess > 0:
                self._overcharge("R12", "TOTAL_ABOVE_PO", text, excess)
            else:
                self.rules.definite("R12", "TOTAL_BELOW_PO", text)
        elif field.status == "NOT_COMPARABLE":
            if coverage == "PARTIAL":
                self.rules.passed("R12", field.explanation)
            else:
                self.rules.uncertain("R12", f"The totals were not compared. {field.explanation}")
        elif field.status == "MISSING":
            if field.po_value is None and field.invoice_value is not None:
                self.rules.not_applicable(
                    "R12", "The PO shows no total, so the invoice was checked line by line only."
                )
            else:
                self.rules.uncertain("R12", "The invoice total is missing.")
        for found in self._found("SUBTOTAL_MISMATCH", "LINE_TOTAL_MISMATCH"):
            self.rules.uncertain("R12", found.description)

    def _anything_else(self) -> None:
        """A safety net: an open finding must never end in an approval."""
        for found in self.report.discrepancies:
            if found.severity != "INFO" and found.discrepancy_type not in self.HANDLED:
                self.rules.uncertain("R15", found.description)
        triggered = any(result.outcome in ("REVIEW", "REJECT") for result in self.rules.results)
        if self.report.reconciliation_status != "MATCHED" and not triggered:
            self.rules.uncertain("R15", "The comparison with the PO was not fully successful.")
