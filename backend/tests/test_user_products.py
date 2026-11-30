"""OCR 등록(user_products) 테스트.
- 앞부분: DB 없이 도는 순수 함수 테스트
- 뒷부분: 실제 DB 에 쓰는 흐름 테스트 (DATABASE_URL + ALLOW_DB_WRITE_TESTS=1 일 때만, 만든 행은 지운다)
LLM 호출은 항상 가짜로 바꾼다 (키·네트워크·비용 없음)."""
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.config import ROOT  # noqa: F401  (.env 로드)
from app.services import user_products as up
from app.services.matcher import Dictionary

SEED = Path(__file__).resolve().parents[1] / "DB" / "seed.json"
JPEG = b"\xff\xd8\xff\xe0" + b"0" * 100
FAKE_BARCODE = "8809999000017"     # 테스트용. 공공데이터·등록 데이터에 없어야 한다


@pytest.fixture(scope="module")
def d():
    if not SEED.exists():
        pytest.skip("backend/DB/seed.json 없음")
    return Dictionary.from_seed(SEED)


def user_row(raw, ocr_allergens=(), may=()):
    return {"id": 7, "barcode": FAKE_BARCODE, "product_name": "테스트", "raw_material": raw,
            "ocr_allergens": list(ocr_allergens), "may_contain": list(may), "model": "m",
            "created_at": datetime.now(timezone.utc)}


# ---------- 순수 함수 ----------
def test_classify_order():
    pub_raw = {"has_raw_material": True}
    pub_noraw = {"has_raw_material": False}
    user = {"id": 1}
    assert up.classify(pub_raw, user) == "public"          # 공공데이터(원재료 있음)가 가장 우선
    assert up.classify(pub_noraw, user) == "existing"
    assert up.classify(None, user) == "existing"
    assert up.classify(pub_noraw, None) == "created"       # 바코드만 있고 원재료 없음 -> 등록 대상
    assert up.classify(None, None) == "created"


def test_user_result_rejudges_with_profile(d):
    r = up.build_user_result(user_row("밀가루, 설탕, 정제수"), ["WHEAT"], d)
    assert r["verdict"] == "danger" and r["product"]["data_source"] == "user_ocr"
    assert r["product"]["user_product_id"] == 7 and r["product"]["report_no"] is None
    assert r["member"] is None
    assert "AI" in r["disclaimer"]
    assert up.build_user_result(user_row("설탕, 정제수"), ["WHEAT"], d)["verdict"] == "safe"


def test_user_result_includes_member_when_given(d):
    member = {"id": str(uuid.uuid4()), "name": "민지"}
    r = up.build_user_result(user_row("밀가루, 설탕"), ["WHEAT"], d, member=member)
    assert r["member"] == member and r["verdict"] == "danger"


def test_llm_only_allergen_raises_safe_to_caution(d):
    row = user_row("설탕, 정제수", ocr_allergens=[{"code": "SOYBEAN", "sources": ["llm"]}],
                   may=[{"code": "EGG", "name_ko": "알류"}])
    r = up.build_user_result(row, ["SOYBEAN", "EGG"], d)
    assert r["verdict"] == "caution" and "ocr_estimate" in r["reasons"]
    assert {"code": "SOYBEAN", "name_ko": d.names["SOYBEAN"], "level": "caution"} in r["allergens"]
    assert r["ocr"]["may_contain_in_profile"] == [{"code": "EGG", "name_ko": "알류"}]
    # 프로필에 없는 알레르겐은 판정에 영향 없음
    assert up.build_user_result(row, ["MILK"], d)["verdict"] == "safe"


def test_empty_profile_raises(d):
    with pytest.raises(ValueError):
        up.build_user_result(user_row("밀"), [], d)


# ---------- 실제 DB 흐름 ----------
db = pytest.mark.skipif(
    not (os.environ.get("DATABASE_URL") and os.environ.get("ALLOW_DB_WRITE_TESTS") == "1"),
    reason="DATABASE_URL + ALLOW_DB_WRITE_TESTS=1 필요 (DB 에 쓰기)")


