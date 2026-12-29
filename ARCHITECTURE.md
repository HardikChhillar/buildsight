# Phase 0 audit and architecture

## Audit findings

The codebase is a collection of three files rather than a unified application:

| File | Runtime | Preserved capability | Current limitation |
| --- | --- | --- | --- |
| `backup_main.py` | FastAPI | Excel dataset updates, description matching, unit conversion, caching, match logs, exports | Large monolith, import-time ML/NLTK setup, relative data paths, permissive CORS, no persistence model |
| `main.py` | Flask | PDF upload/rendering, page navigation, scale calibration, annotations, undo, PDF/Excel export | Session-backed state, hard-coded development secret, no durable project/document model |
| `buildsight_main.py` | FastAPI | Primary projects, documents, takeoff, catalog, BOQ/BOM, rates, assistant, planning, execution, and hardening API | No full UI, authentication, migrations, or production deployment automation |

The useful logic is the deterministic unit normalization/conversion and rate
matching in `backup_main.py`, plus the measurement and export workflow in
`main.py`. Neither file should be treated as the long-term module boundary.

## Existing endpoints

### FastAPI rate matching (`backup_main.py`, port 8000)

`GET /health`, `GET /`, `POST /update-dataset/`, `POST /query-rate/`,
`GET /dataset-info/`, `GET /dataset-entries/`, `GET /match-logs/`,
`GET /token-usage/`, `POST /clear-cache/`, `POST /refresh-descriptions/`,
`POST /select-unit/`.

### Flask measurement (`main.py`, port 5000)

`GET|POST /`, `GET /page/<page_num>`, `GET /get_page_image/<page_num>`,
`POST /api/adjust_zoom`, `POST /api/set_scale`, `POST /api/reset_scale`,
`POST /api/create_annotation`, `POST /api/undo_annotation`,
`POST /api/clear_annotations`, `POST /api/save_pdf`, `GET /download/pdf/<filename>`,
`POST /api/save_excel`, `GET /api/get_data_preview`, and
`GET /download/excel/<filename>`. Phase 0 adds `GET /health`.

## Target architecture

FastAPI should become the primary API in Phase 1. The intended boundaries are:

1. API/application layer for projects, documents, measurements, BOQ/BOM, and
   workflow approvals.
2. Document storage and extraction layer with immutable document revisions.
3. Deterministic construction calculation layer for units, geometry, and
   quantities.
4. Construction intelligence layer for retrieval, matching, and explanations.
5. Persistent relational data layer with audit/revision records.
6. Web UI that consumes the API rather than duplicating calculations.

The Flask viewer should first be treated as a source of measurement behavior,
then its calculations should move behind FastAPI endpoints in Phase 2.

## Proposed initial entities

`Project`, `ProjectRevision`, `Document`, `DocumentRevision`, `DrawingSheet`,
`Measurement`, `MeasurementEvidence`, `Activity`, `BoqItem`, `BomItem`,
`Material`, `RateSource`, `EstimateRevision`, `Approval`, and `AuditEvent`.

All extracted values and calculated quantities should retain source/revision,
unit, calculation inputs, confidence, and approval state.

## Phase 0 review

Phase 0 deliverables remain appropriately scoped: the audit, architecture
document, dependency manifest, environment template, startup instructions,
health checks, and baseline tests are all present. No Phase 0 deliverable was
duplicated into a second application or expanded into a premature full rebuild.

- Both prototypes remain runnable and are not silently merged.
- Health endpoints are liveness checks only; they do not initialize ML models.
- The FastAPI cache path is configurable and its parent directory is created on
  save.
- Secrets and upload paths are configurable through environment variables.
- No database, authentication, document persistence, or AI model redesign is
  claimed in Phase 0. Database and document persistence are Phase 1 additions
  in `buildsight_main.py`.

## Phase 1 implementation

`buildsight_main.py` is now the primary FastAPI entrypoint. It provides:

- SQLite-backed project creation, listing, and retrieval.
- Filesystem-backed document uploads linked to projects.
- Document metadata listing and download.
- UUID-based storage names that prevent filename collisions and path traversal.
- A 50 MiB upload limit and explicit missing-resource errors.
- Automatic initial schema creation for the Phase 1 SQLite database.

This is intentionally a foundation rather than a full construction domain
model. Authentication, versioned migrations, revision approval, document extraction,
drawing sheets, and the measurement UI remain later work.

