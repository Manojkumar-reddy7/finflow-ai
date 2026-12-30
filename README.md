# FinFlow AI

**Intelligent Invoice Processing & Payment Validation**

FinFlow AI helps a finance team decide whether a supplier invoice is safe to pay. It reads an invoice and its purchase order (PO), compares them line by line, checks payment rules and earlier invoices, and recommends one of three outcomes with its reasons: **Approved**, **Rejected** or **Needs manual review**.

AI reads the documents. Fixed, tested rules make the decision. The app never makes a payment.

## The problem

Before paying an invoice, someone has to check that it matches what was ordered: the right vendor, quantities, prices, tax and total, and that it was not paid already. Done by hand this is slow, and small differences are easy to miss. Leaving the decision to an AI model is risky too, because its answers can be wrong and are hard to explain. FinFlow AI separates the two: a language model turns documents into data, and ordinary code judges that data the same way every time.

## Main features

- Reads PDF invoices, and purchase orders in PDF, XLSX or XLS
- Extracts the data with Google Gemini, and removes any number or reference that is not printed in the document
- Matches line items in any order, and compares vendor, GSTIN, PO number, currency, quantities, prices, tax and totals
- Applies 16 rules, with rounding tolerances and overcharge limits per currency
- Recognises duplicates, resubmissions and retries from the saved history
- Shows a dashboard with filters and interactive charts, without ever mixing currencies
- Exports CSV reports per invoice and per line item
- Saves every run in SQLite locally, or in PostgreSQL on a server

## Screenshots

*To be added.* Save images of the app with the fictional sample documents in `docs/screenshots/`, and replace this line with, for example:
`![Dashboard](docs/screenshots/dashboard.png)`

| Page | File |
| --- | --- |
| Overview Dashboard | `dashboard.png` |
| Decision with its reasons | `decision.png` |
| Processing History | `history.png` |
| Reports | `reports.png` |

## Architecture

```mermaid
flowchart TD
    A[Invoice PDF] --> C[File checks and text extraction<br>separate process, time limit]
    B[PO as PDF or Excel] --> C
    C --> D[Google Gemini<br>text to structured data]
    D --> E[Validation<br>values must be printed in the document]
    E --> F[Reconciliation<br>invoice against PO]
    F --> G[Decision engine<br>16 fixed rules]
    H[(SQLite or PostgreSQL)] -->|earlier invoices| G
    G -->|every run is saved| H
    H --> I[History, dashboard, CSV reports]
```

Only the Gemini step uses AI. Reading the history, deciding and saving happen in one database transaction, so the same invoice cannot be approved twice, even if two people submit it at the same moment.

### How extraction works

1. The text of the PDF is read locally. For an Excel PO, the item table is read straight from the cells and is not sent to Gemini.
2. Gemini returns JSON in a fixed format. It is told to copy, never to calculate or guess, and to use null for anything missing.
3. The answer is checked against the document. A number, date or reference that is not printed there is removed and reported.
4. A missing value stays missing. It is never treated as zero, and leads to a manual review if it is needed.

If Gemini fails, the attempt is recorded as failed, without a decision. Scanned PDFs are recognised and reported as unsupported.

## Reconciliation

All comparisons are plain Python with exact decimal arithmetic. AI is not involved.

- **Line items** are matched by item code, then by description, in any order. Doubtful pairs are reported, not guessed.
- **Partial invoices** are normal: billing less than was ordered is noted, not treated as a problem. Billing more is.
- **Missing values** are reported as missing or not verifiable, never treated as zero.
- **Tolerances** cover rounding only and depend on the currency. They are set in `ReconciliationConfig` in `modules/validator.py`:

  | Currency | Grand total | Line amount | Unit price |
  | --- | --- | --- | --- |
  | INR | 0.50 | 0.01 | 0.005 |
  | USD, and any other | 0.01 | 0.01 | 0.001 |

  Quantities must be equal. A unit price difference must also be negligible over the whole quantity, and the grand total tolerance applies in full only when a total was rounded to a whole number.

| Result | Meaning |
| --- | --- |
| `MATCHED` | No differences, and everything important could be checked |
| `DISCREPANCIES_FOUND` | At least one difference needs review |
| `INCOMPLETE` | No such difference, but something important could not be checked |

