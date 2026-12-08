"""
2단계: 서울특별시 2026년 세출예산서(실·국별) + 명시이월사업조서 하이브리드 파싱

실행:
    python src/02_pdf_hybrid_parser.py            # pdfplumber 파싱 + 검증, 실패 블록은 API 보완 대기로 기록
    python src/02_pdf_hybrid_parser.py --llm      # 실패 블록만 Claude API로 재추출 (자격 증명 필요)

입력: data/raw/manifest.csv 에서 region=서울, section ∈ {세출, 명시이월} 인 PDF

[세출예산서 구조] 표 선이 아니라 좌표로 열이 나뉜 텍스트 (단위: 천원)
  x < 241        : 부서·정책·단위·세부 명칭 ('부서 :', '정책 :', '단위 :' 라벨, '(일반회계)' 회계 표시)
  x1 ≤ 312       : 2025 예산
  x1 ≤ 383       : 2026 예산
  x1 ≤ 454       : 증감 (같은 칸 왼쪽에서 편성목 코드 '(100-201-01)' 이 시작되므로 숫자+우측정렬로 구분)
  385 ≤ x < 748  : 예산과목 및 산출근거
  x ≥ 748        : 산출 금액
  '(X…)' 표기     : 금액 칸 위 작은 글씨 부기 금액. 의미(재원 구분)는 예산서 일러두기로 확인 전이므로 값만 보존

[검증] 문서 안의 합계로 행 단위 대조 (1천원 = 1,000원 이상 차이 → 실패)
  증감 = 2026 - 2025 / 하위 합계 = 상위 금액 (세부→단위→정책→부서→실·국) / 편성목 합 = 세부사업 2026 예산
  실패한 단위사업 블록만 --llm 으로 Claude API(JSON 스키마 강제)에 재추출을 맡기고,
  API 결과도 같은 검증을 통과해야만 채택한다 (extraction_method='claude_api').

모든 출력 행: source_file, page_num(PDF 쪽 순번), printed_page(인쇄 쪽번호), extraction_method
"""

from __future__ import annotations

import argparse
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd
import pdfplumber

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "data" / "raw"
OUT = ROOT / "data" / "processed"
AUDIT = ROOT / "outputs" / "audit"

# 세출예산서 열 경계 (기후환경본부 629~664쪽 좌표 실측값)
X_NAME_MAX = 241
X1_2025 = (306, 313)  # 금액은 각 칸 오른쪽 정렬(x1≈310/381/452)
X1_2026 = (377, 384)
X1_DIFF = (448, 455)
X_RIGHT_MIN = 385
X_CALC_AMT = 748
MAX_CONTENT_SIZE = 9.5  # 머리글(10pt)·쪽번호(11pt) 제외

AMT_RE = re.compile(r"^△?-?[\d,]+$")
XAMT_RE = re.compile(r"^\(X(△?[\d,]+)\)$")
CHAE_RE = re.compile(r"^\(채(△?[\d,]+)\)$")  # '(채…)' 부기: 의미 확인 전, 값만 별도 보존
SO_RE = re.compile(r"^\(소(△?[\d,]+)\)$")  # '(소…)' 부기(재난안전실 등): 의미 확인 전, 값만 별도 보존
CODE_RE = re.compile(r"^\((\d{3}-\d{3}-\d{2})\)$")
ACCT_RE = re.compile(r"^\((.*(?:회계|기금))\)$")
LABELS = {"부서", "정책", "단위"}
LEVEL_ORDER = ["실국", "부서", "정책", "단위", "세부"]


def amt(s: str | None) -> int | None:
    if s is None or s in ("", "-"):
        return 0 if s == "-" else None
    s = s.replace(",", "").strip()
    neg = s.startswith("△") or s.startswith("-")
    s = s.lstrip("△-")
    return -int(s) if neg else int(s)


# =============================================================== 세출예산서
@dataclass
class Entity:
    level: str
    name: str
    b2025: int | None
    b2026: int | None
    diff: int | None
    x2025: int | None = None
    x2026: int | None = None
    xdiff: int | None = None
    account: str | None = None
    page_num: int = 0
    printed_page: str | None = None
    parent: "Entity | None" = None
    children: list = field(default_factory=list)
    chae2025: int | None = None
    chae2026: int | None = None
    so2025: int | None = None
    so2026: int | None = None
    items: list = field(default_factory=list)      # 편성목 (세부만)
    basis_lines: list = field(default_factory=list)  # 산출근거 원문 줄 (세부만)
    method: str = "pdfplumber"


