"""통합 실행기: 원자료 수집 → 1단계 → 2단계 → 3단계 → 4단계(2026 집행 추적) → HTML 보고서.

실행:
    python src/run_pipeline.py                      # 서울, 설정(config/pipeline.json) 그대로
    python src/run_pipeline.py --skip-fetch         # 내려받기 없이 data/raw 에 있는 파일로만
    python src/run_pipeline.py --from 2             # 2단계부터 (1단계 산출물 재사용)
    python src/run_pipeline.py --llm                # 2단계 검증 실패 블록을 Claude API로 보완

- 각 단계는 별도 프로세스로 실행하고, 하나라도 실패하면 거기서 멈춘다.
- 2단계 필수 검증이 하나라도 실패하면 3단계·보고서는 만들되 보고서 맨 위에 경고를 띄우고 종료 코드 2를 돌려준다.
- 4단계는 지방재정365 세부사업별 세출현황(Sheet)을 받아 2026 집행을 붙인다. 받지 못하고 저장본도 없으면 건너뛰고 나머지는 그대로 만든다.
- 3단계가 끝나면 outputs/runs 의 가장 최근 정상 실행과 비교해 바뀐 사업을 보고서 맨 앞에 보여 준다 (src/run_diff.py).
- 실행 기록과 주요 산출물 사본은 outputs/runs/<시각>/ 에 남긴다 (다음 실행과 비교하는 기준).
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

import fetch_sources  # noqa: E402
import report_html  # noqa: E402
import run_diff  # noqa: E402

STEPS = {
    1: ("1단계 집행 스크리닝", "01_eda_screening.py"),
    2: ("2단계 PDF 파싱·검증", "02_pdf_hybrid_parser.py"),
    3: ("3단계 매칭·분류", "03_entity_resolution.py"),
    4: ("4단계 2026 집행 추적", "04_execution_tracking.py"),
}
SKIPPED = 3  # 4단계: 집행 자료를 받지 못했고 저장본도 없어 건너뜀
SNAPSHOT = [
    "data/processed/03_seoul_matched_all.csv",
    "data/processed/03_seoul_core_candidates.csv",
    "data/processed/03_seoul_candidates_classified.csv",
    "outputs/audit/03_match_summary.json",
    "outputs/audit/02_parse_checks_failed.csv",
    "data/raw/manifest.csv",
    "outputs/audit/run_diff.csv",
    "outputs/audit/run_diff.json",
    "data/processed/04_seoul_execution_tracking.csv",
    "outputs/audit/04_tracking_summary.json",
]


def run_step(n: int, extra: list[str]) -> dict:
    name, script = STEPS[n]
    print(f"\n▶ {name}")
    t = time.time()
    proc = subprocess.run([sys.executable, str(SRC / script), *extra], cwd=ROOT,
                          capture_output=True, text=True)
    out = (proc.stdout or "") + (proc.stderr or "")
    tail = out.strip().splitlines()[-12:]
    for line in tail:
        print("   " + line)
    return {"step": n, "name": name, "returncode": proc.returncode, "elapsed_sec": round(time.time() - t, 1),
            "output_tail": tail}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--region", default="서울")
    ap.add_argument("--skip-fetch", action="store_true")
    ap.add_argument("--from", dest="start", type=int, default=1, choices=[1, 2, 3, 4])
    ap.add_argument("--llm", action="store_true")
    args = ap.parse_args()

    if args.region != "서울":
        raise SystemExit(f"[범위] {args.region}: 2·3단계 파서가 아직 서울 예산서 양식만 지원합니다.")

    started = datetime.now()
    run_dir = ROOT / "outputs" / "runs" / started.strftime("%Y%m%d_%H%M%S")
    info: dict = {"region": args.region, "started_at": started.isoformat(timespec="seconds"),
                  "args": vars(args), "steps": []}

    if not args.skip_fetch:
        print("▶ 원자료 수집")
        try:
            info["fetch"] = fetch_sources.main(args.region)
        except Exception as e:  # noqa: BLE001 - 네트워크 오류는 기록하고 기존 파일로 진행할지 사람이 정한다
            print(f"   수집 실패: {type(e).__name__}: {e}\n   --skip-fetch 로 기존 파일만 써서 다시 실행할 수 있습니다.")
            return 1
        if info["fetch"]["오류"]:
            print("   수집 오류가 있어 중단합니다. config/pipeline.json 의 실국명과 게시글 링크 문구를 확인하세요.")
            return 1

    status = 0
    for n in range(args.start, 5):
        extra = ["--llm"] if (n == 2 and args.llm) else []
        if n == 4 and args.skip_fetch:
            extra = ["--skip-fetch"]
        r = run_step(n, extra)
        info["steps"].append(r)
        if n == 4 and r["returncode"] == SKIPPED:
            r["skipped"] = True
            print("   (4단계 건너뜀: 보고서에 2026 집행 추적 없이 만듭니다)")
            continue
        if r["returncode"] != 0:
            print(f"\n✖ {r['name']} 실패 (종료 코드 {r['returncode']}). 위 출력을 확인하세요.")
            status = 1
            break
        if n == 2:
            failed = pd.read_csv(ROOT / "outputs" / "audit" / "02_parse_checks_failed.csv")
            info["parse_hard_failures"] = int(len(failed))
            if len(failed):
                print(f"   ⚠ 필수 검증 실패 {len(failed)}건: 보고서에 경고를 표시합니다.")
                status = 2

    info["elapsed_sec"] = round((datetime.now() - started).total_seconds(), 1)
    if status != 1:
        print("\n▶ 지난 실행 대비 변화")
        base = run_diff.latest_base(args.region)
        if base is None:
            run_diff.clear()
            info["diff"] = None
            print("   비교할 이전 실행이 없습니다 (이번 실행이 기준이 됩니다).")
        else:
            diff_rows, diff_summary = run_diff.compare(base)
            run_diff.write(diff_rows, diff_summary)
            info["diff"] = diff_summary
            print("   " + run_diff.describe(diff_summary))
        print("\n▶ HTML 보고서")
        info["report"] = str(report_html.main(args.region, run_info=info).relative_to(ROOT))
        summ = json.loads((ROOT / "outputs" / "audit" / "03_match_summary.json").read_text(encoding="utf-8"))
        info["summary"] = {k: summ[k] for k in ("핵심후보수", "판정", "확보한_실국") if k in summ}

    run_dir.mkdir(parents=True, exist_ok=True)
    for rel in SNAPSHOT:
        p = ROOT / rel
        if p.exists():
            shutil.copy2(p, run_dir / p.name)
    info["status"] = {0: "성공", 1: "실패", 2: "완료(검증 경고)"}[status]
    (run_dir / "run.json").write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n{info['status']} · {info['elapsed_sec']:.0f}초 · 실행 기록 → {run_dir.relative_to(ROOT)}")
    return status


if __name__ == "__main__":
    sys.exit(main())
