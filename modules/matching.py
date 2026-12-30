"""Pair invoice lines with purchase order lines.

A pair is only made when it is certain. Anything doubtful is reported as
AMBIGUOUS or unmatched, with an explanation, for a person to decide.
"""

from collections import defaultdict
from collections.abc import Callable
from difflib import SequenceMatcher

from modules.schemas import LineItem, LineItemMatch
from modules.validator import normalise_code, normalise_text

# How alike two descriptions must be to be mentioned as a hint. Never used to match.
HINT_SIMILARITY = 0.75
# Comparing every line with every other gets slow, so very long documents get no hints.
MAX_HINT_COMPARISONS = 5000


def match_line_items(
    invoice_items: list[LineItem], po_items: list[LineItem]
) -> list[LineItemMatch]:
    """Match by item code first, then by description. The order of lines is ignored."""
    matches: list[LineItemMatch] = []
    invoice_left = list(range(len(invoice_items)))
    po_left = list(range(len(po_items)))

    def record(status: str, invoice: list[int], po: list[int], text: str, method=None) -> None:
        matches.append(
            LineItemMatch(status=status, method=method, invoice_indexes=invoice, po_indexes=po,
                          explanation=text)
        )
        for index in invoice:
            invoice_left.remove(index)
        for index in po:
            po_left.remove(index)

    # Step 1: item codes.
    for invoice, po in _shared_groups(
        invoice_items, po_items, invoice_left, po_left, lambda item: normalise_code(item.item_code)
    ):
        code = invoice_items[invoice[0]].item_code
        if len(invoice) == len(po) == 1:
            record("MATCHED", invoice, po, f"Matched by item code {code}.", "ITEM_CODE")
            continue
        # The same code appears more than once: the description may tell the lines apart.
        for sub_invoice, sub_po in _shared_groups(
            invoice_items, po_items, invoice, po, lambda item: normalise_text(item.description)
        ):
            if len(sub_invoice) == len(sub_po) == 1:
                record("MATCHED", sub_invoice, sub_po,
                       f"Matched by item code {code} and description.", "ITEM_CODE")
        invoice = [index for index in invoice if index in invoice_left]
        po = [index for index in po if index in po_left]
        if invoice and po:
            record("AMBIGUOUS", invoice, po,
                   f"Item code {code} appears more than once, so the lines cannot be paired "
                   "with certainty.")

    # Step 2: descriptions, for lines that are still unmatched.
    for invoice, po in _shared_groups(
        invoice_items, po_items, invoice_left, po_left, lambda item: normalise_text(item.description)
    ):
        if len(invoice) > 1 or len(po) > 1:
            record("AMBIGUOUS", invoice, po,
                   "Several lines share this description, so they cannot be paired with certainty.")
        elif invoice_items[invoice[0]].item_code and po_items[po[0]].item_code:
            record("AMBIGUOUS", invoice, po,
                   "The descriptions agree but the item codes differ. Check that it is the same item.")
        else:
            record("MATCHED", invoice, po,
                   "Matched by description, because an item code is not on both documents.",
                   "DESCRIPTION")

    # Step 3: whatever remains has no certain partner.
    give_hints = len(invoice_left) * len(po_left) <= MAX_HINT_COMPARISONS
    for index in list(invoice_left):
        item = invoice_items[index]
        if not normalise_code(item.item_code) and not normalise_text(item.description):
            record("AMBIGUOUS", [index], [],
                   "This invoice line has no item code or description, so it cannot be matched.")
            continue
        text = "No line on the PO has this item code or description."
        hint = None
        if give_hints:
            hint = _closest_description(item, [po_items[position] for position in po_left])
        if hint:
            text += f' The closest is "{hint}", which was not matched automatically.'
        record("NOT_ON_PO", [index], [], text)
    for index in list(po_left):
        record("NOT_INVOICED", [], [index], "This PO item is not on the invoice.")

    # Show invoice lines in invoice order, then PO items that were not invoiced.
    return sorted(matches, key=lambda match: match.invoice_indexes or [len(invoice_items)])


def _shared_groups(
    invoice_items: list[LineItem],
    po_items: list[LineItem],
    invoice_indexes: list[int],
    po_indexes: list[int],
    get_key: Callable[[LineItem], str],
) -> list[tuple[list[int], list[int]]]:
    """Group lines with the same key. Returns only keys found on both documents."""
    groups: dict[str, tuple[list[int], list[int]]] = defaultdict(lambda: ([], []))
    for side, items, indexes in ((0, invoice_items, invoice_indexes), (1, po_items, po_indexes)):
        for index in indexes:
            key = get_key(items[index])
            if key:
                groups[key][side].append(index)
    return [group for group in groups.values() if group[0] and group[1]]


def _closest_description(item: LineItem, candidates: list[LineItem]) -> str | None:
    """Return the most similar description, if any is similar enough to mention."""
    text = normalise_text(item.description)
    scored = [
        (SequenceMatcher(None, text, normalise_text(candidate.description)).ratio(),
         candidate.description)
        for candidate in candidates
        if text and candidate.description
    ]
    score, description = max(scored, default=(0, None))
    return description if score >= HINT_SIMILARITY else None
