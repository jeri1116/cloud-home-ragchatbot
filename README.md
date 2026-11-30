# 자취방 계약 안내 RAG 챗봇 (jachwi-rag-chatbot)

처음 자취하는 대학생이 원룸·오피스텔 월세 계약의 **집 보기 → 계약 → 입주 → 거주 → 퇴거** 단계마다 확인할 것을
법령·공공기관 자료 근거와 출처·기준일과 함께 알려주는 RAG 챗봇입니다.

> 클라우드 아키텍처 실습 과제 · 한양대학교 ERICA
> 현재 단계: **13주차 — RAG 챗봇 MVP** · 서비스 주소: https://d2edk14i39gjpl.cloudfront.net
> 디버깅 이력: [docs/week13-debugging.md](docs/week13-debugging.md) · 실행 화면: [docs/screenshots/week13/](docs/screenshots/week13/)

## 아키텍처 (13주차 구현 범위)

```
사용자 ──HTTPS──▶ CloudFront ──(OAC)──▶ S3 (프론트엔드, 비공개)
                     │
                     └─ /api/* ──(X-Origin-Verify 헤더)──▶ API Gateway (스로틀링 10rps/20burst)
                                                              │
                                                              ▼
                                                   Lambda 질문 처리 (Python 3.13, arm64)
                                                   · 입력 검사 · 개인정보 가림 · 법령 용어 보완
                                                   │            │                 │
                                     Retrieve(2갈래)│   Converse  │       PutItem    │
                                                   ▼            ▼                 ▼
                            Bedrock Knowledge Bases   Bedrock Claude      DynamoDB 대화 저장
                            (Titan Embeddings V2,     Sonnet 4.6          (가린 질문, TTL 30일)
                             S3 Vectors 인덱스)        (근거 번호 대조)
                                   ▲
                    S3 processed/ ─┘  ← scripts/prepare_docs.py (법령 조문 136개, 조 단위 + 메타데이터)

S3 문서 저장소: raw/ · pending/ · processed/ · reports/  (버전 관리, KMS 암호화, 퍼블릭 차단, HTTPS 강제)
CloudWatch Logs(14일) · 오류/지연 경보 ──▶ SNS 알림
```

| 구성 요소 | 13주차 (현재) | 이후 주차 |
|---|---|---|
| 웹 프론트엔드 | S3 + CloudFront(OAC) 채팅 화면, 근거 번호 → 출처 카드(조문 원문·시행일·원문 링크) | WAF, 체크리스트·계산기 |
| 백엔드 API | API Gateway + Lambda: 검색 → 생성 → 근거 대조 → 저장 | 스트리밍 응답, Guardrails |
| 문서 | 법령 조문 136개 (주택임대차보호법·시행령, 민법 임대차, 확정일자 규칙, 전월세 신고, 중개보수, 전입신고) | 표준계약서·공공기관 안내·판례, 수집·처리 Lambda |
| 벡터 검색 | Bedrock Knowledge Bases + **S3 Vectors** (OpenSearch Serverless 대신, 사용량 과금) | 하이브리드 검색·재순위 검토 |
| 모델 | Titan Text Embeddings V2 (1024차원), Claude Sonnet 4.6 (글로벌 교차 리전 추론) | 질문 재작성용 경량 모델 |

## 개발 환경

| 도구 | 버전 | 용도 |
|---|---|---|
| Claude Code | 2.1 | AI 코딩 도구 (프로젝트 규칙은 `CLAUDE.md`) |
| AWS CLI | 2.41 | AWS 계정 접근 |
| AWS SAM CLI | 1.174 | 인프라(IaC) 빌드·배포 |
| GitHub CLI / Git | 2.105 / 2.53 | 저장소 관리 |
| Python | 3.13 | Lambda 런타임, 테스트 |

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m unittest discover -s tests -v   # 단위 테스트
.venv/bin/cfn-lint template.yaml                     # 템플릿 검사
aws configure                                        # 리전: ap-northeast-2
./scripts/deploy.sh                                  # 배포
./scripts/destroy.sh                                 # 전체 삭제 (과제 확인 후)
```

## 데이터 준비

```bash
.venv/bin/python scripts/prepare_docs.py   # legalize-kr(커밋 고정)에서 법령을 받아 data/processed/에 조 단위 청크 + .metadata.json 생성
./scripts/deploy.sh                        # 배포 + processed/ 업로드 + Knowledge Bases 동기화
```

## 확인 방법

```bash
curl https://<CloudFront 주소>/api/health          # 200 {"status":"ok", ...}
curl https://<API Gateway 주소>/api/health         # 403 (CloudFront 우회 차단)
```