## Phase 2 implementation

The primary API now provides a first manual-takeoff vertical slice:

- PDF page metadata and PNG rendering through PyMuPDF.
- Per-document, per-page scale calibration.
- Persisted line and rectangle measurements.
- Deterministic length and area quantities derived from calibration.
- Retrieval of saved measurements after application recreation.

The Phase 2 slice intentionally does not claim a browser UI, arbitrary geometry,
undo/edit history, measurement exports, or drawing-AI extraction yet. Those
remain follow-up work within the drawing and takeoff phases.

## Phase 2 review

The implemented Phase 2 slice satisfies the core acceptance path: a PDF page
can be rendered, calibrated, measured for length or area, persisted, reopened,
and reproduced. It is intentionally narrower than the full objective list:
there is no browser viewer, arbitrary geometry, undo/edit history, or export
yet. No unrelated drawing-AI or BOQ behavior was added.

## Phase 3 implementation

The construction catalog is editable through the API and FastAPI's generated
documentation:

- Activities define a name, unit, and measurement rule.
- Activity variants define alternate construction forms and rules.
- Materials define a name and unit.
- Material recipes associate one material with an activity, including quantity
  per activity unit and a 0-100% wastage value.

Catalog records are persistent, updateable through the API, and have uniqueness
and foreign-key validation.
They are not yet linked to measurements or BOQ generation; that is Phase 4.

## Phase 3 review

Phase 3 meets its acceptance criterion: activities and material recipes can be
created and updated through the API without editing Python source. The catalog
does not include rates, suppliers, inventory, or BOQ behavior; adding those
would have exceeded the phase boundary.

## Phase 4 implementation

The first BOQ vertical slice now provides:

- Explicit measurement review status (`pending`, `reviewed`, `rejected`).
- Measurement-to-activity links supplied when creating a draft BOQ.
- Draft BOQ revisions per project.
- Deterministic quantity reuse from reviewed measurements.
- Canonical unit validation between measurements and activities.
- Source references containing document, page, and measurement IDs.
- Calculation references containing measurement geometry and calibration IDs.
- Draft item description editing and BOQ approval.

Phase 4 intentionally does not claim XLSX/PDF export, rate matching, cost
estimation, revision diffing, or automatic activity matching. Those remain
follow-up work.

## Phase 4 review

Phase 4 meets its acceptance path: a reviewed measurement can be linked to an
activity, appear in an approved BOQ, and retain source and calculation
references. BOQ export, rate matching, cost estimation, and revision comparison
remain intentionally unimplemented.

## Phase 5 implementation

The BOM vertical slice now provides:

- Recipe verification status before use.
- BOM generation from an approved BOQ only.
- Recipe factor multiplication against approved activity quantities.
- Explicit wastage calculation.
- Aggregation of repeated material requirements.
- Optional stock comparison and shortage quantity.
- Supported deterministic stock-unit conversions where compatible.
- Per-source calculation breakdown for reproducibility.

Phase 5 intentionally does not claim procurement orders, supplier selection,
inventory transactions, BOM export, or rate/cost integration. Unsupported unit
conversions are rejected instead of silently producing questionable quantities.

## Phase 5 review

Phase 5 meets its acceptance path: an approved BOQ and verified recipe produce
reproducible material quantities with explicit factor, wastage, aggregation,
stock-conversion, shortage, and per-source calculation references. It is not
overdone: procurement, inventory transactions, supplier management, costing,
and rate matching remain separate concerns. The remaining Phase 5 gaps are
intentional: there is no versioned migration framework, BOM export, or
transactional stock ledger yet.

## Phase 6 implementation

The primary application now has a bounded rate-matching workflow:

- Rate sources retain name, version, and provenance.
- Rate entries retain activity, description, unit, currency, and rate.
- BOQ items receive ranked compatible candidates using activity identity,
  description similarity, and canonical unit validation.
- Low-confidence automatic matches are marked for review rather than treated
  as confirmed.
- Users can manually correct a match while retaining an explicit manual status.
- Cost estimates include quantity, rate, amount, confidence, explanation, and
  source provenance.
- The existing `backup_main.py` matcher remains preserved and independently
  available; it is not imported into the primary application at startup.

Phase 6 review boundary: this implementation satisfies the supported-item
matching and transparent-estimate acceptance path without adding procurement,
supplier workflows, inventory transactions, or an AI matcher. The legacy
service's dataset and Excel endpoints remain available, while bulk Excel
import/export into the new catalog and PDF/Excel estimate export remain
follow-up work.

