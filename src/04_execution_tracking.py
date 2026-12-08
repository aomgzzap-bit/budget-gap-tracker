"""4단계: 당해연도(2026) 집행 추적. 3단계 사업 목록에 지방재정365 월별 집행 자료(Sheet, src/fetch_lofin.py)를 붙인다.

질문: 2025에 못 쓰고도 2026에 유지·증액된 사업(핵심후보)이 2026에는 실제로 쓰이고 있는가?
      2026 예산서에 없던 사업(미편성 추정)은 이월된 돈을 2026에 쓰고 있는가?

연결 방법 (사업명만으로 연도를 건너지 않는다):
  1) 3단계 행(2025 xlsx 기준) ↔ 2025-12-31 Sheet 자료: (회계, 세부사업명, 예산현액, 지출액) 정확 일치 → 세부사업코드(dbiz_cd)
     금액이 다르면(사후 보정 가능) (회계, 세부사업명) 이 양쪽에서 하나뿐일 때만 '이름만 일치'로 연결하고 표시한다.
  2) dbiz_cd + 회계코드로 2026 자료를 찾는다. 코드가 없으면 같은 회계에서 이름이 하나뿐일 때만 '이름일치(코드 다름)'.
     2026에 같은 (코드, 회계)가 여러 행이면 합산하지 않고 '검토필요'로 남긴다.
  3) 2026 월말 자료마다 지출액·예산현액을 붙여 월별 집행률을 만든다(새 금액을 만들지 않고 API 값의 비율만 계산).

점검:
  - 명시이월 사업은 2026 예산현액에 이월액이 들어 있어야 한다 → 2026 (예산현액 - 편성액) 과 2025 명시이월액을 대조한다.
    (예산현액 - 편성액)은 전년도 이월 전체(명시·사고·계속비)로 보이므로 '같음' 또는 '이상'이 정상이고,
    '미달'은 이월액이 2026 현액에 보이지 않는 사업이라 따로 적는다.

표시 기준 (--track-rate, 기본 30%):
  A 핵심후보 중 2026 집행률이 기준 미만
  B 2026 미편성 추정 사업의 2026 예산현액·지출액 (전부)
  C 핵심후보가 아닌 2026 증액·신규 사업 중 2026 예산현액 10억 이상, 집행률 기준 미만

실행: python src/04_execution_tracking.py [--track-rate 30] [--skip-fetch] [--refresh-latest]
종료 코드: 0 정상, 1 오류, 3 자료를 받지 못했고 저장된 자료도 없어 건너뜀
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import fetch_lofin as lf  # noqa: E402

PROC = ROOT / "data" / "processed"
AUDIT = ROOT / "outputs" / "audit"
LAF = "1100000"
EXEC_YEAR, PREV_YEAR = 2026, 2025
MIN_BUDGET = 1_000_000_000


def load_snapshot(path: Path) -> pd.DataFrame:
    return pd.read_csv(path, dtype={"dbiz_cd": str, "acnt_dv_cd": str, "laf_cd": str, "exe_ymd": str})


def cached(fyr: int) -> list[str]:
    return sorted(p.stem.split("_")[-1] for p in lf.LOFIN_DIR.glob(f"세부사업별세출현황_{LAF}_{fyr}_*.csv"))


def gather(skip_fetch: bool, refresh_latest: bool) -> tuple[str, list[str]]:
    """(기준일, 월말 날짜들). 필요한 스냅샷을 받아 둔다."""
    if skip_fetch:
        have = cached(EXEC_YEAR)
        if not have or not lf.snapshot_path(PREV_YEAR, f"{PREV_YEAR}1231", LAF).exists():
            raise lf.FetchError("저장된 집행 자료가 없습니다.")
        asof = have[-1]
        return asof, [d for d in lf.month_ends(EXEC_YEAR, asof) if d in have]
    asof, n = lf.latest_asof(EXEC_YEAR, LAF)
    print(f"  기준일 {asof} ({n:,}행)")
    lf.fetch_snapshot(PREV_YEAR, f"{PREV_YEAR}1231", LAF)
    months = lf.month_ends(EXEC_YEAR, asof)
    for d in months:
        lf.fetch_snapshot(EXEC_YEAR, d, LAF)
    lf.fetch_snapshot(EXEC_YEAR, asof, LAF, refresh=refresh_latest)
    return asof, months


def link_2025(m: pd.DataFrame, a25: pd.DataFrame) -> pd.DataFrame:
    a = a25.rename(columns={"acnt_dv_nm": "회계", "dbiz_nm": "세부사업명"})
    a["_k"] = a["회계"] + "\x01" + a["세부사업명"]
    m = m.copy()
    m["_k"] = m["회계"] + "\x01" + m["세부사업명"]
    assert m["집행_source_row"].is_unique
    j = m.merge(a[["회계", "세부사업명", "bdg_cash_amt", "ep_amt", "dbiz_cd", "acnt_dv_cd"]],
                left_on=["회계", "세부사업명", "2025예산현액_원", "2025지출액_원"],
                right_on=["회계", "세부사업명", "bdg_cash_amt", "ep_amt"], how="left").drop(columns=["bdg_cash_amt", "ep_amt"])
    # 같은 이름·금액이 API에 여러 행이면 어느 코드인지 모르므로 연결하지 않는다
    multi = j["집행_source_row"].duplicated(keep=False)
    j.loc[multi, ["dbiz_cd", "acnt_dv_cd"]] = None
    j = j.drop_duplicates(subset=["집행_source_row"]).reset_index(drop=True)
    j["코드연결"] = j["dbiz_cd"].notna().map({True: "정확일치", False: ""})

    # 이름만 일치: 양쪽에서 (회계, 세부사업명)이 하나뿐인 경우
    uniq_api = a[~a["_k"].duplicated(keep=False)].set_index("_k")
    uniq_m = set(m.loc[~m["_k"].duplicated(keep=False), "_k"])
    for i in j.index[j["dbiz_cd"].isna()]:
        k = j.at[i, "_k"]
        if k in uniq_m and k in uniq_api.index:
            j.at[i, "dbiz_cd"] = uniq_api.at[k, "dbiz_cd"]
            j.at[i, "acnt_dv_cd"] = uniq_api.at[k, "acnt_dv_cd"]
            j.at[i, "코드연결"] = "이름만 일치(2025 금액 다름)"
    j.loc[j["dbiz_cd"].isna(), "코드연결"] = "연결 실패"
    return j.drop(columns="_k")


def find_2026(row: pd.Series, snap: pd.DataFrame, by_code: dict, by_name: dict) -> tuple[str, pd.Series | None]:
    if pd.notna(row["dbiz_cd"]):
        hits = by_code.get((row["dbiz_cd"], row["acnt_dv_cd"]), [])
        if len(hits) == 1:
            return "코드일치", snap.loc[hits[0]]
        if len(hits) > 1:
            return f"코드 다중행 {len(hits)}개(검토필요)", None
    hits = by_name.get((row["회계"], row["세부사업명"]), [])
    if len(hits) == 1:
        return "이름일치(코드 다름, 검토필요)", snap.loc[hits[0]]
    if len(hits) > 1:
        return f"이름 다중행 {len(hits)}개(검토필요)", None
    return "2026 집행자료 없음", None


def index(snap: pd.DataFrame) -> tuple[dict, dict]:
    by_code: dict = {}
    by_name: dict = {}
    for i, r in snap.iterrows():
        by_code.setdefault((r["dbiz_cd"], r["acnt_dv_cd"]), []).append(i)  # Sheet 자료에는 부서코드가 없다
        by_name.setdefault((r["acnt_dv_nm"], r["dbiz_nm"]), []).append(i)
    return by_code, by_name


def rate(ep, cash):
    return round(ep / cash * 100, 2) if pd.notna(cash) and cash else None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--track-rate", type=float, default=30.0, help="2026 집행률이 이 값(%%) 미만이면 표시")
    ap.add_argument("--skip-fetch", action="store_true", help="내려받지 않고 저장된 자료만 사용")
    ap.add_argument("--refresh-latest", action="store_true", help="기준일 자료를 다시 받기")
    a = ap.parse_args()

    print("[1/4] 지방재정365 집행 자료 준비")
    try:
        asof, months = gather(a.skip_fetch, a.refresh_latest)
    except lf.FetchError as e:
        print(f"  건너뜀: {e}\n  네트워크를 확인하거나, 저장된 자료가 있으면 --skip-fetch 로 다시 실행하세요.")
        # 이전 실행의 추적 결과가 보고서·스냅샷에 섞이지 않도록 지운다
        (AUDIT / "04_tracking_summary.json").unlink(missing_ok=True)
        (PROC / "04_seoul_execution_tracking.csv").unlink(missing_ok=True)
        return 3
    print(f"  기준일 {asof}, 월말 {len(months)}개 ({months[0] if months else '-'} ~ {months[-1] if months else '-'})")

    print("[2/4] 2025 사업 ↔ 세부사업코드 연결")
    m = pd.read_csv(PROC / "03_seoul_matched_all.csv")
    a25 = load_snapshot(lf.snapshot_path(PREV_YEAR, f"{PREV_YEAR}1231", LAF))
    t = link_2025(m, a25)
    # 점검: 1단계 원자료(2025 xlsx) 서울본청 전체 ↔ 2025-12-31 Sheet 자료
    x = pd.read_csv(PROC / "01_bonchung_all.csv")
    x = x[x["지역"] == "서울"]
    xk = x[["회계", "세부사업명", "예산현액", "지출액"]].astype(str).agg("\x01".join, axis=1).value_counts()
    ak = a25[["acnt_dv_nm", "dbiz_nm", "bdg_cash_amt", "ep_amt"]].astype(str).agg("\x01".join, axis=1).value_counts()
    xlsx_check = {"xlsx_서울본청": int(len(x)), "Sheet_20251231": int(len(a25)),
                  "회계·사업명·예산현액·지출액_일치": int(pd.concat([xk, ak], axis=1, join="inner").min(axis=1).sum())}
    print("  2025 원자료 대조: " + json.dumps(xlsx_check, ensure_ascii=False))
    print("  " + json.dumps(t["코드연결"].value_counts().to_dict(), ensure_ascii=False))

    print("[3/4] 2026 월별 집행 붙이기")
    snaps = {d: load_snapshot(lf.snapshot_path(EXEC_YEAR, d, LAF)) for d in months + [asof]}
    cur = snaps[asof]
    by_code, by_name = index(cur)
    found = [find_2026(r, cur, by_code, by_name) for _, r in t.iterrows()]
    t["2026_연결"] = [f[0] for f in found]
    for col, src in (("2026_세부사업명", "dbiz_nm"), ("2026_예산현액_원", "bdg_cash_amt"),
                     ("2026_편성액_원", "cpl_amt"), ("2026_지출액_원", "ep_amt"), ("2026_dbiz_cd", "dbiz_cd"),
                     ("2026_acnt_dv_cd", "acnt_dv_cd")):
        t[col] = [f[1][src] if f[1] is not None else None for f in found]
    t["2026_집행률"] = [rate(e, c) for e, c in zip(t["2026_지출액_원"], t["2026_예산현액_원"])]
    t["2026_현액-편성액_원"] = t["2026_예산현액_원"] - t["2026_편성액_원"]
    t["2026_이름변경"] = t["2026_세부사업명"].notna() & (t["2026_세부사업명"] != t["세부사업명"])

    # 월말 집행률: 기준일 자료에서 찾은 (세부사업코드, 회계코드)로 같은 행을 찾는다
    for d in months:
        s = snaps[d].set_index(["dbiz_cd", "acnt_dv_cd"])
        s = s[~s.index.duplicated(keep=False)]
        vals = []
        for _, r in t.iterrows():
            k = (r["2026_dbiz_cd"], r["2026_acnt_dv_cd"])
            vals.append(rate(s.at[k, "ep_amt"], s.at[k, "bdg_cash_amt"]) if pd.notna(k[0]) and k in s.index else None)
        t[f"집행률_{d[:6]}"] = vals

    asof_d = datetime.strptime(asof, "%Y%m%d")
    elapsed = round(asof_d.timetuple().tm_yday / (366 if asof_d.year % 4 == 0 else 365) * 100, 1)
    low = t["2026_집행률"].notna() & (t["2026_집행률"] < a.track_rate)
    grow = t["2026변화"].isin(["증액", "신규(2025 본예산 0)"])
    t["추적표시"] = ""
    t.loc[t["핵심후보"] & low, "추적표시"] = "A 핵심후보·2026 집행 부진"
    t.loc[t["판정"].str.startswith("2026 미편성"), "추적표시"] = "B 미편성 추정·2026 집행 확인"
    t.loc[(t["추적표시"] == "") & grow & low & (t["2026_예산현액_원"] >= MIN_BUDGET), "추적표시"] = "C 2026 증액·집행 부진"

    # 점검: 명시이월액 ↔ 2026 (현액 - 편성액). 명시이월조서는 천원 단위라 1,000원 미만 차이는 같음으로 본다
    carry = t[t["명시이월액_원"].notna() & t["2026_예산현액_원"].notna()]
    gap = carry["2026_현액-편성액_원"] - carry["명시이월액_원"]
    carry_check = {
        "대상": int(len(carry)),
        "같음": int((gap.abs() < 1000).sum()),
        "이상(사고이월 등이 더해진 것으로 봄)": int((gap >= 1000).sum()),
        "미달(이월액이 2026 현액에 다 보이지 않음, 검토)": carry.loc[gap <= -1000, "세부사업명"].tolist(),
    }

    print("[4/4] 저장")
    PROC.mkdir(parents=True, exist_ok=True)
    keep = ["집행_source_row", "1단계_목록", "회계", "분야", "부문", "세부사업명", "판정", "핵심후보", "2026변화",
            "2025예산현액_원", "2025지출액_원", "2025집행률", "명시이월액_원", "예산서_2026본예산_원", "예산서_인쇄쪽",
            "예산서_실국", "예산서_부서", "명시이월_실국", "명시이월_부서",
            "코드연결", "dbiz_cd", "2026_연결", "2026_세부사업명", "2026_이름변경", "2026_예산현액_원", "2026_편성액_원",
            "2026_현액-편성액_원", "2026_지출액_원", "2026_집행률"] + [f"집행률_{d[:6]}" for d in months] + ["추적표시"]
    t = t[keep]
    t.to_csv(PROC / "04_seoul_execution_tracking.csv", index=False, encoding="utf-8-sig")
    review = t[(t["코드연결"] != "정확일치") | t["2026_연결"].str.contains("검토필요") | t["2026_이름변경"]]
    review.to_csv(AUDIT / "04_execution_link_review.csv", index=False, encoding="utf-8-sig")
    summary = {
        "기준일": asof,
        "연간_경과율": elapsed,
        "월말_자료": months,
        "추적_기준_집행률_미만": a.track_rate,
        "출처": "지방재정365 재정 데이터셋 > 세부사업별 세출현황 (Sheet, 서울본청, 일 단위)",
        "코드연결": t["코드연결"].value_counts().to_dict(),
        "2026_연결": t["2026_연결"].value_counts().to_dict(),
        "2026_이름변경": int(t["2026_이름변경"].sum()),
        "추적표시": t.loc[t["추적표시"] != "", "추적표시"].value_counts().to_dict(),
        "점검_명시이월액_vs_2026현액-편성액": carry_check,
        "점검_2025xlsx_vs_Sheet20251231": xlsx_check,
    }
    (AUDIT / "04_tracking_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print("→ data/processed/04_seoul_execution_tracking.csv, outputs/audit/04_execution_link_review.csv")
    return 0


if __name__ == "__main__":
    sys.exit(main())
