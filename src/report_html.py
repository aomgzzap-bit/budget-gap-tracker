"""1~3단계 산출물을 한 장짜리 HTML 보고서로 묶는다. 새 수치를 만들지 않고 산출 CSV만 읽는다.

실행: python src/report_html.py [--out outputs/briefing/report_서울.html] [--run-info run.json]
"""

from __future__ import annotations

import argparse
import html
import json
from datetime import datetime
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
PROC = ROOT / "data" / "processed"
AUDIT = ROOT / "outputs" / "audit"
RAW = ROOT / "data" / "raw"

CSS = """
body{font-family:-apple-system,"Apple SD Gothic Neo","Noto Sans KR",sans-serif;max-width:1180px;margin:32px auto;
     padding:0 20px;color:#1f2328;line-height:1.55}
h1{font-size:24px;margin-bottom:4px} h3{font-size:15px;margin-top:22px} h2{font-size:18px;margin-top:36px;border-bottom:1px solid #d0d7de;padding-bottom:6px}
.meta{color:#57606a;font-size:13px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin:18px 0}
.card{border:1px solid #d0d7de;border-radius:8px;padding:12px 14px}
.card b{display:block;font-size:22px} .card span{font-size:12px;color:#57606a}
.ok{color:#1a7f37} .bad{color:#cf222e}
table{border-collapse:collapse;width:100%;font-size:13px;margin:8px 0}
th,td{border-bottom:1px solid #eaeef2;padding:6px 8px;text-align:left;vertical-align:top}
th{background:#f6f8fa;position:sticky;top:0} td.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.note{font-size:13px;color:#57606a} details{margin:8px 0}
"""


def eok(v) -> str:
    return "" if pd.isna(v) else f"{v / 1e8:,.1f}"


def pct(v) -> str:
    return "" if pd.isna(v) else f"{v:.1f}%"


def page(v) -> str:
    return "" if pd.isna(v) else f"{int(v)}쪽"


def table(df: pd.DataFrame, num_cols: set[str]) -> str:
    if df.empty:
        return '<p class="note">해당 없음</p>'
    head = "".join(f"<th>{html.escape(c)}</th>" for c in df.columns)
    rows = []
    for _, r in df.iterrows():
        tds = "".join(f'<td class="{"n" if c in num_cols else ""}">{html.escape(str(r[c]) if pd.notna(r[c]) else "")}</td>'
                      for c in df.columns)
        rows.append(f"<tr>{tds}</tr>")
    return f"<table><thead><tr>{head}</tr></thead><tbody>{''.join(rows)}</tbody></table>"


def case_view(df: pd.DataFrame) -> pd.DataFrame:
    out = pd.DataFrame({
        "세부사업": df["세부사업명"],
        "소관": df["예산서_부서"].fillna(df["명시이월_실국"].fillna("") + " " + df["명시이월_부서"].fillna("")).str.strip(),
        "회계": df["회계"],
        "2025 예산현액(억)": df["2025예산현액_원"].map(eok),
        "2025 집행률": df["2025집행률"].map(pct),
        "명시이월(억)": df["명시이월액_원"].map(eok),
        "2025 본예산(억)": df["예산서_2025본예산_원"].map(eok),
        "2026 본예산(억)": df["예산서_2026본예산_원"].map(eok),
        "판정": df["판정"],
        "예산서": df["예산서_인쇄쪽"].map(page),
        "명시이월조서": df["명시이월_인쇄쪽"].map(page),
        "1단계 목록": df["1단계_목록"].fillna(""),
    })
    return out