## Phase 6 review

Phase 6 meets its core acceptance path: supported BOQ items can be matched to
known rates, uncertain matches remain reviewable, manual corrections are
recorded, and estimates retain explanations and rate provenance. It was not
overdone: the legacy matcher was preserved rather than imported at startup,
and no procurement, supplier, inventory, or AI behavior was added. Bulk Excel
catalog import/export and estimate PDF/XLSX export remain intentionally
incomplete.

## Phase 7 implementation

The primary app now has a provider-independent construction assistant baseline:

- `ConstructionModelProvider` defines the provider boundary.
- `RuleBasedConstructionProvider` gives deterministic answers without an
  external API key or model dependency.
- PDF text retrieval ranks project pages by question-term evidence.
- Structured extraction returns page text, simple numeric dimensions, and
  document/page evidence.
- Activity normalization ranks existing catalog activities with confidence and
  explanations.
- BOQ suggestions are schema-valid and explicitly `draft_only`; BOM suggestions
  remain empty until verified BOQ/recipe context is supplied.
- Missing-information warnings identify absent source evidence, activities, or
  measurable quantities.
- A repeatable evaluation endpoint reports baseline case accuracy.

Phase 7 satisfies the defined assistant acceptance path without mutating
project data. It intentionally does not claim OCR, general document
understanding, automatic BOQ/BOM approval, model training, or production
quality from the deterministic baseline. Those require later evaluation and
provider-specific work.

## Phase 7 review

Phase 7 meets its defined acceptance boundary: the assistant answers a
limited class of questions from project PDF evidence, returns schema-valid
draft suggestions, identifies missing information, and exposes a repeatable
baseline evaluation. It is not overdone: no external provider, model training,
automatic approval, or mutation of BOQ/BOM data was introduced. Retrieval is
currently PDF-text based, so OCR and raster drawing understanding remain
intentionally unimplemented.

## Phase 8 implementation

The primary app now provides a reviewed drawing-intelligence baseline:

- Candidate dimensions are extracted from supported numeric unit expressions.
- A deliberately small supported symbol vocabulary is identified from text:
  wall, door, window, column, beam, and stair.
- Candidates retain document/page evidence, raw text, confidence, and review
  status.
- Candidates can be accepted or rejected by a human before downstream use.
- A project-level evaluation endpoint reports accepted-label recall against a
  supplied test case.

Phase 8 is intentionally conservative. Candidate geometry is stored as an
explicit empty object because the current baseline has no reliable raster
vision detector. It does not claim OCR, general symbol detection, automatic
measurements, annotation approval, or model accuracy beyond the supplied
evaluation cases. A later vision backend can populate the same candidate
contract with coordinates and confidence.

## Phase 8 review

Phase 8 provides the requested reviewable candidate and evaluation path for
the supported baseline targets. It is not overdone: text-derived dimensions
and symbols are clearly marked as candidates, geometry is not fabricated, and
human review remains required. The missing real OCR/vision detector,
coordinate-bearing geometry, annotation export, and labeled-dataset
evaluation are intentional follow-up work.

## Phase 9 implementation

Phase 9 now starts with model-quality infrastructure rather than an unsupported
claim of specialization:

- Versioned construction task datasets can be created.
- Cases retain questions, optional evidence context, and expected terms.
- Provider/model metadata records name, version, provider, artifact URI, and
  notes.
- Evaluations persist case-level results and aggregate accuracy.
- Evaluation responses identify the dataset and model versions.
- The built-in provider is explicitly labeled as a deterministic baseline and
  reports `improvement_claimed: false`.

This establishes a regression contract for later retrieval, prompting,
pretrained-model, or fine-tuning experiments. Phase 9 does not yet claim a
construction SLM, fine-tuned weights, retrieval improvement, or acceptable
latency/cost tradeoffs because no external model artifact or labeled benchmark
has been introduced.

## Phase 9 review

Phase 9 meets its intentionally limited acceptance boundary: construction
tasks can be versioned, model/provider metadata can be registered, and
repeatable case-level evaluation results are persisted. It is not overdone:
the built-in provider remains a baseline and explicitly makes no improvement
claim. Fine-tuning, model serving, retrieval benchmarking, and cost/latency
comparisons remain future work requiring real artifacts and labeled data.