def printed_page_no(page) -> str | None:
    """하단·상단 '- 662 -' 쪽번호: 본문(8~9pt)이 아닌 11pt 숫자만 사용."""
    nums = [w["text"] for w in page.extract_words(extra_attrs=["size"])
            if w["size"] >= 10.5 and w["text"].isdigit()]
    return nums[0] if nums else None


def page_lines(page) -> list[list[dict]]:
    words = [w for w in page.extract_words(extra_attrs=["size"]) if w["size"] < MAX_CONTENT_SIZE]
    words.sort(key=lambda w: (round(w["top"]), w["x0"]))
    lines: list[list[dict]] = []
    for w in words:
        if lines and abs(lines[-1][0]["top"] - w["top"]) <= 3:
            lines[-1].append(w)
        else:
            lines.append([w])
    return [sorted(l, key=lambda w: w["x0"]) for l in lines]


def classify(line: list[dict], footer_name: str) -> dict:
    out = {"left": [], "a": {}, "x": {}, "chae": {}, "so": {}, "right": [], "calc_amt": None, "calc_x": None}
    for w in line:
        t, x0, x1 = w["text"], w["x0"], w["x1"]
        xm = XAMT_RE.match(t)
        chm = CHAE_RE.match(t)
        som = SO_RE.match(t)
        col = None
        for key, (lo, hi) in (("2025", X1_2025), ("2026", X1_2026), ("diff", X1_DIFF)):
            if lo <= x1 <= hi and x0 >= X_NAME_MAX - 5:
                col = key
        if chm or som:
            if col:
                out["chae" if chm else "so"][col] = amt((chm or som).group(1))
            continue
        if col and (AMT_RE.match(t) or xm) and not CODE_RE.match(t):
            (out["x"] if xm else out["a"])[col] = amt(xm.group(1) if xm else t)
        elif x0 < X_NAME_MAX:
            out["left"].append(t)
        elif x0 >= X_CALC_AMT - 40 and xm:
            out["calc_x"] = amt(xm.group(1))
        elif x0 >= X_CALC_AMT and AMT_RE.match(t):
            out["calc_amt"] = amt(t)
        elif x0 >= X_CALC_AMT and t == footer_name:
            pass  # 쪽 하단 실·국명
        elif x0 >= X_RIGHT_MIN - 10:
            out["right"].append(t)
        else:
            out["left"].append(t)
    return out


