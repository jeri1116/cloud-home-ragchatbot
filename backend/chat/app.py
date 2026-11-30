"""질문 처리 Lambda (13주차 MVP).

기획서 '질문 답변 흐름' ①~④를 구현한다.
① 질문 입력: CloudFront 헤더 검사, 입력 검사, 개인정보 가림, 검색용 질문 보완
② 관련 문서 검색: Bedrock Knowledge Bases Retrieve (현행 자료 필터) + 단계 가산점 → 근거 5개
③ 근거 기반 답변 생성: Bedrock Claude (Converse API), 근거 번호 대조
④ 답변 및 출처 표시: 답변 + 출처 카드 + 안내 문구 반환, 대화는 가린 상태로 DynamoDB 30일 보관
"""

import hmac
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timezone

import boto3
from botocore.config import Config

SERVICE = "jachwi-rag-chatbot"
VERSION = "0.3.4"
DISCLAIMER = (
    "법률 자문이 아닌 공식 자료 안내입니다. 구체적인 사안은 "
    "대한법률구조공단(132) 등에 상담하세요."
)
NO_EVIDENCE = (
    "제공된 공식 자료에서 근거를 찾지 못했습니다. "
    "대한법률구조공단(132), 주택임대차분쟁조정위원회 등 상담 기관에 문의해 주세요."
)

CONTRACT_TYPES = {"월세", "반전세", "전세"}
STAGES = {"집 보기", "계약", "입주", "거주", "퇴거"}
MAX_MESSAGE_LEN = 1000

RETRIEVE_K = 20      # KB에서 받을 후보 수 (기획서: 후보 20개)
TOP_N = 5            # 답변에 쓸 근거 수
TERM_K = 10          # 법령 용어만으로 하는 두 번째 검색의 후보 수
TITLE_BONUS = 0.05   # 조문 제목에 법령 용어가 들어 있을 때 가산점 (키워드 신호)
# 거의 모든 조문 제목에 들어가는 일반 단어는 가산점 대상에서 뺀다
GENERIC_TERMS = {"주택", "임대차", "계약", "계약의", "신고", "임대인의", "임차인의"}
PER_DOC_MAX = 2      # 한 법령에서 고르는 최대 조문 수 (한 규칙이 근거 5개를 독차지하지 않게)
MIN_SCORE = 0.25     # 이보다 낮으면 근거로 쓰지 않는다
STAGE_BONUS = 0.03   # 선택한 단계와 맞는 자료에 주는 가산점

# 순서 중요: 주민등록번호 → 전화번호 → 계좌번호
# \b 대신 숫자 경계를 쓴다 (한글도 단어 문자라 "5678이에요"에서 \b가 실패함)
PII_PATTERNS = [
    ("[주민등록번호]", re.compile(r"(?<!\d)\d{6}\s?-\s?[1-8]\d{6}(?!\d)")),
    ("[전화번호]", re.compile(r"(?<!\d)01[016789][-\s.]?\d{3,4}[-\s.]?\d{4}(?!\d)")),
    ("[전화번호]", re.compile(r"(?<!\d)0\d{1,2}[-\s.]\d{3,4}[-\s.]\d{4}(?!\d)")),
    ("[계좌번호]", re.compile(r"(?<!\d)\d{2,6}-\d{2,6}-\d{4,8}(?:-\d{1,6})?(?!\d)")),
]

# 구어체 → 법령 용어 보완 (질문 재작성의 규칙 기반 MVP 버전)
QUERY_HINTS = [
    (re.compile(r"보증금.*(안|못).*(돌려|줘|받)|돌려.*안.*줘"), "보증금 반환 임차권등기명령"),
    (re.compile(r"확정일자"), "확정일자 우선변제권 대항요건"),
    (re.compile(r"전입"), "전입신고 주민등록 대항력"),
    (re.compile(r"복비|중개.?수수료|중개비"), "중개보수 한도"),
    (re.compile(r"전월세.?신고|임대차.?신고"), "주택 임대차 계약의 신고"),
    # 집·옵션(가구·가전)이 망가진 경우: '고장' 외의 구어 표현(부러졌어, 망가졌어, 새로 사야 해?)도 수선 의무로 연결
    (re.compile(r"고장|수리|고쳐|곰팡이|누수|보일러|망가|부러|부서|파손|깨[졌져지]|"
                r"(침대|가구|옵션|에어컨|냉장고|세탁기|가전|싱크대|변기|문고리|도어락).*(안\s?돼|교체|바꿔|사야|사줘)"),
     "임대인의 수선의무 필요비"),
    (re.compile(r"(중간|중도)에.*(나가|퇴실|해지)|계약.*해지"), "계약 해지 해지통고"),
    (re.compile(r"연장|갱신|재계약"), "계약갱신 요구 묵시적 갱신"),
    (re.compile(r"월세.*(올|인상)|(올려|인상)"), "차임 증액 청구 제한"),
    (re.compile(r"특약"), "강행규정 임차인에게 불리한 약정 무효"),
    (re.compile(r"원상.?복구|원상.?회복"), "원상회복의무"),
]

