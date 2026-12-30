"""FinFlow AI - Streamlit user interface.

This file only contains the pages. Documents are read, compared and decided on in
the `modules` folder, and every processing run is saved by the `database` folder.

Run with:  streamlit run app.py
"""

import hashlib
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from decimal import Decimal

import pandas as pd
import streamlit as st

from database.db_manager import (
    DatabaseError,
    filter_processing_runs,
    get_connection,
    get_dashboard_statistics,
    get_database_url,
    get_line_item_results,
    get_processing_run_by_id,
    initialize_database,
    new_run_id,
)
from modules.ai_extractor import ExtractionError, extract_with_gemini, validate_extraction
from modules.analytics import (
    DECISIONS,
    DashboardMetrics,
    RunFilter,
    calculate_metrics,
    count_by_period,
    count_findings,
    count_statuses,
    currency_options,
    filter_runs,
    format_money,
    load_runs,
    local_time,
    vendor_options,
)
from modules.charts import DECISION_NAMES, count_chart, decision_chart, trend_chart, value_chart
from modules.document_reader import read_document
from modules.file_validation import find_file_problem
from modules.po_parser import PO_EXTENSIONS
from modules.processing_service import (
    ProcessingOutcome,
    complete_run,
    load_outcome,
    record_failure,
    record_unreadable,
)
from modules.report_generator import (
    LINE_ITEM_COLUMNS,
    REPORT_COLUMNS,
    build_line_item_report,
    build_report,
    to_csv,
)
from modules.schemas import (
    DecisionResult,
    ExtractionResult,
    Invoice,
    LineItem,
    PurchaseOrder,
    ReconciliationReport,
)
from modules.settings import apply_time_zone

APP_NAME = "FinFlow AI"
APP_SUBTITLE = "Intelligent Invoice Processing & Payment Validation"

logger = logging.getLogger(__name__)

PREVIEW_ROWS = 100  # Rows of a report shown on the page. The file always has them all.

MAX_TABLE_ROWS = 20  # Longer tables scroll instead of making the page longer.

# History filter: label -> conditions for filter_processing_runs().
DECISION_FILTERS = {
    "All": {},
    "Approved": {"final_decision": "APPROVED"},
    "Rejected": {"final_decision": "REJECTED"},
    "Needs manual review": {"final_decision": "NEEDS MANUAL REVIEW"},
    "Failed, no decision": {"processing_status": "FAILED"},
}

# (icon, title, description) for each processing step.
PROCESSING_STAGES = [
    ("upload_file", "Document upload", "Invoice and purchase order are received."),
    ("document_scanner", "AI data extraction", "Key fields are read from the documents."),
    ("compare_arrows", "Invoice and PO reconciliation", "Line items and totals are compared."),
    ("rule", "Business rule validation", "Payment rules are checked."),
    ("task_alt", "Final decision", "Approve, reject or send to manual review."),
]

# How each comparison result is shown: (symbol and label, text colour, background).
RESULT_STYLES = {
    "MATCH": ("✓ Match", "#166534", "#DCFCE7"),
    "MISMATCH": ("✗ Mismatch", "#991B1B", "#FEE2E2"),
    "MISSING": ("? Missing", "#92400E", "#FEF3C7"),
    "NOT_COMPARABLE": ("– Not comparable", "#475569", "#E2E8F0"),
    "NOT_VERIFIABLE": ("– Not verifiable", "#475569", "#E2E8F0"),
    "HIGH": ("High", "#991B1B", "#FEE2E2"),
    "MEDIUM": ("Medium", "#92400E", "#FEF3C7"),
    "INFO": ("Info", "#1E40AF", "#DBEAFE"),
    "APPROVED": ("Approved", "#166534", "#DCFCE7"),
    "REJECTED": ("Rejected", "#991B1B", "#FEE2E2"),
    "NEEDS MANUAL REVIEW": ("Needs manual review", "#92400E", "#FEF3C7"),
    "FAILED": ("Failed", "#475569", "#E2E8F0"),
    "PASS": ("✓ Pass", "#166534", "#DCFCE7"),
    "REJECT": ("✗ Reject", "#991B1B", "#FEE2E2"),
    "REVIEW": ("? Review", "#92400E", "#FEF3C7"),
    "NOT_APPLICABLE": ("– Not checked", "#475569", "#E2E8F0"),
}
# How each decision is shown: (label, short explanation, background colour).
DECISION_STYLES = {
    "APPROVED": ("Approved", "No business rule was triggered.", "#166534"),
    "REJECTED": ("Rejected", "At least one confirmed violation was found.", "#991B1B"),
    "NEEDS MANUAL REVIEW": (
        "Needs manual review", "A person must check the points below before a decision.", "#92400E"
    ),
}
DUPLICATE_LABELS = {
    "NO_DUPLICATE": "None found",
    "POSSIBLE_DUPLICATE": "Possible",
    "CONFIRMED_DUPLICATE": "Confirmed",
    "RESUBMISSION": "Resubmitted",
    "INCONCLUSIVE": "Not checked",
}
MATCH_TYPE_LABELS = {
    "CONFIRMED": "Confirmed duplicate",
    "RESUBMISSION": "Resubmission",
    "POSSIBLE": "Possible duplicate",
    "RETRY": "Retry after a failed attempt",
}
MATCH_LABELS = {
    "MATCHED": "Matched",
    "NOT_ON_PO": "Not on the PO",
    "NOT_INVOICED": "Not invoiced",
    "AMBIGUOUS": "Uncertain match",
}
COVERAGE_LABELS = {
    "FULL": "In full",
    "PARTIAL": "In part",
    "EXCEEDS_ORDER": "Exceeded",
    "UNKNOWN": "Unclear",
}

