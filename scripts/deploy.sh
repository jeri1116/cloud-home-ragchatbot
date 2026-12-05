#!/usr/bin/env bash
# 서울 리전(ap-northeast-2)에 인프라를 배포하고 테스트 페이지를 올린다.
set -euo pipefail
# Homebrew AWS CLI(Python 3.15)가 시스템 expat 대신 Homebrew expat을 쓰도록
[ -d /opt/homebrew/opt/expat/lib ] && export DYLD_LIBRARY_PATH=/opt/homebrew/opt/expat/lib
cd "$(dirname "$0")/.."
SAM=".venv/bin/sam"

STAGE="${STAGE:-dev}"
STACK="jachwi-rag-chatbot-${STAGE}"
REGION="ap-northeast-2"
ALERT_EMAIL="${ALERT_EMAIL:-}"
MODEL_ID="${MODEL_ID:-}"        # 비우면 템플릿 기본값 (global.anthropic.claude-sonnet-4-6)
MODEL_NAME="${MODEL_NAME:-}"    # 예: anthropic.claude-sonnet-4-6

# CloudFront → API Gateway 비밀 헤더 (배포마다 새로 만들어 CloudFront와 Lambda에 같이 반영)
SECRET="$(openssl rand -hex 24)"

PARAMS=("Stage=$STAGE" "OriginVerifySecret=$SECRET")
[ -n "$ALERT_EMAIL" ] && PARAMS+=("AlertEmail=$ALERT_EMAIL")
[ -n "$MODEL_ID" ] && PARAMS+=("GenerationModelId=$MODEL_ID" "GenerationModelName=$MODEL_NAME")

# SKIP_DOCS=1: 법령 원문을 다시 받지 않고 커밋된 data/processed를 그대로 쓴다 (GitHub API 실패 대비)
[ "${SKIP_DOCS:-}" = 1 ] || .venv/bin/python scripts/prepare_docs.py
"$SAM" build --template template.yaml
"$SAM" deploy \
  --stack-name "$STACK" \
  --region "$REGION" \
  --resolve-s3 \
  --capabilities CAPABILITY_IAM \
  --no-confirm-changeset \
  --no-fail-on-empty-changeset \
  --parameter-overrides "${PARAMS[@]}" \
  --tags project=jachwi-rag-chatbot course=cloud-architecture

out() { aws cloudformation describe-stacks --stack-name "$STACK" --region "$REGION" \
  --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }

WEB_BUCKET="$(out FrontendBucketName)"
DOCS_BUCKET="$(out DocsBucketName)"
DIST_ID="$(out DistributionId)"
URL="$(out WebsiteUrl)"

# 문서 저장소 경로 만들기 (raw/ pending/ processed/ reports/)
for p in raw/ pending/ processed/ reports/; do
  aws s3api put-object --bucket "$DOCS_BUCKET" --key "$p" --region "$REGION" >/dev/null
done

# 데이터 준비 Ⓑ→Ⓒ: 조문 청크를 processed/에 올리고 Knowledge Bases 동기화(임베딩·적재)
KB_ID="$(out KnowledgeBaseId)"
DS_ID="$(out DataSourceId)"
aws s3 sync data/processed/ "s3://$DOCS_BUCKET/processed/" --delete --region "$REGION"
JOB="$(aws bedrock-agent start-ingestion-job --knowledge-base-id "$KB_ID" --data-source-id "$DS_ID" \
  --region "$REGION" --query ingestionJob.ingestionJobId --output text)"
echo "KB 동기화 시작: $JOB"
while :; do
  STATUS="$(aws bedrock-agent get-ingestion-job --knowledge-base-id "$KB_ID" --data-source-id "$DS_ID" \
    --ingestion-job-id "$JOB" --region "$REGION" --query ingestionJob.status --output text)"
  [[ "$STATUS" == COMPLETE || "$STATUS" == FAILED || "$STATUS" == STOPPED ]] && break
  sleep 10
done
aws bedrock-agent get-ingestion-job --knowledge-base-id "$KB_ID" --data-source-id "$DS_ID" \
  --ingestion-job-id "$JOB" --region "$REGION" \
  --query "ingestionJob.[status,statistics,failureReasons]" --output json
[ "$STATUS" = COMPLETE ] || { echo "KB 동기화 실패: $STATUS"; exit 1; }

aws s3 sync frontend/ "s3://$WEB_BUCKET/" --delete --region "$REGION"
aws cloudfront create-invalidation --distribution-id "$DIST_ID" --paths "/*" >/dev/null

echo
echo "배포 완료: $URL"
echo "(CloudFront 첫 배포는 전파에 몇 분 걸릴 수 있습니다)"
