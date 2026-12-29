# BuildSight Phase 12

## Current implementation

The primary application is [buildsight_main.py](./buildsight_main.py).
It provides durable projects, document uploads, PDF page rendering, scale
calibration, persisted manual takeoff measurements, and an editable construction
catalog, BOQ draft workflow, and BOM calculation workflow using SQLite and
filesystem storage. The original prototypes remain available:

- `buildsight_main.py`: primary FastAPI application. Run it with
  `uvicorn buildsight_main:app --reload --port 8000`.
- `backup_main.py`: FastAPI rate-matching API. Run it with
  `uvicorn backup_main:app --reload --port 8001`.
- `main.py`: Flask PDF measurement tool. Run it with
  `flask --app main:app run --port 5000`.

The rate-matching and measurement prototypes are intentionally not rewritten.
Their useful calculation and viewer behavior will be integrated incrementally
in later phases.

## Local setup

1. Use Python 3.11 or newer.
2. Create and activate a virtual environment.
3. Install dependencies:

   ```bash
   python -m pip install -r requirements.txt
   ```

4. Copy `.env.example` to `.env` and set local secrets. An OpenAI key is
   optional because the current assistant baseline is deterministic.
5. Start the primary service or either preserved prototype using the commands
   above.
6. Check `GET /health` and `GET /ready` on the primary service. The preserved
   prototypes expose their own `GET /health` endpoints.

## Phase 1 workflow

Create a project:

```bash
curl -X POST http://localhost:8000/projects \
  -H 'Content-Type: application/json' \
  -d '{"name":"Example project","description":"Phase 1 test"}'
```

Upload a document using the returned project ID:

```bash
curl -X POST http://localhost:8000/projects/<project-id>/documents \
  -F 'file=@/path/to/drawing.pdf'
```

Projects and document metadata are stored in `data/buildsight.db`; uploaded
files are stored in `data/documents`. Both locations can be overridden with
`BUILDSIGHT_DATABASE` and `BUILDSIGHT_DOCUMENT_STORAGE`. Restarting the service
does not lose these records.

## Phase 2 manual takeoff workflow

Only PDF documents can be rendered or measured. After uploading a PDF:

1. `GET /documents/<document-id>/pages` lists page dimensions and rotations.
2. `GET /documents/<document-id>/pages/<page-number>/image` returns a PNG page
   rendering.
3. `PUT /documents/<document-id>/calibration` stores a known pixel distance,
   real-world distance, and unit for a page.
4. `POST /documents/<document-id>/measurements` stores a line or rectangle
   measurement and calculates its quantity deterministically.
5. `GET /documents/<document-id>/measurements` reopens saved measurements.

Coordinates are currently pixel coordinates in the rendered page image. A
rectangle quantity uses the calibrated unit squared (for example `m2`), while
a line quantity uses the calibrated unit (for example `m`).

## Phase 3 construction catalog

Catalog records can be created and edited through the documented FastAPI
interface without changing Python source:

- `POST|GET|PUT /activities` and `/activities/<activity-id>` for activities
  with units and measurement rules.
- `POST|GET|PUT /activities/<activity-id>/variants` for activity variants.
- `POST|GET|PUT /materials` and `/materials/<material-id>` for material
  definitions and units.
- `POST|GET|PUT /material-recipes` and `/material-recipes/<recipe-id>` for
  activity-to-material recipes with quantities
  per activity unit and bounded wastage percentages.

Recipe responses include the related activity and material names and units.
The catalog is used as the activity definition layer for the Phase 4 BOQ and
Phase 5 BOM workflows below. Verified recipes are required for BOM generation.

## Phase 4 BOQ workflow

1. Review a measurement with
   `POST /measurements/<measurement-id>/review` and
   `{"status":"reviewed"}`.
2. Create a draft with
   `POST /projects/<project-id>/boq/drafts` using:

   ```json
   {
     "links": [
       {"measurement_id": "...", "activity_id": "..."}
     ]
   }
   ```

3. Retrieve drafts with `GET /projects/<project-id>/boq` or
   `GET /boq/<boq-id>`.
4. Edit a draft item with `PATCH /boq-items/<item-id>`.
5. Approve it with `POST /boq/<boq-id>/approve`.