def parse_expenditure(pdf_path: Path) -> tuple[Entity | None, list[dict]]:
    """실·국 1개 PDF → 계층 트리. 분류하지 못한 줄은 unparsed 로 반환."""
    unparsed: list[dict] = []
    root: Entity | None = None
    stack: dict[str, Entity] = {}
    cur_detail: Entity | None = None
    cur_item: dict | None = None
    account = None
    pend_label, pend_name, pend_x, pend_chae, pend_so = None, [], {}, {}, {}
    last_entity: Entity | None = None

    with pdfplumber.open(pdf_path) as pdf:
        footer_name = re.sub(r"\s+", "", (pdf.pages[0].extract_text() or "").splitlines()[0])
        started = False
        for pi, page in enumerate(pdf.pages, start=1):
            text = page.extract_text() or ""
            if "부서·정책·단위·세부" not in text:
                if started and text.strip():
                    unparsed.append({"page_num": pi, "text": "(머리글 없는 쪽)"})
                continue
            started = True
            printed = printed_page_no(page)
            for line in page_lines(page):
                c = classify(line, footer_name)
                left = " ".join(c["left"]).strip()

                # ---- 좌측: 회계 / 라벨 / 명칭 조각
                if left:
                    am = ACCT_RE.match(left)
                    if am:
                        account = am.group(1)
                    else:
                        toks = c["left"]
                        if len(toks) >= 2 and toks[0] in LABELS and toks[1] == ":":
                            pend_label, toks = toks[0], toks[2:]
                        elif toks and toks[0].rstrip(":") in LABELS and toks[0].endswith(":"):
                            pend_label, toks = toks[0].rstrip(":"), toks[1:]
                        frag = " ".join(toks)
                        # 금액이 첫 줄에 찍히고 이름 끝('회계)' 등)만 다음 줄로 넘어간 경우: 괄호가 열린 직전 개체에 붙인다
                        if (frag and not pend_name and pend_label is None and last_entity is not None
                                and last_entity.name.count("(") > last_entity.name.count(")")):
                            last_entity.name = f"{last_entity.name}{frag}"
                        elif frag:
                            pend_name.append(frag)
                if c["x"] and not c["a"]:
                    pend_x = c["x"]
                if c["chae"]:
                    pend_chae = c["chae"]
                if c["so"]:
                    pend_so = c["so"]

                # ---- 금액 줄 → 개체 확정
                if "2026" in c["a"]:
                    level = pend_label or ("실국" if root is None else "세부")
                    e = Entity(level=level, name=" ".join(pend_name).strip(),
                               b2025=c["a"].get("2025"), b2026=c["a"].get("2026"), diff=c["a"].get("diff"),
                               x2025=pend_x.get("2025"), x2026=pend_x.get("2026"), xdiff=pend_x.get("diff"),
                               page_num=pi, printed_page=printed)
                    e.chae2025, e.chae2026 = pend_chae.get("2025"), pend_chae.get("2026")
                    pend_chae = {}
                    e.so2025, e.so2026 = pend_so.get("2025"), pend_so.get("2026")
                    pend_so = {}
                    last_entity = e
                    if level == "실국":
                        root = e
                        stack = {"실국": e}
                    else:
                        if level == "정책":
                            account = None
                        idx = LEVEL_ORDER.index(level)
                        parent = next((stack[l] for l in reversed(LEVEL_ORDER[:idx]) if l in stack), root)
                        e.parent = parent
                        parent.children.append(e)
                        stack[level] = e
                        for l in LEVEL_ORDER[idx + 1:]:
                            stack.pop(l, None)
                    e.account = account
                    cur_detail = e if level == "세부" else None
                    cur_item = None
                    pend_label, pend_name, pend_x = None, [], {}
                elif c["a"]:
                    unparsed.append({"page_num": pi, "text": " ".join(w["text"] for w in line),
                                     "reason": "2026 열 없는 금액 줄"})

                # ---- 우측: 편성목 / 산출근거
                if c["right"] or c["calc_amt"] is not None:
                    rtext = " ".join(c["right"]).strip()
                    cm = CODE_RE.match(c["right"][0]) if c["right"] else None
                    if cur_detail is None:
                        unparsed.append({"page_num": pi, "text": rtext, "reason": "세부사업 밖 산출근거"})
                        continue
                    cur_detail.basis_lines.append(rtext + (f" [{c['calc_amt']:,}]" if c["calc_amt"] is not None else ""))
                    if cm:
                        cur_item = {"code": cm.group(1), "name": " ".join(c["right"][1:]),
                                    "amount": c["calc_amt"], "page_num": pi}
                        cur_detail.items.append(cur_item)
    return root, unparsed


def walk(e: Entity):
    yield e
    for ch in e.children:
        yield from walk(ch)


def ancestors(e: Entity) -> dict:
    d = {}
    p = e
    while p is not None:
        d[p.level] = p.name
        p = p.parent
    return d


def check_tree(root: Entity, source_file: str) -> list[dict]:
    checks = []

    def add(e, check, expected, actual, kind="필수"):
        checks.append({"source_file": source_file, "page_num": e.page_num, "printed_page": e.printed_page,
                       "level": e.level, "name": e.name, "check": check, "kind": kind,
                       "expected_천원": expected, "actual_천원": actual,
                       "diff_원": None if expected is None or actual is None else (actual - expected) * 1000,
                       "ok": expected is not None and actual is not None and expected == actual})

    for e in walk(root):
        if e.b2025 is not None and e.b2026 is not None and e.diff is not None:
            add(e, "증감=2026-2025", e.diff, e.b2026 - e.b2025)
        else:
            add(e, "금액 3열 존재", 3, sum(v is not None for v in (e.b2025, e.b2026, e.diff)))
        if e.children:
            vals = [c.b2026 for c in e.children]
            add(e, "하위합=2026", e.b2026, None if None in vals else sum(vals))
            # 2026 예산서에는 2026년에 편성되지 않은(폐지·이관) 세부사업이 나오지 않으므로
            # 2025 상위 금액 ≥ 하위 합이 정상일 수 있다. 파싱 실패 판정에서 제외하고 참고로만 기록.
            vals = [c.b2025 for c in e.children]
            add(e, "하위합=2025(참고: 2026 미편성 사업 차액)", e.b2025, None if None in vals else sum(vals), "참고")
        if e.level == "세부":
            if e.items:
                vals = [i["amount"] for i in e.items]
                add(e, "편성목합=2026", e.b2026, None if None in vals else sum(vals))
            elif e.b2026:
                add(e, "편성목합=2026", e.b2026, None)
    return checks


