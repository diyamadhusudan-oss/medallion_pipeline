"""
main.py - the FastAPI app. Its only job: receive a CSV and store it in Blob Storage.

Run it with:   uvicorn main:app --reload
Then open:     http://127.0.0.1:8000/docs   (interactive page to upload a file)

The data processing is NOT done here - that is ingestion.py's job.
"""
import logging
import os
import re
import subprocess
import sys

from azure.core.exceptions import AzureError
from fastapi import Depends, FastAPI, File, HTTPException, UploadFile

import config
from auth import (LoginRequest, TokenData, TokenResponse, authenticate_user,
                  create_token, require_role)
from azure_services import blob_crud
from layers.common import read_csv_bytes

config.setup_logging()
logger = logging.getLogger("api")

app = FastAPI(title="CSV Ingestion API", version="1.0")

ALLOWED_CONTENT_TYPES = {
    "text/csv", "application/csv", "application/vnd.ms-excel",
    "text/plain", "application/octet-stream",   # some browsers/tools send these for .csv
}


def _safe_blob_name(filename: str) -> str:
    """Keep only the file name (no folders) and replace odd characters."""
    name = os.path.basename(filename.replace("\\", "/"))
    return re.sub(r"[^A-Za-z0-9._ -]+", "_", name)


@app.get("/")
def health():
    return {"status": "ok", "upload_endpoint": "/upload"}


@app.post("/token", response_model=TokenResponse)
def login(request: LoginRequest):
    """Log in with username + password and receive a JWT access token."""
    user = authenticate_user(request.username, request.password)
    if user is None:
        raise HTTPException(status_code=401, detail="Incorrect username or password")
    token = create_token(user["username"], user["role"])
    return TokenResponse(access_token=token, token_type="bearer")


# The role is NOT written inside the endpoints: require_role() does the checking.
@app.get("/bronze")
def bronze_resource(user: TokenData = Depends(require_role("bronze"))):
    return {"layer": "bronze", "message": "Bronze resources: basic cleaned data.",
            "user": user.username, "role": user.role}


@app.get("/silver")
def silver_resource(user: TokenData = Depends(require_role("silver"))):
    return {"layer": "silver", "message": "Silver resources: transformed data and intermediate analytics.",
            "user": user.username, "role": user.role}


@app.get("/gold")
def gold_resource(user: TokenData = Depends(require_role("gold"))):
    return {"layer": "gold", "message": "Gold resources: advanced analytics and KPIs.",
            "user": user.username, "role": user.role}


@app.post("/upload")
def upload_csv(file: UploadFile = File(...), run_ingestion: bool = False):
    """
    Upload a CSV file to Azure Blob Storage.

    - Validates the file (must be a non-empty, readable .csv)
    - Creates the Blob container if needed and stores the file
    - Optional: ?run_ingestion=true also starts ingestion.py in the background
    """
    # 1. validate name and type
    if not file.filename or not file.filename.lower().endswith(".csv"):
        raise HTTPException(status_code=400, detail="Only .csv files are accepted.")
    if file.content_type and file.content_type.lower() not in ALLOWED_CONTENT_TYPES:
        raise HTTPException(status_code=400, detail=f"Unsupported content type '{file.content_type}'.")

    # 2. read and validate the content (size, not empty, really parses as CSV)
    data = file.file.read()
    if len(data) > config.MAX_UPLOAD_MB * 1024 * 1024:
        raise HTTPException(status_code=413, detail=f"File is larger than {config.MAX_UPLOAD_MB} MB.")
    try:
        preview = read_csv_bytes(data, nrows=5)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    # 3. store in Blob Storage
    blob_name = _safe_blob_name(file.filename)
    try:
        result = blob_crud.upload_blob(blob_name, data)
    except config.ConfigError as exc:
        logger.error("Configuration problem: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))
    except (AzureError, IOError) as exc:
        logger.exception("Blob upload failed")
        raise HTTPException(status_code=502, detail=f"Azure Blob Storage error: {exc}")

    response = {
        "message": "CSV uploaded to Azure Blob Storage.",
        **result,
        "columns_detected": list(preview.columns),
        "next_step": f'python ingestion.py --blob "{blob_name}"',
    }

    # 4. optional: start the separate ingestion script (fire-and-forget)
    if run_ingestion:
        subprocess.Popen(
            [sys.executable, str(config.BASE_DIR / "ingestion.py"), "--blob", blob_name],
            cwd=str(config.BASE_DIR),
        )
        response["ingestion_started"] = True
        logger.info("Started ingestion.py for '%s'", blob_name)
    return response