SYSTEM_PROMPT = """당신은 처음 자취하는 대학생에게 주택 임대차(월세) 계약을 안내하는 도우미입니다.
규칙:
1. <근거> 안의 자료만 사용합니다. 자료에 없는 내용(금액, 기간, 절차)은 지어내지 않습니다.
2. 사실을 말하는 문장 끝에는 근거 번호를 [1], [2]처럼 답니다. 근거 번호는 <근거>에 있는 번호만 씁니다.
3. "결론 → 이유 → 지금 할 일" 순서로, 대학생이 이해할 수 있는 쉬운 말로 씁니다. 법률 용어는 괄호로 풀어 줍니다.
4. "반드시 이깁니다", "이 계약은 안전합니다" 같은 단정적 판단은 하지 않습니다.
5. 근거 조문이 질문 상황에 일반 원칙으로 적용되면, 조문의 말과 질문의 표현이 달라도 답합니다. 이때 "집주인이 넣어 준 옵션 가구라면"처럼 적용 조건을 밝히고, 근거로 판단할 수 없는 경우(예: 임차인이 망가뜨린 경우)는 자료로 확인되지 않는다고 말합니다. 근거 자료가 질문 주제와 전혀 관련이 없을 때만 다른 말 없이 정확히 NO_EVIDENCE 라고만 답합니다.
6. 마크다운 서식(**굵게**, #제목, 표, --- 구분선)은 쓰지 말고, 짧은 문단과 "- " 목록만 씁니다. 600자 안팎으로 씁니다.
7. <근거>에 없는 웹사이트 주소나 기관 이름을 새로 만들어 쓰지 않습니다. 상담처는 대한법률구조공단(132)만 안내합니다."""

log = logging.getLogger()
log.setLevel(logging.INFO)

_table = None
_agent_rt = None
_bedrock_rt = None


def _get_table():
    global _table
    if _table is None:
        _table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
    return _table


def _get_agent_rt():
    global _agent_rt
    if _agent_rt is None:
        _agent_rt = boto3.client("bedrock-agent-runtime")
    return _agent_rt


def _get_bedrock_rt():
    global _bedrock_rt
    if _bedrock_rt is None:
        _bedrock_rt = boto3.client(
            "bedrock-runtime",
            config=Config(read_timeout=25, retries={"max_attempts": 2, "mode": "standard"}),
        )
    return _bedrock_rt


def mask_pii(text: str) -> tuple[str, list[str]]:
    """개인정보를 가리고, 가린 항목 종류 목록을 함께 돌려준다."""
    found = []
    for label, pattern in PII_PATTERNS:
        text, n = pattern.subn(label, text)
        if n and label not in found:
            found.append(label)
    return text, found


def legal_terms(question: str) -> list[str]:
    """구어체 질문에서 찾아낸 법령 용어 목록 (규칙 기반 질문 보완)."""
    terms: list[str] = []
    for pat, hint in QUERY_HINTS:
        if pat.search(question):
            terms += [t for t in hint.split() if t not in terms]
    return terms


def build_search_query(question: str, contract_type: str, stage: str) -> str:
    """검색용 질문: 구어체에 법령 용어를 덧붙이고 상황(유형·단계)을 붙인다."""
    parts = [question] + legal_terms(question) + [f"주택 임대차 {contract_type} {stage}"]
    return " ".join(parts)[:1000]


def _kb_search(text: str, k: int) -> list[dict]:
    res = _get_agent_rt().retrieve(
        knowledgeBaseId=os.environ["KNOWLEDGE_BASE_ID"],
        retrievalQuery={"text": text},
        retrievalConfiguration={
            "vectorSearchConfiguration": {
                "numberOfResults": k,
                "filter": {"equals": {"key": "status", "value": "현행"}},
            }
        },
    )
    return res.get("retrievalResults", [])