Only the two uploaded documents are compared here. Duplicates are found in a later step.

## Business rules

Fixed rules decide, never AI. The policy is in `modules/business_rules.py`. One rejection makes the invoice **Rejected**; otherwise one open question makes it **Needs manual review**; otherwise it is **Approved**.

| Decision | Reasons |
| --- | --- |
| Rejected | The same invoice was already approved, different vendor GSTIN, different PO number, more billed than ordered, or an overcharge above the limit |
| Needs manual review | Missing or unreadable information, uncertain line matches, items not on the PO, a different vendor name, tax or currency, an overcharge within the limit, prices or totals below the PO, a possible duplicate, or an invoice that was rejected or reviewed before |
| Approved | None of the above |

No payment is ever made.

### Overcharges

A unit price, total or sum that is too high is judged in this order:

1. Within the rounding tolerance: no difference.
2. Above the **lower** of the currency's limit and 1% of the PO value: **Rejected**.
3. Up to and including that limit: **Needs manual review**.
4. In a currency without a limit: always **Needs manual review**.

The limits are 100 INR and 1 USD (`overcharge_limits`), and the percentage is `overcharge_percentage`. For example, on a PO of 2,000 INR, 1% is 20 INR, so an overcharge of 21 INR is rejected. The PO value is its printed total, or the sum of its lines if there is none.

### Duplicate detection

An invoice is recognised by its vendor (GSTIN, or name if a GSTIN is missing) and its number.

| Earlier run of the same invoice | New run |
| --- | --- |
| Approved | Rejected as a confirmed duplicate |
| Rejected, or sent to manual review | Needs manual review |
| Failed or incomplete | Judged normally, as a retry |

Each attempt is saved separately with its own run ID, and refers to the earlier run.

## Dashboard and reports

Everything shown comes from the saved runs. Dates are days in this computer's time zone.

**Invoices and runs are counted separately.** An invoice that is processed three times is three runs, but one invoice. It counts by its *current* run: the one that approved it, otherwise its latest completed run, otherwise its latest incomplete run. So a rejected duplicate does not turn an approved invoice into a rejected one. Filters are applied afterwards, and never change an invoice's decision.

| Figure | Counts |
| --- | --- |
| Total, approved, rejected, manual review | Invoices |
| Approval rate | Approved invoices ÷ invoices whose current run was completed |
| Invoice value | Invoices, per currency. Unknown amounts are listed separately, not counted as zero |
| Trend, discrepancies, processing status | Runs |

A run without a readable invoice number or vendor counts as a separate invoice, because it cannot be recognised.

**CSV reports** contain the runs that match the filters:

- *Invoice report*: one row per run. To add up amounts, use only rows with `Yes` under Current Result, one currency at a time.
- *Line item report*: one row per invoice or PO line, with both values and the result.

PO Number is the number printed on the invoice. An empty cell means that the value is not known. Text that a spreadsheet could run as a formula starts with an apostrophe. Excel may shorten very long numbers when it opens a CSV file; the file itself is exact.

## Technology

| Area | Technology |
| --- | --- |
| User interface | Streamlit |
| AI extraction | Google Gemini (`google-genai`) |
| PDF and Excel reading | PyMuPDF, pandas, openpyxl, python-calamine |
| Data structures and checks | Pydantic, with `Decimal` for all amounts |
| Charts | Plotly |
| Database | SQLite, or PostgreSQL with psycopg |
| Tests | pytest |

## Run it on your computer

You need Python 3.12 or later. The tests were run with 3.12 on Linux and 3.14 on Windows. These commands are for Windows PowerShell, in the project folder.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

If PowerShell blocks the activation script, first run `Set-ExecutionPolicy -Scope Process -ExecutionPolicy RemoteSigned`. Skip the last command if you already have a `.env` file, because it would be replaced.

