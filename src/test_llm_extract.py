"""2단계 Claude API 보완 경로 시험 호출 (1회).

pdfplumber 검증을 이미 통과한 단위사업 하나를 Claude에 보내고, 결과를 pdfplumber 결과와 대조한다.
2단계 산출물은 바꾸지 않으며 결과는 outputs/audit/02_llm_smoke_test.json 에만 저장한다.

실행: python src/test_llm_extract.py
"""

import importlib.util
import json
import re
from pathlib import Path

import anthropic
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("parser02", ROOT / "src" / "02_pdf_hybrid_parser.py")
p2 = importlib.util.module_from_spec(spec)
import sys  # noqa: E402

sys.modules["parser02"] = p2  # Python 3.9 dataclass 는 모듈 등록이 필요
spec.loader.exec_module(p2)

PDF = ROOT / "data" / "raw" / "6a2b6b381544d9.03369784.pdf"  # 기후환경본부
UNIT = "자원회수시설 건립 및 운영"


def key(s: str) -> str:
    return re.sub(r"\s+", "", s)


def main() -> None:
    load_dotenv(ROOT / ".env", override=True)
    root, _ = p2.parse_expenditure(PDF)
    unit = next(e for e in p2.walk(root) if e.level == "단위" and key(e.name) == key(UNIT))
    ref = {key(c.name): c for c in unit.children}

    client = anthropic.Anthropic()
    rows, meta = p2.llm_extract_unit(client, unit, PDF)

    result = {"unit": unit.name, "unit_2026_천원": unit.b2026, "unit_2025_천원": unit.b2025, "meta": meta,
              "pdfplumber_세부사업수": len(ref), "comparison": [], "llm_rows": rows}
    if rows is None:
        print(f"추출 실패: stop_reason={meta['stop_reason']}")
    else:
        for r in rows:
            c = ref.get(key(r["세부사업명"]))
            items_llm = sorted((i["코드"].strip("()"), i["금액_천원"]) for i in r["편성목"])
            items_ref = sorted((i["code"], i["amount"]) for i in c.items) if c else None
            result["comparison"].append({
                "세부사업명": r["세부사업명"], "pdfplumber_매칭": c is not None,
                "2025_일치": c is not None and c.b2025 == r["예산액_2025_천원"],
                "2026_일치": c is not None and c.b2026 == r["예산액_2026_천원"],
                "증감_일치": c is not None and c.diff == r["증감액_천원"],
                "편성목_일치": items_llm == items_ref,
            })
        missing = [c.name for k, c in ref.items() if k not in {key(r["세부사업명"]) for r in rows}]
        result["pdfplumber에만_있는_세부사업"] = missing
        # 실제 파이프라인과 같은 채택 검증 (복사본에 적용해 원본 트리는 건드리지 않음)
        import copy
        result["채택검증_통과"] = p2.apply_llm(copy.deepcopy(unit), rows)

        ok = sum(all(v for k, v in c.items() if k != "세부사업명") for c in result["comparison"])
        print(f"모델 {meta['model']}, stop_reason={meta['stop_reason']}, fallback={meta['fallback_used']}, "
              f"토큰 입력 {meta['input_tokens']:,} / 출력 {meta['output_tokens']:,}")
        print(f"세부사업 Claude {len(rows)}건 / pdfplumber {len(ref)}건, 전 항목 일치 {ok}건, "
              f"누락 {len(missing)}건, 채택검증 {'통과' if result['채택검증_통과'] else '실패'}")
        for c in result["comparison"]:
            if not all(v for k, v in c.items() if k != "세부사업명"):
                print("  불일치:", c)

    out = ROOT / "outputs" / "audit" / "02_llm_smoke_test.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"→ {out.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
