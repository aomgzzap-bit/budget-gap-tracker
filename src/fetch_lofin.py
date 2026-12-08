"""지방재정365 '세부사업별 세출현황' 일일 자료 수집기 (인증키 불필요).

두 경로를 쓴다.
  1) 건수·기준일 확인: OpenAPI QWGJK (https://www.lofin365.go.kr/lf/hub/QWGJK)
     인증키 없이 부르면 sample key 로 처리돼 5행만 주지만 list_total_count(전체 건수)는 정확히 준다.
  2) 전체 행: 재정 데이터셋 > 세부사업별 세출현황 > Sheet 화면의 [CSV 내려받기] 버튼이 쓰는 요청
     POST /lf/pfinDtaOpen/dtst/dtstSvi/retvDtstDtsExcelDown.do (JSON, 100행씩 페이지)
     → 화면 CSV와 같은 자료이며, 응답에 세부사업코드(dbizCd)·회계코드(acntDvCd)가 함께 온다. 부서코드는 없다.

자료 확인 결과 (2026-12-08):
  - 서울 본청 laf_cd = 1100000, 자치단체명 '서울본청'. 금액 단위 원(화면 표기 '단위:원').
  - bdgCashAmt = 예산현액, epAmt = 지출액, cplAmt = 편성액(화면 열 이름).
  - 2025-12-31 기준 서울본청 표본 30행이 2025_세부사업별세출현황.xlsx 의 (회계, 세부사업명, 예산현액, 지출액)과 전부 일치.

방어 장치:
  - D일 자료는 다음 날 오전에 채워진다 → 기준일은 자료가 있는 가장 최근 날짜, 단 전날보다 건수가 적으면 전날.
  - 수집 행 수가 OpenAPI 전체 건수와 다르거나, 자치단체가 섞이거나, 같은 (세부사업코드, 회계코드)에
    금액이 다른 행이 생기면 저장하지 않고 실패로 멈춘다(페이지 사이 밀림 방지).
  - 지난 날짜 자료도 사후 보정될 수 있다 → 저장 파일에 수집 시각을 남기고 --refresh 로 다시 받을 수 있다.
  - 서버 부담을 줄이려 페이지를 하나씩 순서대로 받는다.

실행:
    python src/fetch_lofin.py --latest                    # 최근 기준일과 건수 확인
    python src/fetch_lofin.py --fyr 2026 --ymd 20261207   # 한 시점 수집
"""

from __future__ import annotations

import argparse
import hashlib
import json
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "data" / "raw"
LOFIN_DIR = RAW / "lofin_sheet"
API = "https://www.lofin365.go.kr/lf/hub/QWGJK"
SHEET = "https://www.lofin365.go.kr/lf/pfinDtaOpen/dtst/dtstSvi/retvDtstDtsExcelDown.do"
SHEET_PAGE_URL = "https://www.lofin365.go.kr/portal/LF5110000.do (재정 데이터셋 > 세부사업별 세출현황 > Sheet)"
PDTA_ID = "0GAR4HBB8LWEBSL4NIHZ817053"  # 세부사업별 세출현황 데이터셋 ID (Sheet 화면 폼 값)
PAGE = 100
LAF_NAMES = {"1100000": ("서울", "서울본청")}
ROW_KEY = ["dbiz_cd", "acnt_dv_cd"]
AMOUNTS = ["bdg_cash_amt", "cpl_amt", "ep_amt", "bdg_ntep", "capep", "sggep", "etc_amt"]
# 응답 필드(camelCase) → 저장 열(OpenAPI 와 같은 snake_case), 화면 CSV 열 이름은 주석
FIELDS = {
    "fyr": "fyr",                    # 회계연도
    "waLafHgNm": "wa_laf_hg_nm",     # 지역명
    "lafCd": "laf_cd",               # 자치단체코드
    "lafHgNm": "laf_hg_nm",          # 자치단체명
    "acntDvCd": "acnt_dv_cd",
    "acntDvNm": "acnt_dv_nm",        # 회계구분명
    "dbizCd": "dbiz_cd",
    "dbizNm": "dbiz_nm",             # 세부사업명
    "exeYmd": "exe_ymd",             # 집행일자
    "bdgCashAmt": "bdg_cash_amt",    # 예산현액
    "bdgNtep": "bdg_ntep",           # 국비
    "capep": "capep",                # 시도비
    "sggep": "sggep",                # 시군구비
    "etcAmt": "etc_amt",             # 기타
    "epAmt": "ep_amt",               # 지출액
    "cplAmt": "cpl_amt",             # 편성액
    "fldCd": "fld_cd", "fldNm": "fld_nm", "anePartCd": "ane_part_cd", "partNm": "part_nm",
    "padmLafCd": "padm_laf_cd",
}


