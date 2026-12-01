# CSV -> Blob Storage -> Cosmos DB (Medallion pipeline)

Upload any CSV with FastAPI, store it in Azure Blob Storage, then run one script
that cleans and analyses it in three steps (Bronze, Silver, Gold) and saves each
step in its own Cosmos DB container.

```
 you ──> POST /upload ──> Blob Storage (raw CSV)
                              │
                     python ingestion.py
                              │
        Bronze ──> Silver ──> Gold   (each saved to its own Cosmos DB container)
```

## Project layout

```
project/
├── main.py                  FastAPI app: the /upload endpoint
├── ingestion.py             Standalone script: Blob -> Bronze -> Silver -> Gold -> Cosmos DB
├── auth.py                  Login, JWT tokens and role checking (RBAC)
├── config.py                All settings, read from environment variables / .env
├── azure_services/
│   ├── blob_crud.py         Blob Storage helpers (upload, download, list, delete)
│   └── cosmos_crud.py       Cosmos DB helpers (create db/containers, upsert, query, delete)
├── layers/
│   ├── common.py            Shared helpers (CSV reading, column detection, JSON documents)
│   ├── bronze.py            Basic cleaning
│   ├── silver.py            Deeper cleaning + intermediate analytics
│   └── gold.py              Advanced analytics
├── requirements.txt
└── .env.example
```

The folder is called `azure_services` (not `azure`) on purpose: a local folder named
`azure` would hide the real `azure` Python packages and break the imports.

## Setup (local: Docker, Azurite, Cosmos DB emulator - no Azure account needed)

1. Start your local services first:
   - Azurite (Blob) on `127.0.0.1:10000`
   - the Cosmos DB emulator on `http://localhost:8081`
   (If Azurite complains about an unsupported API version, start it with `--skipApiVersionCheck`.)
2. Python 3.10 or newer. Create a virtual environment and install the packages:
   ```
   python -m venv .venv
   source .venv/bin/activate        # Windows: .venv\Scripts\activate
   pip install -r requirements.txt
   ```
3. Nothing else is required. `config.py` already defaults to the same emulator endpoint, key and
   Azurite connection string used in the training scripts. A `.env` file (see `.env.example`) is
   only for overriding them.

## Run it

```
uvicorn main:app --reload          # start the API
```
Open http://127.0.0.1:8000/docs, expand `POST /upload`, choose a CSV and press Execute.
The response shows the blob name and the exact command for the next step. Then:

```
python ingestion.py                      # newest CSV in the container
python ingestion.py --blob my_file.csv   # a specific CSV
python ingestion.py --all                # every CSV in the container
python ingestion.py --list               # just list the CSVs
python ingestion.py --target demand      # choose the main metric for Gold yourself
python ingestion.py --clean              # delete this dataset's old documents first
```
(`/upload?run_ingestion=true` can also start the script for you in the background.)

Then open the Cosmos DB VS Code extension (or the emulator's Data Explorer) -> `medallion_db` and look inside `bronze`, `silver`, `gold`.

## What each layer does

**Bronze** (minimal cleaning, keeps the original information)
- column names become `lower_snake_case`, duplicates get `_2`, `_3`
- spaces trimmed; blank / `N/A` / `null` / `nan` / `-` / `?` become real missing values
- completely empty rows and columns are dropped
- types are detected from the data: numbers, true/false, dates (IDs like `007` stay text)
- the word `None` is kept as a real value (it is often a genuine category)

**Silver** (cleaned and validated + intermediate analytics)
- exact duplicate rows removed
- text tidied (`radio` / `Radio` become one spelling)
- missing values filled: numbers -> median, true/false -> most common, text -> `Unknown`
- outliers are flagged in a `has_outlier` column (rows are kept)
- if there is a date column: year, month, quarter, day-of-week and weekend columns are added
- extra documents: a `profile` (statistics, top correlations, value counts) and a `quality_report`
  (what was removed / filled / flagged, plus warnings)

**Gold** (reporting-ready analytics, all as documents)
- `kpi_summary`: totals, mean, median, spread, p90 for every numeric column
- `group_breakdown`: one document per category (rank, totals, averages, lift vs overall)
- `trend_point` / `trend_summary`: monthly (or weekly/daily for short data) averages, growth,
  rolling average, anomaly flags, and whether the trend is up, down or flat
- `seasonality`: average by month of year and by weekday
- `drivers`: what relates most to the main metric (correlations, a simple regression, category effects)

The main metric is picked automatically (a numeric column whose name looks like
demand / sales / revenue / ..., otherwise the last numeric column). Use `--target` to override.

## Cosmos DB documents

- Database `medallion_db` and containers `bronze`, `silver`, `gold` are created automatically.
- Partition key: `/dataset_id` (the CSV file name without `.csv`).
- Ids are predictable, e.g. `sales__bronze__00000001` or `sales__gold__kpi_summary__kpi_summary`.
  Because writes are *upserts*, running the script again on the same file replaces the documents
  instead of duplicating them. If the new file has fewer rows than before, use `--clean`.
- Every document has `layer`, `doc_type` (`record`, `profile`, `kpi_summary`, ...), `source_blob`
  and `ingested_at`. Example query: `SELECT * FROM c WHERE c.doc_type = "group_breakdown"`.
- If a CSV has a column called `id`, `layer`, etc., it is stored as `data_id`, `data_layer`, ...

## Login and roles (RBAC)

Log in at `POST /token` with a username and password to get a JWT. Send it as a Bearer token.
Roles go bronze < silver < gold: a higher role can open everything the lower roles can.

| Username | Password | Role | Can open |
|---|---|---|---|
| bronze_user | bronze123 | bronze | /bronze |
| silver_user | silver123 | silver | /bronze, /silver |
| gold_user | gold123 | gold | /bronze, /silver, /gold |

Wrong, expired or tampered token -> 401. Valid token but not enough role -> 403.
These users are dummy data for practice. `/upload` is unchanged and needs no login.
Set `JWT_SECRET_KEY` (and optionally `JWT_EXPIRE_MINUTES`, default 30) in `.env` to change the signing key.

## Notes

- Saving ~35,000 documents to the emulator can take a few minutes. If it feels slow or you see
  errors, lower `COSMOS_WORKERS` (for example to 4) in `.env`.
- A new upload with the same file name replaces the old blob.
- Keep `.env` out of git (it is in `.gitignore`).