def tree_rows(root: Entity, source_file: str, dept_doc: str):
    hier, detail, items = [], [], []
    for e in walk(root):
        anc = ancestors(e)
        base = {"source_file": source_file, "page_num": e.page_num, "printed_page": e.printed_page,
                "extraction_method": e.method, "실국": dept_doc, "부서": anc.get("부서"),
                "정책사업": anc.get("정책"), "회계": e.account, "단위사업": anc.get("단위")}
        hier.append({**base, "level": e.level, "name": e.name,
                     "예산액_2026_천원": e.b2026, "전년도예산액_2025_천원": e.b2025, "증감액_천원": e.diff,
                     "X부기_2026_천원": e.x2026, "X부기_2025_천원": e.x2025,
                     "채부기_2026_천원": e.chae2026, "채부기_2025_천원": e.chae2025,
                     "소부기_2026_천원": e.so2026, "소부기_2025_천원": e.so2025})
        if e.level == "세부":
            detail.append({**base, "세부사업": e.name, "세부사업_키": re.sub(r"\s+", "", e.name),
                           "예산액_2026_천원": e.b2026, "전년도예산액_2025_천원": e.b2025, "증감액_천원": e.diff,
                           "예산액_2026_원": None if e.b2026 is None else e.b2026 * 1000,
                           "전년도예산액_2025_원": None if e.b2025 is None else e.b2025 * 1000,
                           "X부기_2026_천원": e.x2026, "채부기_2026_천원": e.chae2026, "소부기_2026_천원": e.so2026, "편성목수": len(e.items),
                           "산출근거": "\n".join(e.basis_lines)})
            for it in e.items:
                items.append({"source_file": source_file, "page_num": it["page_num"],
                              "extraction_method": e.method, "실국": dept_doc, "부서": anc.get("부서"),
                              "단위사업": anc.get("단위"), "세부사업": e.name,
                              "편성목코드": it["code"], "편성목": it["name"], "금액_2026_천원": it["amount"]})
    return hier, detail, items