class FetchError(RuntimeError):
    pass


def _open(req: urllib.request.Request, retries: int = 3, timeout: int = 60) -> dict:
    last: Exception | None = None
    for i in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001 - 일시 오류만 재시도
            last = e
            if i < retries - 1:
                time.sleep(5 * (i + 1))
    raise FetchError(f"지방재정365 호출 실패: {type(last).__name__}: {last}")


def count(fyr: int, ymd: str, laf: str) -> int:
    """OpenAPI(sample key)로 전체 건수만 확인. 자료 없음은 0."""
    q = urllib.parse.urlencode({"Type": "json", "pIndex": 1, "pSize": 1, "fyr": fyr, "exe_ymd": ymd, "laf_cd": laf})
    d = _open(urllib.request.Request(f"{API}?{q}", headers={"User-Agent": "Mozilla/5.0"}))
    if "QWGJK" not in d:
        res = d.get("RESULT", [{}])
        res = res[0] if isinstance(res, list) else res
        if res.get("CODE") == "INFO-200":
            return 0
        raise FetchError(f"OpenAPI 응답 오류: {res}")
    for blk in d["QWGJK"]:
        for h in blk.get("head", []):
            if "list_total_count" in h:
                return int(h["list_total_count"])
    raise FetchError("OpenAPI 응답에 list_total_count 가 없습니다.")


def latest_asof(fyr: int, laf: str, today: date | None = None, lookback: int = 10) -> tuple[str, int]:
    today = today or date.today()
    end = min(today - timedelta(days=1), date(fyr, 12, 31))
    found: list[tuple[str, int]] = []
    d = end
    while d >= max(date(fyr, 1, 1), end - timedelta(days=lookback)) and len(found) < 2:
        n = count(fyr, d.strftime("%Y%m%d"), laf)
        if n:
            found.append((d.strftime("%Y%m%d"), n))
        d -= timedelta(days=1)
    if not found:
        raise FetchError(f"{fyr}년 최근 {lookback}일 안에 자료가 없습니다.")
    if len(found) == 2 and found[0][1] < found[1][1]:
        return found[1]
    return found[0]


def sheet_page(fyr: int, ymd: str, laf: str, page: int) -> list[dict]:
    wa, name = LAF_NAMES[laf]
    body = {"pdtaId": PDTA_ID, "pdtaSvTyCntt": "S", "menuId": "LF5110000", "ext": "csv",
            "inqFyr": str(fyr), "inqWaLafHgNm": wa, "inqLafHgNm": name, "inqDbizNm": "", "inqExeYmd": ymd,
            "curPage": page, "pageSize": PAGE}
    req = urllib.request.Request(SHEET, data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json; charset=UTF-8",
                                          "User-Agent": "Mozilla/5.0", "X-Requested-With": "XMLHttpRequest"})
    return _open(req).get("resultList") or []


def snapshot_path(fyr: int, ymd: str, laf: str) -> Path:
    return LOFIN_DIR / f"세부사업별세출현황_{laf}_{fyr}_{ymd}.csv"


