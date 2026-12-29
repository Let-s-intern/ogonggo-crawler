#!/usr/bin/env bash
# 사이트마다 에이전트를 따로 돌린다. 부르는 쪽은 `.github/workflows/self-heal.yml` 의 fix 잡이다.
#
# 한 번에 다 맡기면 예산이 끝난 순간 아무것도 남지 않았다 (2026-12-29 첫 실행). 한 곳씩 돌려
# 끝난 곳의 결과와 코드는 남기고, 끝까지 못 간 곳은 고치다 만 코드만 버린다.
#
# 읽는 것  .self-heal/report.json
# 남기는 것 .self-heal/result.md (슬랙·PR 본문), result-<id>.md (전문), fixed.json, 인덱스에 올린 코드
set -uo pipefail
export LC_ALL=C.UTF-8

dir=.self-heal
result="$dir/result.md"
# 슬랙 한 통에 세 곳이 다 들어가게 자른다. 전문은 실행 결과 파일에 있다
max_chars=900
sites=0
finished=0
fixed=()
: > "$result"

for id in $(jq -r '.[].workflow_id | numbers' "$dir/report.json"); do
  sites=$((sites + 1))
  name=$(jq -r --argjson id "$id" '.[] | select(.workflow_id == $id) | .name' "$dir/report.json")
  before=$(git write-tree)
  echo "::group::workflow $id"
  timeout "${SITE_TIMEOUT:-18m}" claude -p "$(cat .github/self-heal/prompt.md)

이번에 볼 사이트는 workflow id $id 하나다." \
    --max-budget-usd "$MAX_USD" \
    --output-format json \
    --allowedTools "Read" "Grep" "Glob" "Edit" "Write" \
      "Bash(python -m app.cli failures try:*)" "Bash(python -m app.cli failures page:*)" \
      "Bash(python -m pytest:*)" "Bash(python -m ruff:*)" \
    > "$dir/run-$id.json"
  code=$?
  # 어림 비용과 토큰 수. DeepSeek 청구액과 견줄 때 본다
  jq -c '{subtype, num_turns, total_cost_usd, usage}' "$dir/run-$id.json" || true
  echo "::endgroup::"

  git add -A -- app tests
  after=$(git write-tree)
  note=""
  if [ "$code" -eq 0 ] && [ -s "$dir/result-$id.md" ]; then
    finished=$((finished + 1))
    [ "$before" = "$after" ] || fixed+=("$id")
  else
    note="끝까지 돌지 못했다(종료 코드 $code). 고치다 만 코드는 버렸다."
    git read-tree "$before"
    git checkout-index -af
    git clean -fdq -- app tests
    echo "::warning::workflow $id: $note"
  fi

  body=""
  [ -f "$dir/result-$id.md" ] && body=$(cat "$dir/result-$id.md")
  [ "${#body}" -le "$max_chars" ] || body="${body:0:$max_chars}… (뒤는 result-$id.md)"
  printf '## %s (workflow %s)\n%s\n%s\n\n' "$name" "$id" "$note" "$body" >> "$result"
done

if [ "${#fixed[@]}" -gt 0 ]; then
  printf '%s\n' "${fixed[@]}" | jq -s . > "$dir/fixed.json"
else
  echo '[]' > "$dir/fixed.json"
fi
echo "${sites}곳 중 ${finished}곳을 끝까지 봤다"
[ "$finished" -gt 0 ]