# Colours come from .streamlit/config.toml. This only covers what it cannot.
CUSTOM_CSS = """
<style>
.block-container { max-width: 1200px; padding-top: 4.75rem; }
[data-testid="stMetric"] { background: #FFFFFF; }
/* Streamlit's own table download does not protect against spreadsheet formulas. The
   Reports page does, so that is the only way to export. */
[data-testid="stElementToolbar"] button[aria-label="Download as CSV"] { display: none; }
.ff-banner {
    background: linear-gradient(120deg, #0B1B3A 0%, #1D4ED8 100%);
    color: #FFFFFF; border-radius: 12px; padding: 1.75rem 2rem;
}
.ff-banner-title { font-size: 1.9rem; font-weight: 700; line-height: 1.2; }
.ff-banner-subtitle { font-size: 1.05rem; font-weight: 500; margin-top: 0.35rem; }
.ff-decision { color: #FFFFFF; border-radius: 12px; padding: 1.25rem 1.5rem; }
.ff-decision-title { font-size: 1.6rem; font-weight: 700; line-height: 1.3; }
.ff-banner-text { color: #D6E2FB; margin-top: 0.6rem; max-width: 46rem; }
</style>
"""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def page_header(title: str, description: str) -> None:
    """Show the standard heading used at the top of a page."""
    st.title(title, anchor=False)
    st.markdown(description)


def empty_state(icon: str, title: str, message: str) -> None:
    """Show a centred message where there is no data to display."""
    with st.container(border=True):
        st.markdown(f"### :blue[:material/{icon}:]", text_alignment="center")
        st.markdown(f"**{title}**", text_alignment="center")
        st.caption(message, text_alignment="center")


def decision_label(run: dict) -> str:
    if run["final_decision"] is None:
        return "Failed"
    return DECISION_STYLES[run["final_decision"]][0]


def history_table(runs: list[dict]) -> None:
    """Show processing runs in a table."""
    show_table(
        [
            {
                "Processed on": local_time(run["processing_timestamp"]).strftime("%d %b %Y, %H:%M:%S"),
                "Invoice No.": display_value("", run["invoice_number"], "–"),
                "Vendor": display_value("", run["vendor_name"], "–"),
                "Amount": display_amount(run["grand_total"]),
                "Currency": display_value("", run["currency"], "–"),
                "Decision": run["final_decision"] or "FAILED",
                "Run ID": run["run_id"],
            }
            for run in runs
        ],
        "Decision",
        "No runs.",
    )


def display_amount(saved: str | None) -> str:
    """Format an amount saved as text."""
    return display_value("grand_total", None if saved is None else Decimal(saved), "–")


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------


def overview_page() -> None:
    st.html(
        f"""
        <div class="ff-banner">
            <div class="ff-banner-title">{APP_NAME}</div>
            <div class="ff-banner-subtitle">{APP_SUBTITLE.replace("&", "&amp;")}</div>
            <div class="ff-banner-text">Match supplier invoices against purchase orders,
            check them against your payment rules, and see which are ready to pay.</div>
        </div>
        """
    )

    try:
        with get_connection() as connection:
            every_run = load_runs(connection)
    except DatabaseError as error:
        st.error(str(error), icon=":material/error:")
        return

    selection = RunFilter()
    if every_run:
        selection = run_filters(every_run, "dashboard")
    else:
        with st.container(border=True, horizontal=True, vertical_alignment="center"):
            st.markdown("No invoices processed yet. Start by uploading an invoice.")
            if st.button("Upload an invoice", type="primary", icon=":material/upload_file:"):
                st.switch_page(PROCESSING_PAGE)
    runs = filter_runs(every_run, selection)
    metrics = calculate_metrics(runs)

    show_metrics(metrics)
    if every_run and not runs:
        empty_state("search_off", "No matches", "Try a different filter.")
        return
    show_charts(runs, metrics, selection)
    show_recent_activity(runs)


def run_filters(runs: list[dict], page: str) -> RunFilter:
    """Show the filters shared by the dashboard and the reports, and return the choice."""
    today = date.today()
    periods = {
        "All time": (None, None),
        "Today": (today, today),
        "Last 7 days": (today - timedelta(days=6), today),
        "Last 30 days": (today - timedelta(days=29), today),
        "This month": (today.replace(day=1), today),
        "This year": (today.replace(month=1, day=1), today),
        "Custom range": (None, None),
    }
    vendors = vendor_options(runs)
    with st.container(border=True):
        period_column, decision_column, currency_column, vendor_column = st.columns(4)
        period = period_column.selectbox("Date processed", list(periods), key=f"{page}_period")
        start, end = periods[period]
        if period == "Custom range":
            dates = period_column.date_input(
                "Processed between", value=(), format="DD/MM/YYYY", key=f"{page}_dates"
            )
            # Two dates are needed. While only the first is chosen, it is used as the start.
            start, end = (*dates, None, None)[:2]
        decisions = decision_column.multiselect(
            "Decision", [*DECISIONS, "FAILED"], key=f"{page}_decisions", placeholder="All decisions",
            format_func=lambda value: DECISION_NAMES.get(value, "Failed, no decision"),
        )
        currencies = currency_column.multiselect(
            "Currency", currency_options(runs), key=f"{page}_currencies",
            placeholder="All currencies", format_func=lambda value: value or "Not known",
        )
        chosen_vendors = vendor_column.multiselect(
            "Vendor", list(vendors), key=f"{page}_vendors", placeholder="All vendors",
            format_func=vendors.get,
        )
    return RunFilter(start, end, tuple(decisions), tuple(currencies), tuple(chosen_vendors))