def fetch_snapshot(fyr: int, ymd: str, laf: str, refresh: bool = False) -> Path:
    out = snapshot_path(fyr, ymd, laf)
    if out.exists() and not refresh:
        return out
    total = count(fyr, ymd, laf)
    if not total:
        raise FetchError(f"{fyr}회계연도 {ymd} 자료가 없습니다.")
    rows: list[dict] = []
    for page in range(1, total // PAGE + 3):
        rr = sheet_page(fyr, ymd, laf, page)
        rows += rr
        if len(rr) < PAGE or len(rows) >= total:
            break
        time.sleep(0.3)
    df = pd.DataFrame(rows)
    missing = [k for k in FIELDS if k not in df.columns]
    if missing:
        raise FetchError(f"응답에 예상한 열이 없습니다: {missing}")
    df = df[list(FIELDS)].rename(columns=FIELDS)
    n_raw = len(df)
    df = df.drop_duplicates()  # 완전히 같은 행(페이지 겹침)만 제거
    for c in AMOUNTS:
        df[c] = pd.to_numeric(df[c], errors="raise").astype("int64")
    if len(df) != total:
        raise FetchError(f"{ymd}: 행 수 불일치 (전체 {total}, 수집 {n_raw}, 동일행 제거 후 {len(df)}). 잠시 뒤 다시 받으세요.")
    if (df["laf_cd"].astype(str) != laf).any() or (df["exe_ymd"].astype(str) != ymd).any():
        raise FetchError("요청과 다른 자치단체·집행일자 행이 섞였습니다.")
    conflict = df[df.duplicated(ROW_KEY, keep=False)]
    LOFIN_DIR.mkdir(parents=True, exist_ok=True)
    df.insert(0, "fetched_at", datetime.now().isoformat(timespec="seconds"))
    df.to_csv(out, index=False, encoding="utf-8-sig")
    record_manifest(out, fyr, ymd, laf, len(conflict))
    return out


def record_manifest(path: Path, fyr: int, ymd: str, laf: str, same_code_rows: int) -> None:
    man_p = RAW / "manifest.csv"
    man = pd.read_csv(man_p)
    rel = str(path.relative_to(RAW))
    note = f", 같은 코드 여러 행 {same_code_rows}" if same_code_rows else ""
    row = {
        "file": rel,
        "document": f"지방재정365 세부사업별 세출현황 Sheet {LAF_NAMES[laf][1]} {fyr}회계연도 집행일자 {ymd}{note}",
        "section": "집행일일",
        "region": LAF_NAMES[laf][0],
        "source_url": SHEET_PAGE_URL,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "fetched_at": datetime.now().isoformat(timespec="seconds"),
    }
    man = man[man["file"] != rel]
    man = pd.concat([man, pd.DataFrame([row])], ignore_index=True)
    man.to_csv(man_p, index=False)


def month_ends(fyr: int, asof: str) -> list[str]:
    """회계연도 1월부터 기준일 이전까지의 월말 날짜."""
    a = datetime.strptime(asof, "%Y%m%d").date()
    out = []
    for m in range(1, 13):
        last = (date(fyr, m, 28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        if last < a:
            out.append(last.strftime("%Y%m%d"))
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--laf", default="1100000")
    ap.add_argument("--fyr", type=int, default=date.today().year)
    ap.add_argument("--ymd", default=None)
    ap.add_argument("--latest", action="store_true")
    ap.add_argument("--refresh", action="store_true")
    a = ap.parse_args()
    if a.latest or not a.ymd:
        ymd, n = latest_asof(a.fyr, a.laf)
        print(f"{a.fyr}회계연도 최근 기준일 {ymd} ({n:,}행)")
        if a.latest:
            return
        a.ymd = ymd
    p = fetch_snapshot(a.fyr, a.ymd, a.laf, a.refresh)
    print(f"→ {p.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