def diff_section(run_info: dict | None) -> tuple[str, str]:
    """(요약 카드, 본문). 비교 결과는 run_diff.py 가 쓴 파일만 읽는다."""
    if run_info is not None and "diff" in run_info:
        summary = run_info["diff"]
    else:
        jp = AUDIT / "run_diff.json"
        summary = json.loads(jp.read_text(encoding="utf-8")) if jp.exists() else None
    if summary is None:
        return "", ('<h2>지난 실행 대비 변화</h2><p class="note">비교할 이전 실행이 없습니다. '
                    "이번 실행이 다음 비교의 기준이 됩니다.</p>")
    rows = pd.read_csv(AUDIT / "run_diff.csv")
    n = summary["변화_건수"]
    total = sum(n.values())
    core = summary["핵심후보수"]
    card = (f'<div class="card"><b>{total}</b><span>지난 실행 대비 바뀐 사업 '
            f'(핵심후보 진입 {n.get("핵심후보 진입", 0)}, 이탈 {n.get("핵심후보 이탈", 0)})</span></div>')
    info = summary.get("기준_실행_정보", {})
    src = summary.get("원자료_변화", {})
    notes = [f"기준 실행: {html.escape(summary['기준_실행'])} ({html.escape(str(info.get('started_at', '')))})",
             f"핵심후보 {core['이전']} → {core['현재']}건, 모집단 {summary['모집단']['이전']:,} → {summary['모집단']['현재']:,}건"]
    dept = summary.get("확보한_실국", {})
    if dept.get("추가") or dept.get("제외"):
        notes.append("확보 실국 " + ", ".join([f"추가 {'·'.join(dept['추가'])}"] * bool(dept.get("추가"))
                                         + [f"제외 {'·'.join(dept['제외'])}"] * bool(dept.get("제외"))))
    for lab in ("새 파일", "내용 바뀐 파일", "빠진 파일"):
        if src.get(lab):
            notes.append(f"{lab}: " + ", ".join(src[lab]))
    if summary.get("기준값_변화"):
        notes.append("기준값 변경: " + ", ".join(f"{k} {a}→{b}" for k, (a, b) in summary["기준값_변화"].items())
                     + " (아래 변화 일부는 데이터가 아니라 기준 변경 때문)")
    body = ["<h2>지난 실행 대비 변화</h2>", '<p class="note">' + "<br>".join(notes) + "</p>"]
    if total == 0:
        body.append('<p class="note">바뀐 사업 없음.</p>')
        return card, "\n".join(body)
    view = pd.DataFrame({
        "변화": rows["변화유형"],
        "세부사업": rows["세부사업명"],
        "회계": rows["회계"],
        "이전 판정": rows["이전_판정"].fillna(""),
        "현재 판정": rows["현재_판정"].fillna(""),
        "바뀐 항목": rows["바뀐_항목"].fillna(""),
        "2025 집행률": rows["현재_2025집행률"].map(pct),
        "예산서": rows["현재_예산서_인쇄쪽"].map(page),
    })
    main_kinds = {"핵심후보 진입", "핵심후보 이탈", "판정 변경"}
    top = view[view["변화"].isin(main_kinds)]
    rest = view[~view["변화"].isin(main_kinds)]
    body.append(table(top, {"2025 집행률"}))
    if len(rest):
        body.append(f"<details><summary>수치 변경·모집단 변동 {len(rest)}건</summary>"
                    + table(rest, {"2025 집행률"}) + "</details>")
    return card, "\n".join(body)


def trend(r: pd.Series, months: list[str]) -> str:
    """분기말(3·6·9월)과 마지막 월말 집행률을 짧게."""
    pick = [d for d in months if d[4:6] in ("03", "06", "09")]
    if months and months[-1] not in pick:
        pick.append(months[-1])
    out = []
    for d in pick:
        v = r.get(f"집행률_{d[:6]}")
        out.append(f"{int(d[4:6])}월 {'-' if pd.isna(v) else f'{v:.0f}%'}")
    return " · ".join(out)