## Phase 10 implementation

The primary app now provides a controlled planning and procurement slice:

- An approved BOQ can create auditable planned schedule activities.
- Explicit schedule dependencies can be recorded.
- A BOM can create material-specific procurement requests.
- Supplier quotations retain supplier, rate, currency, and validity notes.
- Purchase orders are linked to requests and quotations and cannot exceed the
  requested quantity.
- Inventory receipt, issue, and adjustment transactions are persisted.
- Inventory transactions update the material stock snapshot only after unit
  compatibility validation.
- All workflow records preserve the relevant project, BOQ/BOM, material, and
  procurement references.

Phase 10 satisfies the controlled planning/procurement acceptance path without
claiming a full ERP. Supplier master data, scheduling dates and calendars,
payments, authorization, partial-receipt reconciliation, and advanced cost
scenarios remain intentionally out of scope.

## Phase 10 review

Phase 10 meets its acceptance path: approved BOQ/BOM data can drive planned
activities, procurement requests, quotations, purchase orders, and auditable
inventory transactions. A unit-conversion issue found by regression testing was
fixed so compatible receipt units update the configured stock unit correctly.
It is not overdone: supplier master data, payments, authorization, calendars,
and full ERP reconciliation remain outside the phase.

## Phase 11 implementation

The primary app now provides an execution, quality, and progress slice:

- Daily site reports are persisted per project and date.
- Actual quantities are recorded against planned schedule activities with unit
  validation.
- Project progress reports planned quantity, actual quantity, and capped
  completion ratio.
- Quality inspections support pending, passed, and failed outcomes.
- Defects can be linked to inspections and retain open-state tracking.
- Change records can reference a BOQ and retain structured impact data.

Phase 11 satisfies the traceability acceptance path for planned work, approved
quantities, actual quantities, material/procurement history, and outstanding
quality/change records. It intentionally does not auto-revise approved BOQs,
recalculate schedules, or alter purchase orders when actuals or changes are
recorded. Dashboards, workflow state transitions, and revision-impact
calculation remain follow-up hardening.

## Phase 11 review

Phase 11 meets its traceability acceptance path: planned activities, approved
quantities, actual quantities, material transactions, quality inspections,
defects, and change records can be related through project and source IDs. It
is not overdone: actuals and changes do not silently mutate approved BOQs,
schedules, or purchase orders. Dashboard presentation, explicit defect/change
state-transition APIs, and computed revision-impact reports remain incomplete.

## Phase 12 implementation

The primary service now includes a small production-hardening foundation:

- `/health` provides liveness without requiring application data.
- `/ready` verifies SQLite connectivity.
- HTTP requests receive correlation IDs and structured completion logs with
  method, path, status, and duration.
- `/maintenance/backup` creates a SQLite backup using the database backup API.
- Backup access requires the configured `BUILDSIGHT_ADMIN_TOKEN`.
- Deployment configuration and limitations are documented.

Phase 12 is intentionally incomplete rather than overstated. It does not yet
provide full user authentication, authorization, organization tenancy,
scheduled/offsite backups, background job orchestration, performance
benchmarks, encryption policy, or a formal security certification. Those
remain required before public production exposure.

## Final cross-phase audit

The implementation is coherent as an incremental foundation:

- Phases 0-1 preserve the two legacy prototypes while establishing the
  primary FastAPI application, SQLite persistence, and document storage.
- Phases 2-5 provide deterministic PDF takeoff, catalog, BOQ, and BOM
  calculations with review/approval gates and calculation references.
- Phase 6 adds rate candidates, manual correction, cost estimates, and
  provenance without importing the legacy matcher at startup.
- Phases 7-9 add a provider boundary, evidence-based draft suggestions,
  drawing candidates, versioned datasets, model metadata, and evaluation
  without claiming production AI quality.
- Phases 10-11 connect approved planning/procurement data to execution,
  actuals, quality, defects, and changes without silently rewriting approved
  records.
- Phase 12 adds liveness/readiness, request correlation, protected SQLite
  backups, deployment documentation, and explicit limitations.

The regression suite covers the implemented contracts across all phases.
Remaining product-level gaps are intentional and concentrated in UI/export,
versioned migrations, full authentication/authorization, organization
isolation, real OCR/vision, external model serving, advanced scheduling,
procurement reconciliation, dashboards, and production operations.
