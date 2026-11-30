"""OCR 로 등록한 제품(user_products)과 공공데이터를 바코드로 연결한다.

바코드 하나의 상태는 세 가지 중 하나다 (위에서부터 먼저 맞는 것):
  public   : 공공데이터에 원재료 정보까지 있다       -> 등록하지 않는다 (LLM 도 부르지 않는다)
  existing : 이미 OCR 로 등록된 바코드다             -> 다시 등록하지 않고 저장된 것을 쓴다
  created  : 어디에도 없다                           -> OCR 결과를 새로 등록한다
공공데이터에 바코드는 있지만 원재료가 없는 제품은 판정할 수 없으므로 'created' 쪽으로 보낸다.
"""
import json

from sqlalchemy import text

from .check import DISCLAIMER
from .matcher import Dictionary, judge

PUBLIC = "public"
EXISTING = "existing"
CREATED = "created"

# F-03: C005 -> I2570 순서. 같은 바코드에 품목보고번호가 여러 개일 수 있어 limit 1
PUBLIC_LOOKUP_SQL = text("""
    select b.barcode, b.source, b.report_no, b.product_name, b.maker_name, b.food_type,
           b.industry, b.shelf_life_text,
           (b.end_dt is not null or b.clsbiz_dt is not null) as discontinued,
           (p.raw_material is not null) as has_raw_material
    from barcodes b
    left join product_reports p on p.report_no = b.report_no
    where b.barcode = :barcode
    order by (p.raw_material is not null) desc, case b.source when 'C005' then 0 else 1 end
    limit 1
""")

_USER_COLS = "id, barcode, product_name, raw_material, ocr_allergens, may_contain, model, created_at"


def find_public(conn, barcode: str) -> dict | None:
    row = conn.execute(PUBLIC_LOOKUP_SQL, {"barcode": barcode}).mappings().first()
    return dict(row) if row else None


def find_user_by_barcode(conn, barcode: str) -> dict | None:
    row = conn.execute(text(f"select {_USER_COLS} from user_products where barcode = :b"),
                       {"b": barcode}).mappings().first()
    return dict(row) if row else None


def find_user_by_id(conn, user_product_id: int) -> dict | None:
    row = conn.execute(text(f"select {_USER_COLS} from user_products where id = :i"),
                       {"i": user_product_id}).mappings().first()
    return dict(row) if row else None


def classify(public: dict | None, user: dict | None) -> str:
    if public and public["has_raw_material"]:
        return PUBLIC
    if user:
        return EXISTING
    return CREATED


def insert_user(conn, barcode: str, product_name: str | None, ocr: dict, model: str) -> tuple[dict, bool]:
    """새로 넣으면 (행, True). 같은 바코드가 동시에 들어와 이미 있으면 (기존 행, False)."""
    row = conn.execute(text(
        "insert into user_products (barcode, product_name, raw_material, ocr_allergens, may_contain, model) "
        "values (:b, :n, :r, cast(:a as jsonb), cast(:m as jsonb), :model) "
        f"on conflict (barcode) do nothing returning {_USER_COLS}"),
        {"b": barcode, "n": product_name or None, "r": ocr["ingredients_text"],
         "a": json.dumps(ocr["allergens"], ensure_ascii=False),
         "m": json.dumps(ocr["may_contain"], ensure_ascii=False), "model": model}).mappings().first()
    if row is not None:
        return dict(row), True
    return find_user_by_barcode(conn, barcode), False


def delete_user(conn, user_product_id: int) -> bool:
    return bool(conn.execute(text("delete from user_products where id = :i"), {"i": user_product_id}).rowcount)


def user_product_view(row: dict) -> dict:
    """프론트에 보여줄 제품 정보. 공공데이터 제품(check.fetch_product)과 같은 키를 쓴다."""
    return {
        "report_no": None, "barcode": row["barcode"], "source": "USER_OCR", "data_source": "user_ocr",
        "user_product_id": row["id"], "product_name": row["product_name"], "maker_name": None,
        "food_type": None, "shelf_life_text": None, "discontinued": None,
        "raw_material": row["raw_material"], "created_at": row["created_at"],
    }


def build_user_result(row: dict, selected: list[str], d: Dictionary,
                      member: dict | None = None) -> dict:
    """저장된 OCR 글자로 프로필(또는 구성원) 기준 판정을 다시 계산한다 (공공데이터 판정과 같은 모양).
    사전은 못 찾았지만 AI 가 지목한 알레르겐이 프로필에 있으면 caution 으로 올린다."""
    v = judge(row["raw_material"], selected, d).to_dict()
    have = {a["code"] for a in v["allergens"]}
    llm_only = [a for a in row["ocr_allergens"] or []
                if a.get("code") in selected and a["code"] not in have]
    for a in llm_only:
        v["allergens"].append({"code": a["code"], "name_ko": d.names.get(a["code"], a["code"]), "level": "caution"})
    if llm_only:
        v["reasons"].append("ocr_estimate")
        if v["verdict"] == "safe":
            v["verdict"] = "caution"
    may = [m for m in row["may_contain"] or [] if m.get("code") in selected]
    return {
        "product": user_product_view(row), **v, "profile": selected,
        "member": {"id": member["id"], "name": member["name"]} if member else None,
        "ocr": {"allergens": row["ocr_allergens"], "may_contain": row["may_contain"],
                "may_contain_in_profile": may, "model": row["model"]},
        "disclaimer": DISCLAIMER + " 사진 인식(AI)으로 등록된 제품이라 오류가 있을 수 있습니다.",
    }
