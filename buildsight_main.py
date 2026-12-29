"""Primary BuildSight application foundation.

Phase 11 provides execution, quality, and progress tracking on top of
Phase 1's durable
project/document workflows and Phase 2's manual takeoff. The legacy rate
matching and measurement prototypes remain available in their original modules
until their behavior is integrated behind this API.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import sqlite3
import tempfile
import uuid
from contextlib import closing
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Protocol

import fitz
from fastapi import FastAPI, File, Header, HTTPException, Response, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field


ROOT = Path(__file__).resolve().parent
DATABASE_PATH = Path(
    os.getenv("BUILDSIGHT_DATABASE", str(ROOT / "data" / "buildsight.db"))
)
DOCUMENT_STORAGE_PATH = Path(
    os.getenv("BUILDSIGHT_DOCUMENT_STORAGE", str(ROOT / "data" / "documents"))
)
MAX_DOCUMENT_BYTES = 50 * 1024 * 1024
logger = logging.getLogger("buildsight")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def connect_database(database_path: Path = DATABASE_PATH) -> sqlite3.Connection:
    database_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def initialize_database(database_path: Path = DATABASE_PATH) -> None:
    with closing(connect_database(database_path)) as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS projects (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS documents (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                original_filename TEXT NOT NULL,
                stored_filename TEXT NOT NULL UNIQUE,
                content_type TEXT NOT NULL,
                size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_documents_project_id
                ON documents(project_id);

            CREATE TABLE IF NOT EXISTS calibrations (
                id TEXT PRIMARY KEY,
                document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
                page_number INTEGER NOT NULL CHECK (page_number >= 0),
                pixel_distance REAL NOT NULL CHECK (pixel_distance > 0),
                real_distance REAL NOT NULL CHECK (real_distance > 0),
                unit TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE (document_id, page_number)
            );

            CREATE TABLE IF NOT EXISTS measurements (
                id TEXT PRIMARY KEY,
                document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
                page_number INTEGER NOT NULL CHECK (page_number >= 0),
                measurement_type TEXT NOT NULL CHECK (measurement_type IN ('line', 'rectangle')),
                points_json TEXT NOT NULL,
                label TEXT NOT NULL DEFAULT '',
                quantity REAL NOT NULL CHECK (quantity >= 0),
                unit TEXT NOT NULL,
                calibration_id TEXT REFERENCES calibrations(id),
                review_status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (review_status IN ('pending', 'reviewed', 'rejected')),
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_measurements_document_page
                ON measurements(document_id, page_number);

            CREATE TABLE IF NOT EXISTS activities (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL UNIQUE,
                description TEXT NOT NULL DEFAULT '',
                unit TEXT NOT NULL,
                measurement_rule TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS activity_variants (
                id TEXT PRIMARY KEY,
                activity_id TEXT NOT NULL REFERENCES activities(id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                unit TEXT NOT NULL,
                measurement_rule TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE (activity_id, name)
            );

            CREATE TABLE IF NOT EXISTS materials (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL UNIQUE,
                description TEXT NOT NULL DEFAULT '',
                unit TEXT NOT NULL,
                stock_quantity REAL NOT NULL DEFAULT 0 CHECK (stock_quantity >= 0),
                stock_unit TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS material_recipes (
                id TEXT PRIMARY KEY,
                activity_id TEXT NOT NULL REFERENCES activities(id) ON DELETE CASCADE,
                material_id TEXT NOT NULL REFERENCES materials(id) ON DELETE CASCADE,
                quantity_per_activity_unit REAL NOT NULL CHECK (quantity_per_activity_unit >= 0),
                wastage_percent REAL NOT NULL DEFAULT 0
                    CHECK (wastage_percent >= 0 AND wastage_percent <= 100),
                verification_status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (verification_status IN ('pending', 'verified', 'rejected')),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE (activity_id, material_id)
            );

            CREATE INDEX IF NOT EXISTS idx_variants_activity_id
                ON activity_variants(activity_id);
            CREATE INDEX IF NOT EXISTS idx_recipes_activity_id
                ON material_recipes(activity_id);

            CREATE TABLE IF NOT EXISTS boqs (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                revision INTEGER NOT NULL CHECK (revision > 0),
                status TEXT NOT NULL DEFAULT 'draft'
                    CHECK (status IN ('draft', 'approved')),
                created_at TEXT NOT NULL,
                approved_at TEXT,
                UNIQUE (project_id, revision)
            );

            CREATE TABLE IF NOT EXISTS boq_items (
                id TEXT PRIMARY KEY,
                boq_id TEXT NOT NULL REFERENCES boqs(id) ON DELETE CASCADE,
                measurement_id TEXT NOT NULL REFERENCES measurements(id),
                activity_id TEXT NOT NULL REFERENCES activities(id),
                description TEXT NOT NULL,
                quantity REAL NOT NULL CHECK (quantity >= 0),
                unit TEXT NOT NULL,
                source_reference TEXT NOT NULL,
                calculation_reference TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE (boq_id, measurement_id)
            );

            CREATE INDEX IF NOT EXISTS idx_boqs_project_id ON boqs(project_id);
            CREATE INDEX IF NOT EXISTS idx_boq_items_boq_id ON boq_items(boq_id);

            CREATE TABLE IF NOT EXISTS boms (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                boq_id TEXT NOT NULL REFERENCES boqs(id),
                created_at TEXT NOT NULL,
                UNIQUE (project_id, boq_id)
            );

            CREATE TABLE IF NOT EXISTS bom_items (
                id TEXT PRIMARY KEY,
                bom_id TEXT NOT NULL REFERENCES boms(id) ON DELETE CASCADE,
                material_id TEXT NOT NULL REFERENCES materials(id),
                material_name TEXT NOT NULL,
                quantity REAL NOT NULL CHECK (quantity >= 0),
                unit TEXT NOT NULL,
                stock_quantity REAL,
                shortage_quantity REAL,
                calculation_reference TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE (bom_id, material_id)
            );

            CREATE INDEX IF NOT EXISTS idx_boms_project_id ON boms(project_id);
            CREATE INDEX IF NOT EXISTS idx_bom_items_bom_id ON bom_items(bom_id);

            CREATE TABLE IF NOT EXISTS rate_sources (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                version TEXT NOT NULL DEFAULT '',
                provenance TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS rate_entries (
                id TEXT PRIMARY KEY,
                source_id TEXT NOT NULL REFERENCES rate_sources(id) ON DELETE CASCADE,
                activity_id TEXT REFERENCES activities(id) ON DELETE SET NULL,
                description TEXT NOT NULL,
                unit TEXT NOT NULL,
                rate REAL NOT NULL CHECK (rate >= 0),
                currency TEXT NOT NULL DEFAULT 'INR',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS boq_item_rates (
                id TEXT PRIMARY KEY,
                boq_item_id TEXT NOT NULL REFERENCES boq_items(id) ON DELETE CASCADE,
                rate_entry_id TEXT NOT NULL REFERENCES rate_entries(id),
                match_status TEXT NOT NULL CHECK (match_status IN ('matched', 'manual', 'rejected')),
                confidence REAL NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
                explanation TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE (boq_item_id)
            );

            CREATE INDEX IF NOT EXISTS idx_rate_entries_activity_id
                ON rate_entries(activity_id);
            CREATE INDEX IF NOT EXISTS idx_boq_item_rates_item_id
                ON boq_item_rates(boq_item_id);

            CREATE TABLE IF NOT EXISTS drawing_candidates (
                id TEXT PRIMARY KEY,
                document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
                page_number INTEGER NOT NULL CHECK (page_number >= 0),
                candidate_type TEXT NOT NULL CHECK (candidate_type IN ('dimension', 'symbol')),
                label TEXT NOT NULL,
                value REAL,
                unit TEXT,
                geometry_json TEXT NOT NULL,
                evidence_json TEXT NOT NULL,
                confidence REAL NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
                review_status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (review_status IN ('pending', 'accepted', 'rejected')),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_drawing_candidates_document_page
                ON drawing_candidates(document_id, page_number);

            CREATE TABLE IF NOT EXISTS assistant_datasets (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                version TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                UNIQUE (name, version)
            );

            CREATE TABLE IF NOT EXISTS assistant_dataset_cases (
                id TEXT PRIMARY KEY,
                dataset_id TEXT NOT NULL REFERENCES assistant_datasets(id) ON DELETE CASCADE,
                question TEXT NOT NULL,
                context TEXT NOT NULL DEFAULT '',
                expected_terms_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS assistant_models (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                version TEXT NOT NULL,
                provider TEXT NOT NULL,
                artifact_uri TEXT,
                notes TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                UNIQUE (name, version)
            );

            CREATE TABLE IF NOT EXISTS assistant_evaluations (
                id TEXT PRIMARY KEY,
                dataset_id TEXT NOT NULL REFERENCES assistant_datasets(id),
                model_id TEXT NOT NULL REFERENCES assistant_models(id),
                case_count INTEGER NOT NULL CHECK (case_count >= 0),
                passed_count INTEGER NOT NULL CHECK (passed_count >= 0),
                accuracy REAL NOT NULL CHECK (accuracy >= 0 AND accuracy <= 1),
                results_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_assistant_cases_dataset_id
                ON assistant_dataset_cases(dataset_id);
            CREATE INDEX IF NOT EXISTS idx_assistant_evaluations_dataset_id
                ON assistant_evaluations(dataset_id);

            CREATE TABLE IF NOT EXISTS schedule_activities (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                boq_item_id TEXT REFERENCES boq_items(id) ON DELETE SET NULL,
                name TEXT NOT NULL,
                quantity REAL NOT NULL CHECK (quantity >= 0),
                unit TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'planned'
                    CHECK (status IN ('planned', 'in_progress', 'completed', 'cancelled')),
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS schedule_dependencies (
                id TEXT PRIMARY KEY,
                predecessor_id TEXT NOT NULL REFERENCES schedule_activities(id) ON DELETE CASCADE,
                successor_id TEXT NOT NULL REFERENCES schedule_activities(id) ON DELETE CASCADE,
                dependency_type TEXT NOT NULL DEFAULT 'finish_to_start',
                UNIQUE (predecessor_id, successor_id),
                CHECK (predecessor_id != successor_id)
            );

            CREATE TABLE IF NOT EXISTS procurement_requests (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                bom_id TEXT NOT NULL REFERENCES boms(id),
                material_id TEXT NOT NULL REFERENCES materials(id),
                quantity REAL NOT NULL CHECK (quantity > 0),
                unit TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'requested'
                    CHECK (status IN ('requested', 'quoted', 'ordered', 'fulfilled', 'cancelled')),
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS supplier_quotations (
                id TEXT PRIMARY KEY,
                procurement_request_id TEXT NOT NULL REFERENCES procurement_requests(id) ON DELETE CASCADE,
                supplier_name TEXT NOT NULL,
                unit_rate REAL NOT NULL CHECK (unit_rate >= 0),
                currency TEXT NOT NULL,
                validity_note TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS purchase_orders (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                procurement_request_id TEXT NOT NULL REFERENCES procurement_requests(id),
                quotation_id TEXT NOT NULL REFERENCES supplier_quotations(id),
                quantity REAL NOT NULL CHECK (quantity > 0),
                unit TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'issued'
                    CHECK (status IN ('issued', 'partially_received', 'received', 'cancelled')),
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS inventory_transactions (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                material_id TEXT NOT NULL REFERENCES materials(id),
                purchase_order_id TEXT REFERENCES purchase_orders(id),
                quantity REAL NOT NULL CHECK (quantity != 0),
                unit TEXT NOT NULL,
                transaction_type TEXT NOT NULL
                    CHECK (transaction_type IN ('receipt', 'issue', 'adjustment')),
                note TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_schedule_project_id ON schedule_activities(project_id);
            CREATE INDEX IF NOT EXISTS idx_procurement_project_id ON procurement_requests(project_id);
            CREATE INDEX IF NOT EXISTS idx_inventory_project_material
                ON inventory_transactions(project_id, material_id);

            CREATE TABLE IF NOT EXISTS site_reports (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                report_date TEXT NOT NULL,
                notes TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                UNIQUE (project_id, report_date)
            );

            CREATE TABLE IF NOT EXISTS actual_quantities (
                id TEXT PRIMARY KEY,
                site_report_id TEXT NOT NULL REFERENCES site_reports(id) ON DELETE CASCADE,
                schedule_activity_id TEXT NOT NULL REFERENCES schedule_activities(id),
                quantity REAL NOT NULL CHECK (quantity >= 0),
                unit TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS quality_inspections (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                schedule_activity_id TEXT REFERENCES schedule_activities(id) ON DELETE SET NULL,
                status TEXT NOT NULL CHECK (status IN ('passed', 'failed', 'pending')),
                notes TEXT NOT NULL DEFAULT '',
                inspected_at TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS defects (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                inspection_id TEXT REFERENCES quality_inspections(id) ON DELETE SET NULL,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'open'
                    CHECK (status IN ('open', 'in_progress', 'resolved', 'closed')),
                created_at TEXT NOT NULL,
                resolved_at TEXT
            );

            CREATE TABLE IF NOT EXISTS change_records (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                boq_id TEXT REFERENCES boqs(id) ON DELETE SET NULL,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'proposed'
                    CHECK (status IN ('proposed', 'approved', 'rejected', 'implemented')),
                impact_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_site_reports_project_date
                ON site_reports(project_id, report_date);
            CREATE INDEX IF NOT EXISTS idx_actual_quantities_report_id
                ON actual_quantities(site_report_id);
            CREATE INDEX IF NOT EXISTS idx_defects_project_id ON defects(project_id);
            CREATE INDEX IF NOT EXISTS idx_changes_project_id ON change_records(project_id);
            """
        )
        columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(measurements)")
        }
        if "review_status" not in columns:
            connection.execute(
                "ALTER TABLE measurements ADD COLUMN review_status TEXT NOT NULL DEFAULT 'pending'"
            )
        recipe_columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(material_recipes)")
        }
        if "verification_status" not in recipe_columns:
            connection.execute(
                """
                ALTER TABLE material_recipes
                ADD COLUMN verification_status TEXT NOT NULL DEFAULT 'pending'
                """
            )
        material_columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(materials)")
        }
        if "stock_quantity" not in material_columns:
            connection.execute(
                """
                ALTER TABLE materials
                ADD COLUMN stock_quantity REAL NOT NULL DEFAULT 0
                """
            )
        if "stock_unit" not in material_columns:
            connection.execute(
                "ALTER TABLE materials ADD COLUMN stock_unit TEXT NOT NULL DEFAULT ''"
            )
            connection.execute(
                "UPDATE materials SET stock_unit = unit WHERE stock_unit = ''"
            )
        connection.commit()