# =============================================================== Claude API 보완
LLM_SCHEMA = {
    "type": "object",
    "properties": {
        "세부사업": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "세부사업명": {"type": "string"},
                    "예산액_2025_천원": {"type": "integer"},
                    "예산액_2026_천원": {"type": "integer"},
                    "증감액_천원": {"type": "integer"},
                    "편성목": {"type": "array", "items": {
                        "type": "object",
                        "properties": {"코드": {"type": "string"}, "과목명": {"type": "string"},
                                       "금액_천원": {"type": "integer"}},
                        "required": ["코드", "과목명", "금액_천원"], "additionalProperties": False}},
                },
                "required": ["세부사업명", "예산액_2025_천원", "예산액_2026_천원", "증감액_천원", "편성목"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["세부사업"],
    "additionalProperties": False,
}

LLM_SYSTEM = (
    "너는 한국 지방자치단체 세출예산서 PDF의 텍스트를 구조화하는 추출기다. "
    "주어진 텍스트에 실제로 적힌 숫자만 옮기고, 계산하거나 추정해서 채우지 않는다. "
    "금액 단위는 천원이며 '△'는 음수다. '(X...)' 부기 금액은 예산액이 아니므로 무시한다. "
    "편성목은 '(100-201-01) 사무관리비 89,800' 형태의 줄이며, 그 아래 'ㅇ' 산출근거 줄은 편성목이 아니다."
)


def llm_extract_unit(client, unit: Entity, pdf_path: Path) -> tuple[list[dict] | None, dict]:
    """반환: (세부사업 목록 또는 None, 호출 메타정보: 모델·stop_reason·토큰 사용량)."""
    pages = sorted({unit.page_num} | {d.page_num for d in unit.children}
                   | {i["page_num"] for d in unit.children for i in d.items})
    pages = list(range(pages[0], pages[-1] + 1))
    with pdfplumber.open(pdf_path) as pdf:
        text = "\n\n".join(f"[PDF {p}쪽]\n" + (pdf.pages[p - 1].extract_text(layout=True) or "") for p in pages)
    prompt = (f"아래는 세출예산서의 일부다. 단위사업 '{unit.name}' (2026 예산 {unit.b2026:,}천원) 에 속한 "
              f"세부사업 전부를 순서대로 추출하라. 다른 단위사업의 세부사업은 포함하지 마라.\n\n{text}")
    resp = client.beta.messages.create(
        model="claude-opus-5-5",
        max_tokens=16000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        system=LLM_SYSTEM,
        output_config={"effort": "high", "format": {"type": "json_schema", "schema": LLM_SCHEMA}},
        messages=[{"role": "user", "content": prompt}],
    )
    u = resp.usage
    meta = {"model": resp.model, "stop_reason": resp.stop_reason, "pages": pages,
            "input_tokens": u.input_tokens, "output_tokens": u.output_tokens,
            "fallback_used": any(getattr(b, "type", "") == "fallback" for b in resp.content)}
    if resp.stop_reason != "end_turn":
        return None, meta
    txt = next((b.text for b in resp.content if b.type == "text"), None)
    return (json.loads(txt)["세부사업"] if txt else None), meta


def apply_llm(unit: Entity, rows: list[dict]) -> bool:
    """API 결과가 문서 합계 검증을 통과할 때만 교체."""
    if unit.b2026 is None or unit.b2025 is None:
        return False
    if sum(r["예산액_2026_천원"] for r in rows) != unit.b2026:
        return False
    if sum(r["예산액_2025_천원"] for r in rows) != unit.b2025:
        return False
    for r in rows:
        if r["예산액_2026_천원"] - r["예산액_2025_천원"] != r["증감액_천원"]:
            return False
        if r["편성목"] and sum(i["금액_천원"] for i in r["편성목"]) != r["예산액_2026_천원"]:
            return False
    old = {c.name.replace(" ", ""): c for c in unit.children}
    new_children = []
    for r in rows:
        prev = old.get(r["세부사업명"].replace(" ", ""))
        e = Entity(level="세부", name=r["세부사업명"], b2025=r["예산액_2025_천원"], b2026=r["예산액_2026_천원"],
                   diff=r["증감액_천원"], account=unit.account, page_num=prev.page_num if prev else unit.page_num,
                   printed_page=prev.printed_page if prev else unit.printed_page, parent=unit, method="claude_api")
        e.basis_lines = prev.basis_lines if prev else []
        e.items = [{"code": i["코드"].strip("()"), "name": i["과목명"], "amount": i["금액_천원"],
                    "page_num": e.page_num} for i in r["편성목"]]
        new_children.append(e)
    unit.children = new_children
    return True


# =============================================================== 명시이월조서
CARRY_COLS = ["연번", "실국_부서", "정책사업", "단위사업", "세부사업", "이월내용", "예산과목", "예산액", "이월액", "이월사유"]


def join_cell(s: str | None, glue: str = "") -> str:
    return glue.join((s or "").split("\n")).strip()


def parse_carryover(pdf_path: Path):
    projects, items, sections, checks = [], [], [], []
    account, cur = None, None
    with pdfplumber.open(pdf_path) as pdf:
        for pi, page in enumerate(pdf.pages, start=1):
            printed = printed_page_no(page)
            for t in page.find_tables():
                for raw in t.extract():
                    r = dict(zip(CARRY_COLS, [(c or "") for c in raw]))
                    if r["연번"].startswith("연번"):
                        continue
                    head = r["연번"].strip()
                    if head and not head.isdigit():   # 회계 소계 줄
                        sec = {"source_file": pdf_path.name, "page_num": pi, "printed_page": printed,
                               "회계": head, "예산액_천원": amt(r["예산액"]), "이월액_천원": amt(r["이월액"])}
                        sections.append(sec)
                        if head != "일반·특별회계":
                            account = head
                        continue
                    if head.isdigit():
                        dept = r["실국_부서"].split("\n")
                        # 사업 첫 줄은 '계' 줄이다. 일부 행은 표 추출에서 '계' 글자만 빠지고 금액은 남는다.
                        is_total = r["예산과목"].strip() in ("계", "")
                        cur = {"source_file": pdf_path.name, "page_num": pi, "printed_page": printed,
                               "extraction_method": "pdfplumber", "회계": account, "연번": int(head),
                               "실국": dept[0].strip(), "부서": join_cell("\n".join(dept[1:])).strip("()"),
                               "정책사업": join_cell(r["정책사업"]), "단위사업": join_cell(r["단위사업"]),
                               "세부사업": join_cell(r["세부사업"], " "),
                               "세부사업_키": re.sub(r"\s+", "", r["세부사업"]),
                               "예산액_천원": amt(r["예산액"]) if is_total else None,
                               "이월액_천원": amt(r["이월액"]) if is_total else None,
                               "계_라벨누락": r["예산과목"].strip() == "",
                               "이월내용": join_cell(r["이월내용"], "\n"), "이월사유": join_cell(r["이월사유"], " ")}
                        projects.append(cur)
                        continue
                    if cur is None:
                        continue
                    # 연번 없는 줄: 같은 사업의 편성목 또는 쪽 넘김 이어쓰기
                    for k in ("이월내용", "이월사유"):
                        if r[k].strip():
                            cur[k] += ("\n" if k == "이월내용" else " ") + join_cell(r[k], "\n" if k == "이월내용" else " ")
                    subj = join_cell(r["예산과목"])
                    if subj == "계":
                        cur["예산액_천원"], cur["이월액_천원"] = amt(r["예산액"]), amt(r["이월액"])
                    elif subj:
                        cm = re.match(r"\((\d{5})\)\s*(.*)", subj)
                        items.append({"source_file": pdf_path.name, "page_num": pi, "extraction_method": "pdfplumber",
                                      "회계": cur["회계"], "연번": cur["연번"], "세부사업": cur["세부사업"],
                                      "통계목코드": cm.group(1) if cm else None, "예산과목": cm.group(2) if cm else subj,
                                      "예산액_천원": amt(r["예산액"]), "이월액_천원": amt(r["이월액"])})

    pj = pd.DataFrame(projects)
    it = pd.DataFrame(items)

    def add(name, page, check, expected, actual):
        checks.append({"source_file": pdf_path.name, "page_num": page, "printed_page": None, "level": "명시이월",
                       "name": name, "check": check, "kind": "필수",
                       "expected_천원": expected, "actual_천원": actual,
                       "diff_원": None if expected is None or actual is None else (actual - expected) * 1000,
                       "ok": expected is not None and actual is not None and expected == actual})

    for _, p in pj.iterrows():
        sub = it[(it["회계"] == p["회계"]) & (it["연번"] == p["연번"])]
        for col in ("예산액_천원", "이월액_천원"):
            add(f"{p['회계']} #{p['연번']} {p['세부사업']}", p["page_num"], f"과목합={col}",
                p[col], int(sub[col].fillna(0).sum()) if len(sub) else None)
    for s in sections:
        sub = pj if s["회계"] == "일반·특별회계" else pj[pj["회계"] == s["회계"]]
        for col in ("예산액_천원", "이월액_천원"):
            add(s["회계"], s["page_num"], f"사업합={col}", s[col], int(sub[col].fillna(0).sum()))
    for df in (pj,):
        for col in ("예산액_천원", "이월액_천원"):
            df[col.replace("천원", "원")] = df[col] * 1000
    return pj, it, pd.DataFrame(sections), checks


# =============================================================== main
def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--llm", action="store_true", help="검증 실패 블록을 Claude API로 재추출")
    args = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    AUDIT.mkdir(parents=True, exist_ok=True)

    man = pd.read_csv(RAW / "manifest.csv")
    man = man[man["region"] == "서울"]
    exp_files = man[man["section"] == "세출"]
    carry_files = man[man["section"] == "명시이월"]

    client = None
    if args.llm:
        import anthropic
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
        client = anthropic.Anthropic()

    all_h, all_d, all_i, all_checks, all_unparsed, llm_log = [], [], [], [], [], []
    for _, f in exp_files.iterrows():
        path = RAW / f["file"]
        dept_doc = f["document"].split()[-1]
        root, unparsed = parse_expenditure(path)
        if root is None:
            print(f"  ! {dept_doc}: 세출 상세 쪽을 찾지 못함")
            continue
        checks = check_tree(root, f["file"])

        # 실패가 있는 단위사업 블록 → API 보완 대상
        bad_units = {}
        for c in checks:
            if c["ok"] or c["kind"] != "필수":
                continue
            e = next((x for x in walk(root) if x.page_num == c["page_num"] and x.name == c["name"]
                      and x.level == c["level"]), None)
            unit = e if e is not None and e.level == "단위" else (e.parent if e is not None and e.level == "세부" else None)
            if unit is not None:
                bad_units[id(unit)] = unit
        for unit in bad_units.values():
            status = "API 보완 대기"
            if client is not None:
                try:
                    rows, _meta = llm_extract_unit(client, unit, path)
                    status = "API 채택" if rows and apply_llm(unit, rows) else "API 결과 검증 실패(미채택)"
                except Exception as ex:  # noqa: BLE001 - 실패 사유를 감사 로그에 남긴다
                    status = f"API 오류: {type(ex).__name__}: {ex}"
            llm_log.append({"source_file": f["file"], "실국": dept_doc, "page_num": unit.page_num,
                            "단위사업": unit.name, "status": status})
        if client is not None and bad_units:
            checks = check_tree(root, f["file"])

        h, d, i = tree_rows(root, f["file"], dept_doc)
        all_h += h; all_d += d; all_i += i; all_checks += checks
        all_unparsed += [{"source_file": f["file"], **u} for u in unparsed]
        n_fail = sum(not c["ok"] and c["kind"] == "필수" for c in checks)
        print(f"  {dept_doc}: 세부사업 {len(d):,}건, 편성목 {len(i):,}건, 검증 {len(checks):,}건 중 실패 {n_fail}, "
              f"미분류 줄 {len(unparsed)}, 실국 합계 2026 {root.b2026:,}천원")

    for _, f in carry_files.iterrows():
        pj, it, secs, checks = parse_carryover(RAW / f["file"])
        pj.to_csv(OUT / "02_seoul_carryover_projects.csv", index=False, encoding="utf-8-sig")
        it.to_csv(OUT / "02_seoul_carryover_items.csv", index=False, encoding="utf-8-sig")
        secs.to_csv(OUT / "02_seoul_carryover_sections.csv", index=False, encoding="utf-8-sig")
        all_checks += checks
        print(f"  명시이월조서: 사업 {len(pj)}건, 과목 {len(it)}건, 검증 {len(checks)}건 중 실패 "
              f"{sum(not c['ok'] for c in checks)}")

    pd.DataFrame(all_h).to_csv(OUT / "02_seoul_budget_hierarchy.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame(all_d).to_csv(OUT / "02_seoul_budget_detail.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame(all_i).to_csv(OUT / "02_seoul_budget_items.csv", index=False, encoding="utf-8-sig")
    ck = pd.DataFrame(all_checks)
    ck.to_csv(AUDIT / "02_parse_checks.csv", index=False, encoding="utf-8-sig")
    hard_fail = ck[~ck["ok"] & (ck["kind"] == "필수")]
    hard_fail.to_csv(AUDIT / "02_parse_checks_failed.csv", index=False, encoding="utf-8-sig")
    ref = ck[~ck["ok"] & (ck["kind"] == "참고")].copy()
    ref["2026미편성_추정차액_천원"] = ref["expected_천원"] - ref["actual_천원"]
    ref.to_csv(OUT / "02_seoul_2025_only_gap.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame(all_unparsed, columns=["source_file", "page_num", "text", "reason"]).to_csv(
        AUDIT / "02_unparsed_lines.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame(llm_log, columns=["source_file", "실국", "page_num", "단위사업", "status"]).to_csv(
        AUDIT / "02_llm_blocks.csv", index=False, encoding="utf-8-sig")
    print(f"필수 검증 {int((ck['kind'] == '필수').sum()):,}건 중 실패 {len(hard_fail)}건 "
          f"→ outputs/audit/02_parse_checks_failed.csv")
    print(f"참고: 2025 하위합 미달 {len(ref)}건 → data/processed/02_seoul_2025_only_gap.csv")
    print(f"API 보완 대상 단위사업 {len(llm_log)}개 → outputs/audit/02_llm_blocks.csv")


if __name__ == "__main__":
    main()
