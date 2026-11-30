#!/usr/bin/env bash
# API 演示：录入/更正结论、补登/撤销同址对应、缺结论与结论冲突时暂停出数、正常出数。
# 用法：先启动服务（docker compose up -d 或 uvicorn app.asgi:app），再执行 ./demo.sh
# 注意：请在全新数据库上运行（链接不可重复登记）；重复运行前删除数据卷/数据库文件。
set -euo pipefail
BASE="${BASE:-http://127.0.0.1:8000}"
RESP="$(mktemp)"
trap 'rm -f "$RESP"' EXIT

req() { # req METHOD PATH [JSON] —— 打印一次 API 请求与响应
  local method="$1" path="$2" body="${3:-}"
  local args=(-sS -X "$method" "$BASE$path" -o "$RESP" -w '%{http_code}')
  if [ -n "$body" ]; then
    args+=(-H 'Content-Type: application/json' -d "$body")
  fi
  local code
  code="$(curl "${args[@]}")"
  echo
  echo ">>> $method $path ${body:+  body=$body}"
  python3 -m json.tool --no-ensure-ascii < "$RESP" 2>/dev/null || cat "$RESP"
  echo "    [HTTP $code]"
}

put_conclusion() { # 静默录入一条结论
  curl -sS -X PUT "$BASE/conclusions/$1/$2" -H 'Content-Type: application/json' \
       -d "{\"is_vacant\": $3, \"investigator\": \"bulk\"}" -o /dev/null
}

echo "== 0. 名册与抽样概况（固定数据） =="
req GET /rosters

# 每册前 4 个抽中编号用于演示
mapfile -t W < <(curl -sS "$BASE/samples/water"    | python3 -c "import sys,json;[print(u['unit_id']) for u in json.load(sys.stdin)['units'][:4]]")
mapfile -t P < <(curl -sS "$BASE/samples/property" | python3 -c "import sys,json;[print(u['unit_id']) for u in json.load(sys.stdin)['units'][:4]]")
echo
echo "演示用抽中编号: water=${W[*]} property=${P[*]}"

echo
echo "== 1. 批量录入结论：两册全部入样住房先按非空置录入（property 的 ${P[3]} 故意留空） =="
n=0
while read -r uid; do put_conclusion water "$uid" false; n=$((n+1)); done \
  < <(curl -sS "$BASE/samples/water" | python3 -c "import sys,json;[print(u['unit_id']) for u in json.load(sys.stdin)['units']]")
echo "    water 已录入 $n 条"
n=0
while read -r uid; do
  [ "$uid" = "${P[3]}" ] && continue
  put_conclusion property "$uid" false; n=$((n+1))
done < <(curl -sS "$BASE/samples/property" | python3 -c "import sys,json;[print(u['unit_id']) for u in json.load(sys.stdin)['units']]")
echo "    property 已录入 $n 条（${P[3]} 留空）"

echo
echo "== 2. 把第一对同址住房更正为空置（两册结论一致） =="
req PUT "/conclusions/water/${W[0]}"    '{"is_vacant": true, "investigator": "demo"}'
req PUT "/conclusions/property/${P[0]}" '{"is_vacant": true, "investigator": "demo"}'

echo
echo "== 3. 补登一对一同址对应（前 3 对） =="
req POST /links "{\"roster1\": \"water\", \"unit1\": \"${W[0]}\", \"roster2\": \"property\", \"unit2\": \"${P[0]}\"}"
req POST /links "{\"roster1\": \"water\", \"unit1\": \"${W[1]}\", \"roster2\": \"property\", \"unit2\": \"${P[1]}\"}"
req POST /links "{\"roster1\": \"water\", \"unit1\": \"${W[2]}\", \"roster2\": \"property\", \"unit2\": \"${P[2]}\"}"

echo
echo "== 4. 一对一约束：重复挂接被拒（HTTP 409） =="
req POST /links "{\"roster1\": \"water\", \"unit1\": \"${W[0]}\", \"roster2\": \"property\", \"unit2\": \"${P[3]}\"}"

echo
echo "== 5. property:${P[3]} 缺结论 -> 暂停出数（HTTP 409，列出抽中编号） =="
req GET /estimate

echo
echo "== 6. 补上结论并挂接，但与供水册结论相反 -> 仍暂停出数 =="
req PUT "/conclusions/property/${P[3]}" '{"is_vacant": true, "investigator": "demo"}'
req POST /links "{\"roster1\": \"water\", \"unit1\": \"${W[3]}\", \"roster2\": \"property\", \"unit2\": \"${P[3]}\"}"
req GET /estimate

echo
echo "== 7. 更正结论（改为一致） -> 正常出数 =="
req PUT "/conclusions/property/${P[3]}" '{"is_vacant": false, "investigator": "demo"}'
req GET /estimate

echo
echo "== 8. 撤销一对同址对应 -> 归户与入样概率变化，估计随之变化 =="
req DELETE "/links/water/${W[0]}"
req GET /estimate

echo
echo "== 9. 清除一条结论 -> 再次缺结论，暂停出数 =="
req DELETE "/conclusions/property/${P[1]}"
req GET /estimate

echo
echo "演示结束。"