def row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row)


class ProjectCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=5000)


class CalibrationCreate(BaseModel):
    page_number: int = Field(ge=0)
    points: list[list[float]] = Field(min_length=2, max_length=2)
    real_distance: float = Field(gt=0)
    unit: str = Field(min_length=1, max_length=30)


class MeasurementCreate(BaseModel):
    page_number: int = Field(ge=0)
    measurement_type: str
    points: list[list[float]] = Field(min_length=2, max_length=2)
    label: str = Field(default="", max_length=500)


class ActivityCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=5000)
    unit: str = Field(min_length=1, max_length=30)
    measurement_rule: str = Field(min_length=1, max_length=100)


class MaterialCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=5000)
    unit: str = Field(min_length=1, max_length=30)
    stock_quantity: float = Field(default=0, ge=0)
    stock_unit: str | None = Field(default=None, max_length=30)


class VariantCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=5000)
    unit: str = Field(min_length=1, max_length=30)
    measurement_rule: str = Field(min_length=1, max_length=100)


class RecipeCreate(BaseModel):
    activity_id: str
    material_id: str
    quantity_per_activity_unit: float = Field(ge=0)
    wastage_percent: float = Field(default=0, ge=0, le=100)


class RecipeVerification(BaseModel):
    status: str


class BomDraftCreate(BaseModel):
    boq_id: str


class RateSourceCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    version: str = Field(default="", max_length=100)
    provenance: str = Field(min_length=1, max_length=2000)


class RateEntryCreate(BaseModel):
    source_id: str
    activity_id: str | None = None
    description: str = Field(min_length=1, max_length=1000)
    unit: str = Field(min_length=1, max_length=30)
    rate: float = Field(ge=0)
    currency: str = Field(default="INR", min_length=1, max_length=10)


class RateMatchCorrection(BaseModel):
    rate_entry_id: str


class AssistantQuery(BaseModel):
    question: str = Field(min_length=3, max_length=2000)


class AssistantExtractionRequest(BaseModel):
    document_id: str
    page_number: int | None = Field(default=None, ge=0)


class AssistantEvaluationCase(BaseModel):
    question: str = Field(min_length=3, max_length=2000)
    expected_terms: list[str] = Field(min_length=1, max_length=20)


class AssistantEvaluationRequest(BaseModel):
    cases: list[AssistantEvaluationCase] = Field(min_length=1, max_length=20)


class DrawingCandidateReview(BaseModel):
    review_status: str


class DrawingEvaluationRequest(BaseModel):
    expected_labels: list[str] = Field(min_length=1, max_length=50)


class AssistantDatasetCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    version: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=2000)


class AssistantDatasetCaseCreate(BaseModel):
    question: str = Field(min_length=3, max_length=2000)
    context: str = Field(default="", max_length=10000)
    expected_terms: list[str] = Field(min_length=1, max_length=20)


class AssistantModelCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    version: str = Field(min_length=1, max_length=100)
    provider: str = Field(min_length=1, max_length=200)
    artifact_uri: str | None = Field(default=None, max_length=1000)
    notes: str = Field(default="", max_length=2000)


class PlanningCreate(BaseModel):
    boq_id: str


class ScheduleDependencyCreate(BaseModel):
    predecessor_id: str
    successor_id: str
    dependency_type: str = Field(default="finish_to_start", max_length=50)


class QuotationCreate(BaseModel):
    supplier_name: str = Field(min_length=1, max_length=200)
    unit_rate: float = Field(ge=0)
    currency: str = Field(min_length=1, max_length=10)
    validity_note: str = Field(default="", max_length=1000)


class PurchaseOrderCreate(BaseModel):
    quotation_id: str
    quantity: float = Field(gt=0)


class InventoryTransactionCreate(BaseModel):
    material_id: str
    purchase_order_id: str | None = None
    quantity: float
    unit: str = Field(min_length=1, max_length=30)
    transaction_type: str
    note: str = Field(default="", max_length=1000)


class SiteReportCreate(BaseModel):
    report_date: str = Field(min_length=10, max_length=10)
    notes: str = Field(default="", max_length=5000)


class ActualQuantityCreate(BaseModel):
    schedule_activity_id: str
    quantity: float = Field(ge=0)
    unit: str = Field(min_length=1, max_length=30)
    note: str = Field(default="", max_length=1000)


class QualityInspectionCreate(BaseModel):
    schedule_activity_id: str | None = None
    status: str
    notes: str = Field(default="", max_length=5000)
    inspected_at: str = Field(min_length=10, max_length=40)


class DefectCreate(BaseModel):
    inspection_id: str | None = None
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=5000)


class ChangeRecordCreate(BaseModel):
    boq_id: str | None = None
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=5000)
    impact: dict[str, Any] = Field(default_factory=dict)


class BackupRequest(BaseModel):
    destination: str = Field(min_length=1, max_length=500)


class MeasurementReview(BaseModel):
    status: str


class BoqDraftCreate(BaseModel):
    links: list[dict[str, str]] = Field(min_length=1)


class BoqItemUpdate(BaseModel):
    description: str = Field(min_length=1, max_length=500)


class ConstructionModelProvider(Protocol):
    def answer(self, question: str, context: list[dict[str, Any]]) -> str:
        ...


class RuleBasedConstructionProvider:
    """A deterministic baseline provider used until an external model is configured."""

    def answer(self, question: str, context: list[dict[str, Any]]) -> str:
        if not context:
            return "No matching project-source evidence was found."
        snippets = " ".join(item["text"].strip() for item in context[:3])
        return f"Based on the project sources: {snippets[:1200]}"