Draft creation requires reviewed measurements and compatible units. Each BOQ
item retains document/page/measurement source references and the
calibration/geometry calculation reference. Approved BOQs cannot be edited.
BOQ export and revision comparison remain later work.

## Phase 5 BOM workflow

1. Mark each recipe as verified with
   `POST /material-recipes/<recipe-id>/verify` and
   `{"status":"verified"}`.
2. Approve the source BOQ.
3. Generate a BOM with
   `POST /projects/<project-id>/bom/drafts` and
   `{"boq_id":"..."}`.
4. Retrieve BOMs with `GET /projects/<project-id>/bom` or
   `GET /bom/<bom-id>`.

The BOM calculation multiplies each approved BOQ quantity by the verified
recipe factor, applies the recipe wastage percentage, aggregates repeated
materials, and compares the result with the material's optional stock quantity,
converting supported compatible stock units such as grams to kilograms. Each
BOM item retains the per-BOQ-item calculation breakdown. Unsupported unit
conversions are rejected rather than silently approximated. BOM export and
procurement integration remain later work.

The PDF measurement tool also requires the Poppler system executable used by
`pdf2image`. Install Poppler using the package manager for the host OS if PDF
page rendering fails.

## Phase 6 rate workflow

1. Create a rate source with `POST /rate-sources`, including its name, version,
   and publication/provenance note.
2. Add supported rate entries with `POST /rate-entries`. Entries may be linked
   to a catalog activity and must declare a unit and currency.
3. Match a BOQ with `POST /boq/<boq-id>/rate-matches`. Candidates are ranked
   using activity identity, description similarity, and compatible units.
4. Review the candidate explanation and source provenance. Correct a selection
   with `POST /boq-items/<item-id>/rate-match` when needed.
5. Retrieve the transparent estimate with `GET /boq/<boq-id>/estimate`.

The estimate preserves rate source name, version, provenance, confidence, and
matching explanation for each priced line. Incompatible units are excluded
from automatic candidates and rejected for manual correction. The preserved
`backup_main.py` service remains available for its existing dataset and Excel
rate-matching endpoints; the primary app's rate catalog is deliberately
separate so the legacy service is not imported as a side effect.

## Phase 7 construction assistant

The primary app includes a provider-independent, deterministic baseline
assistant. It retrieves text evidence from project PDFs, ranks catalog
activities, and returns schema-valid draft-only BOQ suggestions:

1. Ask a project question with
   `POST /projects/<project-id>/assistant/query`.
2. Extract structured text and dimensions from a document with
   `POST /projects/<project-id>/assistant/extract`.
3. Run a repeatable baseline evaluation with
   `POST /projects/<project-id>/assistant/evaluate`.

Assistant responses include source document/page evidence, match explanations,
missing-information warnings, and explicit `draft_only` statuses. They do not
write measurements, BOQs, or BOMs. The current provider is intentionally
deterministic and does not claim OCR, broad natural-language understanding,
external-model quality, or automatic approval. A future provider can implement
the `ConstructionModelProvider` interface without changing the API contract.

## Phase 8 drawing intelligence

The application now supports a conservative candidate-review workflow for
PDF drawings:

1. Generate candidate dimensions and supported text-symbol targets with
   `POST /documents/<document-id>/drawing-candidates`.
2. List candidates with
   `GET /documents/<document-id>/drawing-candidates`.
3. Accept or reject each candidate with
   `POST /drawing-candidates/<candidate-id>/review`.
4. Measure accepted-label recall on a test case with
   `POST /projects/<project-id>/drawing-candidates/evaluate`.

Candidates retain page evidence, raw text, confidence, and review state.
Supported baseline targets are numeric dimensions with common units and
textual mentions of wall, door, window, column, beam, or stair. Candidate
geometry is intentionally empty until a vision backend can provide reliable
coordinates. The baseline does not claim OCR, raster symbol detection,
general drawing understanding, automatic geometry creation, or production
accuracy.

## Phase 9 model evaluation

Phase 9 begins with reproducible evaluation infrastructure:

1. Create a versioned task dataset with `POST /assistant/datasets`.
2. Add curated cases, including optional evidence context, with
   `POST /assistant/datasets/<dataset-id>/cases`.