@pytest.fixture(scope="module")
def client():
    from fastapi.testclient import TestClient
    from sqlalchemy import text

    from app.auth import CurrentUser, current_user
    from app.db import get_engine
    from app.main import app

    test_uid = str(uuid.uuid4())
    app.dependency_overrides[current_user] = lambda: CurrentUser(id=test_uid, is_anonymous=True)
    c = TestClient(app)
    original = c.get("/profile").json()["allergens"]
    with get_engine().connect() as conn:
        assert conn.execute(text("select 1 from barcodes where barcode = :b"), {"b": FAKE_BARCODE}).first() is None
        assert conn.execute(text("select 1 from user_products where barcode = :b"), {"b": FAKE_BARCODE}).first() is None
        c.public_bc = conn.execute(text(
            "select b.barcode from barcodes b join product_reports p on p.report_no = b.report_no "
            "where p.raw_material is not null limit 1")).scalar()
    c.put("/profile", json={"allergens": ["WHEAT", "MILK"]})
    yield c
    app.dependency_overrides.pop(current_user, None)
    with get_engine().begin() as conn:
        conn.execute(text("delete from scan_history where barcode = :b"), {"b": FAKE_BARCODE})
        conn.execute(text("delete from user_products where barcode = :b"), {"b": FAKE_BARCODE})
    c.put("/profile", json={"allergens": original})


@pytest.fixture()
def llm(monkeypatch):
    from app.routers import ocr as ocr_router
    from app.services import ocr
    calls = []
    ocr_router._hits.clear()

    def fake(image, mime, names):
        calls.append(1)
        return {"is_ingredient_label": True, "product_name": "사진속이름",
                "ingredients_text": "밀가루, 정제수, 탈지분유",
                "allergens": [{"code": "WHEAT", "evidence": "밀가루"}], "may_contain": ["EGG"]}
    monkeypatch.setattr(ocr, "call_llm", fake)
    return calls


def scan(client, barcode, name=None):
    data = {"barcode": barcode} | ({"product_name": name} if name else {})
    return client.post("/ocr/scan", data=data, files={"image": ("a.jpg", JPEG, "image/jpeg")})


@db
def test_scan_public_skips_llm_and_insert(client, llm):
    if not client.public_bc:
        pytest.skip("원재료가 있는 공공데이터 바코드가 DB 에 없음")
    r = scan(client, client.public_bc)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "public" and body["user_product_id"] is None
    assert body["product"]["data_source"] == "public" and llm == []


@db
def test_scan_created_then_existing_then_lookup_and_history(client, llm):
    r = scan(client, FAKE_BARCODE, name="  내 과자 ")
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["status"] == "created" and b["verdict"] == "danger" and len(llm) == 1
    assert b["product"]["product_name"] == "내 과자" and b["product"]["raw_material"].startswith("밀가루")
    assert {a["code"] for a in b["allergens"]} == {"WHEAT", "MILK"}
    uid = b["user_product_id"]

    again = scan(client, FAKE_BARCODE).json()                     # 두 번째: 등록 안 하고 LLM 도 안 부름
    assert again["status"] == "existing" and again["user_product_id"] == uid and len(llm) == 1

    look = client.get(f"/products/barcode/{FAKE_BARCODE}")
    assert look.status_code == 200 and look.json()["data_source"] == "user_ocr"
    assert look.json()["user_product_id"] == uid

    j = client.get(f"/products/user/{uid}/judge").json()
    assert j["verdict"] == "danger" and j["ocr"]["may_contain"][0]["code"] == "EGG"

    h = client.post("/history", json={"user_product_id": uid})
    assert h.status_code == 201 and h.json()["product"]["user_product_id"] == uid
    assert any(x["user_product_id"] == uid for x in client.get("/history").json())
    assert client.post("/history", json={"report_no": "1", "user_product_id": uid}).status_code == 422

    assert client.delete(f"/products/user/{uid}").status_code == 204
    assert client.get(f"/products/user/{uid}/judge").status_code == 404
    assert client.get(f"/products/barcode/{FAKE_BARCODE}").json()["can_register_by_ocr"] is True


@db
def test_scan_validation(client, llm):
    assert scan(client, "12-34").status_code == 422
    assert client.post("/ocr/scan", data={"barcode": FAKE_BARCODE},
                       files={"image": ("a.txt", b"hello", "text/plain")}).status_code == 415
    client.put("/profile", json={"allergens": []})
    try:
        r = scan(client, FAKE_BARCODE)
        assert r.status_code == 400 and r.json()["action"] == "set_profile" and llm == []
    finally:
        client.put("/profile", json={"allergens": ["WHEAT", "MILK"]})
