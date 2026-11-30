"""데이터 준비 Ⓐ~Ⓑ: 법령 원문을 받아 조(條) 단위 청크 + 메타데이터 파일로 만든다.

- 원문: 공개 GitHub 저장소 legalize-kr/legalize-kr (국가법령정보센터 데이터 정리본)
  재현 가능하도록 커밋을 고정해서 받는다.
- 결과: data/processed/{문서ID}/{조}.md  +  {조}.md.metadata.json
  (Bedrock Knowledge Bases가 읽는 메타데이터 형식, 분할은 여기서 끝내고 KB에서는 '분할 안 함')

사용: .venv/bin/python scripts/prepare_docs.py
"""

import json
import pathlib
import re
import shutil
import urllib.parse
import urllib.request
from datetime import date

ROOT = pathlib.Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "processed"
REPO = "legalize-kr/legalize-kr"
COMMIT = "86a0b08ca6d1b157540af598f0e156e95524ae61"  # 2026-11-27 기준

# 문서ID, 저장소 경로, 포함할 조 (None이면 전체), 답변에 주로 쓰는 단계
SOURCES = [
    ("housing-lease-act", "주택임대차보호법/법률.md", None, "계약,입주,거주,퇴거"),
    ("housing-lease-decree", "주택임대차보호법/시행령.md", None, "계약,입주,퇴거"),
    ("civil-act-lease", "민법/법률.md", ("618", "654"), "계약,거주,퇴거"),
    ("fixed-date-rule", "주택임대차계약증서상의확정일자부여및임대차정보제공에관한규칙/법무부령.md", None, "집 보기,입주"),
    ("real-estate-report-act", "부동산거래신고등에관한법률/법률.md",
     ["6의2", "6의3", "6의4", "6의5", "28"], "계약,입주"),
    ("real-estate-report-decree", "부동산거래신고등에관한법률/시행령.md", ["4의3"], "계약,입주"),
    ("broker-act", "공인중개사법/법률.md", ["25", "30", "32", "33"], "집 보기,계약"),
    ("broker-rule", "공인중개사법/시행규칙.md", ["20"], "계약"),
    ("resident-registration-act", "주민등록법/법률.md", ["16"], "입주"),
]

ARTICLE_RE = re.compile(r"^##### 제(\d+)조(?:의(\d+))? \((.+?)\)\s*$", re.M)


def _get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "jachwi-rag-prepare"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()


def fetch_raw(path: str, ref: str) -> str:
    return _get(f"https://raw.githubusercontent.com/{REPO}/{ref}/kr/{urllib.parse.quote(path)}").decode("utf-8")


def fetch(path: str) -> tuple[str, str]:
    """오늘 시행 중인 버전을 돌려준다.

    저장소 최신본이 '공포됐지만 아직 시행 전'인 개정본이면,
    그 파일의 개정 이력(커밋)을 거슬러 올라가 시행일이 오늘 이전인 버전을 쓴다.
    """
    today = date.today().isoformat()
    text = fetch_raw(path, COMMIT)
    if front_matter(text).get("시행일자", "") <= today:
        return text, COMMIT
    q = urllib.parse.urlencode({"path": f"kr/{path}", "sha": COMMIT, "per_page": 10})
    for c in json.loads(_get(f"https://api.github.com/repos/{REPO}/commits?{q}")):
        older = fetch_raw(path, c["sha"])
        if front_matter(older).get("시행일자", "") <= today:
            return older, c["sha"]
    raise RuntimeError(f"{path}: 시행 중인 버전을 찾지 못함")


def front_matter(text: str) -> dict:
    m = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    meta = {}
    for line in (m.group(1) if m else "").splitlines():
        if ":" in line and not line.startswith(" "):
            k, v = line.split(":", 1)
            meta[k.strip()] = v.strip().strip("'\"")
    return meta


def wanted(sel, num: str, sub: str | None) -> bool:
    key = f"{num}의{sub}" if sub else num
    if sel is None:
        return True
    if isinstance(sel, tuple):  # 조 번호 범위
        return int(sel[0]) <= int(num) <= int(sel[1])
    return key in sel


def clean(body: str) -> str:
    body = body.replace("\\.", ".")
    body = re.sub(r"\*\*(.+?)\*\*", r"\1", body)
    body = re.sub(r"\n{3,}", "\n\n", body)
    return body.strip()


def main() -> None:
    if OUT.exists():
        shutil.rmtree(OUT)
    total = 0
    for doc_id, path, sel, stages in SOURCES:
        text, ref = fetch(path)
        meta = front_matter(text)
        title = meta.get("제목", path.split("/")[0])
        kind = meta.get("법령구분", "")
        effective = meta.get("시행일자", "")
        # 저장소에는 공포만 되고 아직 시행 전인 개정본이 들어 있을 수 있다 → 상태를 구분한다
        status = "현행" if effective <= date.today().isoformat() else "시행 예정"
        agency = "법제처 국가법령정보센터"
        heads = list(ARTICLE_RE.finditer(text))
        count = 0
        for i, h in enumerate(heads):
            num, sub, name = h.group(1), h.group(2), h.group(3)
            if not wanted(sel, num, sub) or name == "삭제":
                continue
            end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
            # 부칙·별표 등 다음 큰 제목이 나오면 거기서 끊는다
            body = re.split(r"\n#{1,4} ", text[h.end():end])[0]
            body = clean(body)
            if not body or body.startswith("삭제"):
                continue
            article = f"제{num}조의{sub}" if sub else f"제{num}조"
            law_name = title
            url = f"https://www.law.go.kr/법령/{urllib.parse.quote(title)}/{urllib.parse.quote(article)}"
            content = f"{law_name} > {article} ({name})\n시행 {effective} ({status})\n\n{body}\n"
            d = OUT / doc_id
            d.mkdir(parents=True, exist_ok=True)
            fname = f"{article}.md"
            (d / fname).write_text(content, encoding="utf-8")
            (d / f"{fname}.metadata.json").write_text(json.dumps({"metadataAttributes": {
                "title": law_name,
                "article": article,
                "articleTitle": name,
                "docType": "법령",
                "lawKind": kind,
                "agency": agency,
                "effectiveDate": effective,
                "status": status,
                "region": "전국",
                "stages": stages,
                "url": url,
            }}, ensure_ascii=False, indent=1), encoding="utf-8")
            count += 1
        total += count
        if ref != COMMIT:
            print(f"  (최신본은 시행 전 → 시행 중인 버전 {ref[:7]} 사용)")
        print(f"{doc_id:28s} {title} ({kind}, 시행 {effective}, {status}) → 조문 {count}개")
    print(f"합계 {total}개 청크 → {OUT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