def retrieve(query: str, stage: str, terms: list[str] | None = None) -> list[dict]:
    """두 갈래 검색 후 합쳐서 근거 TOP_N개를 고른다.

    1) 전체 질문(+보완어)으로 의미 검색
    2) 법령 용어만으로 짧게 검색 — 긴 구어체 질문은 임베딩이 흐려져 핵심 조문
       (예: 제3조 대항력, 제3조의3 임차권등기명령)이 후보 20개 밖으로 밀렸다
    합친 뒤 단계 가산점 + 조문 제목에 용어가 들어 있으면 가산점(키워드 신호)을 준다.
    """
    terms = terms or []
    results = _kb_search(query, RETRIEVE_K)
    if terms:
        results += _kb_search(" ".join(terms), TERM_K)

    merged: dict[str, dict] = {}
    for r in results:
        meta = r.get("metadata", {}) or {}
        key = f"{meta.get('title', '')}|{meta.get('article', '')}"
        score = float(r.get("score", 0.0))
        if key in merged and merged[key]["score"] >= score:
            continue
        bonus = STAGE_BONUS if stage in str(meta.get("stages", "")) else 0.0
        if any(t in str(meta.get("articleTitle", "")) for t in terms if t not in GENERIC_TERMS):
            bonus += TITLE_BONUS
        merged[key] = {
            "text": r.get("content", {}).get("text", ""),
            "meta": meta,
            "score": score,
            "rank_score": score + bonus,
        }
    hits = [h for h in merged.values() if h["score"] >= MIN_SCORE]
    hits.sort(key=lambda h: h["rank_score"], reverse=True)
    picked, per_doc = [], {}
    for h in hits:
        title = h["meta"].get("title", "")
        if per_doc.get(title, 0) >= PER_DOC_MAX:
            continue
        per_doc[title] = per_doc.get(title, 0) + 1
        picked.append(h)
        if len(picked) == TOP_N:
            break
    return picked


def _source_body(text: str) -> str:
    """청크 앞의 '법령명 > 조문 / 시행일' 머리말을 뗀 본문."""
    lines = text.split("\n")
    return "\n".join(lines[2:]).strip() if len(lines) > 2 else text


def build_prompt(question: str, ctx: dict, hits: list[dict]) -> str:
    docs = []
    for i, h in enumerate(hits, 1):
        m = h["meta"]
        docs.append(
            f'<자료 번호="{i}" 출처="{m.get("title", "")} {m.get("article", "")}'
            f' ({m.get("articleTitle", "")})" 시행일="{m.get("effectiveDate", "")}">\n'
            f"{_source_body(h['text'])}\n</자료>"
        )
    return (
        f"<근거>\n" + "\n".join(docs) + "\n</근거>\n\n"
        f"<상황>계약 유형: {ctx['contractType']} / 단계: {ctx['stage']} / 지역: {ctx['region']}</상황>\n"
        f"<질문>{question}</질문>"
    )


def generate(prompt: str) -> str:
    res = _get_bedrock_rt().converse(
        modelId=os.environ["MODEL_ID"],
        system=[{"text": SYSTEM_PROMPT}],
        messages=[{"role": "user", "content": [{"text": prompt}]}],
        inferenceConfig={"maxTokens": 1200, "temperature": 0.2},
    )
    blocks = res["output"]["message"]["content"]
    return "".join(b.get("text", "") for b in blocks).strip()


def clean_markdown(text: str) -> str:
    """화면에 그대로 보이는 마크다운 기호를 지운다 (모델이 규칙을 어길 때 대비)."""
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"^\s*#{1,6}\s*", "", text, flags=re.M)
    text = re.sub(r"^\s*(-{3,}|\*{3,}|_{3,})\s*$", "", text, flags=re.M)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


CITE_RE = re.compile(r"\[(\d+(?:\s*,\s*\d+)*)\]")


def check_citations(answer: str, n_sources: int) -> tuple[str, list[int]]:
    """답변의 근거 번호가 실제 근거 범위 안에 있는지 대조한다.

    없는 번호는 지우고, 실제로 쓰인 번호 목록을 돌려준다.
    """
    used: list[int] = []

    def fix(m):
        nums = [int(x) for x in re.split(r"\s*,\s*", m.group(1))]
        ok = [n for n in nums if 1 <= n <= n_sources]
        for n in ok:
            if n not in used:
                used.append(n)
        return "".join(f"[{n}]" for n in ok)

    return CITE_RE.sub(fix, answer), sorted(used)


def _response(status: int, body: dict) -> dict:
    return {
        "statusCode": status,
        "headers": {
            "Content-Type": "application/json; charset=utf-8",
            "Cache-Control": "no-store",
        },
        "body": json.dumps(body, ensure_ascii=False),
    }


def _from_cloudfront(event: dict) -> bool:
    expected = os.environ.get("ORIGIN_VERIFY_SECRET", "")
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    got = headers.get("x-origin-verify", "")
    return bool(expected) and hmac.compare_digest(got, expected)


def health() -> dict:
    return _response(
        200,
        {
            "status": "ok",
            "service": SERVICE,
            "version": VERSION,
            "stage": os.environ.get("STAGE", "local"),
            "region": os.environ.get("AWS_REGION", "local"),
            "time": datetime.now(timezone.utc).isoformat(),
        },
    )


