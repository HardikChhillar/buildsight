import fitz
import pytest
from fastapi.testclient import TestClient

import buildsight_main


@pytest.fixture
def client(tmp_path, monkeypatch):
    return TestClient(buildsight_main.create_app(database_path=tmp_path / "b.db"))


def project(client):
    return client.post("/projects", json={"name": "demo"}).json()["id"]


def upload(client, pid, data):
    return client.post(f"/projects/{pid}/documents", files={"file": ("plan.pdf", data, "application/pdf")})


def plan():
    doc = fitz.open()
    doc.new_page(width=600, height=400).insert_text((60, 60), "wall 4.0 m")
    return doc.tobytes()


def test_upload_calibrate_measure(client):
    doc = upload(client, project(client), plan()).json()["id"]
    assert client.get(f"/documents/{doc}/pages/0/image").status_code == 200
    scale = client.put(f"/documents/{doc}/calibration", json={"page_number": 0, "points": [[0, 0], [100, 0]], "real_distance": 4, "unit": "m"})
    assert scale.json()["pixels_per_unit"] == 25.0
    m = client.post(f"/documents/{doc}/measurements", json={"page_number": 0, "measurement_type": "line", "points": [[0, 0], [50, 0]], "label": "wall"})
    assert m.status_code == 201, m.text


def test_broken_pdf_is_stored_but_cannot_be_opened(client):
    doc = upload(client, project(client), b"not a pdf").json()["id"]
    r = client.get(f"/documents/{doc}/pages")
    assert r.status_code == 422 and r.json()["detail"]


def test_empty_project_name_is_refused(client):
    assert client.post("/projects", json={"name": ""}).status_code == 422
