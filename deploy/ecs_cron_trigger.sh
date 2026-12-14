#!/usr/bin/env bash
# -----------------------------------------------------------------------------
# GongXueYunPass 外部 Linux/ECS 准点触发 GitHub Actions (workflow_dispatch) 脚本模板
# 用途：彻底摆脱 GitHub Actions 免费 schedule 队列偶发 1~15 小时延迟，实现精确准点打卡。
#
# 配置方式（在 ECS 上创建 /etc/gxy_trigger.env，并 chmod 600）：
#   GITHUB_REPO="your_username/GongXueYunPass"
#   GITHUB_REF="main"
#   GITHUB_WORKFLOW="clock.yml"
#   GITHUB_PAT="github_pat_xxx"   # 仅需该仓库 Actions: Read and write 权限
#
# Crontab 示例（确保服务器时区为 Asia/Shanghai）：
#   17 9  * * * /usr/local/bin/trigger_gxy.sh START false >> /var/log/gxy_trigger.log 2>&1
#   13 11 * * * /usr/local/bin/trigger_gxy.sh START true  >> /var/log/gxy_trigger.log 2>&1
#   17 17 * * * /usr/local/bin/trigger_gxy.sh END   false >> /var/log/gxy_trigger.log 2>&1
#   23 19 * * * /usr/local/bin/trigger_gxy.sh END   true  >> /var/log/gxy_trigger.log 2>&1
# -----------------------------------------------------------------------------
set -euo pipefail

ENV_FILE="${GXY_TRIGGER_ENV:-/etc/gxy_trigger.env}"
if [ -f "$ENV_FILE" ]; then
  # shellcheck disable=SC1090
  source "$ENV_FILE"
fi

SIGN_TYPE="${1:-START}"
IS_FALLBACK="${2:-false}"
MODE="${3:-auto}"

GITHUB_REPO="${GITHUB_REPO:?请在 /etc/gxy_trigger.env 配置 GITHUB_REPO}"
GITHUB_PAT="${GITHUB_PAT:?请在 /etc/gxy_trigger.env 配置 GITHUB_PAT}"
GITHUB_REF="${GITHUB_REF:-main}"
GITHUB_WORKFLOW="${GITHUB_WORKFLOW:-clock.yml}"

API_URL="https://api.github.com/repos/${GITHUB_REPO}/actions/workflows/${GITHUB_WORKFLOW}/dispatches"
PAYLOAD=$(cat <<EOF
{"ref":"${GITHUB_REF}","inputs":{"mode":"${MODE}","sign_type":"${SIGN_TYPE}","force_checkin":"false","is_fallback":"${IS_FALLBACK}"}}
EOF
)

TS="$(date '+%Y-%m-%d %H:%M:%S %Z')"
for attempt in 1 2 3; do
  HTTP_CODE=$(curl -sS -o /tmp/gxy_dispatch_resp.txt -w "%{http_code}" --connect-timeout 15 --max-time 30 \
    -X POST \
    -H "Accept: application/vnd.github+json" \
    -H "Authorization: Bearer ${GITHUB_PAT}" \
    -H "X-GitHub-Api-Version: 2022-11-28" \
    -H "Content-Type: application/json" \
    "$API_URL" \
    -d "$PAYLOAD" || echo "000")

  if [ "$HTTP_CODE" = "204" ]; then
    echo "[$TS] OK dispatch mode=${MODE} sign_type=${SIGN_TYPE} is_fallback=${IS_FALLBACK} (attempt=${attempt})"
    exit 0
  fi
  echo "[$TS] WARN dispatch failed http=${HTTP_CODE} attempt=${attempt} body=$(head -c 200 /tmp/gxy_dispatch_resp.txt 2>/dev/null || true)"
  sleep $((attempt * 5))
done

echo "[$TS] ERROR dispatch failed after 3 attempts"
exit 1