def show_metrics(metrics: DashboardMetrics) -> None:
    rate = metrics.approval_rate
    cards = [
        (":blue[:material/receipt_long:] Total invoices", f"{metrics.invoices:,}",
         "Different invoices with a result. Each is counted once, however often it was processed."),
        (":green[:material/check_circle:] Approved", f"{metrics.decisions['APPROVED']:,}", None),
        (":red[:material/cancel:] Rejected", f"{metrics.decisions['REJECTED']:,}", None),
        (":orange[:material/flag:] Manual review",
         f"{metrics.decisions['NEEDS MANUAL REVIEW']:,}", None),
        (":blue[:material/percent:] Approval rate", "–" if rate is None else f"{rate:.1f}%",
         f"Approved invoices as a share of the {metrics.evaluated:,} that were fully evaluated. "
         "Failed and incomplete attempts are left out."),
    ]
    for column, (label, value, explanation) in zip(st.columns(5), cards):
        column.metric(label, value, border=True, help=explanation)

    if metrics.runs:
        notes = [
            f"Processing runs: {metrics.runs:,}, of which {metrics.failed_runs:,} failed. An invoice "
            "that was processed more than once counts once, by its approval or else its latest result."
        ]
        if metrics.unidentified:
            notes.append(
                f"Without a readable number or vendor: {metrics.unidentified:,}. "
                "Each of these runs is counted as a separate invoice."
            )
        st.caption(" ".join(notes))

    st.subheader("Invoice value processed", anchor=False)
    if metrics.values:
        for number in range(0, len(metrics.values), 3):
            for column, value in zip(st.columns(3), metrics.values[number:number + 3]):
                # The currency comes from a document, so it is only shown in the value,
                # which is not interpreted as formatting.
                column.metric(
                    "1 invoice" if value.invoices == 1 else f"{value.invoices:,} invoices",
                    f"{value.currency} {format_money(value.total)}", border=True,
                )
        note = "Total of all processed invoices, whatever the decision. Currencies are never added together."
    else:
        st.columns(3)[0].metric("No invoice values yet", "–", border=True)
        note = ""
    if metrics.without_value:
        note += f" Not included, because the amount or currency is not known: {metrics.without_value:,}."
    if note:
        st.caption(note.strip())


def show_charts(runs: list[dict], metrics: DashboardMetrics, selection: RunFilter) -> None:
    """Show every chart, and the numbers behind them as tables."""

    def draw(figure, name: str, description: str) -> None:
        st.plotly_chart(figure, key=f"chart_{name}", config={"displayModeBar": False}, alt=description)

    st.subheader("Analytics", anchor=False)
    trend, decisions = st.columns([3, 2])
    periods = []
    with trend, st.container(border=True, height="stretch"):
        with st.container(horizontal=True, vertical_alignment="center", height=40, border=False):
            st.markdown("**Processing trend**")
            period = "Daily"
            if runs:
                period = st.segmented_control(
                    "Period", ["Daily", "Monthly"], default="Daily", required=True,
                    key="trend_period", label_visibility="collapsed",
                )
        st.caption("Processing runs over time, including repeated and failed ones.")
        if runs:
            periods = count_by_period(runs, period, selection.start, selection.end)
            draw(trend_chart(periods, period == "Monthly"), "trend", "Processing runs over time")
        else:
            empty_state("show_chart", "No activity yet", "Invoices processed over time will appear here.")
    with decisions, st.container(border=True, height="stretch"):
        with st.container(vertical_alignment="center", height=40, border=False):
            st.markdown("**Decision distribution**")
        st.caption("Invoices by their current decision.")
        if metrics.invoices:
            draw(decision_chart(metrics.decisions), "decisions", "Invoices by decision")
        else:
            empty_state("donut_large", "No decisions to show", "The split between decisions will appear here.")

    findings = count_findings(runs)
    statuses = [(name.capitalize(), count) for name, count in count_statuses(runs).items()]
    discrepancies, processing = st.columns([3, 2])
    with discrepancies, st.container(border=True, height="stretch"):
        st.markdown("**Most frequent discrepancies**")
        st.caption("Processing runs in which each problem was found. A run can have several.")
        if findings:
            draw(count_chart(findings, "Runs"), "findings", "Processing runs by kind of discrepancy")
        else:
            empty_state("rule", "No discrepancies", "Differences and other problems will appear here.")
    with processing, st.container(border=True, height="stretch"):
        st.markdown("**Processing status**")
        st.caption(
            "Processing runs. Incomplete: a document could not be read or compared. "
            "Failed: a technical problem."
        )
        if runs:
            draw(count_chart(statuses, "Runs"), "statuses", "Processing runs by status")
        else:
            empty_state("sync", "No runs yet", "Successful and failed runs will appear here.")

    with st.container(border=True):
        st.markdown("**Invoice value by currency**")
        st.caption("Each currency has its own scale, so bar lengths cannot be compared between currencies.")
        if metrics.values:
            draw(value_chart(metrics.values), "values", "Invoice value by currency and decision")
        else:
            empty_state("payments", "No values to show", "Invoice totals per currency will appear here.")

    if not runs:
        return
    with st.expander("Chart data as tables"):
        tabs = st.tabs(["Trend", "Decisions", "Discrepancies", "Processing status", "Value"])
        date_format = "%b %Y" if period == "Monthly" else "%d %b %Y"
        tables = [
            [{period: day.strftime(date_format), "Runs": f"{count:,}"} for day, count in periods],
            [{"Decision": DECISION_NAMES[name], "Invoices": f"{count:,}"}
             for name, count in metrics.decisions.items()],
            [{"Discrepancy": name, "Runs": f"{count:,}"} for name, count in findings],
            [{"Status": name, "Runs": f"{count:,}"} for name, count in statuses],
            [
                {"Currency": value.currency, "Invoices": f"{value.invoices:,}"}
                | {name: format_money(value.by_decision.get(decision, Decimal(0)))
                   for decision, name in DECISION_NAMES.items()}
                | {"Total": format_money(value.total)}
                for value in metrics.values
            ],
        ]
        for tab, rows in zip(tabs, tables):
            with tab:
                show_table(rows, [], "Nothing to show.")


