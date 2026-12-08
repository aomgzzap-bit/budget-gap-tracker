"""
1단계: 지방재정365 '세부사업별 세출현황' 엑셀 구조 진단 및 서울·경기 본청 스크리닝

실행:
    python src/01_eda_screening.py
    python src/01_eda_screening.py --input data/raw/2025_세부사업별세출현황.xlsx

동작 순서
  1) 진단: 상단 행에서 '단위:' 표기와 헤더(1~2단 병합 헤더)를 찾아 실제 컬럼명을 확정한다.
     단위 표기를 찾지 못하면 추정하지 않고 중단한다 (--unit 으로 명시 지정 가능).
  2) 필터: 지역 ∈ {서울, 경기} AND 자치단체 == '본청' 만 남긴다 (자치구·시군 제외).
  3) 검증: 집행잔액 == 예산현액 - 지출액, 예산현액_계 == 재원별 합 을 행 단위로 대조한다.
  4) 산출: 집행률 = 지출액 / 예산현액 * 100 (예산현액 0원 행은 집행률 결측)
     - 금고 예치·예비비·내부거래·채무상환·보조금 반환·법정 이전재원은 '비사업성'으로 표시해
       순위에서만 제외하고, 목록은 outputs/audit/01_nonproject_flagged.csv 로 남긴다
     - 예산현액 10억 원 이상 사업 중 지자체별 집행률 하위 30건
     - 지자체별 집행잔액 상위 30건
     - 분야·부문별 집계표, 분야별 집계표
     - 진단 리포트(JSON)

모든 결과 행에는 원자료 추적용 source_file, source_row(엑셀 행 번호)가 붙는다.
원자료에는 부서(실·국) 컬럼이 없으므로 동일 세부사업명이 같은 회계 안에 여러 번 나올 수 있다.
이 경우 임의로 합산하지 않고 각 행을 별개 사업 단위로 유지한다 (중복 현황은 진단 리포트에 기록).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

import pandas as pd
from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[1]
RAW_DIR = ROOT / "data" / "raw"
OUT_DIR = ROOT / "data" / "processed"
AUDIT_DIR = ROOT / "outputs" / "audit"

TARGET_REGIONS = {"서울": "서울특별시", "경기": "경기도"}
# 원자료 표기가 정식 명칭으로 들어온 경우도 수용
REGION_ALIASES = {"서울": "서울", "서울특별시": "서울", "경기": "경기", "경기도": "경기"}
TARGET_GOV = "본청"

BUDGET_THRESHOLD_WON = 1_000_000_000  # 10억 원
TOP_N = 30
HEADER_SCAN_ROWS = 15

UNIT_MULTIPLIER = {"원": 1, "천원": 1_000, "백만원": 1_000_000}

# 원자료 헤더 → 표준 컬럼명. 필수 컬럼이 하나라도 없으면 중단한다.
REQUIRED = {
    "지역": "지역",
    "자치단체": "자치단체",
    "회계": "회계",
    "세부사업명": "세부사업명",
    "예산현액_계": "예산현액",
    "지출액": "지출액",
    "집행잔액": "집행잔액",
    "분야": "분야",
    "부문": "부문",
}
OPTIONAL = {
    "예산현액_국비": "예산현액_국비",
    "예산현액_시도비": "예산현액_시도비",
    "예산현액_시군구비": "예산현액_시군구비",
    "예산현액_기타": "예산현액_기타",
}
# 비사업성 항목: 집행률 개념이 사업 성과와 무관한 재무·이전 항목.
# 2025 원자료 서울·경기 본청 세부사업명을 전수 검토해 정한 규칙이다 (공백 제거 후 정규식 매칭).
# 원자료 행은 삭제하지 않고 플래그만 달며, 순위 산출에서만 제외한다.
NONPROJECT_RULES = [
    ("자금예치", r"예치"),                                   # 도금고 예치, 여유자금 예치, 예치금
    ("예비비", r"예비비"),
    ("회계·기금간 내부거래", r"전출|예탁|예수금|기금및회계융자|기금.*적립"),
    ("채무상환", r"원리금|차입금|지방채.*상환|지방채증권|공채.*상환|기금.*상환"),
    ("보조금 반환", r"보조금(이자)?반환|^반환금"),
    ("법정 이전재원", r"교부금|재정보전금"),
]
# 위 규칙에 걸리지만 실제 사업으로 확인된 이름 패턴 (오탐 방지)
NONPROJECT_EXCEPTIONS = r"보상금상환|부채상환연장|성실상환자|반환공여구역|반환구역개발|반환보증"

AMOUNT_COLS = ["예산현액", "지출액", "집행잔액",
               "예산현액_국비", "예산현액_시도비", "예산현액_시군구비", "예산현액_기타"]


def norm(v) -> str | None:
    if v is None:
        return None
    s = re.sub(r"\s+", "", str(v))
    return s or None


# ---------------------------------------------------------------- 1) 진단
def diagnose(ws) -> dict:
    head = [list(r) for r in ws.iter_rows(min_row=1, max_row=HEADER_SCAN_ROWS, values_only=True)]

    unit, unit_cell = None, None
    for ri, row in enumerate(head, start=1):
        for ci, v in enumerate(row):
            m = re.search(r"단위\s*[:：]?\s*(백만\s*원|천\s*원|원)", str(v or ""))
            if m:
                unit, unit_cell = m.group(1).replace(" ", ""), f"R{ri}C{ci + 1}"
                break
        if unit:
            break

    hdr_idx = next((i for i, row in enumerate(head) if "세부사업명" in [norm(v) for v in row]), None)
    if hdr_idx is None:
        raise SystemExit(f"[진단 실패] 상위 {HEADER_SCAN_ROWS}행에서 '세부사업명' 헤더를 찾지 못했습니다.")

    top = [norm(v) for v in head[hdr_idx]]
    sub = [norm(v) for v in head[hdr_idx + 1]] if hdr_idx + 1 < len(head) else [None] * len(top)
    # 2단 헤더 여부: 다음 행에 데이터가 아닌 텍스트(계/국비 등)만 있으면 하위 헤더로 본다
    sub_is_header = any(s for s in sub) and not any(isinstance(v, (int, float)) for v in head[hdr_idx + 1])

    names, last_top = [], None
    for t, s in zip(top, sub if sub_is_header else [None] * len(top)):
        if t:
            last_top = t
        if s:
            names.append(f"{t or last_top}_{s}")
        else:
            names.append(t)

    data_start = hdr_idx + (2 if sub_is_header else 1) + 1  # 1-based 엑셀 행 번호
    return {
        "unit": unit,
        "unit_cell": unit_cell,
        "header_row": hdr_idx + 1,
        "two_level_header": sub_is_header,
        "raw_columns": names,
        "data_start_row": data_start,
        "preview_rows": [[None if v is None else str(v) for v in r] for r in head[:data_start + 2]],
    }


def build_colmap(raw_columns: list[str | None]) -> dict[str, int]:
    idx = {c: i for i, c in enumerate(raw_columns) if c}
    missing = [k for k in REQUIRED if k not in idx]
    if missing:
        raise SystemExit(
            "[진단 실패] 필수 컬럼을 찾지 못했습니다: " + ", ".join(missing)
            + "\n  실제 컬럼: " + ", ".join(str(c) for c in raw_columns)
        )
    colmap = {REQUIRED[k]: idx[k] for k in REQUIRED}
    colmap.update({OPTIONAL[k]: idx[k] for k in OPTIONAL if k in idx})
    return colmap


# ---------------------------------------------------------------- 2) 로드 + 필터
def load_filtered(ws, diag: dict, colmap: dict[str, int], source_file: str):
    i_region, i_gov = colmap["지역"], colmap["자치단체"]
    width = len(diag["raw_columns"])
    rows, total = [], 0
    gov_values: dict[str, dict[str, int]] = {}
    for excel_row, r in enumerate(ws.iter_rows(min_row=diag["data_start_row"], values_only=True),
                                  start=diag["data_start_row"]):
        if r is None or all(v is None for v in r):
            continue
        total += 1
        r = tuple(r) + (None,) * (width - len(r))  # read_only 모드에서 뒤쪽 빈 셀이 잘리는 경우 대비
        region = REGION_ALIASES.get(norm(r[i_region]) or "")
        if region is None:
            continue
        gov = norm(r[i_gov]) or ""
        gov_values.setdefault(region, {}).setdefault(gov, 0)
        gov_values[region][gov] += 1
        if gov != TARGET_GOV:
            continue
        rec = {k: r[i] for k, i in colmap.items()}
        rec["지역"] = region
        rec["source_file"] = source_file
        rec["source_row"] = excel_row
        rows.append(rec)

    df = pd.DataFrame(rows)
    return df, total, gov_values


def to_won(df: pd.DataFrame, multiplier: int) -> tuple[pd.DataFrame, dict]:
    non_numeric = {}
    for c in [c for c in AMOUNT_COLS if c in df.columns]:
        raw = df[c]
        num = pd.to_numeric(raw.astype(str).str.replace(",", "").str.strip()
                            .replace({"": None, "None": None}), errors="coerce")
        bad = num.isna() & raw.notna()
        if bad.any():
            non_numeric[c] = int(bad.sum())
        df[c] = num * multiplier
    return df, non_numeric


def account_type(name: str) -> str:
    n = norm(name) or ""
    if n == "일반회계":
        return "일반회계"
    if "특별회계" in n:
        return "특별회계"
    if "기금" in n:
        return "기금"
    # 경기도 원자료는 특별회계명을 '소방안전' 등 접미어 없이 표기하는 경우가 있어
    # 추정 분류하지 않고 확인 필요로 남긴다.
    return "미분류(회계명확인필요)"


def nonproject_reason(name) -> str | None:
    n = norm(name) or ""
    if re.search(NONPROJECT_EXCEPTIONS, n):
        return None
    hits = [label for label, pat in NONPROJECT_RULES if re.search(pat, n)]
    return "; ".join(hits) or None


# ---------------------------------------------------------------- 3) 정합성 검증
def integrity(df: pd.DataFrame) -> pd.DataFrame:
    checks = []
    resid = df["예산현액"] - df["지출액"] - df["집행잔액"]
    checks.append(("집행잔액≠예산현액-지출액", resid.abs() >= 1, resid))
    src = [c for c in ["예산현액_국비", "예산현액_시도비", "예산현액_시군구비", "예산현액_기타"] if c in df.columns]
    if len(src) == 4:
        d = df["예산현액"] - df[src].sum(axis=1)
        checks.append(("예산현액_계≠재원별합", d.abs() >= 1, d))
    checks.append(("지출액>예산현액", df["지출액"] > df["예산현액"], df["지출액"] - df["예산현액"]))
    checks.append(("음수금액", (df[["예산현액", "지출액", "집행잔액"]] < 0).any(axis=1), pd.Series(0, index=df.index)))

    out = []
    for name, mask, diff in checks:
        if mask.any():
            sub = df.loc[mask, ["source_file", "source_row", "지역", "회계", "세부사업명",
                                "예산현액", "지출액", "집행잔액"]].copy()
            sub["check"] = name
            sub["diff_won"] = diff[mask]
            out.append(sub)
    return pd.concat(out) if out else pd.DataFrame()


# ---------------------------------------------------------------- 4) 산출
def summarize(df: pd.DataFrame, keys: list[str]) -> pd.DataFrame:
    g = df.groupby(keys, dropna=False).agg(
        사업수=("세부사업명", "size"),
        사업수_10억이상=("예산현액", lambda s: int((s >= BUDGET_THRESHOLD_WON).sum())),
        예산현액=("예산현액", "sum"),
        지출액=("지출액", "sum"),
        집행잔액=("집행잔액", "sum"),
    ).reset_index()
    g["집행률"] = (g["지출액"] / g["예산현액"].where(g["예산현액"] > 0) * 100).round(2)
    return g.sort_values(keys[:-1] + ["집행잔액"], ascending=[True] * (len(keys) - 1) + [False])


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", type=Path, default=None, help="세부사업별 세출현황 xlsx (기본: data/raw/*세출현황*.xlsx)")
    ap.add_argument("--unit", choices=list(UNIT_MULTIPLIER), default=None,
                    help="엑셀에 단위 표기가 없을 때만 명시 지정")
    args = ap.parse_args()

    src = args.input
    if src is None:
        cands = sorted(RAW_DIR.glob("*세출현황*.xlsx"))
        if len(cands) != 1:
            raise SystemExit(f"[입력] data/raw 에서 세출현황 xlsx 를 1개로 특정할 수 없습니다: {cands}")
        src = cands[0]
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    AUDIT_DIR.mkdir(parents=True, exist_ok=True)

    print(f"[1/4] 진단: {src.name}")
    wb = load_workbook(src, read_only=True, data_only=True)
    ws = wb.worksheets[0]
    diag = diagnose(ws)
    if diag["unit"] is None and args.unit is None:
        raise SystemExit("[진단 실패] '단위:' 표기를 찾지 못했습니다. 원자료를 확인한 뒤 --unit 으로 지정하세요.")
    if args.unit and diag["unit"] and args.unit != diag["unit"]:
        raise SystemExit(f"[진단 실패] --unit={args.unit} 이 파일 표기({diag['unit']})와 다릅니다.")
    unit = args.unit or diag["unit"]
    colmap = build_colmap(diag["raw_columns"])
    print(f"  시트='{ws.title}', 헤더행={diag['header_row']}, 2단헤더={diag['two_level_header']}, "
          f"데이터시작행={diag['data_start_row']}, 단위={unit} ({diag['unit_cell'] or '--unit 지정'})")
    print(f"  실제 컬럼: {diag['raw_columns']}")

    print("[2/4] 서울·경기 본청 필터링 (전체 행 스캔, 수 분 소요)")
    df, total_rows, gov_values = load_filtered(ws, diag, colmap, src.name)
    wb.close()
    if df.empty:
        raise SystemExit("[필터] 서울·경기 본청 행이 0건입니다. 지역/자치단체 표기를 확인하세요: "
                         + json.dumps({k: list(v)[:10] for k, v in gov_values.items()}, ensure_ascii=False))
    df, non_numeric = to_won(df, UNIT_MULTIPLIER[unit])
    df["자치단체명"] = df["지역"].map(TARGET_REGIONS)
    df["회계구분"] = df["회계"].map(account_type)
    df["집행률"] = (df["지출액"] / df["예산현액"].where(df["예산현액"] > 0) * 100).round(2)
    df["비사업성_사유"] = df["세부사업명"].map(nonproject_reason)
    df["비사업성"] = df["비사업성_사유"].notna()
    print(f"  전체 {total_rows:,}행 → 본청 {len(df):,}행 "
          + ", ".join(f"{r}={n:,}" for r, n in df["지역"].value_counts().items()))

    print("[3/4] 정합성 검증")
    bad = integrity(df)
    if not bad.empty:
        p = AUDIT_DIR / "01_excel_integrity_mismatch.csv"
        bad.to_csv(p, index=False, encoding="utf-8-sig")
        print(f"  ! 불일치 {len(bad):,}건 → {p.relative_to(ROOT)}")
    else:
        print("  산식 불일치 0건 (집행잔액=예산현액-지출액, 예산현액=재원별합, 지출액≤예산현액)")

    print("[4/4] 산출물 저장")
    front = ["source_file", "source_row", "지역", "자치단체명", "회계구분", "회계", "분야", "부문",
             "세부사업명", "예산현액", "지출액", "집행잔액", "집행률", "비사업성", "비사업성_사유"]
    df = df[front + [c for c in df.columns if c not in front]]

    proj = df[~df["비사업성"]]  # 순위는 실제 사업만 대상
    big = df[df["예산현액"] >= BUDGET_THRESHOLD_WON]
    big_proj = proj[proj["예산현액"] >= BUDGET_THRESHOLD_WON]
    low = (big_proj.sort_values(["지역", "집행률", "집행잔액"], ascending=[True, True, False])
                   .groupby("지역", group_keys=False).head(TOP_N))
    low.insert(0, "순위", low.groupby("지역").cumcount() + 1)
    unspent = (proj.sort_values(["지역", "집행잔액"], ascending=[True, False])
                   .groupby("지역", group_keys=False).head(TOP_N))
    unspent.insert(0, "순위", unspent.groupby("지역").cumcount() + 1)

    outputs = {
        "01_bonchung_all.csv": df,
        "01_low_execution_rate_bottom30.csv": low,
        "01_unspent_balance_top30.csv": unspent,
        # 전체 합계는 원자료와 대조 가능하도록 비사업성 포함, 사업만 본 집계는 별도 파일
        "01_summary_by_field_sector.csv": summarize(df, ["지역", "분야", "부문"]),
        "01_summary_by_field_sector_projects_only.csv": summarize(proj, ["지역", "분야", "부문"]),
        "01_summary_by_field.csv": summarize(df, ["지역", "분야"]),
        "01_summary_by_field_projects_only.csv": summarize(proj, ["지역", "분야"]),
        "01_summary_by_account.csv": summarize(df, ["지역", "회계구분", "회계"]),
    }
    for name, frame in outputs.items():
        frame.to_csv(OUT_DIR / name, index=False, encoding="utf-8-sig")
        print(f"  {OUT_DIR.relative_to(ROOT) / name}  ({len(frame):,}행)")

    flagged = df[df["비사업성"]].sort_values(["지역", "비사업성_사유", "예산현액"], ascending=[True, True, False])
    p = AUDIT_DIR / "01_nonproject_flagged.csv"
    flagged.to_csv(p, index=False, encoding="utf-8-sig")
    print(f"  {p.relative_to(ROOT)}  ({len(flagged):,}행, 사람 검토용)")

    dup = df.duplicated(["지역", "회계", "세부사업명"], keep=False)
    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "source_file": src.name,
        "sheet": ws.title,
        **{k: v for k, v in diag.items() if k != "preview_rows"},
        "unit_applied": unit,
        "column_mapping": {k: diag["raw_columns"][i] for k, i in colmap.items()},
        "total_data_rows": total_rows,
        "region_government_counts": gov_values,
        "filtered_rows_by_region": df["지역"].value_counts().to_dict(),
        "rows_by_account_type": df.groupby(["지역", "회계구분"]).size()
                                  .rename("n").reset_index().to_dict("records"),
        "budget_zero_rows": df.loc[df["예산현액"] == 0, "지역"].value_counts().to_dict(),
        "budget_ge_1bn_rows": big["지역"].value_counts().to_dict(),
        "budget_ge_1bn_project_rows": big_proj["지역"].value_counts().to_dict(),
        "nonproject_rules": {label: pat for label, pat in NONPROJECT_RULES},
        "nonproject_exceptions": NONPROJECT_EXCEPTIONS,
        "nonproject_by_reason": flagged.groupby(["지역", "비사업성_사유"])
                                       .agg(n=("세부사업명", "size"), 예산현액=("예산현액", "sum"))
                                       .reset_index().to_dict("records"),
        "duplicate_name_rows_same_account": int(dup.sum()),
        "non_numeric_amount_cells": non_numeric,
        "integrity_mismatch_rows": int(len(bad)),
        "totals_won": df.groupby("지역")[["예산현액", "지출액", "집행잔액"]].sum().astype("int64")
                        .to_dict("index"),
        "notes": [
            "원자료에 부서(실·국) 컬럼이 없음: 동일 세부사업명 중복 행은 합산하지 않고 개별 유지",
            "집행 기준일은 엑셀 내부에 표기되지 않음: 지방재정365 다운로드 화면의 기준일을 별도 기록할 것",
            "회계구분 '미분류'는 회계명에 '특별회계/기금' 접미어가 없는 경우로, 원자료 회계명을 그대로 보존함",
        ],
        "preview_rows": diag["preview_rows"],
    }
    (OUT_DIR / "01_diagnostics.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"  {OUT_DIR.relative_to(ROOT) / '01_diagnostics.json'}")


if __name__ == "__main__":
    sys.exit(main())
