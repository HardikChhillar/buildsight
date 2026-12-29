import ast
from pathlib import Path

import fitz
from fastapi.testclient import TestClient


ROOT = Path(__file__).resolve().parents[1]


def _source(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def test_application_sources_parse():
    for name in ("main.py", "backup_main.py", "buildsight_main.py"):
        ast.parse(_source(name), filename=name)


def test_health_contracts_are_present():
    assert '@app.get("/health")' in _source("backup_main.py")
    assert '@app.get("/health")' in _source("main.py")


def test_phase12_health_readiness_observability_and_protected_backup(tmp_path, monkeypatch):
    from buildsight_main import create_app

    database_path = tmp_path / "buildsight.db"
    client = TestClient(create_app(database_path, tmp_path / "documents"))
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"
    assert health.headers["x-request-id"]
    ready = client.get("/ready")
    assert ready.status_code == 200
    assert ready.json()["status"] == "ready"
    backup = tmp_path / "backups" / "buildsight-copy.db"
    denied = client.post(
        "/maintenance/backup", json={"destination": str(backup)}
    )
    assert denied.status_code == 401
    monkeypatch.setenv("BUILDSIGHT_ADMIN_TOKEN", "test-admin-token")
    created = client.post(
        "/maintenance/backup",
        json={"destination": str(backup)},
        headers={"X-Admin-Token": "test-admin-token"},
    )
    assert created.status_code == 201
    assert backup.is_file()


def test_phase0_operational_files_exist():
    for name in ("requirements.txt", ".env.example", "README.md", "ARCHITECTURE.md"):
        assert (ROOT / name).is_file()


def test_measurement_secret_is_not_hard_coded():
    source = _source("main.py")
    assert "your_secret_key_here" not in source


def test_phase1_project_and_document_survive_app_recreation(tmp_path):
    from buildsight_main import create_app

    database_path = tmp_path / "buildsight.db"
    storage_path = tmp_path / "documents"
    client = TestClient(create_app(database_path, storage_path))

    project_response = client.post(
        "/projects",
        json={"name": "Bridge rehabilitation", "description": "Test project"},
    )
    assert project_response.status_code == 201
    project = project_response.json()

    upload_response = client.post(
        f"/projects/{project['id']}/documents",
        files={"file": ("drawing.pdf", b"pdf test content", "application/pdf")},
    )
    assert upload_response.status_code == 201
    document = upload_response.json()

    restarted_client = TestClient(create_app(database_path, storage_path))
    project_after_restart = restarted_client.get(f"/projects/{project['id']}")
    assert project_after_restart.status_code == 200
    assert project_after_restart.json()["document_count"] == 1

    download_response = restarted_client.get(
        f"/documents/{document['id']}/download"
    )
    assert download_response.status_code == 200
    assert download_response.content == b"pdf test content"


def test_phase1_rejects_unknown_project_and_oversized_document(tmp_path):
    from buildsight_main import MAX_DOCUMENT_BYTES, create_app

    client = TestClient(create_app(tmp_path / "db.sqlite", tmp_path / "files"))
    unknown_response = client.post(
        "/projects/not-a-project/documents",
        files={"file": ("drawing.pdf", b"content", "application/pdf")},
    )
    assert unknown_response.status_code == 404

    project = client.post("/projects", json={"name": "Small project"}).json()
    oversized_response = client.post(
        f"/projects/{project['id']}/documents",
        files={
            "file": (
                "large.bin",
                b"x" * (MAX_DOCUMENT_BYTES + 1),
                "application/octet-stream",
            )
        },
    )
    assert oversized_response.status_code == 413


def test_phase1_rejects_blank_project_name(tmp_path):
    from buildsight_main import create_app

    client = TestClient(create_app(tmp_path / "db.sqlite", tmp_path / "files"))
    response = client.post("/projects", json={"name": "   "})
    assert response.status_code == 422


def test_phase2_renders_calibrates_and_persists_measurements(tmp_path):
    from buildsight_main import create_app

    pdf = fitz.open()
    page = pdf.new_page(width=200, height=100)
    page.insert_text((10, 20), "Drawing")
    pdf_bytes = pdf.tobytes()
    pdf.close()

    client = TestClient(create_app(tmp_path / "db.sqlite", tmp_path / "files"))
    project = client.post("/projects", json={"name": "Takeoff project"}).json()
    document = client.post(
        f"/projects/{project['id']}/documents",
        files={"file": ("plan.pdf", pdf_bytes, "application/pdf")},
    ).json()
    document_id = document["id"]

    pages = client.get(f"/documents/{document_id}/pages")
    assert pages.status_code == 200
    assert pages.json()[0]["page_number"] == 0

    image = client.get(f"/documents/{document_id}/pages/0/image")
    assert image.status_code == 200
    assert image.headers["content-type"] == "image/png"
    assert image.content.startswith(b"\x89PNG")

    calibration = client.put(
        f"/documents/{document_id}/calibration",
        json={
            "page_number": 0,
            "points": [[0, 0], [100, 0]],
            "real_distance": 10,
            "unit": "m",
        },
    )
    assert calibration.status_code == 201
    assert calibration.json()["pixels_per_unit"] == 10

    line = client.post(
        f"/documents/{document_id}/measurements",
        json={
            "page_number": 0,
            "measurement_type": "line",
            "points": [[0, 0], [50, 0]],
            "label": "Wall",
        },
    )
    assert line.status_code == 201
    assert line.json()["quantity"] == 5
    assert line.json()["unit"] == "m"

    rectangle = client.post(
        f"/documents/{document_id}/measurements",
        json={
            "page_number": 0,
            "measurement_type": "rectangle",
            "points": [[0, 0], [50, 20]],
        },
    )
    assert rectangle.status_code == 201
    assert rectangle.json()["quantity"] == 10
    assert rectangle.json()["unit"] == "m2"

    measurements = client.get(f"/documents/{document_id}/measurements")
    assert measurements.status_code == 200
    assert [item["quantity"] for item in measurements.json()] == [5, 10]


def test_phase2_requires_calibration_and_rejects_non_pdf(tmp_path):
    from buildsight_main import create_app

    client = TestClient(create_app(tmp_path / "db.sqlite", tmp_path / "files"))
    project = client.post("/projects", json={"name": "Takeoff project"}).json()
    document = client.post(
        f"/projects/{project['id']}/documents",
        files={"file": ("notes.txt", b"not a PDF", "text/plain")},
    ).json()

    pages = client.get(f"/documents/{document['id']}/pages")
    assert pages.status_code == 415

    pdf = fitz.open()
    pdf.new_page()
    pdf_bytes = pdf.tobytes()
    pdf.close()
    pdf_document = client.post(
        f"/projects/{project['id']}/documents",
        files={"file": ("plan.pdf", pdf_bytes, "application/pdf")},
    ).json()
    response = client.post(
        f"/documents/{pdf_document['id']}/measurements",
        json={
            "page_number": 0,
            "measurement_type": "line",
            "points": [[0, 0], [10, 0]],
        },
    )
    assert response.status_code == 409


def test_phase3_catalog_supports_activities_variants_materials_and_recipes(tmp_path):
    from buildsight_main import create_app

    client = TestClient(create_app(tmp_path / "db.sqlite", tmp_path / "files"))
    activity = client.post(
        "/activities",
        json={
            "name": "Brick masonry",
            "description": "Masonry in cement mortar",
            "unit": "m3",
            "measurement_rule": "volume",
        },
    )
    assert activity.status_code == 201
    activity_data = activity.json()
    assert activity_data["unit"] == "m3"

    variant = client.post(
        f"/activities/{activity_data['id']}/variants",
        json={
            "name": "External wall",
            "description": "External masonry variant",
            "unit": "m3",
            "measurement_rule": "volume",
        },
    )
    assert variant.status_code == 201
    assert len(client.get(f"/activities/{activity_data['id']}/variants").json()) == 1

    material = client.post(
        "/materials",
        json={"name": "Common brick", "description": "Standard brick", "unit": "nos"},
    )
    assert material.status_code == 201
    material_data = material.json()

    recipe = client.post(
        "/material-recipes",
        json={
            "activity_id": activity_data["id"],
            "material_id": material_data["id"],
            "quantity_per_activity_unit": 500,
            "wastage_percent": 5,
        },
    )
    assert recipe.status_code == 201
    assert recipe.json()["material_name"] == "Common brick"
    assert recipe.json()["wastage_percent"] == 5
    assert len(
        client.get(
            f"/material-recipes?activity_id={activity_data['id']}"
        ).json()
    ) == 1

    updated_activity = client.put(
        f"/activities/{activity_data['id']}",
        json={
            "name": "Brick masonry updated",
            "description": "Updated masonry",
            "unit": "m3",
            "measurement_rule": "volume",
        },
    )
    assert updated_activity.status_code == 200
    assert updated_activity.json()["name"] == "Brick masonry updated"
    updated_recipe = client.put(
        f"/material-recipes/{recipe.json()['id']}",
        json={
            "activity_id": activity_data["id"],
            "material_id": material_data["id"],
            "quantity_per_activity_unit": 525,
            "wastage_percent": 6,
        },
    )
    assert updated_recipe.status_code == 200
    assert updated_recipe.json()["quantity_per_activity_unit"] == 525


def test_phase3_catalog_rejects_duplicate_names_and_missing_recipe_references(tmp_path):
    from buildsight_main import create_app

    client = TestClient(create_app(tmp_path / "db.sqlite", tmp_path / "files"))
    payload = {
        "name": "Concrete work",
        "description": "",
        "unit": "m3",
        "measurement_rule": "volume",
    }
    assert client.post("/activities", json=payload).status_code == 201
    assert client.post("/activities", json=payload).status_code == 409
    missing_recipe = client.post(
        "/material-recipes",
        json={
            "activity_id": "missing",
            "material_id": "missing",
            "quantity_per_activity_unit": 1,
        },
    )
    assert missing_recipe.status_code == 404


def test_phase4_links_reviewed_measurement_to_boq_and_approves_it(tmp_path):
    from buildsight_main import create_app

    pdf = fitz.open()
    pdf.new_page(width=200, height=100)
    pdf_bytes = pdf.tobytes()
    pdf.close()

    client = TestClient(create_app(tmp_path / "db.sqlite", tmp_path / "files"))
    project = client.post("/projects", json={"name": "BOQ project"}).json()
    document = client.post(
        f"/projects/{project['id']}/documents",
        files={"file": ("plan.pdf", pdf_bytes, "application/pdf")},
    ).json()
    measurement = client.post(
        f"/documents/{document['id']}/measurements",
        json={
            "page_number": 0,
            "measurement_type": "line",
            "points": [[0, 0], [100, 0]],
        },
    )
    assert measurement.status_code == 409
    client.put(
        f"/documents/{document['id']}/calibration",
        json={
            "page_number": 0,
            "points": [[0, 0], [100, 0]],
            "real_distance": 10,
            "unit": "m",
        },
    )
    measurement = client.post(
        f"/documents/{document['id']}/measurements",
        json={
            "page_number": 0,
            "measurement_type": "line",
            "points": [[0, 0], [50, 0]],
            "label": "Foundation wall",
        },
    ).json()
    activity = client.post(
        "/activities",
        json={
            "name": "Foundation wall",
            "description": "",
            "unit": "m",
            "measurement_rule": "length",
        },
    ).json()

    not_reviewed = client.post(
        f"/projects/{project['id']}/boq/drafts",
        json={
            "links": [
                {"measurement_id": measurement["id"], "activity_id": activity["id"]}
            ]
        },
    )
    assert not_reviewed.status_code == 409

    reviewed = client.post(
        f"/measurements/{measurement['id']}/review",
        json={"status": "reviewed"},
    )
    assert reviewed.status_code == 200
    assert reviewed.json()["review_status"] == "reviewed"

    draft = client.post(
        f"/projects/{project['id']}/boq/drafts",
        json={
            "links": [
                {"measurement_id": measurement["id"], "activity_id": activity["id"]}
            ]
        },
    )
    assert draft.status_code == 201
    boq = draft.json()
    assert boq["status"] == "draft"
    assert boq["revision"] == 1
    assert boq["items"][0]["quantity"] == 5
    assert boq["items"][0]["source_reference"]["document_id"] == document["id"]
    assert boq["items"][0]["calculation_reference"]["calibration_id"]

    edited = client.patch(
        f"/boq-items/{boq['items'][0]['id']}",
        json={"description": "Reviewed foundation wall"},
    )
    assert edited.status_code == 200
    assert edited.json()["description"] == "Reviewed foundation wall"

    approved = client.post(f"/boq/{boq['id']}/approve")
    assert approved.status_code == 200
    assert approved.json()["status"] == "approved"
    blocked_edit = client.patch(
        f"/boq-items/{boq['items'][0]['id']}",
        json={"description": "Should fail"},
    )
    assert blocked_edit.status_code == 409


def test_phase4_rejects_unit_mismatch(tmp_path):
    from buildsight_main import create_app

    pdf = fitz.open()
    pdf.new_page()
    pdf_bytes = pdf.tobytes()
    pdf.close()
    client = TestClient(create_app(tmp_path / "db.sqlite", tmp_path / "files"))
    project = client.post("/projects", json={"name": "Unit project"}).json()
    document = client.post(
        f"/projects/{project['id']}/documents",
        files={"file": ("plan.pdf", pdf_bytes, "application/pdf")},
    ).json()
    client.put(
        f"/documents/{document['id']}/calibration",
        json={
            "page_number": 0,
            "points": [[0, 0], [10, 0]],
            "real_distance": 1,
            "unit": "m",
        },
    )
    measurement = client.post(
        f"/documents/{document['id']}/measurements",
        json={
            "page_number": 0,
            "measurement_type": "line",
            "points": [[0, 0], [10, 0]],
        },
    ).json()
    activity = client.post(
        "/activities",
        json={
            "name": "Area activity",
            "description": "",
            "unit": "m2",
            "measurement_rule": "area",
        },
    ).json()
    client.post(
        f"/measurements/{measurement['id']}/review",
        json={"status": "reviewed"},
    )
    response = client.post(
        f"/projects/{project['id']}/boq/drafts",
        json={
            "links": [
                {"measurement_id": measurement["id"], "activity_id": activity["id"]}
            ]
        },
    )
    assert response.status_code == 422


def test_phase5_generates_reproducible_bom_with_wastage_aggregation_and_stock(tmp_path):
    from buildsight_main import create_app

    pdf = fitz.open()
    pdf.new_page()
    pdf_bytes = pdf.tobytes()
    pdf.close()
    client = TestClient(create_app(tmp_path / "db.sqlite", tmp_path / "files"))
    project = client.post("/projects", json={"name": "BOM project"}).json()
    document = client.post(
        f"/projects/{project['id']}/documents",
        files={"file": ("plan.pdf", pdf_bytes, "application/pdf")},
    ).json()
    client.put(
        f"/documents/{document['id']}/calibration",
        json={
            "page_number": 0,
            "points": [[0, 0], [10, 0]],
            "real_distance": 1,
            "unit": "m",
        },
    )
    measurements = []
    for start, end in ((0, 5), (5, 10)):
        measurements.append(
            client.post(
                f"/documents/{document['id']}/measurements",
                json={
                    "page_number": 0,
                    "measurement_type": "line",
                    "points": [[start, 0], [end, 0]],
                },
            ).json()
        )
    activity = client.post(
        "/activities",
        json={
            "name": "Concrete strip",
            "description": "",
            "unit": "m",
            "measurement_rule": "length",
        },
    ).json()
    material = client.post(
        "/materials",
        json={
            "name": "Cement",
            "description": "",
            "unit": "kg",
            "stock_quantity": 50000,
            "stock_unit": "g",
        },
    ).json()
    recipe = client.post(
        "/material-recipes",
        json={
            "activity_id": activity["id"],
            "material_id": material["id"],
            "quantity_per_activity_unit": 50,
            "wastage_percent": 10,
        },
    ).json()
    for measurement in measurements:
        client.post(
            f"/measurements/{measurement['id']}/review",
            json={"status": "reviewed"},
        )
    boq = client.post(
        f"/projects/{project['id']}/boq/drafts",
        json={
            "links": [
                {"measurement_id": item["id"], "activity_id": activity["id"]}
                for item in measurements
            ]
        },
    ).json()
    client.post(f"/boq/{boq['id']}/approve")
    unverified = client.post(
        f"/projects/{project['id']}/bom/drafts",
        json={"boq_id": boq["id"]},
    )
    assert unverified.status_code == 409

    verified = client.post(
        f"/material-recipes/{recipe['id']}/verify",
        json={"status": "verified"},
    )
    assert verified.status_code == 200
    bom_response = client.post(
        f"/projects/{project['id']}/bom/drafts",
        json={"boq_id": boq["id"]},
    )
    assert bom_response.status_code == 201
    bom = bom_response.json()
    assert len(bom["items"]) == 1
    assert bom["items"][0]["quantity"] == 55
    assert bom["items"][0]["stock_quantity"] == 50
    assert bom["items"][0]["shortage_quantity"] == 5
    assert len(bom["items"][0]["calculation_reference"]["calculations"]) == 2
    repeated = client.post(
        f"/projects/{project['id']}/bom/drafts",
        json={"boq_id": boq["id"]},
    )
    assert repeated.status_code == 201
    assert repeated.json()["id"] == bom["id"]

    planning = client.post(
        f"/projects/{project['id']}/planning",
        json={"boq_id": boq["id"]},
    )
    assert planning.status_code == 201
    assert planning.json()["activities"][0]["status"] == "planned"
    procurement = client.post(
        f"/projects/{project['id']}/procurement/from-bom",
        json={"boq_id": bom["id"]},
    )
    assert procurement.status_code == 201
    request = procurement.json()["requests"][0]
    quotation = client.post(
        f"/procurement/{request['id']}/quotations",
        json={
            "supplier_name": "Local supplier",
            "unit_rate": 10,
            "currency": "INR",
        },
    )
    assert quotation.status_code == 201
    purchase_order = client.post(
        f"/procurement/{request['id']}/purchase-orders",
        json={"quotation_id": quotation.json()["id"], "quantity": 55},
    )
    assert purchase_order.status_code == 201
    transaction = client.post(
        f"/projects/{project['id']}/inventory-transactions",
        json={
            "material_id": bom["items"][0]["material_id"],
            "purchase_order_id": purchase_order.json()["id"],
            "quantity": 55,
            "unit": "kg",
            "transaction_type": "receipt",
        },
    )
    assert transaction.status_code == 201
    assert transaction.json()["quantity"] == 55

    report = client.post(
        f"/projects/{project['id']}/site-reports",
        json={"report_date": "2026-10-24", "notes": "Foundation progress"},
    )
    assert report.status_code == 201
    actual = client.post(
        f"/site-reports/{report.json()['id']}/actual-quantities",
        json={
            "schedule_activity_id": planning.json()["activities"][0]["id"],
            "quantity": 0.4,
            "unit": "m",
            "note": "Completed today",
        },
    )
    assert actual.status_code == 201
    progress = client.get(f"/projects/{project['id']}/progress")
    assert progress.status_code == 200
    assert progress.json()["activities"][0]["actual_quantity"] == 0.4
    assert progress.json()["activities"][0]["completion_ratio"] == 0.8
    inspection = client.post(
        f"/projects/{project['id']}/quality-inspections",
        json={
            "schedule_activity_id": planning.json()["activities"][0]["id"],
            "status": "failed",
            "notes": "Rework required",
            "inspected_at": "2026-10-24T10:00:00Z",
        },
    )
    assert inspection.status_code == 201
    defect = client.post(
        f"/projects/{project['id']}/defects",
        json={
            "inspection_id": inspection.json()["id"],
            "title": "Foundation defect",
            "description": "Surface voids observed",
        },
    )
    assert defect.status_code == 201
    change = client.post(
        f"/projects/{project['id']}/changes",
        json={
            "boq_id": boq["id"],
            "title": "Scope change",
            "description": "Increase foundation length",
            "impact": {"quantity_delta": 2, "unit": "m"},
        },
    )
    assert change.status_code == 201
    assert change.json()["impact"]["quantity_delta"] == 2


def test_phase6_matches_rates_with_provenance_and_manual_correction(tmp_path):
    from buildsight_main import create_app

    pdf = fitz.open()
    pdf.new_page(width=200, height=100)
    pdf_bytes = pdf.tobytes()
    pdf.close()
    client = TestClient(create_app(tmp_path / "db.sqlite", tmp_path / "files"))
    project = client.post("/projects", json={"name": "Rates project"}).json()
    document = client.post(
        f"/projects/{project['id']}/documents",
        files={"file": ("plan.pdf", pdf_bytes, "application/pdf")},
    ).json()
    client.put(
        f"/documents/{document['id']}/calibration",
        json={
            "page_number": 0,
            "points": [[0, 0], [100, 0]],
            "real_distance": 10,
            "unit": "m",
        },
    )
    measurement = client.post(
        f"/documents/{document['id']}/measurements",
        json={
            "page_number": 0,
            "measurement_type": "line",
            "points": [[0, 0], [50, 0]],
        },
    ).json()
    activity = client.post(
        "/activities",
        json={
            "name": "Foundation wall",
            "description": "",
            "unit": "m",
            "measurement_rule": "length",
        },
    ).json()
    client.post(
        f"/measurements/{measurement['id']}/review",
        json={"status": "reviewed"},
    )
    boq = client.post(
        f"/projects/{project['id']}/boq/drafts",
        json={
            "links": [
                {"measurement_id": measurement["id"], "activity_id": activity["id"]}
            ]
        },
    ).json()
    source = client.post(
        "/rate-sources",
        json={
            "name": "Schedule of rates",
            "version": "2025",
            "provenance": "Published schedule, page 12",
        },
    ).json()
    entry = client.post(
        "/rate-entries",
        json={
            "source_id": source["id"],
            "activity_id": activity["id"],
            "description": "Foundation wall",
            "unit": "meter",
            "rate": 1250,
            "currency": "INR",
        },
    ).json()

    matches = client.post(f"/boq/{boq['id']}/rate-matches")
    assert matches.status_code == 200
    assert matches.json()["matches"][0]["status"] == "matched"
    assert matches.json()["matches"][0]["selected"]["source"]["provenance"] == (
        "Published schedule, page 12"
    )
    estimate = client.get(f"/boq/{boq['id']}/estimate")
    assert estimate.status_code == 200
    assert estimate.json()["total"] == 6250
    assert estimate.json()["lines"][0]["confidence"] == 1

    correction = client.post(
        f"/boq-items/{boq['items'][0]['id']}/rate-match",
        json={"rate_entry_id": entry["id"]},
    )
    assert correction.status_code == 200
    assert correction.json()["match_status"] == "manual"


def test_phase7_assistant_retrieves_evidence_and_returns_schema_valid_drafts(tmp_path):
    from buildsight_main import create_app

    pdf = fitz.open()
    page = pdf.new_page(width=300, height=200)
    page.insert_text((30, 50), "Foundation wall length 12 m. Use concrete activity.")
    pdf_bytes = pdf.tobytes()
    pdf.close()
    client = TestClient(create_app(tmp_path / "db.sqlite", tmp_path / "files"))
    project = client.post("/projects", json={"name": "Assistant project"}).json()
    document = client.post(
        f"/projects/{project['id']}/documents",
        files={"file": ("specification.pdf", pdf_bytes, "application/pdf")},
    ).json()
    activity = client.post(
        "/activities",
        json={
            "name": "Foundation wall",
            "description": "Concrete foundation wall",
            "unit": "m",
            "measurement_rule": "length",
        },
    ).json()

    response = client.post(
        f"/projects/{project['id']}/assistant/query",
        json={"question": "What is the foundation wall length?"},
    )
    assert response.status_code == 200
    result = response.json()
    assert result["provider"] == "rule-based-baseline"
    assert result["evidence"][0]["document_id"] == document["id"]
    assert result["activity_suggestions"][0]["activity_id"] == activity["id"]
    assert result["boq_suggestions"][0]["status"] == "draft_only"
    assert result["bom_suggestions"] == []
    assert result["missing_information"] == []

    extraction = client.post(
        f"/projects/{project['id']}/assistant/extract",
        json={"document_id": document["id"], "page_number": 0},
    )
    assert extraction.status_code == 200
    extracted = extraction.json()["pages"][0]
    assert extracted["dimensions"][0]["value"] == 12
    assert extracted["dimensions"][0]["unit"] == "m"

    evaluation = client.post(
        f"/projects/{project['id']}/assistant/evaluate",
        json={
            "cases": [
                {
                    "question": "What is the foundation wall length?",
                    "expected_terms": ["foundation wall", "12 m"],
                }
            ]
        },
    )
    assert evaluation.status_code == 200
    assert evaluation.json()["accuracy"] == 1

    candidates = client.post(
        f"/documents/{document['id']}/drawing-candidates?page_number=0"
    )
    assert candidates.status_code == 201
    detected = candidates.json()["candidates"]
    assert any(
        candidate["candidate_type"] == "dimension" and candidate["value"] == 12
        for candidate in detected
    )
    wall = next(candidate for candidate in detected if candidate["label"] == "wall")
    reviewed = client.post(
        f"/drawing-candidates/{wall['id']}/review",
        json={"review_status": "accepted"},
    )
    assert reviewed.status_code == 200
    assert reviewed.json()["review_status"] == "accepted"
    drawing_evaluation = client.post(
        f"/projects/{project['id']}/drawing-candidates/evaluate",
        json={"expected_labels": ["wall", "door"]},
    )
    assert drawing_evaluation.status_code == 200
    assert drawing_evaluation.json()["recall"] == 0.5


def test_phase7_assistant_reports_missing_evidence(tmp_path):
    from buildsight_main import create_app

    client = TestClient(create_app(tmp_path / "db.sqlite", tmp_path / "files"))
    project = client.post("/projects", json={"name": "Empty assistant"}).json()
    response = client.post(
        f"/projects/{project['id']}/assistant/query",
        json={"question": "What quantity should be ordered?"},
    )
    assert response.status_code == 200
    assert "A relevant project document passage" in response.json()[
        "missing_information"
    ]


def test_phase9_versions_dataset_model_and_persists_evaluation(tmp_path):
    from buildsight_main import create_app

    client = TestClient(create_app(tmp_path / "db.sqlite", tmp_path / "files"))
    dataset = client.post(
        "/assistant/datasets",
        json={
            "name": "construction-qa",
            "version": "1.0",
            "description": "Baseline construction questions",
        },
    )
    assert dataset.status_code == 201
    dataset_id = dataset.json()["id"]
    case = client.post(
        f"/assistant/datasets/{dataset_id}/cases",
        json={
            "question": "What is the foundation length?",
            "context": "Foundation wall length is 12 m.",
            "expected_terms": ["foundation wall", "12 m"],
        },
    )
    assert case.status_code == 201
    model = client.post(
        "/assistant/models",
        json={
            "name": "rule-based-baseline",
            "version": "1.0",
            "provider": "built-in",
            "notes": "Deterministic evaluation baseline",
        },
    )
    assert model.status_code == 201
    evaluation = client.post(
        f"/assistant/datasets/{dataset_id}/evaluate?model_id={model.json()['id']}"
    )
    assert evaluation.status_code == 200
    assert evaluation.json()["accuracy"] == 1
    assert evaluation.json()["comparison"]["improvement_claimed"] is False
    assert evaluation.json()["dataset"]["version"] == "1.0"
