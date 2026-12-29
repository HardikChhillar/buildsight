# BuildSight

Construction takeoff from drawings: upload a PDF, calibrate the scale, measure, and build a draft BOQ and bill of materials.

## What it does
- Projects and document uploads saved in SQLite
- PDF page rendering, scale calibration and saved manual measurements
- Editable construction catalog, BOQ drafts and BOM calculation
- Two earlier prototypes are kept: rate matching (`backup_main.py`) and PDF measuring (`main.py`)

## Run
    pip install -r requirements.txt
    cp .env.example .env
    uvicorn buildsight_main:app --reload --port 8000

## Why this stack
| Choice | Reason |
|---|---|
| FastAPI + SQLite | One small service, no database server |
| PyMuPDF | Renders drawing pages |
| Sentence Transformers + FAISS | Matches item descriptions by meaning |

## Status
An early version. Its tests were not run for this release.

Details: [docs/DETAILS.md](docs/DETAILS.md) and [ARCHITECTURE.md](ARCHITECTURE.md)