def show_recent_activity(runs: list[dict]) -> None:
    st.subheader("Recent processing activity", anchor=False)
    if not runs:
        empty_state("history", "No recent runs", "Your latest processed invoices will be listed here.")
        return
    recent = runs[:10]
    st.caption(
        f"The latest {len(recent)} of {len(runs):,} processing runs. "
        "Tick the box at the start of a row to open its full record."
    )
    event = show_table(
        [
            {
                "Run ID": run["run_id"],
                "Invoice No.": display_value("", run["invoice_number"], "–"),
                "Vendor": display_value("", run["vendor_name"], "–"),
                "Currency": display_value("", run["currency"], "–"),
                "Amount": display_amount(run["grand_total"]),
                "Decision": run["outcome"],
                "Risk": (run["risk_level"] or "–").capitalize(),
                "Processed on": local_time(run["processing_timestamp"]).strftime("%d %b %Y, %H:%M"),
            }
            for run in recent
        ],
        "Decision", "", key="recent_runs", on_select="rerun", selection_mode="single-row",
    )
    if event.selection.rows:
        st.session_state["opened_run"] = recent[event.selection.rows[0]]["run_id"]
        st.switch_page(HISTORY_PAGE)


def processing_page() -> None:
    page_header(
        "New Invoice Processing",
        "Upload an invoice and its purchase order. FinFlow AI extracts their details, compares "
        "them and applies your business rules to reach a decision.",
    )

    invoice_column, po_column = st.columns(2)
    with invoice_column, st.container(border=True):
        st.subheader(":material/description: Invoice", anchor=False)
        invoice_file = st.file_uploader("Invoice document (PDF)", type=["pdf"])
    with po_column, st.container(border=True):
        st.subheader(":material/shopping_cart: Purchase Order", anchor=False)
        po_file = st.file_uploader("Purchase order document (PDF, XLSX or XLS)", type=PO_EXTENSIONS)

    st.info(
        "Text from your documents is sent to Google's Gemini API for extraction. On Gemini's "
        "free tier, Google may use it to improve its products, so do not upload confidential "
        "documents there.",
        icon=":material/shield:",
    )

    # A click sets "submission" to a new run ID. It is removed as soon as it is read, so
    # each click is processed once, however often Streamlit runs this page again.
    submission = st.session_state.pop("submission", None)
    button_place = st.empty()
    if submission:
        # Disabled while working, so an impatient second click cannot start another run.
        button_place.button(
            "Processing...", disabled=True, key="processing_button", width="stretch"
        )
        st.session_state.pop("processed", None)  # Never show old results as new ones.
        try:
            outcome = process_documents(submission, invoice_file, po_file)
        except Exception as error:
            # Only the type is logged: the message could quote the document.
            logger.error("Run %s stopped unexpectedly: %s", submission, type(error).__name__)
            problem = "An unexpected problem stopped processing. Please try again."
            st.error(problem, icon=":material/error:")
            outcome = record_failure(
                submission, [problem], {"invoice": invoice_file.name, "purchase_order": po_file.name}
            )
        if outcome:
            st.session_state["processed"] = {
                "file_ids": {get_file_id(invoice_file), get_file_id(po_file)},
                "outcome": outcome,
            }

    processed = st.session_state.get("processed")
    current_files = {get_file_id(file) for file in (invoice_file, po_file) if file}
    # The same upload is only processed again if the first attempt did not succeed.
    finished = (
        processed is not None
        and current_files == processed["file_ids"]
        and processed["outcome"].processing_status == "COMPLETED"
        and not processed["outcome"].save_error
    )
    button_place.button(
        "Process Documents", type="primary", icon=":material/play_arrow:", width="stretch",
        key="process_button", on_click=start_submission, disabled=finished,
        help="These files have been processed. Upload a file again to repeat it." if finished else None,
    )

    if processed:
        if current_files <= processed["file_ids"]:
            show_outcome(processed["outcome"])
        else:
            st.info("The selected files have changed. Process them to see their details.")

    st.subheader("Processing stages", anchor=False)
    st.caption("Every run is saved and can be found under Processing History.")
    with st.container(border=True):
        for number, (icon, title, description) in enumerate(PROCESSING_STAGES, start=1):
            st.markdown(f":blue[:material/{icon}:] **{number}. {title}** — {description}")


def start_submission() -> None:
    st.session_state["submission"] = new_run_id()


def get_file_id(uploaded_file) -> str | None:
    return uploaded_file.file_id if uploaded_file else None