def create_app(
    database_path: Path = DATABASE_PATH,
    document_storage_path: Path = DOCUMENT_STORAGE_PATH,
) -> FastAPI:
    initialize_database(database_path)
    document_storage_path.mkdir(parents=True, exist_ok=True)
    application = FastAPI(
        title="BuildSight AI",
        version="1.0.0-phase12",
        description="Construction project, takeoff, catalog, BOQ, BOM, and assistant foundation.",
    )

    @application.middleware("http")
    async def request_observability(request, call_next):
        request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        started = datetime.now(timezone.utc)
        response = await call_next(request)
        elapsed_ms = (
            datetime.now(timezone.utc) - started
        ).total_seconds() * 1000
        response.headers["X-Request-ID"] = request_id
        logger.info(
            "request_complete request_id=%s method=%s path=%s status=%s duration_ms=%.2f",
            request_id,
            request.method,
            request.url.path,
            response.status_code,
            elapsed_ms,
        )
        return response

    @application.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "service": "buildsight"}

    @application.get("/ready")
    def readiness() -> dict[str, str]:
        try:
            with closing(connect_database(database_path)) as connection:
                connection.execute("SELECT 1").fetchone()
        except sqlite3.Error as error:
            logger.exception("database_readiness_failed")
            raise HTTPException(status_code=503, detail="Database is not ready") from error
        return {"status": "ready", "service": "buildsight"}

    @application.post("/maintenance/backup", status_code=201)
    def backup_database(
        payload: BackupRequest, x_admin_token: str | None = Header(default=None)
    ) -> dict[str, str]:
        configured_token = os.getenv("BUILDSIGHT_ADMIN_TOKEN")
        if not configured_token or x_admin_token != configured_token:
            raise HTTPException(status_code=401, detail="Valid admin token required")
        destination = Path(payload.destination).expanduser().resolve()
        if destination == database_path.resolve():
            raise HTTPException(
                status_code=422, detail="Backup destination must differ from database"
            )
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            with closing(connect_database(database_path)) as source:
                with sqlite3.connect(destination) as target:
                    source.backup(target)
        except (OSError, sqlite3.Error) as error:
            logger.exception("database_backup_failed destination=%s", destination)
            raise HTTPException(status_code=500, detail="Database backup failed") from error
        return {"status": "created", "backup_path": str(destination)}

    def project_or_404(project_id: str) -> dict[str, Any]:
        with closing(connect_database(database_path)) as connection:
            row = connection.execute(
                "SELECT * FROM projects WHERE id = ?", (project_id,)
            ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Project not found")
        return row_to_dict(row)

    def document_or_404(document_id: str) -> sqlite3.Row:
        with closing(connect_database(database_path)) as connection:
            row = connection.execute(
                "SELECT * FROM documents WHERE id = ?", (document_id,)
            ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Document not found")
        return row

    def pdf_path_for(document_id: str) -> Path:
        document = document_or_404(document_id)
        if document["content_type"] != "application/pdf":
            raise HTTPException(status_code=415, detail="Document is not a PDF")
        path = document_storage_path / document["stored_filename"]
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Stored document is missing")
        return path

    def open_pdf(document_id: str) -> fitz.Document:
        try:
            return fitz.open(pdf_path_for(document_id))
        except (fitz.FileDataError, OSError) as error:
            raise HTTPException(
                status_code=422, detail="Stored file is not a readable PDF"
            ) from error

    def detect_drawing_candidates(
        document_id: str, page_number: int, page: fitz.Page
    ) -> list[dict[str, Any]]:
        text = " ".join(page.get_text().split())
        candidates: list[dict[str, Any]] = []
        for match, value, unit in re.findall(
            r"(\b(\d+(?:\.\d+)?)\s*(mm|cm|m|ft|in)\b)",
            text,
            flags=re.IGNORECASE,
        ):
            candidates.append(
                {
                    "candidate_type": "dimension",
                    "label": "dimension",
                    "value": float(value),
                    "unit": unit.lower(),
                    "geometry": {},
                    "evidence": {"raw_text": match, "text": text},
                    "confidence": 0.8,
                }
            )
        symbol_labels = ("wall", "door", "window", "column", "beam", "stair")
        lower_text = text.lower()
        for label in symbol_labels:
            if re.search(rf"\b{label}\b", lower_text):
                candidates.append(
                    {
                        "candidate_type": "symbol",
                        "label": label,
                        "value": None,
                        "unit": None,
                        "geometry": {},
                        "evidence": {"matched_text": label, "text": text},
                        "confidence": 0.45,
                    }
                )
        return candidates

    def retrieve_project_evidence(
        project_id: str, question: str, limit: int = 5
    ) -> list[dict[str, Any]]:
        terms = {
            term.lower()
            for term in question.split()
            if len(term.strip(".,:;!?")) >= 3
        }
        with closing(connect_database(database_path)) as connection:
            documents = connection.execute(
                "SELECT * FROM documents WHERE project_id = ? ORDER BY created_at",
                (project_id,),
            ).fetchall()
        evidence: list[dict[str, Any]] = []
        for document in documents:
            if document["content_type"] != "application/pdf":
                continue
            path = document_storage_path / document["stored_filename"]
            if not path.is_file():
                continue
            try:
                pdf = fitz.open(path)
            except (fitz.FileDataError, OSError):
                continue
            try:
                for page_number, page in enumerate(pdf):
                    text = " ".join(page.get_text().split())
                    if not text:
                        continue
                    normalized_text = text.lower()
                    score = sum(
                        1 for term in terms if term.strip(".,:;!?") in normalized_text
                    )
                    if score:
                        evidence.append(
                            {
                                "document_id": document["id"],
                                "document_name": document["original_filename"],
                                "page_number": page_number,
                                "text": text,
                                "score": score,
                            }
                        )
            finally:
                pdf.close()
        evidence.sort(key=lambda item: item["score"], reverse=True)
        return evidence[:limit]

    def normalized_activity_suggestions(
        project_id: str, question: str
    ) -> list[dict[str, Any]]:
        del project_id
        with closing(connect_database(database_path)) as connection:
            activities = connection.execute(
                "SELECT id, name, description, unit, measurement_rule FROM activities"
            ).fetchall()
        query = question.lower().strip()
        suggestions = []
        for activity in activities:
            score = SequenceMatcher(
                None, query, f"{activity['name']} {activity['description']}".lower()
            ).ratio()
            if score >= 0.25:
                suggestions.append(
                    {
                        "activity_id": activity["id"],
                        "name": activity["name"],
                        "unit": activity["unit"],
                        "measurement_rule": activity["measurement_rule"],
                        "confidence": round(score, 6),
                        "explanation": "Catalog activity ranked by name and description similarity",
                    }
                )
        return sorted(
            suggestions, key=lambda suggestion: suggestion["confidence"], reverse=True
        )[:5]

    def assistant_missing_information(
        question: str, evidence: list[dict[str, Any]], activities: list[dict[str, Any]]
    ) -> list[str]:
        missing: list[str] = []
        if not evidence:
            missing.append("A relevant project document passage")
        if not activities:
            missing.append("A matching normalized construction activity")
        lower_question = question.lower()
        if any(term in lower_question for term in ("quantity", "how much", "boq")):
            if not any(char.isdigit() for item in evidence for char in item["text"]):
                missing.append("A measurable dimension or reviewed takeoff quantity")
        return missing

    def page_or_404(pdf: fitz.Document, page_number: int) -> fitz.Page:
        if page_number < 0 or page_number >= len(pdf):
            raise HTTPException(status_code=404, detail="PDF page not found")
        return pdf[page_number]

    def point_distance(points: list[list[float]]) -> float:
        if any(len(point) != 2 for point in points):
            raise HTTPException(status_code=422, detail="Points must contain x and y")
        result = (
            (points[1][0] - points[0][0]) ** 2
            + (points[1][1] - points[0][1]) ** 2
        ) ** 0.5
        if result <= 0:
            raise HTTPException(status_code=422, detail="Points must be distinct")
        return result

    @application.get("/")
    def root() -> dict[str, Any]:
        return {
            "name": "BuildSight AI",
            "version": "1.0.0-phase12",
            "endpoints": [
                "/projects",
                "/projects/{project_id}/documents",
                "/documents/{document_id}/pages",
                "/documents/{document_id}/measurements",
                "/activities",
                "/materials",
                "/material-recipes",
                "/projects/{project_id}/boq/drafts",
                "/projects/{project_id}/boq",
                "/projects/{project_id}/bom/drafts",
                "/projects/{project_id}/bom",
            ],
        }

    @application.get("/activities")
    def list_activities() -> list[dict[str, Any]]:
        with closing(connect_database(database_path)) as connection:
            rows = connection.execute(
                "SELECT * FROM activities ORDER BY name"
            ).fetchall()
        return [row_to_dict(row) for row in rows]

    @application.post("/activities", status_code=201)
    def create_activity(payload: ActivityCreate) -> dict[str, Any]:
        activity_id = str(uuid.uuid4())
        timestamp = utc_now()
        try:
            with closing(connect_database(database_path)) as connection:
                connection.execute(
                    """
                    INSERT INTO activities
                    (id, name, description, unit, measurement_rule, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        activity_id,
                        payload.name.strip(),
                        payload.description,
                        payload.unit.strip(),
                        payload.measurement_rule.strip(),
                        timestamp,
                        timestamp,
                    ),
                )
                connection.commit()
        except sqlite3.IntegrityError as error:
            raise HTTPException(
                status_code=409, detail="Activity name already exists"
            ) from error
        with closing(connect_database(database_path)) as connection:
            row = connection.execute(
                "SELECT * FROM activities WHERE id = ?", (activity_id,)
            ).fetchone()
        return row_to_dict(row)

    @application.put("/activities/{activity_id}")
    def update_activity(
        activity_id: str, payload: ActivityCreate
    ) -> dict[str, Any]:
        timestamp = utc_now()
        try:
            with closing(connect_database(database_path)) as connection:
                if connection.execute(
                    "SELECT id FROM activities WHERE id = ?", (activity_id,)
                ).fetchone() is None:
                    raise HTTPException(status_code=404, detail="Activity not found")
                connection.execute(
                    """
                    UPDATE activities
                    SET name = ?, description = ?, unit = ?, measurement_rule = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        payload.name.strip(),
                        payload.description,
                        payload.unit.strip(),
                        payload.measurement_rule.strip(),
                        timestamp,
                        activity_id,
                    ),
                )
                connection.commit()
        except sqlite3.IntegrityError as error:
            raise HTTPException(
                status_code=409, detail="Activity name already exists"
            ) from error
        with closing(connect_database(database_path)) as connection:
            row = connection.execute(
                "SELECT * FROM activities WHERE id = ?", (activity_id,)
            ).fetchone()
        return row_to_dict(row)

    @application.get("/activities/{activity_id}/variants")
    def list_variants(activity_id: str) -> list[dict[str, Any]]:
        with closing(connect_database(database_path)) as connection:
            activity = connection.execute(
                "SELECT id FROM activities WHERE id = ?", (activity_id,)
            ).fetchone()
            if activity is None:
                raise HTTPException(status_code=404, detail="Activity not found")
            rows = connection.execute(
                "SELECT * FROM activity_variants WHERE activity_id = ? ORDER BY name",
                (activity_id,),
            ).fetchall()
        return [row_to_dict(row) for row in rows]

    @application.post("/activities/{activity_id}/variants", status_code=201)
    def create_variant(
        activity_id: str, payload: VariantCreate
    ) -> dict[str, Any]:
        variant_id = str(uuid.uuid4())
        timestamp = utc_now()
        try:
            with closing(connect_database(database_path)) as connection:
                if connection.execute(
                    "SELECT id FROM activities WHERE id = ?", (activity_id,)
                ).fetchone() is None:
                    raise HTTPException(status_code=404, detail="Activity not found")
                connection.execute(
                    """
                    INSERT INTO activity_variants
                    (id, activity_id, name, description, unit, measurement_rule, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        variant_id,
                        activity_id,
                        payload.name.strip(),
                        payload.description,
                        payload.unit.strip(),
                        payload.measurement_rule.strip(),
                        timestamp,
                    ),
                )
                connection.commit()
        except sqlite3.IntegrityError as error:
            raise HTTPException(
                status_code=409, detail="Activity variant name already exists"
            ) from error
        with closing(connect_database(database_path)) as connection:
            row = connection.execute(
                "SELECT * FROM activity_variants WHERE id = ?", (variant_id,)
            ).fetchone()
        return row_to_dict(row)

    @application.put("/activities/{activity_id}/variants/{variant_id}")
    def update_variant(
        activity_id: str, variant_id: str, payload: VariantCreate
    ) -> dict[str, Any]:
        timestamp = utc_now()
        try:
            with closing(connect_database(database_path)) as connection:
                if connection.execute(
                    """
                    SELECT id FROM activity_variants
                    WHERE id = ? AND activity_id = ?
                    """,
                    (variant_id, activity_id),
                ).fetchone() is None:
                    raise HTTPException(status_code=404, detail="Variant not found")
                connection.execute(
                    """
                    UPDATE activity_variants
                    SET name = ?, description = ?, unit = ?, measurement_rule = ?
                    WHERE id = ? AND activity_id = ?
                    """,
                    (
                        payload.name.strip(),
                        payload.description,
                        payload.unit.strip(),
                        payload.measurement_rule.strip(),
                        variant_id,
                        activity_id,
                    ),
                )
                connection.commit()
        except sqlite3.IntegrityError as error:
            raise HTTPException(
                status_code=409, detail="Activity variant name already exists"
            ) from error
        with closing(connect_database(database_path)) as connection:
            row = connection.execute(
                "SELECT * FROM activity_variants WHERE id = ?", (variant_id,)
            ).fetchone()
        return row_to_dict(row)

    @application.get("/materials")
    def list_materials() -> list[dict[str, Any]]:
        with closing(connect_database(database_path)) as connection:
            rows = connection.execute("SELECT * FROM materials ORDER BY name").fetchall()
        return [row_to_dict(row) for row in rows]

    @application.post("/materials", status_code=201)
    def create_material(payload: MaterialCreate) -> dict[str, Any]:
        material_id = str(uuid.uuid4())
        timestamp = utc_now()
        try:
            with closing(connect_database(database_path)) as connection:
                connection.execute(
                    """
                    INSERT INTO materials
                    (id, name, description, unit, stock_quantity, stock_unit,
                     created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        material_id,
                        payload.name.strip(),
                        payload.description,
                        payload.unit.strip(),
                        payload.stock_quantity,
                        (payload.stock_unit or payload.unit).strip(),
                        timestamp,
                        timestamp,
                    ),
                )
                connection.commit()
        except sqlite3.IntegrityError as error:
            raise HTTPException(
                status_code=409, detail="Material name already exists"
            ) from error
        with closing(connect_database(database_path)) as connection:
            row = connection.execute(
                "SELECT * FROM materials WHERE id = ?", (material_id,)
            ).fetchone()
        return row_to_dict(row)

    @application.put("/materials/{material_id}")
    def update_material(
        material_id: str, payload: MaterialCreate
    ) -> dict[str, Any]:
        timestamp = utc_now()
        try:
            with closing(connect_database(database_path)) as connection:
                if connection.execute(
                    "SELECT id FROM materials WHERE id = ?", (material_id,)
                ).fetchone() is None:
                    raise HTTPException(status_code=404, detail="Material not found")
                connection.execute(
                    """
                    UPDATE materials
                    SET name = ?, description = ?, unit = ?, stock_quantity = ?,
                        stock_unit = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        payload.name.strip(),
                        payload.description,
                        payload.unit.strip(),
                        payload.stock_quantity,
                        (payload.stock_unit or payload.unit).strip(),
                        timestamp,
                        material_id,
                    ),
                )
                connection.commit()
        except sqlite3.IntegrityError as error:
            raise HTTPException(
                status_code=409, detail="Material name already exists"
            ) from error
        with closing(connect_database(database_path)) as connection:
            row = connection.execute(
                "SELECT * FROM materials WHERE id = ?", (material_id,)
            ).fetchone()
        return row_to_dict(row)

    @application.get("/material-recipes")
    def list_recipes(activity_id: str | None = None) -> list[dict[str, Any]]:
        query = """
            SELECT r.*, a.name AS activity_name, a.unit AS activity_unit,
                   m.name AS material_name, m.unit AS material_unit
            FROM material_recipes r
            JOIN activities a ON a.id = r.activity_id
            JOIN materials m ON m.id = r.material_id
        """
        parameters: tuple[str, ...] = ()
        if activity_id is not None:
            query += " WHERE r.activity_id = ?"
            parameters = (activity_id,)
        query += " ORDER BY a.name, m.name"
        with closing(connect_database(database_path)) as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [row_to_dict(row) for row in rows]

    @application.post("/material-recipes", status_code=201)
    def create_recipe(payload: RecipeCreate) -> dict[str, Any]:
        recipe_id = str(uuid.uuid4())
        timestamp = utc_now()
        with closing(connect_database(database_path)) as connection:
            if connection.execute(
                "SELECT id FROM activities WHERE id = ?", (payload.activity_id,)
            ).fetchone() is None:
                raise HTTPException(status_code=404, detail="Activity not found")
            if connection.execute(
                "SELECT id FROM materials WHERE id = ?", (payload.material_id,)
            ).fetchone() is None:
                raise HTTPException(status_code=404, detail="Material not found")
            try:
                connection.execute(
                    """
                    INSERT INTO material_recipes
                    (id, activity_id, material_id, quantity_per_activity_unit,
                     wastage_percent, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        recipe_id,
                        payload.activity_id,
                        payload.material_id,
                        payload.quantity_per_activity_unit,
                        payload.wastage_percent,
                        timestamp,
                        timestamp,
                    ),
                )
                connection.commit()
            except sqlite3.IntegrityError as error:
                raise HTTPException(
                    status_code=409,
                    detail="A recipe already exists for this activity and material",
                ) from error
        recipes = list_recipes(payload.activity_id)
        return next(recipe for recipe in recipes if recipe["id"] == recipe_id)

    @application.put("/material-recipes/{recipe_id}")
    def update_recipe(recipe_id: str, payload: RecipeCreate) -> dict[str, Any]:
        timestamp = utc_now()
        with closing(connect_database(database_path)) as connection:
            if connection.execute(
                "SELECT id FROM material_recipes WHERE id = ?", (recipe_id,)
            ).fetchone() is None:
                raise HTTPException(status_code=404, detail="Recipe not found")
            if connection.execute(
                "SELECT id FROM activities WHERE id = ?", (payload.activity_id,)
            ).fetchone() is None:
                raise HTTPException(status_code=404, detail="Activity not found")
            if connection.execute(
                "SELECT id FROM materials WHERE id = ?", (payload.material_id,)
            ).fetchone() is None:
                raise HTTPException(status_code=404, detail="Material not found")
            try:
                connection.execute(
                    """
                    UPDATE material_recipes
                    SET activity_id = ?, material_id = ?, quantity_per_activity_unit = ?,
                        wastage_percent = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        payload.activity_id,
                        payload.material_id,
                        payload.quantity_per_activity_unit,
                        payload.wastage_percent,
                        timestamp,
                        recipe_id,
                    ),
                )
                connection.commit()
            except sqlite3.IntegrityError as error:
                raise HTTPException(
                    status_code=409,
                    detail="A recipe already exists for this activity and material",
                ) from error
        return next(
            recipe for recipe in list_recipes(payload.activity_id)
            if recipe["id"] == recipe_id
        )

    @application.post("/material-recipes/{recipe_id}/verify")
    def verify_recipe(
        recipe_id: str, payload: RecipeVerification
    ) -> dict[str, Any]:
        if payload.status not in {"pending", "verified", "rejected"}:
            raise HTTPException(status_code=422, detail="Invalid recipe status")
        with closing(connect_database(database_path)) as connection:
            cursor = connection.execute(
                """
                UPDATE material_recipes SET verification_status = ?
                WHERE id = ?
                """,
                (payload.status, recipe_id),
            )
            connection.commit()
            if cursor.rowcount == 0:
                raise HTTPException(status_code=404, detail="Recipe not found")
            row = connection.execute(
                "SELECT activity_id FROM material_recipes WHERE id = ?",
                (recipe_id,),
            ).fetchone()
        return next(
            recipe for recipe in list_recipes(row["activity_id"])
            if recipe["id"] == recipe_id
        )

    def canonical_material_unit(unit: str) -> str:
        value = unit.strip().lower().replace(" ", "")
        return {
            "kilogram": "kg",
            "kilograms": "kg",
            "gram": "g",
            "grams": "g",
            "metre": "m",
            "meter": "m",
            "metres": "m",
            "meters": "m",
            "millimetre": "mm",
            "millimeter": "mm",
            "millimetres": "mm",
            "millimeters": "mm",
            "litre": "l",
            "liter": "l",
            "litres": "l",
            "liters": "l",
        }.get(value, value)

    def convert_material_quantity(
        quantity: float, from_unit: str, to_unit: str
    ) -> float:
        source = canonical_material_unit(from_unit)
        target = canonical_material_unit(to_unit)
        if source == target:
            return quantity
        factors = {
            ("kg", "g"): 1000,
            ("g", "kg"): 0.001,
            ("m", "mm"): 1000,
            ("mm", "m"): 0.001,
            ("l", "ml"): 1000,
            ("ml", "l"): 0.001,
        }
        if (source, target) not in factors:
            raise HTTPException(
                status_code=422,
                detail=f"Incompatible material units: {from_unit} and {to_unit}",
            )
        return quantity * factors[(source, target)]

    def get_bom(bom_id: str) -> dict[str, Any]:
        with closing(connect_database(database_path)) as connection:
            bom = connection.execute(
                "SELECT * FROM boms WHERE id = ?", (bom_id,)
            ).fetchone()
            if bom is None:
                raise HTTPException(status_code=404, detail="BOM not found")
            items = connection.execute(
                "SELECT * FROM bom_items WHERE bom_id = ? ORDER BY material_name",
                (bom_id,),
            ).fetchall()
        result = row_to_dict(bom)
        result["items"] = []
        for row in items:
            item = row_to_dict(row)
            item["calculation_reference"] = json.loads(
                item["calculation_reference"]
            )
            result["items"].append(item)
        return result

    @application.post("/projects/{project_id}/bom/drafts", status_code=201)
    def create_bom_draft(
        project_id: str, payload: BomDraftCreate
    ) -> dict[str, Any]:
        project_or_404(project_id)
        with closing(connect_database(database_path)) as connection:
            boq = connection.execute(
                """
                SELECT * FROM boqs
                WHERE id = ? AND project_id = ?
                """,
                (payload.boq_id, project_id),
            ).fetchone()
            if boq is None:
                raise HTTPException(status_code=404, detail="BOQ not found")
            if boq["status"] != "approved":
                raise HTTPException(
                    status_code=409, detail="BOQ must be approved before BOM generation"
                )
            existing_bom = connection.execute(
                "SELECT id FROM boms WHERE project_id = ? AND boq_id = ?",
                (project_id, payload.boq_id),
            ).fetchone()
            if existing_bom is not None:
                return get_bom(existing_bom["id"])
            boq_items = connection.execute(
                "SELECT * FROM boq_items WHERE boq_id = ?",
                (payload.boq_id,),
            ).fetchall()
            requirements: dict[str, dict[str, Any]] = {}
            for item in boq_items:
                recipes = connection.execute(
                    """
                    SELECT r.*, m.name AS material_name, m.unit AS material_unit,
                    m.stock_quantity, m.stock_unit
                    FROM material_recipes r
                    JOIN materials m ON m.id = r.material_id
                    WHERE r.activity_id = ? AND r.verification_status = 'verified'
                    """,
                    (item["activity_id"],),
                ).fetchall()
                if not recipes:
                    raise HTTPException(
                        status_code=409,
                        detail=f"No verified recipe for activity: {item['activity_id']}",
                    )
                for recipe in recipes:
                    required = (
                        item["quantity"] * recipe["quantity_per_activity_unit"]
                    )
                    wastage = required * recipe["wastage_percent"] / 100
                    total = required + wastage
                    material_id = recipe["material_id"]
                    if material_id not in requirements:
                        requirements[material_id] = {
                            "material_name": recipe["material_name"],
                            "unit": recipe["material_unit"],
                            "stock_quantity": recipe["stock_quantity"],
                            "stock_unit": recipe["stock_unit"],
                            "quantity": 0.0,
                            "calculations": [],
                        }
                    requirement = requirements[material_id]
                    requirement["quantity"] += total
                    requirement["calculations"].append(
                        {
                            "boq_item_id": item["id"],
                            "activity_id": item["activity_id"],
                            "activity_quantity": item["quantity"],
                            "recipe_id": recipe["id"],
                            "recipe_factor": recipe["quantity_per_activity_unit"],
                            "base_quantity": required,
                            "wastage_percent": recipe["wastage_percent"],
                            "wastage_quantity": wastage,
                            "total_quantity": total,
                        }
                    )
            bom_id = str(uuid.uuid4())
            timestamp = utc_now()
            connection.execute(
                "INSERT INTO boms (id, project_id, boq_id, created_at) VALUES (?, ?, ?, ?)",
                (bom_id, project_id, payload.boq_id, timestamp),
            )
            for material_id, requirement in requirements.items():
                stock_quantity = convert_material_quantity(
                    requirement["stock_quantity"],
                    requirement["stock_unit"],
                    requirement["unit"],
                )
                shortage = max(requirement["quantity"] - stock_quantity, 0)
                connection.execute(
                    """
                    INSERT INTO bom_items
                    (id, bom_id, material_id, material_name, quantity, unit,
                     stock_quantity, shortage_quantity, calculation_reference, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(uuid.uuid4()),
                        bom_id,
                        material_id,
                        requirement["material_name"],
                        requirement["quantity"],
                        requirement["unit"],
                        stock_quantity,
                        shortage,
                        json.dumps({"calculations": requirement["calculations"]}),
                        timestamp,
                    ),
                )
            connection.commit()
        return get_bom(bom_id)

    @application.get("/projects/{project_id}/bom")
    def list_boms(project_id: str) -> list[dict[str, Any]]:
        project_or_404(project_id)
        with closing(connect_database(database_path)) as connection:
            rows = connection.execute(
                "SELECT * FROM boms WHERE project_id = ? ORDER BY created_at DESC",
                (project_id,),
            ).fetchall()
        return [row_to_dict(row) for row in rows]

    @application.get("/bom/{bom_id}")
    def get_bom_route(bom_id: str) -> dict[str, Any]:
        return get_bom(bom_id)

    @application.post("/rate-sources", status_code=201)
    def create_rate_source(payload: RateSourceCreate) -> dict[str, Any]:
        source_id = str(uuid.uuid4())
        with closing(connect_database(database_path)) as connection:
            connection.execute(
                """
                INSERT INTO rate_sources (id, name, version, provenance, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    source_id,
                    payload.name.strip(),
                    payload.version.strip(),
                    payload.provenance.strip(),
                    utc_now(),
                ),
            )
            connection.commit()
            row = connection.execute(
                "SELECT * FROM rate_sources WHERE id = ?", (source_id,)
            ).fetchone()
        return row_to_dict(row)

    @application.get("/rate-sources")
    def list_rate_sources() -> list[dict[str, Any]]:
        with closing(connect_database(database_path)) as connection:
            rows = connection.execute(
                "SELECT * FROM rate_sources ORDER BY created_at DESC"
            ).fetchall()
        return [row_to_dict(row) for row in rows]

    @application.post("/rate-entries", status_code=201)
    def create_rate_entry(payload: RateEntryCreate) -> dict[str, Any]:
        entry_id = str(uuid.uuid4())
        with closing(connect_database(database_path)) as connection:
            if connection.execute(
                "SELECT id FROM rate_sources WHERE id = ?", (payload.source_id,)
            ).fetchone() is None:
                raise HTTPException(status_code=404, detail="Rate source not found")
            if payload.activity_id is not None and connection.execute(
                "SELECT id FROM activities WHERE id = ?", (payload.activity_id,)
            ).fetchone() is None:
                raise HTTPException(status_code=404, detail="Activity not found")
            connection.execute(
                """
                INSERT INTO rate_entries
                (id, source_id, activity_id, description, unit, rate, currency, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry_id,
                    payload.source_id,
                    payload.activity_id,
                    payload.description.strip(),
                    payload.unit.strip(),
                    payload.rate,
                    payload.currency.strip().upper(),
                    utc_now(),
                ),
            )
            connection.commit()
            row = connection.execute(
                """
                SELECT re.*, rs.name AS source_name, rs.version AS source_version,
                       rs.provenance
                FROM rate_entries re JOIN rate_sources rs ON rs.id = re.source_id
                WHERE re.id = ?
                """,
                (entry_id,),
            ).fetchone()
        return row_to_dict(row)

    @application.get("/rate-entries")
    def list_rate_entries(activity_id: str | None = None) -> list[dict[str, Any]]:
        query = """
            SELECT re.*, rs.name AS source_name, rs.version AS source_version,
                   rs.provenance
            FROM rate_entries re JOIN rate_sources rs ON rs.id = re.source_id
        """
        parameters: tuple[str, ...] = ()
        if activity_id is not None:
            query += " WHERE re.activity_id = ?"
            parameters = (activity_id,)
        query += " ORDER BY re.description"
        with closing(connect_database(database_path)) as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [row_to_dict(row) for row in rows]

    def rate_candidates(item: sqlite3.Row) -> list[dict[str, Any]]:
        with closing(connect_database(database_path)) as connection:
            entries = connection.execute(
                """
                SELECT re.*, a.name AS activity_name, rs.name AS source_name,
                       rs.version AS source_version, rs.provenance
                FROM rate_entries re
                LEFT JOIN activities a ON a.id = re.activity_id
                JOIN rate_sources rs ON rs.id = re.source_id
                """
            ).fetchall()
        candidates = []
        item_description = item["description"].strip().lower()
        item_unit = canonical_unit(item["unit"])
        for entry in entries:
            if canonical_unit(entry["unit"]) != item_unit:
                continue
            description_score = SequenceMatcher(
                None, item_description, entry["description"].strip().lower()
            ).ratio()
            activity_score = (
                1.0 if entry["activity_id"] == item["activity_id"] else 0.0
            )
            score = 0.8 * activity_score + 0.2 * description_score
            candidates.append(
                {
                    "rate_entry_id": entry["id"],
                    "description": entry["description"],
                    "unit": entry["unit"],
                    "rate": entry["rate"],
                    "currency": entry["currency"],
                    "score": round(score, 6),
                    "explanation": (
                        "Exact activity and compatible unit"
                        if activity_score == 1
                        else f"Description similarity {description_score:.2f}; compatible unit"
                    ),
                    "source": {
                        "id": entry["source_id"],
                        "name": entry["source_name"],
                        "version": entry["source_version"],
                        "provenance": entry["provenance"],
                    },
                }
            )
        return sorted(candidates, key=lambda candidate: candidate["score"], reverse=True)

    def matched_rate(item_id: str) -> dict[str, Any] | None:
        with closing(connect_database(database_path)) as connection:
            row = connection.execute(
                """
                SELECT bir.*, re.rate, re.unit, re.currency, re.description,
                       rs.name AS source_name, rs.version AS source_version,
                       rs.provenance
                FROM boq_item_rates bir
                JOIN rate_entries re ON re.id = bir.rate_entry_id
                JOIN rate_sources rs ON rs.id = re.source_id
                WHERE bir.boq_item_id = ?
                """,
                (item_id,),
            ).fetchone()
        return row_to_dict(row) if row is not None else None

    @application.post("/boq/{boq_id}/rate-matches")
    def match_boq_rates(boq_id: str) -> dict[str, Any]:
        boq = get_boq(boq_id)
        results = []
        with closing(connect_database(database_path)) as connection:
            for item in boq["items"]:
                candidates = rate_candidates(
                    connection.execute(
                        "SELECT * FROM boq_items WHERE id = ?", (item["id"],)
                    ).fetchone()
                )
                if not candidates:
                    results.append(
                        {
                            "boq_item_id": item["id"],
                            "status": "unmatched",
                            "candidates": [],
                        }
                    )
                    continue
                best = candidates[0]
                status = "matched" if best["score"] >= 0.8 else "rejected"
                connection.execute(
                    """
                    INSERT INTO boq_item_rates
                    (id, boq_item_id, rate_entry_id, match_status, confidence,
                     explanation, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(boq_item_id) DO UPDATE SET
                        rate_entry_id = excluded.rate_entry_id,
                        match_status = excluded.match_status,
                        confidence = excluded.confidence,
                        explanation = excluded.explanation,
                        created_at = excluded.created_at
                    """,
                    (
                        str(uuid.uuid4()),
                        item["id"],
                        best["rate_entry_id"],
                        status,
                        best["score"],
                        best["explanation"],
                        utc_now(),
                    ),
                )
                results.append(
                    {
                        "boq_item_id": item["id"],
                        "status": status,
                        "selected": best,
                        "candidates": candidates,
                    }
                )
            connection.commit()
        return {"boq_id": boq_id, "matches": results}

    @application.post("/boq-items/{item_id}/rate-match")
    def correct_boq_rate(
        item_id: str, payload: RateMatchCorrection
    ) -> dict[str, Any]:
        with closing(connect_database(database_path)) as connection:
            item = connection.execute(
                "SELECT * FROM boq_items WHERE id = ?", (item_id,)
            ).fetchone()
            entry = connection.execute(
                "SELECT * FROM rate_entries WHERE id = ?", (payload.rate_entry_id,)
            ).fetchone()
            if item is None:
                raise HTTPException(status_code=404, detail="BOQ item not found")
            if entry is None:
                raise HTTPException(status_code=404, detail="Rate entry not found")
            if canonical_unit(item["unit"]) != canonical_unit(entry["unit"]):
                raise HTTPException(status_code=422, detail="Rate unit does not match BOQ unit")
            connection.execute(
                """
                INSERT INTO boq_item_rates
                (id, boq_item_id, rate_entry_id, match_status, confidence,
                 explanation, created_at)
                VALUES (?, ?, ?, 'manual', 1, ?, ?)
                ON CONFLICT(boq_item_id) DO UPDATE SET
                    rate_entry_id = excluded.rate_entry_id,
                    match_status = 'manual', confidence = 1,
                    explanation = excluded.explanation,
                    created_at = excluded.created_at
                """,
                (
                    str(uuid.uuid4()),
                    item_id,
                    payload.rate_entry_id,
                    "Manually selected by user",
                    utc_now(),
                ),
            )
            connection.commit()
        return matched_rate(item_id) or {}

    @application.get("/boq/{boq_id}/estimate")
    def estimate_boq(boq_id: str) -> dict[str, Any]:
        boq = get_boq(boq_id)
        lines = []
        total = 0.0
        currency: str | None = None
        for item in boq["items"]:
            match = matched_rate(item["id"])
            if match is None or match["match_status"] == "rejected":
                lines.append({"boq_item_id": item["id"], "status": "unmatched"})
                continue
            if currency is None:
                currency = match["currency"]
            if match["currency"] != currency:
                raise HTTPException(
                    status_code=422,
                    detail="Matched rates use multiple currencies",
                )
            amount = item["quantity"] * match["rate"]
            total += amount
            lines.append(
                {
                    "boq_item_id": item["id"],
                    "status": match["match_status"],
                    "quantity": item["quantity"],
                    "unit": item["unit"],
                    "rate": match["rate"],
                    "currency": match["currency"],
                    "amount": amount,
                    "confidence": match["confidence"],
                    "explanation": match["explanation"],
                    "provenance": {
                        "source_name": match["source_name"],
                        "source_version": match["source_version"],
                        "provenance": match["provenance"],
                    },
                }
            )
        return {
            "boq_id": boq_id,
            "currency": currency,
            "total": total,
            "lines": lines,
        }

    @application.post("/projects/{project_id}/assistant/query")
    def assistant_query(
        project_id: str, payload: AssistantQuery
    ) -> dict[str, Any]:
        project_or_404(project_id)
        evidence = retrieve_project_evidence(project_id, payload.question)
        activities = normalized_activity_suggestions(project_id, payload.question)
        provider: ConstructionModelProvider = RuleBasedConstructionProvider()
        return {
            "question": payload.question,
            "answer": provider.answer(payload.question, evidence),
            "evidence": evidence,
            "activity_suggestions": activities,
            "boq_suggestions": [
                {
                    "activity_id": activity["activity_id"],
                    "description": activity["name"],
                    "unit": activity["unit"],
                    "status": "draft_only",
                    "explanation": activity["explanation"],
                }
                for activity in activities[:3]
            ],
            "bom_suggestions": [],
            "missing_information": assistant_missing_information(
                payload.question, evidence, activities
            ),
            "provider": "rule-based-baseline",
        }

    @application.post("/projects/{project_id}/assistant/extract")
    def assistant_extract(
        project_id: str, payload: AssistantExtractionRequest
    ) -> dict[str, Any]:
        project_or_404(project_id)
        document = document_or_404(payload.document_id)
        if document["project_id"] != project_id:
            raise HTTPException(
                status_code=404, detail="Document does not belong to project"
            )
        pdf = open_pdf(payload.document_id)
        try:
            pages = (
                [page_or_404(pdf, payload.page_number)]
                if payload.page_number is not None
                else list(pdf)
            )
            extracted: list[dict[str, Any]] = []
            for page_number, page in enumerate(pages):
                text = " ".join(page.get_text().split())
                dimensions = [
                    {
                        "value": float(value),
                        "unit": unit.lower(),
                        "raw": match,
                    }
                    for match, value, unit in re.findall(
                        r"(\b(\d+(?:\.\d+)?)\s*(mm|cm|m|ft|in)\b)",
                        text,
                        flags=re.IGNORECASE,
                    )
                ]
                if text or dimensions:
                    actual_page = (
                        payload.page_number
                        if payload.page_number is not None
                        else page_number
                    )
                    extracted.append(
                        {
                            "document_id": payload.document_id,
                            "page_number": actual_page,
                            "text": text,
                            "dimensions": dimensions,
                            "evidence": {
                                "document_name": document["original_filename"],
                                "page_number": actual_page,
                            },
                        }
                    )
        finally:
            pdf.close()
        return {
            "document_id": payload.document_id,
            "pages": extracted,
            "missing_information": (
                [] if extracted else ["Readable construction text or dimensions"]
            ),
            "status": "draft_only",
        }

    @application.post("/projects/{project_id}/assistant/evaluate")
    def evaluate_assistant(
        project_id: str, payload: AssistantEvaluationRequest
    ) -> dict[str, Any]:
        project_or_404(project_id)
        results = []
        for case in payload.cases:
            response = assistant_query(project_id, AssistantQuery(question=case.question))
            answer = response["answer"].lower()
            matched_terms = [
                term for term in case.expected_terms if term.lower() in answer
            ]
            results.append(
                {
                    "question": case.question,
                    "matched_terms": matched_terms,
                    "expected_terms": case.expected_terms,
                    "passed": len(matched_terms) == len(case.expected_terms),
                }
            )
        passed = sum(1 for result in results if result["passed"])
        return {
            "provider": "rule-based-baseline",
            "case_count": len(results),
            "passed_count": passed,
            "accuracy": passed / len(results),
            "results": results,
        }

    @application.post("/documents/{document_id}/drawing-candidates", status_code=201)
    def create_drawing_candidates(
        document_id: str, page_number: int | None = None
    ) -> dict[str, Any]:
        document = document_or_404(document_id)
        pdf = open_pdf(document_id)
        try:
            page_numbers = (
                [page_number]
                if page_number is not None
                else list(range(len(pdf)))
            )
            candidates: list[dict[str, Any]] = []
            with closing(connect_database(database_path)) as connection:
                for selected_page in page_numbers:
                    page = page_or_404(pdf, selected_page)
                    detected = detect_drawing_candidates(
                        document_id, selected_page, page
                    )
                    connection.execute(
                        """
                        DELETE FROM drawing_candidates
                        WHERE document_id = ? AND page_number = ?
                        """,
                        (document_id, selected_page),
                    )
                    for candidate in detected:
                        candidate_id = str(uuid.uuid4())
                        timestamp = utc_now()
                        connection.execute(
                            """
                            INSERT INTO drawing_candidates
                            (id, document_id, page_number, candidate_type, label, value,
                             unit, geometry_json, evidence_json, confidence,
                             review_status, created_at, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                            """,
                            (
                                candidate_id,
                                document_id,
                                selected_page,
                                candidate["candidate_type"],
                                candidate["label"],
                                candidate["value"],
                                candidate["unit"],
                                json.dumps(candidate["geometry"]),
                                json.dumps(candidate["evidence"]),
                                candidate["confidence"],
                                timestamp,
                                timestamp,
                            ),
                        )
                        candidates.append(
                            {
                                "id": candidate_id,
                                "document_id": document_id,
                                "page_number": selected_page,
                                **candidate,
                                "review_status": "pending",
                            }
                        )
                connection.commit()
        finally:
            pdf.close()
        return {
            "document_id": document["id"],
            "candidates": candidates,
            "status": "pending_review",
        }

    @application.get("/documents/{document_id}/drawing-candidates")
    def list_drawing_candidates(document_id: str) -> list[dict[str, Any]]:
        document_or_404(document_id)
        with closing(connect_database(database_path)) as connection:
            rows = connection.execute(
                """
                SELECT * FROM drawing_candidates
                WHERE document_id = ?
                ORDER BY page_number, created_at
                """,
                (document_id,),
            ).fetchall()
        results = []
        for row in rows:
            result = row_to_dict(row)
            result["geometry"] = json.loads(result.pop("geometry_json"))
            result["evidence"] = json.loads(result.pop("evidence_json"))
            results.append(result)
        return results

    @application.post("/drawing-candidates/{candidate_id}/review")
    def review_drawing_candidate(
        candidate_id: str, payload: DrawingCandidateReview
    ) -> dict[str, Any]:
        if payload.review_status not in {"pending", "accepted", "rejected"}:
            raise HTTPException(status_code=422, detail="Invalid candidate review status")
        with closing(connect_database(database_path)) as connection:
            cursor = connection.execute(
                """
                UPDATE drawing_candidates
                SET review_status = ?, updated_at = ?
                WHERE id = ?
                """,
                (payload.review_status, utc_now(), candidate_id),
            )
            if cursor.rowcount == 0:
                raise HTTPException(status_code=404, detail="Drawing candidate not found")
            connection.commit()
            row = connection.execute(
                "SELECT * FROM drawing_candidates WHERE id = ?", (candidate_id,)
            ).fetchone()
        result = row_to_dict(row)
        result["geometry"] = json.loads(result.pop("geometry_json"))
        result["evidence"] = json.loads(result.pop("evidence_json"))
        return result

    @application.post("/projects/{project_id}/drawing-candidates/evaluate")
    def evaluate_drawing_candidates(
        project_id: str, payload: DrawingEvaluationRequest
    ) -> dict[str, Any]:
        project_or_404(project_id)
        expected = {label.lower() for label in payload.expected_labels}
        with closing(connect_database(database_path)) as connection:
            rows = connection.execute(
                """
                SELECT dc.label
                FROM drawing_candidates dc
                JOIN documents d ON d.id = dc.document_id
                WHERE d.project_id = ? AND dc.review_status = 'accepted'
                """,
                (project_id,),
            ).fetchall()
        predicted = {row["label"].lower() for row in rows}
        matched = sorted(expected & predicted)
        return {
            "expected_labels": sorted(expected),
            "accepted_labels": sorted(predicted),
            "matched_labels": matched,
            "recall": len(matched) / len(expected),
            "status": "baseline_evaluation",
        }

    @application.post("/assistant/datasets", status_code=201)
    def create_assistant_dataset(
        payload: AssistantDatasetCreate,
    ) -> dict[str, Any]:
        dataset_id = str(uuid.uuid4())
        try:
            with closing(connect_database(database_path)) as connection:
                connection.execute(
                    """
                    INSERT INTO assistant_datasets
                    (id, name, version, description, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        dataset_id,
                        payload.name.strip(),
                        payload.version.strip(),
                        payload.description.strip(),
                        utc_now(),
                    ),
                )
                connection.commit()
                row = connection.execute(
                    "SELECT * FROM assistant_datasets WHERE id = ?",
                    (dataset_id,),
                ).fetchone()
        except sqlite3.IntegrityError as error:
            raise HTTPException(
                status_code=409, detail="Dataset name and version already exist"
            ) from error
        return row_to_dict(row)

    @application.post("/assistant/datasets/{dataset_id}/cases", status_code=201)
    def add_assistant_dataset_case(
        dataset_id: str, payload: AssistantDatasetCaseCreate
    ) -> dict[str, Any]:
        case_id = str(uuid.uuid4())
        with closing(connect_database(database_path)) as connection:
            if connection.execute(
                "SELECT id FROM assistant_datasets WHERE id = ?", (dataset_id,)
            ).fetchone() is None:
                raise HTTPException(status_code=404, detail="Assistant dataset not found")
            connection.execute(
                """
                INSERT INTO assistant_dataset_cases
                (id, dataset_id, question, context, expected_terms_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    case_id,
                    dataset_id,
                    payload.question.strip(),
                    payload.context.strip(),
                    json.dumps(payload.expected_terms),
                    utc_now(),
                ),
            )
            connection.commit()
            row = connection.execute(
                "SELECT * FROM assistant_dataset_cases WHERE id = ?", (case_id,)
            ).fetchone()
        result = row_to_dict(row)
        result["expected_terms"] = json.loads(result.pop("expected_terms_json"))
        return result

    @application.get("/assistant/datasets/{dataset_id}")
    def get_assistant_dataset(dataset_id: str) -> dict[str, Any]:
        with closing(connect_database(database_path)) as connection:
            dataset = connection.execute(
                "SELECT * FROM assistant_datasets WHERE id = ?", (dataset_id,)
            ).fetchone()
            if dataset is None:
                raise HTTPException(status_code=404, detail="Assistant dataset not found")
            cases = connection.execute(
                """
                SELECT * FROM assistant_dataset_cases
                WHERE dataset_id = ? ORDER BY created_at
                """,
                (dataset_id,),
            ).fetchall()
        result = row_to_dict(dataset)
        result["cases"] = []
        for case in cases:
            item = row_to_dict(case)
            item["expected_terms"] = json.loads(item.pop("expected_terms_json"))
            result["cases"].append(item)
        return result

    @application.post("/assistant/models", status_code=201)
    def register_assistant_model(
        payload: AssistantModelCreate,
    ) -> dict[str, Any]:
        model_id = str(uuid.uuid4())
        try:
            with closing(connect_database(database_path)) as connection:
                connection.execute(
                    """
                    INSERT INTO assistant_models
                    (id, name, version, provider, artifact_uri, notes, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        model_id,
                        payload.name.strip(),
                        payload.version.strip(),
                        payload.provider.strip(),
                        payload.artifact_uri,
                        payload.notes.strip(),
                        utc_now(),
                    ),
                )
                connection.commit()
                row = connection.execute(
                    "SELECT * FROM assistant_models WHERE id = ?", (model_id,)
                ).fetchone()
        except sqlite3.IntegrityError as error:
            raise HTTPException(
                status_code=409, detail="Model name and version already exist"
            ) from error
        return row_to_dict(row)

    @application.post("/assistant/datasets/{dataset_id}/evaluate")
    def evaluate_assistant_dataset(
        dataset_id: str, model_id: str
    ) -> dict[str, Any]:
        with closing(connect_database(database_path)) as connection:
            dataset = connection.execute(
                "SELECT * FROM assistant_datasets WHERE id = ?", (dataset_id,)
            ).fetchone()
            model = connection.execute(
                "SELECT * FROM assistant_models WHERE id = ?", (model_id,)
            ).fetchone()
            cases = connection.execute(
                """
                SELECT question, context, expected_terms_json
                FROM assistant_dataset_cases
                WHERE dataset_id = ? ORDER BY created_at
                """,
                (dataset_id,),
            ).fetchall()
        if dataset is None:
            raise HTTPException(status_code=404, detail="Assistant dataset not found")
        if model is None:
            raise HTTPException(status_code=404, detail="Assistant model not found")
        if not cases:
            raise HTTPException(status_code=409, detail="Assistant dataset has no cases")

        provider: ConstructionModelProvider = RuleBasedConstructionProvider()
        results = []
        for case in cases:
            context = (
                [{"text": case["context"]}]
                if case["context"]
                else []
            )
            answer = provider.answer(case["question"], context).lower()
            expected_terms = json.loads(case["expected_terms_json"])
            matched_terms = [term for term in expected_terms if term.lower() in answer]
            results.append(
                {
                    "question": case["question"],
                    "expected_terms": expected_terms,
                    "matched_terms": matched_terms,
                    "passed": len(matched_terms) == len(expected_terms),
                }
            )
        passed_count = sum(1 for result in results if result["passed"])
        accuracy = passed_count / len(results)
        evaluation_id = str(uuid.uuid4())
        with closing(connect_database(database_path)) as connection:
            connection.execute(
                """
                INSERT INTO assistant_evaluations
                (id, dataset_id, model_id, case_count, passed_count, accuracy,
                 results_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    evaluation_id,
                    dataset_id,
                    model_id,
                    len(results),
                    passed_count,
                    accuracy,
                    json.dumps(results),
                    utc_now(),
                ),
            )
            connection.commit()
        return {
            "id": evaluation_id,
            "dataset": {
                "id": dataset["id"],
                "name": dataset["name"],
                "version": dataset["version"],
            },
            "model": row_to_dict(model),
            "case_count": len(results),
            "passed_count": passed_count,
            "accuracy": accuracy,
            "results": results,
            "comparison": {
                "baseline": True,
                "improvement_claimed": False,
                "note": "Register and evaluate a distinct provider before claiming improvement",
            },
        }

    @application.post("/projects/{project_id}/planning", status_code=201)
    def create_planning_activities(
        project_id: str, payload: PlanningCreate
    ) -> dict[str, Any]:
        project_or_404(project_id)
        boq = get_boq(payload.boq_id)
        if boq["project_id"] != project_id:
                raise HTTPException(status_code=404, detail="BOQ does not belong to project")
        if boq["status"] != "approved":
                raise HTTPException(status_code=409, detail="BOQ must be approved for planning")
        activities = []
        with closing(connect_database(database_path)) as connection:
                for item in boq["items"]:
                    activity_id = str(uuid.uuid4())
                    connection.execute(
                        """
                        INSERT INTO schedule_activities
                        (id, project_id, boq_item_id, name, quantity, unit, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            activity_id,
                            project_id,
                            item["id"],
                            item["description"],
                            item["quantity"],
                            item["unit"],
                            utc_now(),
                        ),
                    )
                    activities.append(
                        {
                            "id": activity_id,
                            "project_id": project_id,
                            "boq_item_id": item["id"],
                            "name": item["description"],
                            "quantity": item["quantity"],
                            "unit": item["unit"],
                            "status": "planned",
                        }
                    )
                connection.commit()
        return {"project_id": project_id, "boq_id": payload.boq_id, "activities": activities}

    @application.get("/projects/{project_id}/planning")
    def list_planning_activities(project_id: str) -> list[dict[str, Any]]:
        project_or_404(project_id)
        with closing(connect_database(database_path)) as connection:
                rows = connection.execute(
                    "SELECT * FROM schedule_activities WHERE project_id = ? ORDER BY created_at",
                    (project_id,),
                ).fetchall()
        return [row_to_dict(row) for row in rows]

    @application.post("/projects/{project_id}/planning/dependencies", status_code=201)
    def create_schedule_dependency(
        project_id: str, payload: ScheduleDependencyCreate
    ) -> dict[str, Any]:
        project_or_404(project_id)
        dependency_id = str(uuid.uuid4())
        try:
                with closing(connect_database(database_path)) as connection:
                    activities = connection.execute(
                        """
                        SELECT id FROM schedule_activities
                        WHERE project_id = ? AND id IN (?, ?)
                        """,
                        (project_id, payload.predecessor_id, payload.successor_id),
                    ).fetchall()
                    if len(activities) != 2:
                        raise HTTPException(status_code=404, detail="Schedule activity not found")
                    connection.execute(
                        """
                        INSERT INTO schedule_dependencies
                        (id, predecessor_id, successor_id, dependency_type)
                        VALUES (?, ?, ?, ?)
                        """,
                        (
                            dependency_id,
                            payload.predecessor_id,
                            payload.successor_id,
                            payload.dependency_type.strip(),
                        ),
                    )
                    connection.commit()
                    row = connection.execute(
                        "SELECT * FROM schedule_dependencies WHERE id = ?",
                        (dependency_id,),
                    ).fetchone()
        except sqlite3.IntegrityError as error:
                raise HTTPException(status_code=409, detail="Dependency already exists") from error
        return row_to_dict(row)

    @application.post("/projects/{project_id}/procurement/from-bom", status_code=201)
    def create_procurement_requests(
        project_id: str, payload: BomDraftCreate
    ) -> dict[str, Any]:
        project_or_404(project_id)
        bom = get_bom(payload.boq_id)
        if bom["project_id"] != project_id:
                raise HTTPException(status_code=404, detail="BOM does not belong to project")
        requests = []
        with closing(connect_database(database_path)) as connection:
                for item in bom["items"]:
                    if item["quantity"] <= 0:
                        continue
                    request_id = str(uuid.uuid4())
                    connection.execute(
                        """
                        INSERT INTO procurement_requests
                        (id, project_id, bom_id, material_id, quantity, unit, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            request_id,
                            project_id,
                            bom["id"],
                            item["material_id"],
                            item["quantity"],
                            item["unit"],
                            utc_now(),
                        ),
                    )
                    requests.append(
                        {
                            "id": request_id,
                            "project_id": project_id,
                            "bom_id": bom["id"],
                            "material_id": item["material_id"],
                            "quantity": item["quantity"],
                            "unit": item["unit"],
                            "status": "requested",
                        }
                    )
                connection.commit()
        return {"project_id": project_id, "bom_id": bom["id"], "requests": requests}

    @application.get("/projects/{project_id}/procurement")
    def list_procurement_requests(project_id: str) -> list[dict[str, Any]]:
        project_or_404(project_id)
        with closing(connect_database(database_path)) as connection:
                rows = connection.execute(
                    """
                    SELECT pr.*, m.name AS material_name
                    FROM procurement_requests pr JOIN materials m ON m.id = pr.material_id
                    WHERE pr.project_id = ? ORDER BY pr.created_at
                    """,
                    (project_id,),
                ).fetchall()
        return [row_to_dict(row) for row in rows]

    @application.post("/procurement/{request_id}/quotations", status_code=201)
    def add_supplier_quotation(
        request_id: str, payload: QuotationCreate
    ) -> dict[str, Any]:
        quotation_id = str(uuid.uuid4())
        with closing(connect_database(database_path)) as connection:
                if connection.execute(
                    "SELECT id FROM procurement_requests WHERE id = ?", (request_id,)
                ).fetchone() is None:
                    raise HTTPException(status_code=404, detail="Procurement request not found")
                connection.execute(
                    """
                    INSERT INTO supplier_quotations
                    (id, procurement_request_id, supplier_name, unit_rate, currency,
                     validity_note, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        quotation_id,
                        request_id,
                        payload.supplier_name.strip(),
                        payload.unit_rate,
                        payload.currency.strip().upper(),
                        payload.validity_note.strip(),
                        utc_now(),
                    ),
                )
                connection.execute(
                    "UPDATE procurement_requests SET status = 'quoted' WHERE id = ?",
                    (request_id,),
                )
                connection.commit()
                row = connection.execute(
                    "SELECT * FROM supplier_quotations WHERE id = ?", (quotation_id,)
                ).fetchone()
        return row_to_dict(row)

    @application.post("/procurement/{request_id}/purchase-orders", status_code=201)
    def create_purchase_order(
        request_id: str, payload: PurchaseOrderCreate
    ) -> dict[str, Any]:
        order_id = str(uuid.uuid4())
        with closing(connect_database(database_path)) as connection:
                request = connection.execute(
                    "SELECT * FROM procurement_requests WHERE id = ?", (request_id,)
                ).fetchone()
                quotation = connection.execute(
                    "SELECT * FROM supplier_quotations WHERE id = ?", (payload.quotation_id,)
                ).fetchone()
                if request is None:
                    raise HTTPException(status_code=404, detail="Procurement request not found")
                if quotation is None or quotation["procurement_request_id"] != request_id:
                    raise HTTPException(status_code=404, detail="Quotation not found for request")
                if payload.quantity > request["quantity"]:
                    raise HTTPException(status_code=422, detail="Order exceeds requested quantity")
                connection.execute(
                    """
                    INSERT INTO purchase_orders
                    (id, project_id, procurement_request_id, quotation_id, quantity, unit, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        order_id,
                        request["project_id"],
                        request_id,
                        payload.quotation_id,
                        payload.quantity,
                        request["unit"],
                        utc_now(),
                    ),
                )
                connection.execute(
                    "UPDATE procurement_requests SET status = 'ordered' WHERE id = ?",
                    (request_id,),
                )
                connection.commit()
                row = connection.execute(
                    "SELECT * FROM purchase_orders WHERE id = ?", (order_id,)
                ).fetchone()
        return row_to_dict(row)

    @application.post("/projects/{project_id}/inventory-transactions", status_code=201)
    def create_inventory_transaction(
        project_id: str, payload: InventoryTransactionCreate
    ) -> dict[str, Any]:
        project_or_404(project_id)
        if payload.transaction_type not in {"receipt", "issue", "adjustment"}:
                raise HTTPException(status_code=422, detail="Invalid inventory transaction type")
        if payload.transaction_type == "receipt" and payload.quantity <= 0:
                raise HTTPException(status_code=422, detail="Receipt quantity must be positive")
        with closing(connect_database(database_path)) as connection:
                material = connection.execute(
                    "SELECT * FROM materials WHERE id = ?", (payload.material_id,)
                ).fetchone()
                if material is None:
                    raise HTTPException(status_code=404, detail="Material not found")
                stock_quantity = convert_material_quantity(
                    payload.quantity, payload.unit, material["stock_unit"]
                )
                if payload.purchase_order_id is not None:
                    order = connection.execute(
                        """
                        SELECT id FROM purchase_orders
                        WHERE id = ? AND project_id = ?
                        """,
                        (payload.purchase_order_id, project_id),
                    ).fetchone()
                    if order is None:
                        raise HTTPException(status_code=404, detail="Purchase order not found")
                transaction_id = str(uuid.uuid4())
                sign = 1 if payload.transaction_type != "issue" else -1
                signed_quantity = sign * payload.quantity
                stock_delta = sign * stock_quantity
                connection.execute(
                    """
                    INSERT INTO inventory_transactions
                    (id, project_id, material_id, purchase_order_id, quantity, unit,
                     transaction_type, note, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        transaction_id,
                        project_id,
                        payload.material_id,
                        payload.purchase_order_id,
                        signed_quantity,
                        payload.unit.strip(),
                        payload.transaction_type,
                        payload.note.strip(),
                        utc_now(),
                    ),
                )
                connection.execute(
                    "UPDATE materials SET stock_quantity = stock_quantity + ? WHERE id = ?",
                    (stock_delta, payload.material_id),
                )
                connection.commit()
                row = connection.execute(
                    "SELECT * FROM inventory_transactions WHERE id = ?",
                    (transaction_id,),
                ).fetchone()
        return row_to_dict(row)

    @application.post("/projects/{project_id}/site-reports", status_code=201)
    def create_site_report(
        project_id: str, payload: SiteReportCreate
    ) -> dict[str, Any]:
        project_or_404(project_id)
        report_id = str(uuid.uuid4())
        try:
                with closing(connect_database(database_path)) as connection:
                    connection.execute(
                        """
                        INSERT INTO site_reports
                        (id, project_id, report_date, notes, created_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (report_id, project_id, payload.report_date, payload.notes.strip(), utc_now()),
                    )
                    connection.commit()
                    row = connection.execute(
                        "SELECT * FROM site_reports WHERE id = ?", (report_id,)
                    ).fetchone()
        except sqlite3.IntegrityError as error:
                raise HTTPException(status_code=409, detail="Site report date already exists") from error
        result = row_to_dict(row)
        result["actual_quantities"] = []
        return result

    @application.post("/site-reports/{report_id}/actual-quantities", status_code=201)
    def record_actual_quantity(
        report_id: str, payload: ActualQuantityCreate
    ) -> dict[str, Any]:
        actual_id = str(uuid.uuid4())
        with closing(connect_database(database_path)) as connection:
                report = connection.execute(
                    "SELECT * FROM site_reports WHERE id = ?", (report_id,)
                ).fetchone()
                activity = connection.execute(
                    "SELECT * FROM schedule_activities WHERE id = ?",
                    (payload.schedule_activity_id,),
                ).fetchone()
                if report is None:
                    raise HTTPException(status_code=404, detail="Site report not found")
                if activity is None or activity["project_id"] != report["project_id"]:
                    raise HTTPException(status_code=404, detail="Schedule activity not found")
                if canonical_unit(payload.unit) != canonical_unit(activity["unit"]):
                    raise HTTPException(status_code=422, detail="Actual quantity unit does not match planned unit")
                connection.execute(
                    """
                    INSERT INTO actual_quantities
                    (id, site_report_id, schedule_activity_id, quantity, unit, note, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        actual_id,
                        report_id,
                        payload.schedule_activity_id,
                        payload.quantity,
                        payload.unit.strip(),
                        payload.note.strip(),
                        utc_now(),
                    ),
                )
                connection.commit()
                row = connection.execute(
                    "SELECT * FROM actual_quantities WHERE id = ?", (actual_id,)
                ).fetchone()
        return row_to_dict(row)

    @application.get("/projects/{project_id}/progress")
    def project_progress(project_id: str) -> dict[str, Any]:
        project_or_404(project_id)
        with closing(connect_database(database_path)) as connection:
                rows = connection.execute(
                    """
                    SELECT sa.id, sa.name, sa.quantity AS planned_quantity, sa.unit,
                           COALESCE(SUM(aq.quantity), 0) AS actual_quantity
                    FROM schedule_activities sa
                    LEFT JOIN actual_quantities aq ON aq.schedule_activity_id = sa.id
                    WHERE sa.project_id = ?
                    GROUP BY sa.id
                    ORDER BY sa.created_at
                    """,
                    (project_id,),
                ).fetchall()
        activities = []
        for row in rows:
                item = row_to_dict(row)
                planned = item["planned_quantity"]
                item["completion_ratio"] = (
                    min(item["actual_quantity"] / planned, 1.0) if planned else 0.0
                )
                activities.append(item)
        return {"project_id": project_id, "activities": activities}

    @application.post("/projects/{project_id}/quality-inspections", status_code=201)
    def create_quality_inspection(
        project_id: str, payload: QualityInspectionCreate
    ) -> dict[str, Any]:
        project_or_404(project_id)
        inspection_id = str(uuid.uuid4())
        if payload.status not in {"passed", "failed", "pending"}:
                raise HTTPException(status_code=422, detail="Invalid inspection status")
        with closing(connect_database(database_path)) as connection:
                if payload.schedule_activity_id is not None:
                    activity = connection.execute(
                        """
                        SELECT id FROM schedule_activities
                        WHERE id = ? AND project_id = ?
                        """,
                        (payload.schedule_activity_id, project_id),
                    ).fetchone()
                    if activity is None:
                        raise HTTPException(status_code=404, detail="Schedule activity not found")
                connection.execute(
                    """
                    INSERT INTO quality_inspections
                    (id, project_id, schedule_activity_id, status, notes, inspected_at, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        inspection_id,
                        project_id,
                        payload.schedule_activity_id,
                        payload.status,
                        payload.notes.strip(),
                        payload.inspected_at,
                        utc_now(),
                    ),
                )
                connection.commit()
                row = connection.execute(
                    "SELECT * FROM quality_inspections WHERE id = ?", (inspection_id,)
                ).fetchone()
        return row_to_dict(row)

    @application.post("/projects/{project_id}/defects", status_code=201)
    def create_defect(project_id: str, payload: DefectCreate) -> dict[str, Any]:
        project_or_404(project_id)
        defect_id = str(uuid.uuid4())
        with closing(connect_database(database_path)) as connection:
                if payload.inspection_id is not None:
                    inspection = connection.execute(
                        """
                        SELECT id FROM quality_inspections
                        WHERE id = ? AND project_id = ?
                        """,
                        (payload.inspection_id, project_id),
                    ).fetchone()
                    if inspection is None:
                        raise HTTPException(status_code=404, detail="Inspection not found")
                connection.execute(
                    """
                    INSERT INTO defects
                    (id, project_id, inspection_id, title, description, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        defect_id,
                        project_id,
                        payload.inspection_id,
                        payload.title.strip(),
                        payload.description.strip(),
                        utc_now(),
                    ),
                )
                connection.commit()
                row = connection.execute(
                    "SELECT * FROM defects WHERE id = ?", (defect_id,)
                ).fetchone()
        return row_to_dict(row)

    @application.post("/projects/{project_id}/changes", status_code=201)
    def create_change_record(
        project_id: str, payload: ChangeRecordCreate
    ) -> dict[str, Any]:
        project_or_404(project_id)
        change_id = str(uuid.uuid4())
        with closing(connect_database(database_path)) as connection:
                if payload.boq_id is not None and connection.execute(
                    "SELECT id FROM boqs WHERE id = ? AND project_id = ?",
                    (payload.boq_id, project_id),
                ).fetchone() is None:
                    raise HTTPException(status_code=404, detail="BOQ not found")
                connection.execute(
                    """
                    INSERT INTO change_records
                    (id, project_id, boq_id, title, description, impact_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        change_id,
                        project_id,
                        payload.boq_id,
                        payload.title.strip(),
                        payload.description.strip(),
                        json.dumps(payload.impact),
                        utc_now(),
                    ),
                )
                connection.commit()
                row = connection.execute(
                    "SELECT * FROM change_records WHERE id = ?", (change_id,)
                ).fetchone()
        result = row_to_dict(row)
        result["impact"] = json.loads(result.pop("impact_json"))
        return result

    @application.post("/projects", status_code=201)
    def create_project(payload: ProjectCreate) -> dict[str, Any]:
        if not payload.name.strip():
            raise HTTPException(status_code=422, detail="Project name cannot be blank")
        project_id = str(uuid.uuid4())
        timestamp = utc_now()
        with closing(connect_database(database_path)) as connection:
            connection.execute(
                """
                INSERT INTO projects (id, name, description, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    project_id,
                    payload.name.strip(),
                    payload.description,
                    timestamp,
                    timestamp,
                ),
            )
            connection.commit()
        return project_or_404(project_id)

    @application.get("/projects")
    def list_projects() -> list[dict[str, Any]]:
        with closing(connect_database(database_path)) as connection:
            rows = connection.execute(
                "SELECT * FROM projects ORDER BY created_at DESC"
            ).fetchall()
        return [row_to_dict(row) for row in rows]

    @application.get("/projects/{project_id}")
    def get_project(project_id: str) -> dict[str, Any]:
        project = project_or_404(project_id)
        with closing(connect_database(database_path)) as connection:
            document_count = connection.execute(
                "SELECT COUNT(*) FROM documents WHERE project_id = ?", (project_id,)
            ).fetchone()[0]
        project["document_count"] = document_count
        return project

    @application.post("/projects/{project_id}/documents", status_code=201)
    async def upload_document(
        project_id: str, file: UploadFile = File(...)
    ) -> dict[str, Any]:
        project_or_404(project_id)
        original_filename = Path(file.filename or "").name
        if not original_filename:
            raise HTTPException(status_code=400, detail="A filename is required")

        content = await file.read(MAX_DOCUMENT_BYTES + 1)
        if len(content) > MAX_DOCUMENT_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"Document exceeds {MAX_DOCUMENT_BYTES} byte limit",
            )

        document_id = str(uuid.uuid4())
        stored_filename = f"{document_id}-{secrets.token_hex(8)}"
        stored_path = document_storage_path / stored_filename
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=document_storage_path, delete=False
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            temporary_file.write(content)
        os.replace(temporary_path, stored_path)

        record = (
            document_id,
            project_id,
            original_filename,
            stored_filename,
            file.content_type or "application/octet-stream",
            len(content),
            utc_now(),
        )
        try:
            with closing(connect_database(database_path)) as connection:
                connection.execute(
                    """
                    INSERT INTO documents
                    (id, project_id, original_filename, stored_filename, content_type,
                     size_bytes, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    record,
                )
                connection.commit()
        except sqlite3.Error:
            stored_path.unlink(missing_ok=True)
            raise HTTPException(status_code=500, detail="Document could not be saved")

        return {
            "id": document_id,
            "project_id": project_id,
            "original_filename": original_filename,
            "content_type": record[4],
            "size_bytes": len(content),
            "created_at": record[6],
        }

    @application.get("/documents/{document_id}/pages")
    def list_pages(document_id: str) -> list[dict[str, Any]]:
        pdf = open_pdf(document_id)
        try:
            return [
                {
                    "page_number": index,
                    "width": page.rect.width,
                    "height": page.rect.height,
                    "rotation": page.rotation,
                }
                for index, page in enumerate(pdf)
            ]
        finally:
            pdf.close()

    @application.get("/documents/{document_id}/pages/{page_number}/image")
    def render_page(document_id: str, page_number: int) -> Response:
        pdf = open_pdf(document_id)
        try:
            page = page_or_404(pdf, page_number)
            pixmap = page.get_pixmap(matrix=fitz.Matrix(1.5, 1.5), alpha=False)
            return Response(content=pixmap.tobytes("png"), media_type="image/png")
        finally:
            pdf.close()

    @application.put("/documents/{document_id}/calibration", status_code=201)
    def calibrate_page(
        document_id: str, payload: CalibrationCreate
    ) -> dict[str, Any]:
        pdf = open_pdf(document_id)
        try:
            page_or_404(pdf, payload.page_number)
        finally:
            pdf.close()
        pixel_distance = point_distance(payload.points)
        calibration_id = str(uuid.uuid4())
        timestamp = utc_now()
        unit = payload.unit.strip()
        with closing(connect_database(database_path)) as connection:
            connection.execute(
                """
                INSERT INTO calibrations
                (id, document_id, page_number, pixel_distance, real_distance, unit, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(document_id, page_number) DO UPDATE SET
                    id = excluded.id, pixel_distance = excluded.pixel_distance,
                    real_distance = excluded.real_distance, unit = excluded.unit,
                    created_at = excluded.created_at
                """,
                (
                    calibration_id,
                    document_id,
                    payload.page_number,
                    pixel_distance,
                    payload.real_distance,
                    unit,
                    timestamp,
                ),
            )
            connection.commit()
        return {
            "id": calibration_id,
            "document_id": document_id,
            "page_number": payload.page_number,
            "pixels_per_unit": pixel_distance / payload.real_distance,
            "unit": unit,
        }

    @application.post("/documents/{document_id}/measurements", status_code=201)
    def create_measurement(
        document_id: str, payload: MeasurementCreate
    ) -> dict[str, Any]:
        if payload.measurement_type not in {"line", "rectangle"}:
            raise HTTPException(status_code=422, detail="Unsupported measurement type")
        pdf = open_pdf(document_id)
        try:
            page_or_404(pdf, payload.page_number)
        finally:
            pdf.close()
        pixel_distance = point_distance(payload.points)
        with closing(connect_database(database_path)) as connection:
            calibration = connection.execute(
                """
                SELECT * FROM calibrations
                WHERE document_id = ? AND page_number = ?
                """,
                (document_id, payload.page_number),
            ).fetchone()
        if calibration is None:
            raise HTTPException(
                status_code=409,
                detail="Calibrate the page before creating a measurement",
            )
        scale = calibration["real_distance"] / calibration["pixel_distance"]
        width = abs(payload.points[1][0] - payload.points[0][0]) * scale
        height = abs(payload.points[1][1] - payload.points[0][1]) * scale
        if payload.measurement_type == "line":
            quantity, unit = pixel_distance * scale, calibration["unit"]
        else:
            quantity, unit = width * height, f"{calibration['unit']}2"
        measurement_id = str(uuid.uuid4())
        created_at = utc_now()
        with closing(connect_database(database_path)) as connection:
            connection.execute(
                """
                INSERT INTO measurements
                (id, document_id, page_number, measurement_type, points_json, label,
                 quantity, unit, calibration_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    measurement_id,
                    document_id,
                    payload.page_number,
                    payload.measurement_type,
                    json.dumps(payload.points),
                    payload.label,
                    quantity,
                    unit,
                    calibration["id"],
                    created_at,
                ),
            )
            connection.commit()
        return {
            "id": measurement_id,
            "document_id": document_id,
            "page_number": payload.page_number,
            "measurement_type": payload.measurement_type,
            "points": payload.points,
            "label": payload.label,
            "quantity": quantity,
            "unit": unit,
            "calibration_id": calibration["id"],
            "created_at": created_at,
        }

    @application.get("/documents/{document_id}/measurements")
    def list_measurements(document_id: str) -> list[dict[str, Any]]:
        document_or_404(document_id)
        with closing(connect_database(database_path)) as connection:
            rows = connection.execute(
                """
                SELECT id, document_id, page_number, measurement_type, points_json,
                       label, quantity, unit, calibration_id, review_status, created_at
                FROM measurements WHERE document_id = ? ORDER BY created_at
                """,
                (document_id,),
            ).fetchall()
        measurements = []
        for row in rows:
            item = row_to_dict(row)
            item["points"] = json.loads(item.pop("points_json"))
            measurements.append(item)
        return measurements

    @application.post("/measurements/{measurement_id}/review")
    def review_measurement(
        measurement_id: str, payload: MeasurementReview
    ) -> dict[str, Any]:
        if payload.status not in {"reviewed", "rejected", "pending"}:
            raise HTTPException(status_code=422, detail="Invalid review status")
        with closing(connect_database(database_path)) as connection:
            cursor = connection.execute(
                "UPDATE measurements SET review_status = ? WHERE id = ?",
                (payload.status, measurement_id),
            )
            connection.commit()
            if cursor.rowcount == 0:
                raise HTTPException(status_code=404, detail="Measurement not found")
            row = connection.execute(
                "SELECT * FROM measurements WHERE id = ?", (measurement_id,)
            ).fetchone()
        item = row_to_dict(row)
        item["points"] = json.loads(item.pop("points_json"))
        return item

    def canonical_unit(unit: str) -> str:
        value = unit.strip().lower().replace(" ", "")
        return {
            "metre": "m",
            "meter": "m",
            "mtr": "m",
            "sqm": "m2",
            "sq.m": "m2",
            "sqmt": "m2",
            "squaremeter": "m2",
            "squaremetre": "m2",
        }.get(value, value)

    @application.post("/projects/{project_id}/boq/drafts", status_code=201)
    def create_boq_draft(
        project_id: str, payload: BoqDraftCreate
    ) -> dict[str, Any]:
        project_or_404(project_id)
        unique_links = {
            link["measurement_id"]: link["activity_id"] for link in payload.links
        }
        timestamp = utc_now()
        with closing(connect_database(database_path)) as connection:
            revision = connection.execute(
                "SELECT COALESCE(MAX(revision), 0) + 1 FROM boqs WHERE project_id = ?",
                (project_id,),
            ).fetchone()[0]
            measurements = []
            for measurement_id in unique_links:
                row = connection.execute(
                    """
                    SELECT m.*, d.project_id
                    FROM measurements m
                    JOIN documents d ON d.id = m.document_id
                    WHERE m.id = ? AND d.project_id = ?
                    """,
                    (measurement_id, project_id),
                ).fetchone()
                if row is None:
                    raise HTTPException(
                        status_code=404,
                        detail=f"Measurement not found in project: {measurement_id}",
                    )
                if row["review_status"] != "reviewed":
                    raise HTTPException(
                        status_code=409,
                        detail=f"Measurement is not reviewed: {measurement_id}",
                    )
                measurements.append(row)
            boq_id = str(uuid.uuid4())
            connection.execute(
                """
                INSERT INTO boqs (id, project_id, revision, status, created_at)
                VALUES (?, ?, ?, 'draft', ?)
                """,
                (boq_id, project_id, revision, timestamp),
            )
            for measurement in measurements:
                activity = connection.execute(
                    "SELECT * FROM activities WHERE id = ?",
                    (unique_links[measurement["id"]],),
                ).fetchone()
                if activity is None:
                    raise HTTPException(
                        status_code=422,
                        detail=f"Measurement has no linked activity: {measurement['id']}",
                    )
                if canonical_unit(measurement["unit"]) != canonical_unit(activity["unit"]):
                    raise HTTPException(
                        status_code=422,
                        detail=(
                            f"Unit mismatch for measurement {measurement['id']}: "
                            f"{measurement['unit']} vs {activity['unit']}"
                        ),
                    )
                item_id = str(uuid.uuid4())
                connection.execute(
                    """
                    INSERT INTO boq_items
                    (id, boq_id, measurement_id, activity_id, description, quantity,
                     unit, source_reference, calculation_reference, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item_id,
                        boq_id,
                        measurement["id"],
                        activity["id"],
                        activity["name"],
                        measurement["quantity"],
                        activity["unit"],
                        json.dumps(
                            {
                                "document_id": measurement["document_id"],
                                "page_number": measurement["page_number"],
                                "measurement_id": measurement["id"],
                            }
                        ),
                        json.dumps(
                            {
                                "measurement_type": measurement["measurement_type"],
                                "points": json.loads(measurement["points_json"]),
                                "calibration_id": measurement["calibration_id"],
                            }
                        ),
                        timestamp,
                    ),
                )
            connection.commit()
        return get_boq(boq_id)

    @application.get("/projects/{project_id}/boq")
    def list_boqs(project_id: str) -> list[dict[str, Any]]:
        project_or_404(project_id)
        with closing(connect_database(database_path)) as connection:
            rows = connection.execute(
                "SELECT * FROM boqs WHERE project_id = ? ORDER BY revision DESC",
                (project_id,),
            ).fetchall()
        return [row_to_dict(row) for row in rows]

    def get_boq(boq_id: str) -> dict[str, Any]:
        with closing(connect_database(database_path)) as connection:
            boq = connection.execute(
                "SELECT * FROM boqs WHERE id = ?", (boq_id,)
            ).fetchone()
            if boq is None:
                raise HTTPException(status_code=404, detail="BOQ not found")
            items = connection.execute(
                """
                SELECT bi.*, a.name AS activity_name
                FROM boq_items bi JOIN activities a ON a.id = bi.activity_id
                WHERE bi.boq_id = ? ORDER BY bi.created_at
                """,
                (boq_id,),
            ).fetchall()
        result = row_to_dict(boq)
        result["items"] = []
        for item_row in items:
            item = row_to_dict(item_row)
            item["source_reference"] = json.loads(item["source_reference"])
            item["calculation_reference"] = json.loads(item["calculation_reference"])
            result["items"].append(item)
        return result

    @application.get("/boq/{boq_id}")
    def get_boq_route(boq_id: str) -> dict[str, Any]:
        return get_boq(boq_id)

    @application.patch("/boq-items/{item_id}")
    def update_boq_item(
        item_id: str, payload: BoqItemUpdate
    ) -> dict[str, Any]:
        with closing(connect_database(database_path)) as connection:
            row = connection.execute(
                """
                SELECT bi.*, b.status FROM boq_items bi
                JOIN boqs b ON b.id = bi.boq_id WHERE bi.id = ?
                """,
                (item_id,),
            ).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="BOQ item not found")
            if row["status"] != "draft":
                raise HTTPException(status_code=409, detail="Approved BOQ cannot be edited")
            connection.execute(
                "UPDATE boq_items SET description = ? WHERE id = ?",
                (payload.description.strip(), item_id),
            )
            connection.commit()
        result = get_boq(row["boq_id"])
        return next(item for item in result["items"] if item["id"] == item_id)

    @application.post("/boq/{boq_id}/approve")
    def approve_boq(boq_id: str) -> dict[str, Any]:
        with closing(connect_database(database_path)) as connection:
            cursor = connection.execute(
                """
                UPDATE boqs SET status = 'approved', approved_at = ?
                WHERE id = ? AND status = 'draft'
                """,
                (utc_now(), boq_id),
            )
            connection.commit()
            if cursor.rowcount == 0:
                row = connection.execute(
                    "SELECT id FROM boqs WHERE id = ?", (boq_id,)
                ).fetchone()
                if row is None:
                    raise HTTPException(status_code=404, detail="BOQ not found")
                raise HTTPException(status_code=409, detail="BOQ is already approved")
        return get_boq(boq_id)

    @application.get("/projects/{project_id}/documents")
    def list_documents(project_id: str) -> list[dict[str, Any]]:
        project_or_404(project_id)
        with closing(connect_database(database_path)) as connection:
            rows = connection.execute(
                """
                SELECT id, project_id, original_filename, content_type, size_bytes, created_at
                FROM documents WHERE project_id = ? ORDER BY created_at DESC
                """,
                (project_id,),
            ).fetchall()
        return [row_to_dict(row) for row in rows]

    @application.get("/documents/{document_id}")
    def get_document(document_id: str) -> dict[str, Any]:
        with closing(connect_database(database_path)) as connection:
            row = connection.execute(
                """
                SELECT id, project_id, original_filename, content_type, size_bytes, created_at
                FROM documents WHERE id = ?
                """,
                (document_id,),
            ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Document not found")
        return row_to_dict(row)

    @application.get("/documents/{document_id}/download")
    def download_document(document_id: str) -> FileResponse:
        with closing(connect_database(database_path)) as connection:
            row = connection.execute(
                "SELECT * FROM documents WHERE id = ?", (document_id,)
            ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Document not found")
        stored_path = document_storage_path / row["stored_filename"]
        if not stored_path.is_file():
            raise HTTPException(status_code=404, detail="Stored document is missing")
        return FileResponse(
            stored_path,
            media_type=row["content_type"],
            filename=row["original_filename"],
        )

    return application


app = create_app()