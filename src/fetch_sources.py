"""원자료 PDF 수집: config/pipeline.json 에 적힌 실국의 세출예산서와 명시이월조서를 내려받는다.

- 예산서 게시글(listing_url)의 링크 텍스트로 PDF 주소를 찾는다. 이미 data/raw 에 있으면 다시 받지 않는다.
- 받은 파일은 PDF 시그니처(%PDF)를 확인하고, manifest.csv 에 출처 URL·sha256·수집 시각을 남긴다.
- 설정에 없는 실국은 받지 않는다 (받을 범위는 사람이 정한다).

실행: python src/fetch_sources.py [--region 서울] [--dry-run]
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import urllib.request
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "data" / "raw"
CONFIG = ROOT / "config" / "pipeline.json"
UA = "Mozilla/5.0 (budget-research pipeline)"
LINK_RE = re.compile(r'<a\s[^>]*href="([^"]+\.pdf)"[^>]*>(.*?)</a>', re.S | re.I)


def load_config(region: str) -> dict:
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    if region not in cfg:
        raise SystemExit(f"[설정] {region} 항목이 config/pipeline.json 에 없습니다.")
    rc = cfg[region]
    if not rc.get("enabled"):
        raise SystemExit(f"[설정] {region} 은 비활성 상태입니다: {rc.get('_사유', '')}")
    unknown = sorted(set(rc["departments"]) - set(rc.get("available_departments", rc["departments"])))
    if unknown:
        raise SystemExit(f"[설정] available_departments 에 없는 실국명: {unknown}")
    return rc


def fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def listing_links(url: str) -> dict[str, str]:
    """링크 텍스트 → PDF 절대 URL. 같은 텍스트가 여러 번 나오면 처음 것을 쓴다."""
    page = fetch(url).decode("utf-8", errors="replace")
    links: dict[str, str] = {}
    for href, text in LINK_RE.findall(page):
        label = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", text))).strip()
        if label and label not in links:
            links[label] = urljoin(url, html.unescape(href))
    return links


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main(region: str = "서울", dry_run: bool = False) -> dict:
    rc = load_config(region)
    man_path = RAW / "manifest.csv"
    man = pd.read_csv(man_path)
    for col in ("sha256", "fetched_at"):
        if col not in man.columns:
            man[col] = None

    year = rc["budget_year"]
    wanted = [(d, "세출", f"{year}년 예산서 세출예산 {d}") for d in rc["departments"]]
    wanted.append((rc["carryover_link_text"], "명시이월", f"{year}년 예산서 명시이월조서"))

    have = man[man["region"] == region].set_index("document")
    missing = [w for w in wanted if w[2] not in have.index or not (RAW / have.loc[w[2], "file"]).exists()]
    result = {"요청": len(wanted), "기존": len(wanted) - len(missing), "신규": [], "오류": []}

    if missing:
        links = listing_links(rc["listing_url"])
        for label, section, document in missing:
            url = links.get(label)
            if url is None:
                result["오류"].append(f"게시글에서 '{label}' 링크를 찾지 못함")
                continue
            fname = url.rsplit("/", 1)[-1]
            if dry_run:
                result["신규"].append(f"(dry-run) {document} ← {url}")
                continue
            data = fetch(url)
            if not data.startswith(b"%PDF"):
                result["오류"].append(f"{label}: PDF가 아닌 응답 ({len(data):,}바이트)")
                continue
            (RAW / fname).write_bytes(data)
            man = man[man["document"] != document]
            man = pd.concat([man, pd.DataFrame([{
                "file": fname, "document": document, "section": section, "region": region, "source_url": url,
                "sha256": sha256(RAW / fname), "fetched_at": datetime.now().isoformat(timespec="seconds")}])])
            result["신규"].append(f"{document} ({len(data):,}바이트)")

    # 기존 파일의 해시도 채워 둔다 (나중에 원자료가 바뀌었는지 비교하는 기준)
    for i, row in man.iterrows():
        p = RAW / row["file"]
        if pd.isna(row.get("sha256")) and p.exists():
            man.at[i, "sha256"] = sha256(p)
    if not dry_run:
        man.to_csv(man_path, index=False, encoding="utf-8")
    print(f"원자료: 요청 {result['요청']}개 중 기존 {result['기존']}개, 신규 {len(result['신규'])}개, 오류 {len(result['오류'])}개")
    for x in result["신규"] + result["오류"]:
        print("  -", x)
    return result


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--region", default="서울")
    ap.add_argument("--dry-run", action="store_true", help="내려받지 않고 받을 목록만 출력")
    a = ap.parse_args()
    main(a.region, a.dry_run)