def process_documents(run_id: str, invoice_file, po_file) -> ProcessingOutcome | None:
    """Run every stage and save the run.

    Returns None if a file is missing or of the wrong type: nothing was processed then,
    so there is nothing to save.
    """
    with st.status("Processing documents...", expanded=True) as status:

        def stop(problems: list[str]) -> None:
            for problem in problems:
                st.error(problem, icon=":material/error:")
            status.update(label="Processing stopped", state="error", expanded=True)

        st.markdown("**1. Document validation**")
        problems = []
        for label, file, extensions in (
            ("Invoice", invoice_file, ["pdf"]),
            ("Purchase order", po_file, PO_EXTENSIONS),
        ):
            if file is None:
                problems.append(f"{label}: no file selected.")
                continue
            problem = find_file_problem(file.name, file.getvalue(), extensions, file.type)
            if problem:
                problems.append(f"{label}: {problem}")
        if problems:
            return stop(problems)
        st.markdown(":green[:material/check:] Both files are valid.")
        source_files = {"invoice": invoice_file.name, "purchase_order": po_file.name}

        st.markdown("**2. PDF/Excel text extraction**")
        with ThreadPoolExecutor() as pool:  # Both at once, to save the user time.
            invoice_text, po_text = pool.map(
                read_document, ("invoice", "purchase_order"), (invoice_file.name, po_file.name),
                (invoice_file.getvalue(), po_file.getvalue()),
            )
        documents = {"Invoice": (invoice_text, Invoice), "Purchase order": (po_text, PurchaseOrder)}
        problems = [
            f"{label}: {parsed.error}"
            for label, (parsed, _) in documents.items()
            if parsed.status != "success"
        ]
        if problems:
            stop(problems)
            scanned = [parsed for parsed, _ in documents.values() if parsed.status == "needs_ocr"]
            # A scan needs a person. Any other problem needs a better file.
            if len(scanned) == len(problems):
                return record_unreadable(run_id, problems, source_files)
            return record_failure(run_id, problems, source_files)
        st.markdown(":green[:material/check:] Text was read from both files.")

        st.markdown("**3. Gemini AI extraction and data validation**")
        # If one document fails, the other is not sent to Gemini again when the user
        # retries. This is kept in the user's own session and only until a run succeeds.
        finished = st.session_state.setdefault("extracted", {})
        results = {}
        for label, (parsed, document_type) in documents.items():
            file = invoice_file if label == "Invoice" else po_file
            key = (label, hashlib.sha256(file.getvalue()).hexdigest())
            if key in finished:
                results[label] = finished[key]
                st.markdown(f":green[:material/check:] {label} was already read in the last attempt.")
                continue
            try:
                with st.spinner(f"Reading the {label.lower()}..."):
                    answer = extract_with_gemini(parsed, document_type)
                results[label] = validate_extraction(answer, parsed, document_type)
            except ExtractionError as error:
                stop([f"{label}: {error}"])
                return record_failure(run_id, [f"{label}: {error}"], source_files)
            finished[key] = results[label]
            st.markdown(f":green[:material/check:] {label} read and checked against the document.")

        st.markdown("**4. Comparison, decision and saving**")
        outcome = complete_run(run_id, results["Invoice"], results["Purchase order"], source_files)
        if not outcome.save_error:
            finished.clear()
        status.update(label="Processing finished", state="complete", expanded=False)
    return outcome


def show_outcome(outcome: ProcessingOutcome) -> None:
    """Confirm that a run was saved, then show it."""
    if outcome.save_error:
        st.error(
            f"This run was not saved. {outcome.save_error} You can process the files again.",
            icon=":material/error:",
        )
    elif outcome.processing_status == "FAILED":
        st.info(f"The failed attempt was recorded as {outcome.run_id}. You can try again.")
    else:
        st.success(f"Processed and saved. Run ID: {outcome.run_id}", icon=":material/save:")
    show_run_details(outcome)


def show_run_details(outcome: ProcessingOutcome) -> None:
    """Show everything known about a run, whether it is new or from the history."""
    if outcome.previous_run_id:
        st.info(f"Related earlier run: {outcome.previous_run_id}", icon=":material/link:")
    if outcome.decision:
        show_decision(outcome.decision)
    if outcome.report:
        show_reconciliation(outcome.report)
    documents = {"Invoice": outcome.invoice, "Purchase order": outcome.purchase_order}
    documents = {label: result for label, result in documents.items() if result}
    if documents:
        show_results(documents)


def show_decision(decision: DecisionResult) -> None:
    """Show the decision and why it was made. Document text is never formatted."""
    st.subheader("Decision", anchor=False)
    label, summary, colour = DECISION_STYLES[decision.final_decision]
    st.html(
        f'<div class="ff-decision" style="background: {colour}">'
        f'<div class="ff-decision-title">{label}</div><div>{summary}</div></div>'
    )

    duplicates = decision.duplicate_check_result
    duplicate_label = DUPLICATE_LABELS[duplicates.status]
    if duplicates.status == "NO_DUPLICATE" and duplicates.records_checked == 0:
        duplicate_label = "No history"  # "None found" would suggest that something was checked.
    cards = [
        ("Risk level", decision.risk_level.capitalize()),
        ("Rules triggered", str(len({rule.rule_id for rule in decision.triggered_rules}))),
        ("Duplicates", duplicate_label),
    ]
    for column, (name, value) in zip(st.columns(3), cards):
        column.metric(name, value, border=True)

    st.markdown("**Reasons**")
    st.text("\n".join(f"• {reason}" for reason in decision.decision_reasons))

    triggered, every_rule, duplicate_check = st.tabs(["Triggered rules", "All rules", "Duplicate check"])
    for tab, rules in ((triggered, decision.triggered_rules), (every_rule, decision.rules_evaluated)):
        with tab:
            show_table(
                [
                    {
                        "Rule": f"{rule.rule_id} {rule.rule_name}",
                        "Outcome": rule.outcome,
                        "Severity": rule.severity,
                        "Explanation": rule.explanation,
                        "Field": field_label(rule.relevant_field),
                    }
                    for rule in rules
                ],
                ["Outcome", "Severity"],
                "No rules were triggered.",
            )
    with duplicate_check:
        st.text(duplicates.explanation)
        if duplicates.matches:
            show_table(
                [
                    {
                        "Result": MATCH_TYPE_LABELS[match.match_type],
                        "Earlier run": display_value("", match.record.processing_run_id, "–"),
                        "Earlier decision": match.record.final_decision or "FAILED",
                        "Invoice": display_value("", match.record.invoice_number),
                        "Vendor": display_value("", match.record.vendor_name),
                        "Date": display_value("", match.record.invoice_date),
                        "Amount": display_value("grand_total", match.record.grand_total),
                        "Reason": match.reason,
                    }
                    for match in duplicates.matches
                ],
                "Earlier decision",
                "",
            )
        st.caption(f"Earlier runs checked: {duplicates.records_checked}.")


