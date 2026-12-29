"""Comprehensive F-11 Digital Glovebox & Document Vault tests."""

import io

import pytest

import app as hub_app
from db_manager import DatabaseManager
from fuelio_store import FuelioStore
from telemetry_store import TelemetryStore
from vault_store import CarSuperAppStore


def _wire_temp_app(tmp_path, monkeypatch):
    import telemetry_store as ts_mod
    monkeypatch.setattr(ts_mod, "LEGACY_DESKTOP_JSON_FILE", tmp_path / "missing.json")
    monkeypatch.setattr(ts_mod, "LEGACY_JSONL_FILE", tmp_path / "missing.jsonl")
    db_path = tmp_path / "f11.db"
    ts = TelemetryStore(db_path)
    fs = FuelioStore(db_path)
    dm = DatabaseManager(db_path)
    vs = CarSuperAppStore(dm)
    monkeypatch.setattr(hub_app, "store", ts)
    monkeypatch.setattr(hub_app, "fuelio", fs)
    monkeypatch.setattr(hub_app, "db_mgr", dm)
    monkeypatch.setattr(hub_app, "vault", vs)
    return dm, vs, hub_app.app.test_client()


def test_f11_document_orphan_prevention_date_validation_and_lifecycle(tmp_path, monkeypatch):
    dm, vs, client = _wire_temp_app(tmp_path, monkeypatch)

    # Empty title with valid PDF must reject 400 and leave ZERO files written to documents_dir
    r_bad = client.post(
        "/api/documents",
        data={
            "title": "   ",
            "doc_type": "PUC",
            "file": (io.BytesIO(b"%PDF-1.4\n%test"), "puc.pdf"),
        },
        content_type="multipart/form-data",
    )
    assert r_bad.status_code == 400
    written = list(dm.documents_dir.glob("*")) if dm.documents_dir.exists() else []
    assert written == []

    # Invalid or inverted dates rejected
    assert client.post("/api/documents", json={"title": "RC", "expiry_date": "99-99-9999"}).status_code == 400
    assert client.post("/api/documents", json={"title": "RC", "issue_date": "bad"}).status_code == 400
    assert client.post("/api/documents", json={
        "title": "RC",
        "issue_date": "2027-01-10",
        "expiry_date": "2026-12-01",
    }).status_code == 400

    # Updating nonexistent document raises LookupError (no None crash)
    with pytest.raises(LookupError):
        vs.save_document({"title": "Ghost"}, doc_id=9999)

    # Valid PDF upload succeeds, filters by vehicle_id, and soft-deletes cleanly
    r_ok = client.post(
        "/api/documents",
        data={
            "vehicle_id": "2",
            "title": "Insurance Policy",
            "doc_type": "Insurance",
            "doc_number": "POL-12345",
            "expiry_date": "2027-06-30",
            "file": (io.BytesIO(b"%PDF-1.4\n%valid"), "ins.pdf"),
        },
        content_type="multipart/form-data",
    )
    assert r_ok.status_code == 201
    did = r_ok.get_json()["document"]["id"]
    assert len(client.get("/api/documents?vehicle_id=2").get_json()["documents"]) == 1
    assert len(client.get("/api/documents?vehicle_id=1").get_json()["documents"]) == 0
    assert client.delete(f"/api/documents/{did}").status_code == 200
    assert client.delete(f"/api/documents/{did}").status_code == 404


def test_f11_document_patch_extensionless_rejection_and_expiry_status(tmp_path, monkeypatch):
    from datetime import datetime, timedelta
    from time_utils import IST

    dm, vs, client = _wire_temp_app(tmp_path, monkeypatch)

    # Extensionless upload rejected explicitly (not coerced to .pdf)
    r_no_ext = client.post(
        "/api/documents",
        data={
            "title": "No Ext Doc",
            "doc_type": "Other",
            "file": (io.BytesIO(b"%PDF-1.4\n%test"), "README"),
        },
        content_type="multipart/form-data",
    )
    assert r_no_ext.status_code == 400
    assert "extension" in r_no_ext.get_json()["error"].lower()
    written = list(dm.documents_dir.glob("*")) if dm.documents_dir.exists() else []
    assert written == []

    # PATCH unknown ID -> 404
    assert client.patch("/api/documents/9999", json={"notes": "nope"}).status_code == 404

    today = datetime.now(IST).date()
    d_exp = client.post("/api/documents", json={
        "vehicle_id": 1, "title": "Old PUC", "doc_type": "PUC",
        "doc_number": "PUC-01", "issue_date": (today - timedelta(days=200)).isoformat(),
        "expiry_date": (today - timedelta(days=3)).isoformat(), "notes": "Renew soon",
    })
    d_soon = client.post("/api/documents", json={
        "vehicle_id": 1, "title": "Soon Insurance", "doc_type": "Insurance",
        "expiry_date": (today + timedelta(days=10)).isoformat(),
    })
    assert d_exp.status_code == 201 and d_soon.status_code == 201
    exp_id = d_exp.get_json()["document"]["id"]

    # Partial PATCH preserves omitted fields verbatim
    r_patch = client.patch(f"/api/documents/{exp_id}", json={"notes": "Updated helpline"})
    assert r_patch.status_code == 200
    doc = r_patch.get_json()["document"]
    assert doc["notes"] == "Updated helpline"
    assert doc["title"] == "Old PUC"
    assert doc["doc_type"] == "PUC"
    assert doc["doc_number"] == "PUC-01"
    assert doc["issue_date"] == (today - timedelta(days=200)).isoformat()
    assert doc["expiry_date"] == (today - timedelta(days=3)).isoformat()

    # PATCH rejecting expiry_date earlier than stored issue_date
    assert client.patch(f"/api/documents/{exp_id}", json={
        "expiry_date": (today - timedelta(days=300)).isoformat(),
    }).status_code == 400

    # list_documents computes days_until_expiry & status accurately
    listed = {d["title"]: d for d in vs.list_documents(vehicle_id=1)}
    assert listed["Old PUC"]["status"] == "expired"
    assert listed["Old PUC"]["days_until_expiry"] == -3
    assert listed["Soon Insurance"]["status"] == "expiring_soon"
    assert listed["Soon Insurance"]["days_until_expiry"] == 10