def tracking_section() -> tuple[str, str]:
    sp = AUDIT / "04_tracking_summary.json"
    if not sp.exists():
        return "", ('<h2>2026 집행 추적</h2><p class="note">이번 실행에서는 만들지 않았습니다. '
                    "4단계가 지방재정365 자료를 받지 못했습니다. 실행 기록의 4단계 출력을 확인하세요.</p>")
    s = json.loads(sp.read_text(encoding="utf-8"))
    t = pd.read_csv(PROC / "04_seoul_execution_tracking.csv")
    months = s["월말_자료"]
    asof = s["기준일"]
    asof_txt = f"{asof[:4]}.{asof[4:6]}.{asof[6:]}"

    def view(df: pd.DataFrame, carry: bool = False) -> pd.DataFrame:
        v = pd.DataFrame({
            "세부사업": df["세부사업명"] + df["2026_이름변경"].map({True: " (2026명: ", False: ""})
                     + df["2026_세부사업명"].where(df["2026_이름변경"], "").fillna("")
                     + df["2026_이름변경"].map({True: ")", False: ""}),
            "회계": df["회계"],
            "2025 집행률": df["2025집행률"].map(pct),
            "2026 예산현액(억)": df["2026_예산현액_원"].map(eok),
            "2026 지출액(억)": df["2026_지출액_원"].map(eok),
            f"2026 집행률({asof[4:6]}.{asof[6:]})": df["2026_집행률"].map(pct),
            "월말 추이": [trend(r, months) for _, r in df.iterrows()],
            "연결": df["2026_연결"],
            "예산서": df["예산서_인쇄쪽"].map(page),
        })
        if carry:
            v.insert(3, "명시이월(억)", df["명시이월액_원"].map(eok))
            v.insert(4, "2026 편성액(억)", df["2026_편성액_원"].map(eok))
            v.insert(7, "현액-편성액(억)", df["2026_현액-편성액_원"].map(eok))
        return v

    nums = {"2025 집행률", "2026 예산현액(억)", "2026 지출액(억)", f"2026 집행률({asof[4:6]}.{asof[6:]})",
            "명시이월(억)", "현액-편성액(억)", "2026 편성액(억)"}
    a = t[t["추적표시"].fillna("").str.startswith("A")].sort_values("2026_집행률")
    b = t[t["추적표시"].fillna("").str.startswith("B")].sort_values("2026_예산현액_원", ascending=False)
    c = t[t["추적표시"].fillna("").str.startswith("C")].sort_values("2026_예산현액_원", ascending=False)
    chk = s["점검_명시이월액_vs_2026현액-편성액"]
    card = (f'<div class="card"><b>{len(a)}</b><span>핵심후보 중 {asof_txt} 기준 2026 집행률 '
            f'{s["추적_기준_집행률_미만"]:.0f}% 미만</span></div>')
    body = [
        f"<h2>2026 집행 추적 ({asof_txt} 기준)</h2>",
        f'<p class="note">출처: {html.escape(s["출처"])}. 연간 경과율 {s["연간_경과율"]:.1f}%. '
        f'집행률 = 지출액 ÷ 예산현액(편성액+전년도 이월 등). 편성액에는 추경이 반영돼 본예산과 다를 수 있음. 2025 사업과 2026 자료는 세부사업코드로 연결 '
        f"(코드 연결: {html.escape(', '.join(f'{k} {v:,}' for k, v in s['코드연결'].items()))}). "
        f'점검: 명시이월 사업 {chk["대상"]}건 중 2026 (예산현액-편성액)이 명시이월액과 같은 {chk["같음"]}건, '
        f'더 큰 {chk["이상(사고이월 등이 더해진 것으로 봄)"]}건, 작은 {len(chk["미달(이월액이 2026 현액에 다 보이지 않음, 검토)"])}건'
        f'({html.escape(", ".join(chk["미달(이월액이 2026 현액에 다 보이지 않음, 검토)"]))}). '
        "연말 집중 집행이 흔하므로 낮은 집행률만으로 단정하지 말고 부서에 집행 계획을 확인할 것.</p>",
        f'<h3>A. 핵심후보 중 2026 집행률 {s["추적_기준_집행률_미만"]:.0f}% 미만</h3>',
        table(view(a), nums),
        "<h3>B. 2026 미편성 추정 사업의 2026 집행</h3>",
        '<p class="note">예산서에 없어도 이월된 돈은 2026 예산현액에 잡힌다. 편성액이 0이면 2026 새 예산 없이 이월 재원만 있는 것이고, 본예산에 없던 편성액은 추경 등으로 생긴 것이다.</p>',
        table(view(b, carry=True), nums),
        f"<details><summary>C. 핵심후보 밖 2026 증액·신규 사업 중 예산현액 10억 이상, 집행률 "
        f'{s["추적_기준_집행률_미만"]:.0f}% 미만 ({len(c)}건)</summary>' + table(view(c), nums) + "</details>",
    ]
    return card, "\n".join(body)