Open `.env` and set `GEMINI_API_KEY` to your key from [Google AI Studio](https://aistudio.google.com/apikey). Then:

```powershell
streamlit run app.py --server.address localhost
```

The app opens at <http://localhost:8501>. `--server.address localhost` keeps it on your computer. Without it, others on the same network can open it.

To try it, upload `sample_invoice.pdf` and `sample_po.xlsx` from `sample_data`. All sample documents are fictional.

### Settings

Each setting is read from environment variables, then Streamlit secrets, then `.env`.

| Name | Meaning |
| --- | --- |
| `GEMINI_API_KEY` | Needed for extraction |
| `GEMINI_MODEL` | Another Gemini model (optional) |
| `FINFLOW_DB_PATH` | Where to keep the SQLite file. Choose a folder that is not synced, such as by OneDrive: syncing can damage a database that is in use |
| `DATABASE_URL` | Use PostgreSQL instead of SQLite (optional) |
| `FINFLOW_TIMEZONE` | Time zone for dates on a Linux server, such as `Asia/Kolkata` (optional) |

Tolerances are set in `modules/validator.py`, and the decision policy in `modules/business_rules.py`.

### Saved data

Runs are saved in `database/finflow.db`. Uploaded files are not stored, only the extracted data and the file names. The app never changes or deletes an earlier run. To make a backup, close the app and copy the file.

## Tests

```powershell
python -m pip install -r requirements-dev.txt
python -m pytest
```

The tests use a stand-in for Gemini and temporary databases, so they need no key or internet, and never touch your data. The database tests also run on PostgreSQL if `TEST_DATABASE_URL` is set; otherwise that part is skipped. Use a separate database with "test" in its name, because its FinFlow AI data is deleted.

## Deployment

The app is prepared for Streamlit Community Cloud with a PostgreSQL database. Follow [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md). On that platform, a SQLite file is not lasting storage.

## Project structure

```text
app.py                      Pages of the Streamlit interface
modules/
  settings.py               Settings from the environment, Streamlit secrets or .env
  file_validation.py        Checks on uploaded files
  document_reader.py        Reads files in a separate process with a time limit
  pdf_parser.py             Text from PDFs
  po_parser.py              Purchase orders in PDF or Excel
  ai_extractor.py           Gemini, and the checks on its answers
  schemas.py                Data structures
  validator.py              Normalising, sums and tolerances
  matching.py               Pairs invoice lines with PO lines
  reconciliation.py         Compares the two documents
  business_rules.py         The decision policy
  duplicate_detector.py     Looks for the invoice among earlier ones
  decision_engine.py        Applies the rules and explains the decision
  processing_service.py     Decides with the history, and saves the run
  analytics.py, charts.py   Dashboard
  report_generator.py       CSV reports
database/
  db_manager.py             All reading and writing of the database
  postgres.py               PostgreSQL tables and connection
  migrate_to_postgres.py    Copies local runs to PostgreSQL
tests/                      Automated tests
sample_data/                Fictional sample documents
docs/DEPLOYMENT.md          Deployment guide
```

## Security and privacy

- Document text is sent to Google's Gemini API. On its free tier, Google may use it to improve its products, so use only fictional or non-confidential documents there.
- Files are checked for type, content and size (10 MB) and are read in a separate process that is stopped after 30 seconds. They are never written to disk.
- PDFs may have up to 30 pages. Workbooks may have up to 20 sheets, 2,000 rows and 200 columns.
- Instructions hidden in a document cannot change the rules, and the values Gemini returns must be printed in it.
- Keys and passwords come from the environment, Streamlit secrets or `.env`, and are never shown or logged. Connections to PostgreSQL are encrypted.
- All database queries use parameters. CSV files are protected against spreadsheet formulas.

## Known limitations

- **No login.** Everyone who can open the app sees all saved invoices and can use up the Gemini quota.
- **One invoice at a time per PO.** Several different invoices for the same PO are not added up, so billing an order twice under two invoice numbers is not detected.
- **No scanned documents.** OCR is not included.
- **No recorded outcome for manual reviews.** A reviewer cannot yet approve or reject an invoice in the app.
- **Extraction depends on the document.** Unusual layouts can lead to missing values, and then to a manual review. Extraction accuracy has not been measured. Text that is hidden in a PDF is read like any other text.
- **`$` alone is not taken as USD**, because many currencies use it. Such invoices go to manual review.
- **Leaving the page during processing** stops the run without a record.
