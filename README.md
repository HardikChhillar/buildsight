# BuildSight

Construction takeoff from drawings: upload a PDF, calibrate the scale, measure, and build a draft BOQ and bill of materials.

## What it does
- Projects and document uploads saved in SQLite
- PDF page rendering, scale calibration and saved manual measurements
- Editable construction catalog, BOQ drafts and BOM calculation
- Two earlier prototypes are kept: rate matching (`backup_main.py`) and PDF measuring (`main.py`)

## Run
    python3.11 -m venv .venv && source .venv/bin/activate
    pip install -r requirements.txt
    cp .env.example .env
    uvicorn buildsight_main:app --port 8000      # then open http://127.0.0.1:8000/docs

## Use it
There is no web page yet; use `/docs`: create a project, upload a PDF, set the calibration from two points and a known length, add `line` or `rectangle` measurements, then create a BOQ draft.

## Why this stack
| Choice | Reason |
|---|---|
| FastAPI + SQLite | One small service, no database server |
| PyMuPDF | Renders drawing pages |
| Sentence Transformers + FAISS | Matches item descriptions by meaning |

## Status
`pytest tests` checks the main flow and error cases.

## Limitations
- No web interface for `buildsight_main.py`, so there are no screenshots.
- Suggestions come from matching text in the PDF. Nothing is recognised from the drawn lines.
- Any file can be stored as a document; only PDFs can be viewed and measured.
- No sign-in. Run it on your own computer only.

Details: [docs/DETAILS.md](docs/DETAILS.md) and [ARCHITECTURE.md](ARCHITECTURE.md)
