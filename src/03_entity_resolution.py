"""3단계: 1단계 서울 후보 ↔ 2026 세출예산서·명시이월조서 사업명 매칭과 분류.

입력 (1·2단계 산출물만 사용, 새 수치를 만들지 않음)
    data/processed/01_bonchung_all.csv             2025 집행 (원)
    data/processed/01_low_execution_rate_bottom30.csv / 01_unspent_balance_top30.csv
    data/processed/02_seoul_budget_detail.csv      2026 세출예산서 확보 실국 세부사업 (천원·원)
    data/processed/02_seoul_carryover_projects.csv 2025→2026 명시이월조서 전체 (천원·원)

매칭 단계 (회계가 같을 때만 연결)
    1) 정확일치: 공백 제거 사업명이 같음
    2) 정규화일치: 이름 끝의 '(…회계)', '(…계정)', '(…기금)', '(전환사업)' 괄호를 지운 뒤 같음
    3) 유사후보: rapidfuzz ratio ≥ --fuzzy (기본 90). 자동 확정하지 않고 '검토필요'로만 표시
    한쪽이라도 같은 키가 여러 건이면 '다중일치(검토필요)'로 두고 분류에 쓰지 않는다.

분류 (확정 매칭만 사용)
    2026 변화: 2026 본예산 vs 같은 예산서의 2025 본예산(전년도 예산액 열) → 증액/유지/감액/신규
    저집행: 2025 집행률 < --low-rate (기본 50%)
    이월미반영: 집행잔액 ≥ 10억 원인데 명시이월조서에 해당 사업이 없음
    핵심후보: (저집행 또는 이월미반영) 이고 2026 본예산 ≥ 2025 본예산
    주의: 명시이월조서만 반영한다. 사고이월·계속비이월은 이 자료에 없으므로 '미이월잔액'은 불용 확정액이 아니다.
          2026 세출예산서는 일부 실국만 확보했으므로, 미발견은 '다른 실국 소관이거나 2026 미편성'이다.

실행: python src/03_entity_resolution.py [--low-rate 50] [--fuzzy 90]
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import pandas as pd
from rapidfuzz import fuzz, process

ROOT = Path(__file__).resolve().parents[1]
PROC = ROOT / "data" / "processed"
AUDIT = ROOT / "outputs" / "audit"
BUDGET_THRESHOLD_WON = 1_000_000_000  # 1단계와 같은 10억 원 기준
SUFFIX_RE = re.compile(r"\((?:[^()]*(?:회계|계정|기금)[^()]*|전환사업)\)")


def key(s) -> str:
    return re.sub(r"\s+", "", str(s))


def nkey(s) -> str:
    return SUFFIX_RE.sub("", key(s))


def load() -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    allrows = pd.read_csv(PROC / "01_bonchung_all.csv")
    seoul = allrows[allrows["지역"] == "서울"].copy()

    cand = []
    for f, label in [("01_low_execution_rate_bottom30.csv", "집행률하위30"),
                     ("01_unspent_balance_top30.csv", "집행잔액상위30")]:
        t = pd.read_csv(PROC / f)
        t = t[t["지역"] == "서울"][["source_row", "순위"]].assign(목록=label)
        cand.append(t)
    cand = pd.concat(cand)
    cand["표시"] = cand["목록"] + " " + cand["순위"].astype(str) + "위"
    cand = cand.groupby("source_row")["표시"].agg(", ".join).rename("1단계_목록").reset_index()

    detail = pd.read_csv(PROC / "02_seoul_budget_detail.csv")
    detail = detail.drop_duplicates(["source_file", "실국", "부서", "회계", "단위사업", "세부사업"]).copy()
    carry = pd.read_csv(PROC / "02_seoul_carryover_projects.csv")
    return seoul, cand, detail, carry


def resolve(left: pd.DataFrame, right: pd.DataFrame, right_name: str, fuzzy_min: float, tag: str):
    """left(2025 집행 행) 각각에 대해 right(같은 회계) 행 하나를 찾는다.

    반환: (left 인덱스 → right 인덱스 또는 None, 매칭방법, 점수, 비고) 레코드 목록과 검토용 레코드 목록.
    """
    right = right.assign(_k=right[right_name].map(key), _nk=right[right_name].map(nkey))
    left = left.assign(_k=left["세부사업명"].map(key), _nk=left["세부사업명"].map(nkey))
    # 같은 (회계, 키)가 2025 집행 쪽에 몇 건인지: 여러 건이면 어느 행이 어느 사업인지 이름만으로 못 가린다
    lcount_k = left.groupby(["회계", "_k"]).size()
    lcount_nk = left.groupby(["회계", "_nk"]).size()

    out, review = [], []
    exact_taken: set = set()
    for idx, r in left.iterrows():
        pool = right[right["회계"] == r["회계"]]
        rec = {"idx": idx, f"{tag}_idx": None, f"{tag}_매칭방법": "미발견", f"{tag}_유사도": None, f"{tag}_비고": ""}
        if pool.empty:
            rec[f"{tag}_비고"] = "해당 회계가 자료에 없음"
            out.append(rec)
            continue
        for col, lcount, method in [("_k", lcount_k, "정확일치"), ("_nk", lcount_nk, "정규화일치")]:
            hit = pool[pool[col] == r[col]]
            if len(hit) == 0:
                continue
            if len(hit) > 1 or lcount[(r["회계"], r[col])] > 1:
                rec[f"{tag}_매칭방법"] = "다중일치(검토필요)"
                rec[f"{tag}_비고"] = f"자료쪽 {len(hit)}건 / 2025집행쪽 {lcount[(r['회계'], r[col])]}건"
                review.append({"source_row": r["source_row"], "세부사업명": r["세부사업명"], "회계": r["회계"],
                               "대상": tag, "사유": rec[f"{tag}_매칭방법"],
                               "후보": " | ".join(hit[right_name].astype(str)), "유사도": 100.0})
            else:
                rec[f"{tag}_idx"] = hit.index[0]
                rec[f"{tag}_매칭방법"] = method
                rec[f"{tag}_유사도"] = 100.0
                exact_taken.add(hit.index[0])
            break
        out.append(rec)

    # 유사후보: 확정 매칭이 없는 행만, 이미 정확·정규화 일치로 쓰인 자료 행은 제외
    for rec in out:
        if rec[f"{tag}_매칭방법"] != "미발견" or rec[f"{tag}_비고"]:
            continue
        r = left.loc[rec["idx"]]
        pool = right[(right["회계"] == r["회계"]) & (~right.index.isin(exact_taken))]
        if pool.empty:
            continue
        top = process.extract(r["_nk"], pool["_nk"].to_dict(), scorer=fuzz.ratio, limit=3)
        if top and top[0][1] >= fuzzy_min:
            rec[f"{tag}_매칭방법"] = "유사후보(검토필요)"
            rec[f"{tag}_유사도"] = round(top[0][1], 1)
            rec[f"{tag}_비고"] = f"유사후보: {pool.loc[top[0][2], right_name]}"
        if top and top[0][1] >= fuzzy_min - 15:  # 검토 파일에는 조금 낮은 후보까지 참고로 남긴다
            review.append({"source_row": r["source_row"], "세부사업명": r["세부사업명"], "회계": r["회계"],
                           "대상": tag, "사유": rec[f"{tag}_매칭방법"] if rec[f"{tag}_유사도"] else "참고(기준 미달)",
                           "후보": " | ".join(f"{pool.loc[i, right_name]} ({s:.1f})" for _, s, i in top),
                           "유사도": round(top[0][1], 1)})
    return out, review


def classify(row, low_rate: float, covered: set) -> pd.Series:
    res = {}
    b25, b26 = row.get("예산서_2025본예산_원"), row.get("예산서_2026본예산_원")
    if pd.notna(b26):
        if pd.isna(b25) or b25 == 0:
            res["2026변화"] = "신규(2025 본예산 0)"
        elif b26 > b25:
            res["2026변화"] = "증액"
        elif b26 == b25:
            res["2026변화"] = "유지"
        else:
            res["2026변화"] = "감액"
    else:
        res["2026변화"] = "확인불가"
    res["저집행"] = bool(row["집행률"] < low_rate)
    carried = pd.notna(row.get("명시이월액_원"))
    res["이월미반영"] = bool(row["집행잔액"] >= BUDGET_THRESHOLD_WON and not carried)
    res["미이월잔액_원"] = row["집행잔액"] - (row["명시이월액_원"] if carried else 0)
    keep = res["2026변화"] in ("증액", "유지")
    res["핵심후보"] = bool(keep and (res["저집행"] or res["이월미반영"]))
    if res["2026변화"] == "확인불가":
        # 명시이월조서로 소관 실국을 알고, 그 실국 예산서를 확보했는데도 확정·검토 매칭이 없으면 미편성으로 추정
        if row.get("명시이월_실국") in covered and row.get("예산서_매칭방법") == "미발견":
            # 교차 근거: 소관 단위사업의 2025 하위합이 2025 본예산에 못 미치면(2026 미편성 사업 차액) 근거가 있다
            if pd.notna(row.get("소관단위_2025미편성차액_천원")) and row["소관단위_2025미편성차액_천원"] > 0:
                res["판정"] = "2026 미편성 추정(소관 실국 예산서에 없음, 소관 단위사업에 2025 미편성 차액 있음)"
            else:
                res["판정"] = "2026 미편성 추정·근거 약함(소관 단위사업 2025 차액 확인 안 됨)"
        elif row.get("예산서_매칭방법") in ("유사후보(검토필요)", "다중일치(검토필요)"):
            res["판정"] = "2026 예산 검토필요(유사·다중 후보)"
        else:
            res["판정"] = "2026 예산 미확인(확보한 실국 밖이거나 미편성·명칭변경)"
    elif res["핵심후보"]:
        why = " + ".join(x for x, f in [("저집행", res["저집행"]), ("이월미반영", res["이월미반영"])] if f)
        res["판정"] = f"핵심후보: {why}, 2026 {res['2026변화']}"
    elif res["저집행"] or res["이월미반영"]:
        res["판정"] = f"저집행/이월미반영이나 2026 {res['2026변화']}"
    else:
        res["판정"] = f"해당없음(2026 {res['2026변화']})"
    return pd.Series(res)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--low-rate", type=float, default=50.0, help="저집행 기준 집행률(%%), 미만이면 저집행")
    ap.add_argument("--fuzzy", type=float, default=90.0, help="유사후보로 표시할 rapidfuzz ratio 하한")
    args = ap.parse_args()

    seoul, cand, detail, carry = load()
    # 매칭 대상: 1단계 순위와 같은 모집단(서울 본청, 사업성, 예산현액 10억 이상) + 1단계 후보
    univ = seoul[(~seoul["비사업성"]) & (seoul["예산현액"] >= BUDGET_THRESHOLD_WON)]
    univ = univ.merge(cand, on="source_row", how="left")
    univ.index = univ["source_row"]
    # 다중일치 판단은 서울 본청 전체 기준으로 해야 하므로 left 는 전체에서 계산하고 결과만 고른다
    left_all = seoul.set_index("source_row", drop=False)

    b_out, b_rev = resolve(left_all, detail, "세부사업", args.fuzzy, "예산서")
    c_out, c_rev = resolve(left_all, carry, "세부사업", args.fuzzy, "명시이월")
    bm = pd.DataFrame(b_out).set_index("idx")
    cm = pd.DataFrame(c_out).set_index("idx")
    res = univ.join(bm).join(cm)

    dcols = {"source_file": "예산서_source_file", "page_num": "예산서_page_num", "printed_page": "예산서_인쇄쪽",
             "실국": "예산서_실국", "부서": "예산서_부서", "정책사업": "예산서_정책사업", "단위사업": "예산서_단위사업",
             "세부사업": "예산서_세부사업", "전년도예산액_2025_원": "예산서_2025본예산_원",
             "예산액_2026_원": "예산서_2026본예산_원", "증감액_천원": "예산서_증감_천원",
             "extraction_method": "예산서_extraction_method"}
    ccols = {"source_file": "명시이월_source_file", "page_num": "명시이월_page_num", "printed_page": "명시이월_인쇄쪽",
             "실국": "명시이월_실국", "부서": "명시이월_부서", "단위사업": "명시이월_단위사업", "세부사업": "명시이월_세부사업",
             "예산액_원": "명시이월_예산액_원", "이월액_원": "명시이월액_원", "이월사유": "명시이월_사유",
             "extraction_method": "명시이월_extraction_method"}
    confirmed = ("정확일치", "정규화일치")
    bsel = res["예산서_매칭방법"].isin(confirmed)
    csel = res["명시이월_매칭방법"].isin(confirmed)
    bj = detail.loc[res.loc[bsel, "예산서_idx"].astype(int), list(dcols)].rename(columns=dcols)
    bj.index = res.index[bsel]
    cj = carry.loc[res.loc[csel, "명시이월_idx"].astype(int), list(ccols)].rename(columns=ccols)
    cj.index = res.index[csel]
    res = res.join(bj).join(cj)
    # 소관 단위사업의 '2025 하위합 미달'(2단계 참고 검증) 차액을 붙인다: 2026 예산서에서 빠진 사업이 있다는 근거
    gap = pd.read_csv(PROC / "02_seoul_2025_only_gap.csv")
    gap = gap[gap["level"] == "단위"]
    file_of = dict(zip(detail["실국"], detail["source_file"]))
    gmap = {(f, key(n)): v for f, n, v in zip(gap["source_file"], gap["name"], gap["2026미편성_추정차액_천원"])}
    res["소관단위_2025미편성차액_천원"] = [gmap.get((file_of.get(o), key(u))) if pd.notna(u) else None
                                  for o, u in zip(res["명시이월_실국"], res["명시이월_단위사업"])]
    res = pd.concat([res, res.apply(classify, axis=1, low_rate=args.low_rate,
                                      covered=set(detail["실국"].dropna()))], axis=1)
    res["2026본예산_대비_2025집행액_배율"] = (res["예산서_2026본예산_원"] / res["지출액"]).where(res["지출액"] > 0)

    keep = ["source_file", "source_row", "1단계_목록", "회계", "분야", "부문", "세부사업명",
            "예산현액", "지출액", "집행잔액", "집행률",
            "예산서_매칭방법", "예산서_유사도", "예산서_비고", *dcols.values(),
            "명시이월_매칭방법", "명시이월_유사도", "명시이월_비고", *ccols.values(),
            "소관단위_2025미편성차액_천원", "2026변화", "저집행", "이월미반영", "미이월잔액_원", "핵심후보", "판정",
            "2026본예산_대비_2025집행액_배율"]
    res = res[keep].rename(columns={"source_file": "집행_source_file", "source_row": "집행_source_row",
                                    "예산현액": "2025예산현액_원", "지출액": "2025지출액_원",
                                    "집행잔액": "2025집행잔액_원", "집행률": "2025집행률"})
    res = res.reset_index(drop=True)

    PROC.mkdir(parents=True, exist_ok=True)
    AUDIT.mkdir(parents=True, exist_ok=True)
    res.to_csv(PROC / "03_seoul_matched_all.csv", index=False, encoding="utf-8-sig")
    cands = res[res["1단계_목록"].notna()].copy()
    cands.to_csv(PROC / "03_seoul_candidates_classified.csv", index=False, encoding="utf-8-sig")
    core = res[res["핵심후보"]].sort_values("2025집행잔액_원", ascending=False)
    core.to_csv(PROC / "03_seoul_core_candidates.csv", index=False, encoding="utf-8-sig")

    review = pd.DataFrame(b_rev + c_rev)
    review = review[review["source_row"].isin(univ.index)]
    review = review.merge(res[["집행_source_row", "1단계_목록", "2025예산현액_원"]],
                          left_on="source_row", right_on="집행_source_row", how="left").drop(columns="집행_source_row")
    review.to_csv(AUDIT / "03_match_review.csv", index=False, encoding="utf-8-sig")

    def vc(s):
        return {str(k): int(v) for k, v in s.value_counts(dropna=False).items()}

    summary = {
        "기준": {"저집행_집행률_미만": args.low_rate, "유사후보_ratio_이상": args.fuzzy,
                "이월미반영_집행잔액_이상_원": BUDGET_THRESHOLD_WON},
        "모집단_서울본청_사업성_10억이상": int(len(res)),
        "예산서_매칭": vc(res["예산서_매칭방법"]),
        "명시이월_매칭": vc(res["명시이월_매칭방법"]),
        "2026변화": vc(res["2026변화"]),
        "핵심후보수": int(res["핵심후보"].sum()),
        "1단계후보수": int(len(cands)),
        "1단계후보_판정": vc(cands["판정"]),
        "확보한_실국": sorted(detail["실국"].dropna().unique().tolist()),
        "판정": vc(res["판정"]),
        "명시이월_전체사업수": int(len(carry)),
        "명시이월_모집단과_확정매칭": int(res["명시이월_매칭방법"].isin(confirmed).sum()),
    }
    (AUDIT / "03_match_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
