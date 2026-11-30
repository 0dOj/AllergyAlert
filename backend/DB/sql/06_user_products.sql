-- 7단계: OCR 로 등록한 제품 (공공데이터에 원재료 정보가 없는 바코드용)
-- postgres 계정(SQL Editor)으로 한 번 실행한다. 여러 번 실행해도 안전하다.
-- 05_roles.sql 을 먼저 실행해 app_backend 계정이 있어야 한다.

-- 1) OCR 등록 제품: 바코드 1개당 1행
create table if not exists public.user_products (
  id            bigint generated always as identity primary key,
  barcode       text not null unique,                 -- 정규화된 바코드
  product_name  text,                                 -- 사용자가 입력했거나 사진에서 읽은 이름
  raw_material  text not null,                        -- OCR 로 읽은 원재료 원문 (판정은 이 글자로 다시 계산)
  ocr_allergens jsonb not null default '[]'::jsonb,   -- 등록 시점 OCR 결과 (code, level, sources, evidence)
  may_contain   jsonb not null default '[]'::jsonb,   -- 교차오염 주의 문구의 알레르겐
  model         text,                                 -- 사용한 LLM
  created_at    timestamptz not null default now()
);

-- 2) 이력에서 OCR 제품을 가리킬 수 있게 (품목보고번호가 없으므로)
alter table public.scan_history
  add column if not exists user_product_id bigint
  references public.user_products(id) on delete set null;

-- 3) RLS + 권한: 백엔드 계정만 읽고 쓴다
alter table public.user_products enable row level security;
grant select, insert, update, delete on public.user_products to app_backend;
grant usage, select on all sequences in schema public to app_backend;
drop policy if exists backend_user_products on public.user_products;
create policy backend_user_products on public.user_products for all to app_backend using (true) with check (true);

-- 4) 확인: 아래가 user_products / user_product_id 를 한 줄씩 보여주면 완료
select 'user_products' as created, count(*) from public.user_products
union all
select 'scan_history.user_product_id', count(*) from information_schema.columns
 where table_name = 'scan_history' and column_name = 'user_product_id';
