import time
import uuid
from collections import defaultdict, deque

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse

from .. import config
from ..auth import CurrentUser, user_if_member
from ..barcode import MAX_LEN, MIN_LEN, is_valid_length, normalize_barcode
from ..db import get_engine
from ..deps import get_dictionary
from ..services import ocr
from ..services import user_products as up
from ..services.check import DISCLAIMER, build_result
from ..services.members import NO_ALLERGENS_BODY, get_member, member_problem
from ..services.profile import get_profile_codes

router = APIRouter(tags=["ocr"])

# 프로세스 메모리 기반 IP 당 분당 요청 제한 (단일 인스턴스용, 비용 방어)
_hits: dict[str, deque[float]] = defaultdict(deque)


def _rate_limit(key: str) -> None:
    now, limit = time.monotonic(), config.ocr_rate_limit_per_min()
    q = _hits[key]
    while q and now - q[0] >= 60:
        q.popleft()
    if len(q) >= limit:
        raise HTTPException(429, "요청이 너무 많습니다. 잠시 후 다시 시도해 주세요.")
    q.append(now)


def _read_image(image: UploadFile) -> tuple[bytes, str]:
    limit = config.ocr_max_image_bytes()
    data = image.file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(413, f"이미지는 {limit // (1024 * 1024)}MB 이하만 가능합니다.")
    mime = ocr.detect_image_type(data)
    if mime is None:
        raise HTTPException(415, "JPEG, PNG, WEBP 이미지만 지원합니다.")
    return data, mime


def _analyze(request: Request, image: UploadFile) -> dict:
    """사진 검사 -> 비용 제한 -> LLM -> 사전 재검사. 성분표가 아니면 422."""
    data, mime = _read_image(image)
    _rate_limit(request.client.host if request.client else "unknown")
    d = get_dictionary()
    try:
        llm = ocr.call_llm(data, mime, d.names)
    except ocr.OcrError as e:
        raise HTTPException(e.status, e.message)
    result = ocr.combine(llm, d)
    if not result["ingredients_text"]:
        raise HTTPException(422, "성분표(원재료명)를 찾지 못했습니다. 글자가 선명하게 나오도록 다시 촬영해 주세요.")
    return result


@router.post("/ocr/allergens")
def ocr_allergens(request: Request, image: UploadFile = File(...)):
    """성분표 사진 1장 -> 알레르기 유발 추정 물질. 저장하지 않는다(분석만).
    (참고용: 사진 인식과 AI 추정에는 오류가 있을 수 있다)"""
    result = _analyze(request, image)
    return {**result, "model": config.openrouter_model(), "disclaimer": DISCLAIMER}


@router.post("/ocr/scan")
def ocr_scan(request: Request, image: UploadFile = File(...), barcode: str = Form(...),
             product_name: str | None = Form(None),
             member_id: uuid.UUID | None = Form(None),
             user: CurrentUser | None = Depends(user_if_member)):
    """바코드 + 성분표 사진 -> 판정 + 등록. status 로 세 경우를 구분한다.
      public   : 공공데이터에 원재료가 있음. 등록·LLM 호출 없이 공공데이터 판정을 돌려준다.
      existing : 이미 OCR 로 등록된 바코드. 다시 등록하지 않고 저장된 내용으로 판정한다.
      created  : 어디에도 없음. 사진을 분석해 새로 등록하고 판정한다.
    member_id 는 선택: 주면 토큰이 필요하고 내 구성원의 알레르겐으로 판정한다."""
    normalized = normalize_barcode(barcode)
    if not is_valid_length(normalized):
        raise HTTPException(422, f"바코드는 숫자 {MIN_LEN}~{MAX_LEN}자리여야 합니다.")
    d = get_dictionary()

    with get_engine().connect() as conn:
        member = None
        if member_id is None:
            selected = get_profile_codes(conn)
            if not selected:   # LLM 비용을 쓰기 전에 먼저 확인
                return JSONResponse(status_code=400, content={
                    "detail": "알레르겐 프로필을 먼저 설정하세요.", "action": "set_profile"})
        else:
            member = get_member(conn, user.id, member_id, d.names)
            problem = member_problem(member)
            if problem is not None:
                return problem
            selected = member["codes"]
        public = up.find_public(conn, normalized)
        user_row = up.find_user_by_barcode(conn, normalized)
        status = up.classify(public, user_row)
        try:
            if status == up.PUBLIC:
                result = build_result(conn, public["report_no"], normalized, selected, d, member)
                return {"status": status, "barcode": normalized, "user_product_id": None, **result}
            if status == up.EXISTING:
                return {"status": status, "barcode": normalized, "user_product_id": user_row["id"],
                        **up.build_user_result(user_row, selected, d, member)}
        except ValueError:
            if member is None:
                raise
            return JSONResponse(status_code=400, content=NO_ALLERGENS_BODY)

    analyzed = _analyze(request, image)          # created: 여기서만 LLM 을 부른다
    name = (product_name or "").strip()[:200] or analyzed["product_name"] or (public or {}).get("product_name")
    with get_engine().begin() as conn:
        row, inserted = up.insert_user(conn, normalized, name, analyzed, config.openrouter_model())
    status = up.CREATED if inserted else up.EXISTING   # 같은 바코드가 동시에 등록된 경우
    try:
        result = up.build_user_result(row, selected, d, member)
    except ValueError:
        if member is None:
            raise
        return JSONResponse(status_code=400, content=NO_ALLERGENS_BODY)
    return {"status": status, "barcode": normalized, "user_product_id": row["id"], **result}
