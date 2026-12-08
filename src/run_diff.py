"""지난 실행 대비 변화 감지. 두 실행의 03_seoul_matched_all.csv 를 사업 단위로 비교한다.

실행:
    python src/run_diff.py                                  # 현재 산출물 vs outputs/runs 의 가장 최근 정상 실행
    python src/run_diff.py --base outputs/runs/20261208_022856
    python src/run_diff.py --base <실행A> --current <실행B>   # 저장된 두 실행끼리

비교 단위: (회계, 분야, 부문, 세부사업명). 같은 이름이 여러 줄인 경우(기본경비 등)는 집행 원자료 행 순서로 번호를 붙인다.
변화 유형(우선순위 순):
    핵심후보 진입 / 핵심후보 이탈 / 판정 변경 / 수치 변경 / 모집단 신규 / 모집단 제외
수치 변경은 아래 TRACK_NUM 열이 1원 이상 달라진 경우만 본다. 새 수치를 만들지 않고 두 CSV의 값을 그대로 옮긴다.

산출:
    outputs/audit/run_diff.csv   변화가 있는 사업 한 줄씩
    outputs/audit/run_diff.json  기준 실행, 유형별 건수, 원자료 파일 변화, 기준값(임계치) 변화
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
RUNS = ROOT / "outputs" / "runs"
AUDIT = ROOT / "outputs" / "audit"
MATCHED = "03_seoul_matched_all.csv"
SUMMARY = "03_match_summary.json"
MANIFEST = "manifest.csv"
CURRENT_FILES = {
    MATCHED: ROOT / "data" / "processed" / MATCHED,
    SUMMARY: ROOT / "outputs" / "audit" / SUMMARY,
    MANIFEST: ROOT / "data" / "raw" / MANIFEST,
}

KEY = ["회계", "분야", "부문", "세부사업명"]
TRACK_NUM = {
    "2025예산현액_원": "2025 예산현액",
    "2025지출액_원": "2025 지출액",
    "명시이월액_원": "명시이월액",
    "예산서_2025본예산_원": "2025 본예산",
    "예산서_2026본예산_원": "2026 본예산",
}
TRACK_CAT = {"예산서_매칭방법": "예산서 매칭", "명시이월_매칭방법": "명시이월 매칭"}
ORDER = ["핵심후보 진입", "핵심후보 이탈", "판정 변경", "수치 변경", "모집단 신규", "모집단 제외"]


def latest_base(region: str, exclude: Path | None = None) -> Path | None:
    """outputs/runs 에서 같은 지역의 가장 최근 정상(성공·검증 경고) 실행."""
    if not RUNS.exists():
        return None
    for d in sorted((p for p in RUNS.iterdir() if p.is_dir()), reverse=True):
        if exclude is not None and d.resolve() == exclude.resolve():
            continue
        info_p = d / "run.json"
        if not (info_p.exists() and (d / MATCHED).exists()):
            continue
        info = json.loads(info_p.read_text(encoding="utf-8"))
        if info.get("region") == region and info.get("status") in ("성공", "완료(검증 경고)"):
            return d
    return None


def files_of(run_dir: Path | None) -> dict[str, Path]:
    return CURRENT_FILES if run_dir is None else {k: run_dir / k for k in CURRENT_FILES}


def keyed(df: pd.DataFrame) -> pd.DataFrame:
    df = df.sort_values("집행_source_row", kind="stable").copy()
    for c in KEY:
        df[c] = df[c].fillna("")
    df["순번"] = df.groupby(KEY).cumcount()
    return df.set_index(KEY + ["순번"])


def same_num(a, b) -> bool:
    if pd.isna(a) and pd.isna(b):
        return True
    if pd.isna(a) or pd.isna(b):
        return False
    return abs(float(a) - float(b)) < 1


def eok(v) -> str:
    return "없음" if pd.isna(v) else f"{float(v) / 1e8:,.1f}억"


def manifest_changes(base: Path, cur: Path) -> dict:
    if not (base.exists() and cur.exists()):
        return {"비교불가": True}
    b = pd.read_csv(base).set_index("file")
    c = pd.read_csv(cur).set_index("file")
    added = sorted(set(c.index) - set(b.index))
    removed = sorted(set(b.index) - set(c.index))
    changed = sorted(f for f in set(b.index) & set(c.index)
                     if "sha256" in b and "sha256" in c and pd.notna(b.at[f, "sha256"])
                     and pd.notna(c.at[f, "sha256"]) and b.at[f, "sha256"] != c.at[f, "sha256"])
    label = lambda df, fs: [f"{df.at[f, 'document']} ({f})" for f in fs]  # noqa: E731
    return {"새 파일": label(c, added), "빠진 파일": label(b, removed), "내용 바뀐 파일": label(c, changed)}


def compare(base_dir: Path, current_dir: Path | None = None) -> tuple[pd.DataFrame, dict]:
    bf, cf = files_of(base_dir), files_of(current_dir)
    b = keyed(pd.read_csv(bf[MATCHED]))
    c = keyed(pd.read_csv(cf[MATCHED]))

    rows = []
    for k in c.index.union(b.index):
        in_b, in_c = k in b.index, k in c.index
        rb = b.loc[k] if in_b else None
        rc = c.loc[k] if in_c else None
        diffs = []
        if in_b and in_c:
            for col, lab in TRACK_NUM.items():
                if not same_num(rb[col], rc[col]):
                    diffs.append(f"{lab} {eok(rb[col])}→{eok(rc[col])}")
            for col, lab in TRACK_CAT.items():
                if str(rb[col]) != str(rc[col]):
                    diffs.append(f"{lab} {rb[col]}→{rc[col]}")
            core_b, core_c = bool(rb["핵심후보"]), bool(rc["핵심후보"])
            if core_c and not core_b:
                kind = "핵심후보 진입"
            elif core_b and not core_c:
                kind = "핵심후보 이탈"
            elif rb["판정"] != rc["판정"]:
                kind = "판정 변경"
            elif diffs:
                kind = "수치 변경"
            else:
                continue
        else:
            kind = "모집단 신규" if in_c else "모집단 제외"
        r = rc if in_c else rb
        rows.append({
            "변화유형": kind,
            "회계": k[0], "분야": k[1], "부문": k[2], "세부사업명": k[3], "순번": k[4],
            "이전_판정": rb["판정"] if in_b else "",
            "현재_판정": rc["판정"] if in_c else "",
            "바뀐_항목": "; ".join(diffs),
            "현재_2025집행률": r["2025집행률"],
            "현재_2025집행잔액_원": r["2025집행잔액_원"],
            "현재_예산서_인쇄쪽": rc["예산서_인쇄쪽"] if in_c else None,
            "1단계_목록": r["1단계_목록"],
        })
    cols = ["변화유형", "회계", "분야", "부문", "세부사업명", "순번", "이전_판정", "현재_판정", "바뀐_항목",
            "현재_2025집행률", "현재_2025집행잔액_원", "현재_예산서_인쇄쪽", "1단계_목록"]
    out = pd.DataFrame(rows, columns=cols)
    out["_o"] = out["변화유형"].map(ORDER.index)
    out = out.sort_values(["_o", "현재_2025집행잔액_원"], ascending=[True, False]).drop(columns="_o")

    sb = json.loads(bf[SUMMARY].read_text(encoding="utf-8")) if bf[SUMMARY].exists() else {}
    sc = json.loads(cf[SUMMARY].read_text(encoding="utf-8")) if cf[SUMMARY].exists() else {}
    base_info = {}
    if (base_dir / "run.json").exists():
        bi = json.loads((base_dir / "run.json").read_text(encoding="utf-8"))
        base_info = {"started_at": bi.get("started_at"), "status": bi.get("status")}
    summary = {
        "기준_실행": str(base_dir.relative_to(ROOT)) if base_dir.is_relative_to(ROOT) else str(base_dir),
        "기준_실행_정보": base_info,
        "비교_대상": "현재 산출물" if current_dir is None else str(current_dir),
        "변화_건수": {t: int((out["변화유형"] == t).sum()) for t in ORDER},
        "모집단": {"이전": int(len(b)), "현재": int(len(c))},
        "핵심후보수": {"이전": int(b["핵심후보"].sum()), "현재": int(c["핵심후보"].sum())},
        "확보한_실국": {"추가": sorted(set(sc.get("확보한_실국", [])) - set(sb.get("확보한_실국", []))),
                    "제외": sorted(set(sb.get("확보한_실국", [])) - set(sc.get("확보한_실국", [])))},
        "기준값_변화": {k: [sb.get("기준", {}).get(k), v] for k, v in sc.get("기준", {}).items()
                    if sb.get("기준", {}).get(k) != v},
        "원자료_변화": manifest_changes(bf[MANIFEST], cf[MANIFEST]),
    }
    return out, summary


def write(out: pd.DataFrame, summary: dict) -> None:
    AUDIT.mkdir(parents=True, exist_ok=True)
    out.to_csv(AUDIT / "run_diff.csv", index=False, encoding="utf-8-sig")
    (AUDIT / "run_diff.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")


def clear() -> None:
    """비교 대상이 없을 때 이전 실행의 비교 결과가 남아 보고서에 섞이지 않도록 지운다."""
    for n in ("run_diff.csv", "run_diff.json"):
        (AUDIT / n).unlink(missing_ok=True)


def describe(summary: dict) -> str:
    n = summary["변화_건수"]
    parts = [f"{t} {v}" for t, v in n.items() if v]
    return f"기준 {summary['기준_실행']} 대비: " + (", ".join(parts) if parts else "변화 없음")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--region", default="서울")
    ap.add_argument("--base", type=Path, default=None, help="기준 실행 폴더 (기본: 가장 최근 정상 실행)")
    ap.add_argument("--current", type=Path, default=None, help="비교할 실행 폴더 (기본: 현재 산출물)")
    a = ap.parse_args()
    base = a.base.resolve() if a.base else latest_base(a.region, exclude=a.current)
    if base is None:
        raise SystemExit("비교할 이전 실행이 없습니다 (outputs/runs).")
    out, summary = compare(base, a.current.resolve() if a.current else None)
    write(out, summary)
    print(describe(summary))
    print(json.dumps({k: summary[k] for k in ("핵심후보수", "확보한_실국", "기준값_변화", "원자료_변화")},
                     ensure_ascii=False, indent=2))
    print("→ outputs/audit/run_diff.csv, outputs/audit/run_diff.json")


if __name__ == "__main__":
    main()