def show_reconciliation(report: ReconciliationReport) -> None:
    """Show the comparison. As in show_results, document text is never formatted."""
    st.subheader("Reconciliation", anchor=False)
    summary = report.financial_summary
    problems = [item for item in report.discrepancies if item.severity != "INFO"]

    if report.reconciliation_status == "MATCHED":
        st.success("The invoice agrees with the purchase order.", icon=":material/check_circle:")
    elif report.reconciliation_status == "INCOMPLETE":
        st.warning(
            "No differences were found, but some important details could not be checked.",
            icon=":material/warning:",
        )
    else:
        st.error(f"Differences to review: {len(problems)}", icon=":material/error:")
    st.caption("How the two documents compare. The decision above is based on this.")

    difference = summary.grand_total_difference
    cards = [
        ("Differences", str(len(problems))),
        ("Warnings", str(len(report.warnings))),
        ("Order billed", COVERAGE_LABELS[summary.invoice_coverage]),
        (
            "Invoice total minus PO total",
            "Not comparable" if difference is None else display_value("grand_total", difference),
        ),
    ]
    for column, (label, value) in zip(st.columns([2, 2, 3, 3]), cards):
        column.metric(label, value, border=True)

    differences, fields, lines, amounts, notes = st.tabs(
        ["Differences", "Fields", "Line items", "Calculations", "Warnings and missing details"]
    )
    with differences:
        show_table(
            [
                {
                    "Severity": item.severity,
                    "Difference": item.description,
                    "Expected": display_value("", item.expected_value, "–"),
                    "On the invoice": display_value("", item.actual_value, "–"),
                }
                for item in report.discrepancies
            ],
            "Severity",
            "No differences were found.",
        )
    with fields:
        show_table(comparison_rows(report.field_comparisons), "Result", "Nothing was compared.")
    with lines:
        show_line_items(report)
    with amounts:
        st.caption("Amounts printed on each document, checked against our own calculation.")
        show_table(
            [
                {
                    "Document": "Invoice" if item.document == "invoice" else "PO",
                    "Amount": item.name,
                    "Printed": display_value("", item.printed_value),
                    "Calculated": display_value("", item.calculated_value, "–"),
                    "Result": item.status,
                    "Explanation": item.explanation,
                }
                for item in summary.calculations
            ],
            "Result",
            "There was nothing to calculate.",
        )
    with notes:
        st.markdown("**Warnings**")
        st.text("\n".join(f"• {text}" for text in report.warnings) or "None")
        for heading, required in (("Missing, needed for the comparison", True), ("Also missing", False)):
            st.markdown(f"**{heading}**")
            names = [
                f"• {'Invoice' if item.document == 'invoice' else 'PO'}"
                + (f", line {item.line_number}" if item.line_number else "")
                + f": {field_label(item.field_name)}"
                for item in report.missing_fields
                if item.required == required
            ]
            st.text("\n".join(names) or "None")

    compared_at = report.reconciliation_timestamp.astimezone().strftime("%d %b %Y, %H:%M")
    with st.expander(f"Full result as data (compared {compared_at})"):
        st.json(report.model_dump(mode="json"), expanded=1)


def show_line_items(report: ReconciliationReport) -> None:
    """Show an overview of the lines, then every comparison for each matched line."""
    if not report.line_item_comparisons:
        st.caption("Neither document has line items.")
        return

    overview = []
    for line in report.line_item_comparisons:
        row = {"Item": line.description, "Match": MATCH_LABELS[line.match.status]}
        results = {field.field_name: field.status for field in line.field_comparisons}
        for name in ("quantity", "unit_price", "tax_rate", "line_total"):
            row[field_label(name)] = results.get(name, "")
        overview.append(row | {"How it was matched": line.match.explanation})
    columns = [field_label(name) for name in ("quantity", "unit_price", "tax_rate", "line_total")]
    show_table(overview, columns, "")

    details = [
        {"Item": line.description, **row}
        for line in report.line_item_comparisons
        for row in comparison_rows(line.field_comparisons)
    ]
    if details:
        st.markdown("**Details for matched items**")
        show_table(details, "Result", "")


def comparison_rows(comparisons) -> list[dict[str, str]]:
    return [
        {
            "Field": field_label(item.field_name),
            "Invoice": display_value(item.field_name, item.invoice_value),
            "PO": display_value(item.field_name, item.po_value),
            "Result": item.status,
            "Explanation": item.explanation,
        }
        for item in comparisons
    ]


