# 성분표 사진(OCR) 등록 API — FE 연동 안내

## 화면 흐름
1. 바코드 스캔 → `GET /products/barcode/{barcode}`
   - **200**: `data_source`로 출처 구분
     - `"public"` + `has_raw_material: true` → `GET /products/{report_no}/judge` (기존과 동일)
     - `"user_ocr"` → `GET /products/user/{user_product_id}/judge`
     - `"public"` + `has_raw_material: false` → 원재료 정보가 없음. 성분표 촬영 유도
   - **404** `{"fallback":"search_by_name","can_register_by_ocr":true}` → 제품명 검색 또는 **성분표 촬영** 선택
2. 성분표 촬영 → `POST /ocr/scan` (아래). 응답에 판정이 포함되므로 judge를 따로 부를 필요 없음.
3. 이력 저장 → `POST /history`
   - 공공데이터 제품: `{"report_no": "...", "barcode": "..."}` (기존과 동일)
   - OCR 제품: `{"user_product_id": 12}`. 두 값 중 **하나만** 보낸다(둘 다·둘 다 없음 → 422).

## `POST /ocr/scan` — 바코드 + 사진 → 판정·등록
`multipart/form-data`

| 필드 | 필수 | 설명 |
|---|---|---|
| `image` | O | JPEG/PNG/WEBP, 최대 5MB. **긴 변 1600px 안팎 JPEG로 줄여서** 전송 권장. 아이폰 HEIC는 변환 필요 |
| `barcode` | O | 스캔한 바코드 (하이픈 등은 서버가 제거, 숫자 8~14자리) |
| `product_name` | X | 사용자가 입력한 제품명. 없으면 사진에서 읽은 이름 → 공공데이터 이름 순으로 채움 |

응답은 항상 **200**이고, `status`로 세 경우를 구분한다.

| `status` | 의미 | 서버 동작 | 화면 안내 예시 |
|---|---|---|---|
| `public` | 공공데이터에 이미 원재료 정보가 있음 | 등록 안 함, 사진 분석 안 함 | "공공데이터에 등록된 제품입니다" |
| `existing` | 이미 사진으로 등록된 바코드 | 재등록 안 함, 저장된 정보로 판정 | "이전에 등록된 성분표로 확인했습니다" |
| `created` | 어디에도 없음 | 사진 분석 후 **새로 등록** | "성분표를 등록했습니다" |

`public`/`existing`이면 사진은 분석하지 않는다(빠르고 비용 없음). 분석은 `created`일 때만 2~5초 걸린다 → 로딩 표시 필요.

```jsonc
{
  "status": "created", "barcode": "8809999000017", "user_product_id": 12,  // public이면 null
  "product": { "data_source": "user_ocr", "source": "USER_OCR", "product_name": "내 과자",
               "raw_material": "밀가루, 정제수, 탈지분유", "report_no": null, ... },
  "verdict": "danger",                 // danger | caution | safe  (기존 judge와 동일)
  "allergens": [{"code":"WHEAT","name_ko":"밀","level":"danger"}],
  "matched": [...], "unresolved": [...], "reasons": ["direct_match"], "profile": ["WHEAT","MILK"],
  "ocr": {                             // public이면 이 필드 없음
    "allergens": [{"code":"WHEAT","level":"danger","sources":["dictionary","llm"],"evidence":"밀가루"}],
    "may_contain": [{"code":"EGG","name_ko":"알류(가금류)"}],          // "같은 제조시설" 문구
    "may_contain_in_profile": [], "model": "google/gemini-3.8-flash" },
  "disclaimer": "본 결과는 ... 사진 인식(AI)으로 등록된 제품이라 오류가 있을 수 있습니다."
}
```
- 판정은 사용자 프로필 기준이며 기존 `GET /products/{report_no}/judge`와 **같은 모양**이다(공통 컴포넌트 재사용 가능).
- `reasons`에 `ocr_estimate`가 있으면 "AI가 추정한 성분"이라는 표시를 권장. `matched[].start/end`는 `product.raw_material` 기준 위치.
- `ocr.may_contain_in_profile`이 비어 있지 않으면 교차오염 주의 문구를 따로 표시.

## 오류 코드 (`/ocr/scan`)
| 코드 | 원인 | FE 처리 |
|---|---|---|
| 400 `{"action":"set_profile"}` | 프로필 비어 있음 | 프로필 설정 화면으로 이동 |
| 413 / 415 | 5MB 초과 / 이미지 형식 아님 | 축소·JPEG 변환 후 재시도 |
| 422 | 바코드 형식 오류, 또는 성분표 글자를 못 읽음 | `detail` 메시지 표시, 재촬영 유도 |
| 429 | 분당 요청 제한 초과 | 잠시 후 재시도 |
| 502 / 503 / 504 | AI 분석 실패·미설정·시간 초과 | "잠시 후 다시 시도" |

## 기타
- 잘못 등록된 제품 삭제: `DELETE /products/user/{user_product_id}` (204). 삭제 후 같은 바코드로 다시 촬영하면 새로 등록된다. 이력은 남는다.
- 저장 없이 분석만: `POST /ocr/allergens` (`image`만 전송, 프로필과 무관한 전체 알레르겐 추정).
- `GET /history` 목록 항목에 `user_product_id`가 추가됨(공공데이터 제품은 `null`).
- 모든 API 명세와 시험: 서버의 `/docs` 페이지.
