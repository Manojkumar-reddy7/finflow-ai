"""Reaches a decision using the saved history, and saves the run.

This connects the extraction, reconciliation and decision modules to the database,
so that the interface does not need to know how any of them work.
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from database.db_manager import (
    DatabaseError,
    ProcessingRun,
    can_save_invoice,
    get_connection,
    get_historical_invoice_records,
    save_invoice,
    save_processing_run,
    save_purchase_order,
)
from modules.decision_engine import evaluate_invoice
from modules.reconciliation import ReconciliationError, reconcile_documents
from modules.schemas import (
    DecisionResult,
    ExtractionMetadata,
    ExtractionResult,
    Invoice,
    PurchaseOrder,
    ReconciliationReport,
)


@dataclass
class ProcessingOutcome:
    """Everything the interface needs to show one run."""

    run_id: str
    processing_status: str  # COMPLETED, INCOMPLETE or FAILED
    invoice: ExtractionResult | None = None
    purchase_order: ExtractionResult | None = None
    report: ReconciliationReport | None = None
    decision: DecisionResult | None = None
    error_message: str | None = None
    previous_run_id: str | None = None
    save_error: str | None = None  # Set when the run could not be saved.
    source_files: dict[str, str] = field(default_factory=dict)


def complete_run(
    run_id: str, invoice: ExtractionResult, purchase_order: ExtractionResult,
    source_files: dict[str, str], database_path: Path | str | None = None,
) -> ProcessingOutcome:
    """Compare two extracted documents, decide, and save the run."""
    report, error = None, None
    try:
        report = reconcile_documents(invoice.document, purchase_order.document)
    except ReconciliationError as problem:
        error = str(problem)
    outcome = ProcessingOutcome(
        run_id, "COMPLETED" if report else "INCOMPLETE", invoice, purchase_order, report,
        error_message=error, source_files=source_files,
    )
    return _decide_and_save(outcome, database_path)


def record_unreadable(
    run_id: str, problems: list[str], source_files: dict[str, str],
    database_path: Path | str | None = None,
) -> ProcessingOutcome:
    """Save a run whose documents could not be read. The decision is a manual review."""
    outcome = ProcessingOutcome(
        run_id, "INCOMPLETE", error_message="\n".join(problems), source_files=source_files
    )
    return _decide_and_save(outcome, database_path)


def record_failure(
    run_id: str, problems: list[str], source_files: dict[str, str],
    database_path: Path | str | None = None,
) -> ProcessingOutcome:
    """Save a run that a technical problem stopped. It gets no decision."""
    outcome = ProcessingOutcome(
        run_id, "FAILED", error_message="\n".join(problems), source_files=source_files
    )
    try:
        with get_connection(database_path, write=True) as connection:
            _save(connection, outcome)
    except DatabaseError as problem:
        outcome.save_error = str(problem)
    return outcome


def _decide_and_save(
    outcome: ProcessingOutcome, database_path: Path | str | None
) -> ProcessingOutcome:
    """Read the history, decide and save in one transaction.

    The history is read before this run is added, so a run is never compared with
    itself. Because it is one transaction, the same invoice cannot be approved twice
    by two people who submit it at the same moment.
    """

    def decide(**history) -> DecisionResult:
        return evaluate_invoice(
            outcome.report, outcome.invoice, outcome.purchase_order,
            document_problems=[outcome.error_message] if outcome.error_message else [], **history,
        )

    try:
        with get_connection(database_path, write=True) as connection:
            records = get_historical_invoice_records(connection, exclude_run_id=outcome.run_id)
            outcome.decision = decide(historical_records=records)
            outcome.previous_run_id = outcome.decision.duplicate_check_result.previous_run_id
            _save(connection, outcome)
    except DatabaseError as problem:
        # Without a history and a saved record, an approval could be given twice.
        outcome.save_error = str(problem)
        outcome.previous_run_id = None
        outcome.decision = decide(history_available=False)
    return outcome


def _save(connection, outcome: ProcessingOutcome) -> None:
    invoice = outcome.invoice.document if outcome.invoice else None
    po = outcome.purchase_order.document if outcome.purchase_order else None
    decision, report = outcome.decision, outcome.report

    # Incomplete records stay in the run's JSON and out of the financial tables.
    invoice_id = save_invoice(connection, invoice) if invoice and can_save_invoice(invoice) else None
    po_id = save_purchase_order(connection, po) if po and po.po_number else None

    def dump(model) -> dict | None:
        return model.model_dump(mode="json") if model else None

    save_processing_run(
        connection,
        ProcessingRun(
            id=outcome.run_id,
            invoice_id=invoice_id,
            purchase_order_id=po_id,
            previous_run_id=outcome.previous_run_id,
            processing_timestamp=datetime.now(timezone.utc),
            processing_status=outcome.processing_status,
            final_decision=decision.final_decision if decision else None,
            risk_level=decision.risk_level if decision else None,
            reconciliation_status=report.reconciliation_status if report else None,
            duplicate_status=decision.duplicate_check_result.status if decision else None,
            extraction_data={
                "source_files": outcome.source_files,
                "invoice": dump(outcome.invoice),
                "purchase_order": dump(outcome.purchase_order),
            },
            reconciliation_data=dump(report),
            decision_data=dump(decision),
            error_message=outcome.error_message,
        ),
    )


def load_outcome(run: dict) -> ProcessingOutcome:
    """Rebuild the outcome of a saved run, as returned by get_processing_run_by_id()."""
    extraction = run["extraction_data"] or {}

    def load(name: str, document_type: type) -> ExtractionResult | None:
        data = extraction.get(name)
        if not data:
            return None
        return ExtractionResult(
            document=document_type.model_validate(data["document"]),
            metadata=ExtractionMetadata.model_validate(data["metadata"]),
        )

    report, decision = run["reconciliation_data"], run["decision_data"]
    return ProcessingOutcome(
        run_id=run["id"],
        processing_status=run["processing_status"],
        invoice=load("invoice", Invoice),
        purchase_order=load("purchase_order", PurchaseOrder),
        report=ReconciliationReport.model_validate(report) if report else None,
        decision=DecisionResult.model_validate(decision) if decision else None,
        error_message=run["error_message"],
        previous_run_id=run["previous_run_id"],
        source_files=extraction.get("source_files", {}),
    )