def show_table(rows: list[dict[str, str]], result_columns: str | list[str], empty: str, **options):
    """Show a table whose result columns get a label and a colour.

    Other options are passed on to st.dataframe, whose result is returned.
    """
    if not rows:
        st.caption(empty)
        return
    columns = [result_columns] if isinstance(result_columns, str) else result_columns

    def style(value: str) -> str:
        _, colour, background = RESULT_STYLES.get(value, ("", "", ""))
        return f"color: {colour}; background-color: {background}" if colour else ""

    styled = pd.DataFrame(rows).style.map(style, subset=columns)
    styled = styled.format(lambda value: RESULT_STYLES.get(value, (value,))[0], subset=columns)
    height = "content" if len(rows) <= MAX_TABLE_ROWS else 35 * (MAX_TABLE_ROWS + 1)
    return st.dataframe(styled, hide_index=True, height=height, **options)


def show_results(results: dict[str, ExtractionResult]) -> None:
    """Show the extracted documents side by side in tabs.

    Text from documents is only shown with st.dataframe and st.text, which do not
    interpret it as formatting. A document could otherwise insert links or images.
    """
    st.subheader("Extracted details", anchor=False)
    for tab, result in zip(st.tabs(list(results)), results.values()):
        with tab:
            document, metadata = result.document, result.metadata
            st.text(f"Source: {metadata.source_document}")

            if metadata.extraction_status == "success":
                st.success("All fields were found.", icon=":material/check_circle:")
            else:
                st.warning(
                    f"Extracted with {len(metadata.missing_fields)} missing field(s) and "
                    f"{len(metadata.warnings)} warning(s). Check the details below.",
                    icon=":material/warning:",
                )

            details = [
                {"Field": field_label(name), "Value": display_value(name, getattr(document, name))}
                for name in type(document).model_fields
                if name != "line_items"
            ]
            st.dataframe(pd.DataFrame(details), hide_index=True, height="content")

            st.markdown("**Line items**")
            if document.line_items:
                rows = [
                    {
                        field_label(name): display_value(name, getattr(item, name))
                        for name in LineItem.model_fields
                    }
                    for item in document.line_items
                ]
                st.dataframe(pd.DataFrame(rows), hide_index=True)
            else:
                st.caption("No line items were found.")

            if metadata.warnings:
                st.markdown("**Warnings**")
                st.text("\n".join(f"• {warning}" for warning in metadata.warnings))
            if metadata.missing_fields:
                st.markdown("**Missing fields**")
                st.text("\n".join(f"• {field_label(name)}" for name in metadata.missing_fields))


def field_label(name: str) -> str:
    """Turn "vendor_gstin" into "Vendor GSTIN"."""
    label = name.replace("line_items.", "line item ").replace("_", " ")
    label = label[:1].upper() + label[1:]
    return label.replace("gstin", "GSTIN").replace("Po ", "PO ")


def display_value(name: str, value: object, missing: str = "Not found") -> str:
    """Format a value for display, keeping a missing value distinct from zero."""
    if value is None:
        return missing
    if isinstance(value, str):
        return value
    whole, _, decimals = f"{value:,f}".partition(".")
    decimals = decimals.rstrip("0")
    if name not in ("", "quantity", "tax_rate"):
        decimals = decimals.ljust(2, "0")  # Money has at least two decimals.
    return f"{whole}.{decimals}" if decimals else whole


def history_page() -> None:
    page_header("Processing History", "Search and review every invoice that has been processed.")

    opened = st.session_state.get("opened_run")  # Set when a run is chosen on the dashboard.
    if opened:
        st.button("Show all runs", icon=":material/arrow_back:", on_click=close_opened_run)
        show_saved_run(opened)
        return

    number_column, vendor_column = st.columns(2)
    invoice_number = number_column.text_input("Invoice number", icon=":material/search:")
    vendor_name = vendor_column.text_input("Vendor name", icon=":material/search:")
    decision_column, date_column, order_column = st.columns(3)
    decision = decision_column.selectbox("Decision", list(DECISION_FILTERS))
    dates = date_column.date_input("Processed between", value=(), format="DD/MM/YYYY")
    newest_first = order_column.selectbox("Sort by date", ["Newest first", "Oldest first"]) == "Newest first"

    # Two dates are needed. While only the first is chosen, it is used as the start.
    start = datetime.combine(dates[0], time.min).astimezone() if dates else None
    end = None
    if len(dates) == 2:
        end = datetime.combine(dates[1] + timedelta(days=1), time.min).astimezone()

    try:
        with get_connection() as connection:
            total = get_dashboard_statistics(connection)["total_runs"]
            runs = filter_processing_runs(
                connection, invoice_number=invoice_number, vendor_name=vendor_name,
                start=start, end=end, newest_first=newest_first, **DECISION_FILTERS[decision],
            )
    except DatabaseError as error:
        st.error(str(error), icon=":material/error:")
        return

    if total == 0:
        empty_state(
            "inventory_2",
            "No processed invoices",
            "Processed invoices will appear here with their status and details.",
        )
        return
    st.markdown(f"Showing **{len(runs)}** of **{total}** processing runs.")
    if not runs:
        empty_state("search_off", "No matches", "Try a different search or filter.")
        return
    history_table(runs)

    labels = {
        run["run_id"]: f"{local_time(run['processing_timestamp']):%d %b %Y, %H:%M:%S} · "
        f"{run['invoice_number'] or 'No invoice number'} · {decision_label(run)} · {run['run_id']}"
        for run in runs
    }
    selected = st.selectbox(
        "Inspect a run", list(labels), index=None, format_func=labels.get, placeholder="Choose a run"
    )
    if selected:
        show_saved_run(selected)