def _sources(hits: list[dict], used: list[int]) -> list[dict]:
    out = []
    for i, h in enumerate(hits, 1):
        m = h["meta"]
        out.append({
            "n": i,
            "cited": i in used,
            "title": m.get("title", ""),
            "article": m.get("article", ""),
            "articleTitle": m.get("articleTitle", ""),
            "agency": m.get("agency", ""),
            "effectiveDate": m.get("effectiveDate", ""),
            "url": m.get("url", ""),
            "excerpt": _source_body(h["text"])[:600],
            "score": round(h["score"], 3),
        })
    return out


def chat(event: dict) -> dict:
    t0 = time.time()
    try:
        body = json.loads(event.get("body") or "{}")
    except json.JSONDecodeError:
        return _response(400, {"error": "JSON 형식이 아닙니다."})

    message = str(body.get("message", "")).strip()
    if not message:
        return _response(400, {"error": "질문(message)을 입력하세요."})
    if len(message) > MAX_MESSAGE_LEN:
        return _response(400, {"error": f"질문은 {MAX_MESSAGE_LEN}자 이하로 입력하세요."})

    contract_type = body.get("contractType", "월세")
    stage = body.get("stage", "계약")
    if contract_type not in CONTRACT_TYPES or stage not in STAGES:
        return _response(400, {"error": "계약 유형 또는 단계 값이 올바르지 않습니다."})
    region = str(body.get("region", "전국"))[:20]
    ctx = {"contractType": contract_type, "stage": stage, "region": region}

    session_id = str(body.get("sessionId") or uuid.uuid4())[:64]
    masked, pii_types = mask_pii(message)

    # ② 검색 (개인정보를 가린 질문만 외부 서비스로 보낸다)
    query = build_search_query(masked, contract_type, stage)
    t1 = time.time()
    hits = retrieve(query, stage, legal_terms(masked))
    t2 = time.time()

    # ③ 생성
    if hits:
        raw = generate(build_prompt(masked, ctx, hits))
        # 모델이 일부 답을 쓰고 끝에 NO_EVIDENCE를 붙이는 경우도 있어 '포함'으로 검사하고,
        # 근거 번호가 하나도 없는 답변은 근거 없는 답으로 보고 내보내지 않는다
        answer, used = check_citations(clean_markdown(raw.replace("NO_EVIDENCE", "")), len(hits))
        if not used:
            answer, used = NO_EVIDENCE, []
    else:
        answer, used = NO_EVIDENCE, []
    t3 = time.time()

    no_evidence = answer == NO_EVIDENCE
    sources = [] if no_evidence else _sources(hits, used)

    # ④ 저장 (가린 질문만), 로그
    now = int(time.time())
    ttl_days = int(os.environ.get("CONVERSATION_TTL_DAYS", "30"))
    _get_table().put_item(Item={
        "sessionId": session_id,
        "sk": f"MSG#{now}#{uuid.uuid4().hex[:8]}",
        "message": masked,
        "answer": answer,
        "sourceRefs": [f"{s['title']} {s['article']}" for s in sources if s["cited"]],
        "contractType": contract_type,
        "stage": stage,
        "region": region,
        "createdAt": now,
        "expiresAt": now + ttl_days * 86400,
    })
    timings = {
        "retrieveMs": int((t2 - t1) * 1000),
        "generateMs": int((t3 - t2) * 1000),
        "totalMs": int((time.time() - t0) * 1000),
    }
    log.info(json.dumps({
        "event": "chat", "stage": stage, "hits": len(hits), "cited": used,
        "noEvidence": no_evidence, "piiMasked": pii_types, **timings,
    }, ensure_ascii=False))

    return _response(
        200,
        {
            "sessionId": session_id,
            "answer": answer,
            "noEvidence": no_evidence,
            "sources": sources,
            "maskedQuestion": masked,
            "maskedItems": pii_types,
            "searchQuery": query,
            "context": ctx,
            "timings": timings,
            "stored": {"table": os.environ.get("TABLE_NAME"), "ttlDays": ttl_days},
            "disclaimer": DISCLAIMER,
        },
    )


def handler(event, context):
    if not _from_cloudfront(event):
        return _response(403, {"error": "CloudFront를 거친 요청만 허용됩니다."})

    path = event.get("path", "")
    method = event.get("httpMethod", "")
    try:
        if path.endswith("/api/health") and method == "GET":
            return health()
        if path.endswith("/api/chat") and method == "POST":
            return chat(event)
    except Exception:
        log.exception("chat failed")
        return _response(502, {
            "error": "답변을 만드는 중 오류가 발생했습니다. 잠시 후 다시 시도해 주세요.",
            "disclaimer": DISCLAIMER,
        })
    return _response(404, {"error": "없는 경로입니다."})