NUMS = {"2025 예산현액(억)", "2025 집행률", "명시이월(억)", "2025 본예산(억)", "2026 본예산(억)"}


def build(region: str, run_info: dict | None) -> str:
    m = pd.read_csv(PROC / "03_seoul_matched_all.csv")
    summ = json.loads((AUDIT / "03_match_summary.json").read_text(encoding="utf-8"))
    ck = pd.read_csv(AUDIT / "02_parse_checks.csv")
    unparsed = pd.read_csv(AUDIT / "02_unparsed_lines.csv")
    llm = pd.read_csv(AUDIT / "02_llm_blocks.csv")
    review = pd.read_csv(AUDIT / "03_match_review.csv")
    diag = json.loads((PROC / "01_diagnostics.json").read_text(encoding="utf-8"))

    hard = ck[ck["kind"] == "필수"]
    n_fail = int((~hard["ok"]).sum())
    core = m[m["핵심후보"]].sort_values(["저집행", "2025집행잔액_원"], ascending=[False, False])
    unplanned = m[m["판정"].str.startswith("2026 미편성")].sort_values("2025집행잔액_원", ascending=False)
    cands = m[m["1단계_목록"].notna()]
    unknown = cands[cands["판정"].str.contains("미확인|검토필요")]
    review = review[review["사유"] != "참고(기준 미달)"]

    crit = summ["기준"]
    cards = [
        (f"{len(core)}", "핵심후보 (저집행·이월미반영인데 2026 유지·증액)"),
        (f"{len(unplanned)}", "2026 미편성 추정 (명시이월만 있음)"),
        (f"{len(summ['확보한_실국'])}/{len(json.loads((ROOT / 'config' / 'pipeline.json').read_text(encoding='utf-8'))[region].get('available_departments', []))}",
         "2026 세출예산서 확보 실국"),
        (f"{summ['예산서_매칭'].get('정확일치', 0) + summ['예산서_매칭'].get('정규화일치', 0)}/{summ['모집단_서울본청_사업성_10억이상']}",
         "2026 예산서와 확정 매칭된 사업 (모집단)"),
        (f'<span class="{"ok" if n_fail == 0 else "bad"}">{n_fail}</span>', f"PDF 합계 검증 실패 (필수 {len(hard):,}건 중)"),
    ]
    card_html = "".join(f'<div class="card"><b>{v}</b><span>{html.escape(t)}</span></div>' for v, t in cards)
    diff_card, diff_body = diff_section(run_info)
    card_html += diff_card
    track_card, track_body = tracking_section()
    card_html += track_card

    man = pd.read_csv(RAW / "manifest.csv")
    man = man[man["region"].isin([region, "전국"])]
    src = man[["document", "file", "source_url"]].rename(columns={"document": "문서", "file": "파일", "source_url": "출처"})

    run_line = ""
    if run_info:
        run_line = (f" · 실행 {html.escape(run_info.get('started_at', ''))}"
                    f" · 소요 {run_info.get('elapsed_sec', 0):.0f}초")
    warn = ""
    if n_fail:
        warn = (f'<p class="bad"><b>주의:</b> PDF 합계 검증 실패 {n_fail}건이 있습니다. '
                f'outputs/audit/02_parse_checks_failed.csv 를 확인하기 전까지 아래 수치를 인용하지 마세요.</p>')

    parts = [
        f"<h1>{html.escape(region)} 예산 집행-편성 괴리 보고서</h1>",
        f'<p class="meta">집행 {diag.get("source_file", "")} (단위 {diag.get("unit_applied", "")}) × '
        f"2026 세출예산서 {len(summ['확보한_실국'])}개 실국 × 명시이월조서 · 생성 {datetime.now():%Y-%m-%d %H:%M}{run_line}</p>",
        warn,
        f'<div class="cards">{card_html}</div>',
        f'<p class="note">기준: 저집행 = 2025 집행률 {crit["저집행_집행률_미만"]:.0f}% 미만, '
        f'이월미반영 = 집행잔액 {crit["이월미반영_집행잔액_이상_원"] / 1e8:.0f}억 원 이상인데 명시이월조서에 없음, '
        "2026 증감 = 같은 예산서의 2025 본예산 대비. 사고이월·계속비이월·추경은 반영하지 않았으므로 "
        "'불용'으로 단정하지 마세요. 금액 단위: 억 원(소수 첫째 자리 반올림).</p>",
        diff_body,
        "<h2>핵심후보</h2>",
        table(case_view(core), NUMS),
        "<h2>2026 미편성 추정</h2>",
        '<p class="note">소관 실국 예산서를 확보했는데 사업이 없고, 소관 단위사업에 2025 미편성 차액이 있으면 근거 있음으로 본다. '
        "이월 재원으로 집행하는 계획일 수 있으므로 2026 실제 집행 여부를 확인할 것.</p>",
        table(case_view(unplanned), NUMS),
        track_body,
        "<h2>1단계 후보 중 판정 보류</h2>",
        '<p class="note">확보하지 않은 실국 소관이거나, 기금(세출예산서 밖)이거나, 사업명이 유사·중복이라 확정하지 않은 사업.</p>',
        table(case_view(unknown)[["세부사업", "회계", "2025 예산현액(억)", "2025 집행률", "명시이월(억)", "판정", "1단계 목록"]], NUMS),
        "<h2>사람 검토가 필요한 매칭</h2>",
        table(review[["세부사업명", "회계", "대상", "사유", "후보"]].rename(columns={"세부사업명": "세부사업"}), set()),
        "<h2>파싱 품질</h2>",
        f"<p>필수 검증 {len(hard):,}건 중 실패 {n_fail}건, 참고 검증(2025 하위합 미달) "
        f"{int(((ck['kind'] == '참고') & ~ck['ok']).sum())}건, 미분류 줄 {len(unparsed)}건, "
        f"Claude API 보완 블록 {len(llm)}건.</p>",
        "<details><summary>미분류 줄</summary>" + table(unparsed.fillna(""), set()) + "</details>",
        "<h2>원자료</h2>",
        table(src, set()),
    ]
    return ("<!DOCTYPE html><html lang='ko'><head><meta charset='utf-8'>"
            f"<title>{html.escape(region)} 예산 집행-편성 괴리 보고서</title><style>{CSS}</style></head><body>"
            + "\n".join(parts) + "</body></html>")


def main(region: str = "서울", out: Path | None = None, run_info: dict | None = None) -> Path:
    out = (out or ROOT / "outputs" / "briefing" / f"report_{region}.html").resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(build(region, run_info), encoding="utf-8")
    print(f"보고서 → {out.relative_to(ROOT)}")
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--region", default="서울")
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--run-info", type=Path, default=None)
    a = ap.parse_args()
    main(a.region, a.out, json.loads(a.run_info.read_text(encoding="utf-8")) if a.run_info else None)