def close_opened_run() -> None:
    st.session_state.pop("opened_run", None)


def show_saved_run(run_id: str) -> None:
    """Load a run from the database and show its complete details."""
    try:
        with get_connection() as connection:
            run = get_processing_run_by_id(connection, run_id)
        outcome = load_outcome(run)
    except DatabaseError as error:
        st.error(str(error), icon=":material/error:")
        return
    except (TypeError, KeyError, ValueError, ArithmeticError):
        # The run is missing, or its saved data does not have the expected structure.
        st.error("The details of this run could not be read.", icon=":material/error:")
        return

    st.subheader("Run details", anchor=False)
    st.text(
        f"Run ID: {outcome.run_id}\n"
        f"Processed on: {local_time(run['processing_timestamp']):%d %b %Y, %H:%M:%S}\n"
        f"Processing status: {outcome.processing_status.capitalize()}\n"
        f"Files: {', '.join(outcome.source_files.values()) or 'not recorded'}"
    )
    if outcome.error_message:
        st.markdown("**What went wrong**")
        st.text(outcome.error_message)
    show_run_details(outcome)


def reports_page() -> None:
    page_header("Reports", "Choose which processing runs to include, and download them as CSV files.")
    try:
        with get_connection() as connection:
            every_run = load_runs(connection)
            if every_run:
                runs = filter_runs(every_run, run_filters(every_run, "reports"))
                line_results = get_line_item_results(connection, [run["run_id"] for run in runs])
    except DatabaseError as error:
        st.error(str(error), icon=":material/error:")
        return
    if not every_run:
        empty_state(
            "summarize", "No reports available", "Process an invoice first. Its results can then be exported."
        )
        return

    st.markdown(f"**{len(runs)}** of **{len(every_run)}** processing runs are included.")
    if not runs:
        empty_state("search_off", "No matches", "Try a different filter.")
        return

    show_report(
        "Invoice report",
        "One row per processing run. An invoice that was processed again has several rows, so add up "
        "only the rows with **Yes** under Current Result, and only within one currency.",
        build_report(runs), REPORT_COLUMNS, "finflow_invoice_report",
    )
    show_report(
        "Line item report",
        "One row per invoice or purchase order line, with both values and the result of comparing them. "
        "Runs in which no lines could be compared are not included.",
        build_line_item_report(runs, line_results), LINE_ITEM_COLUMNS, "finflow_line_item_report",
    )
    st.caption(
        "An empty cell means that the value is not known. Text that a spreadsheet program could run "
        "as a formula starts with an apostrophe in the files."
    )


def show_report(
    title: str, description: str, rows: list[dict[str, str]], columns: tuple[str, ...], file_name: str
) -> None:
    """Show a preview of a report and its download button."""
    with st.container(border=True):
        st.subheader(title, anchor=False)
        st.markdown(description)
        if not rows:
            st.caption("There is nothing to export for the selected runs.")
            return
        st.dataframe(pd.DataFrame(rows[:PREVIEW_ROWS], columns=columns), hide_index=True)
        if len(rows) > PREVIEW_ROWS:
            st.caption(f"Preview of the first {PREVIEW_ROWS} rows. The file contains all {len(rows):,}.")
        st.download_button(
            f"Download CSV ({len(rows):,} {'row' if len(rows) == 1 else 'rows'})",
            data=to_csv(rows, columns), file_name=f"{file_name}_{date.today()}.csv", mime="text/csv",
            icon=":material/download:", type="primary", on_click="ignore", key=file_name,
        )


# ---------------------------------------------------------------------------
# Navigation and startup
# ---------------------------------------------------------------------------

OVERVIEW_PAGE = st.Page(
    overview_page, title="Overview Dashboard", icon=":material/dashboard:", default=True
)
PROCESSING_PAGE = st.Page(
    processing_page, title="New Invoice Processing", icon=":material/upload_file:", url_path="process"
)
HISTORY_PAGE = st.Page(
    history_page, title="Processing History", icon=":material/history:", url_path="history"
)
REPORTS_PAGE = st.Page(reports_page, title="Reports", icon=":material/summarize:", url_path="reports")

PAGES = [OVERVIEW_PAGE, PROCESSING_PAGE, HISTORY_PAGE, REPORTS_PAGE]


def main() -> None:
    st.set_page_config(page_title=APP_NAME, page_icon=":material/account_balance:", layout="wide")
    st.html(CUSTOM_CSS)
    apply_time_zone()

    # The built-in menu is hidden so the product name can sit above the links.
    current_page = st.navigation(PAGES, position="hidden")
    with st.sidebar:
        st.header(f":material/account_balance: {APP_NAME}", anchor=False)
        st.caption(APP_SUBTITLE)
        st.divider()
        for page in PAGES:
            st.page_link(page)
        st.divider()
        if get_database_url():
            st.caption("Storage: PostgreSQL")
        else:
            st.caption("Storage: local file. On a cloud server it can be lost at any restart.")

    try:
        initialize_database()  # Creates the database on first use and never replaces it.
    except DatabaseError as error:
        st.error(str(error), icon=":material/error:")
    if current_page is not HISTORY_PAGE:
        close_opened_run()  # So that the history starts with the full list next time.
    current_page.run()


if __name__ == "__main__":
    main()