3. Register a provider/model artifact with `POST /assistant/models`.
4. Evaluate it with
   `POST /assistant/datasets/<dataset-id>/evaluate?model_id=<model-id>`.

Evaluation results persist the dataset version, model version, case-level
results, accuracy, and whether an improvement claim was made. The current
rule-based provider is a baseline only and explicitly makes no improvement
claim. Fine-tuning, external model loading, retrieval experiments, and
latency/cost benchmarking require real model artifacts and labeled datasets.

## Phase 10 planning and procurement

Approved BOQ and BOM data can drive controlled planning and procurement:

1. Create planned schedule activities from an approved BOQ with
   `POST /projects/<project-id>/planning`.
2. Add finish-to-start or other explicit dependencies with
   `POST /projects/<project-id>/planning/dependencies`.
3. Create procurement requests from a BOM with
   `POST /projects/<project-id>/procurement/from-bom`.
4. Add supplier quotations with
   `POST /procurement/<request-id>/quotations`.
5. Issue a purchase order with
   `POST /procurement/<request-id>/purchase-orders`.
6. Record receipts, issues, or adjustments with
   `POST /projects/<project-id>/inventory-transactions`.

Each record retains its BOQ/BOM, material, quotation, purchase-order, or
transaction reference. Inventory transactions convert supported compatible
units into the material stock unit before updating its stock snapshot;
unsupported conversions are rejected. This phase does not yet include
supplier master data, payment workflows, scheduling dates, or authorization.

## Phase 11 execution and quality

Execution tracking is linked to the Phase 10 plan:

1. Create a daily site report with
   `POST /projects/<project-id>/site-reports`.
2. Record actual work against a planned activity with
   `POST /site-reports/<report-id>/actual-quantities`.
3. Read planned-versus-actual progress with
   `GET /projects/<project-id>/progress`.
4. Record quality results with
   `POST /projects/<project-id>/quality-inspections`.
5. Track inspection findings with
   `POST /projects/<project-id>/defects`.
6. Record scope changes and their structured impact with
   `POST /projects/<project-id>/changes`.

Actual quantities must use the planned activity unit. Reports, inspections,
defects, and changes retain project and planning/BOQ references. These records
are auditable but do not automatically revise an approved BOQ, schedule, or
purchase order.

## Baseline tests

Run:

```bash
pytest -q
```

The tests cover Phase 0 contracts, the Phase 1 project/document workflow, the
Phase 2 PDF/takeoff workflow, the Phase 3 catalog workflow, the Phase 4 BOQ
workflow, the Phase 5 BOM workflow, and the Phase 6 rate/provenance workflow.
The suite also covers the Phase 7 assistant retrieval, extraction, draft
suggestion, missing-information, and evaluation contracts, plus the Phase 8
drawing-candidate review and evaluation contracts.
It also covers Phase 9 versioned dataset, model registration, and persisted
evaluation contracts.
The Phase 10 tests cover approval-gated planning, procurement requests,
quotations, purchase orders, and inventory receipts.
The Phase 11 tests cover daily reports, actual quantities, progress comparison,
quality inspections, defects, and change records.

## Phase 12 production hardening

The primary service exposes:

- `GET /health` for lightweight liveness.
- `GET /ready` for SQLite readiness.
- `X-Request-ID` response headers and correlated request-completion logs.
- `POST /maintenance/backup` for an authenticated SQLite backup.

Configure `BUILDSIGHT_ADMIN_TOKEN` before using the backup endpoint and send it
as the `X-Admin-Token` header. Store the token outside source control. The
backup destination must be different from the active database path.

For deployment, configure `BUILDSIGHT_DATABASE`,
`BUILDSIGHT_DOCUMENT_STORAGE`, `BUILDSIGHT_UPLOAD_FOLDER`, and
`BUILDSIGHT_CACHE_FILE` to durable, access-controlled locations. Start the
primary service with:

```bash
uvicorn buildsight_main:application --host 0.0.0.0 --port 8000
```

This phase does not claim complete authentication/authorization, organization
tenancy, encryption, scheduled backups, distributed job reliability, or
production security certification. Run behind a trusted reverse proxy and
complete an independent security review before exposing it publicly.
