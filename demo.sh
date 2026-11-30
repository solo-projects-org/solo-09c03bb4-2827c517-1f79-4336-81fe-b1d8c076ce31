#!/usr/bin/env bash
# API 演示：录入/更正结论、补登/撤销同址对应、缺结论与结论冲突时暂停出数、正常出数；
# 督查核查：提交同址清单与阈值、重合度过高停发出数、凭核查号查询、通过核查、版本链退回。
# 用法：先启动服务（docker compose up -d 或 uvicorn app.asgi:app），再执行 ./demo.sh
# 注意：请在全新数据库上运行（链接不可重复登记、核查号从 1 开始）；重复运行前删除数据卷/数据库文件。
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
echo "== 10. 督查核查：提交抽签前核定的同址清单 + 告警阈值（首次提交，核查号留空） =="
# 构造 8 对清单：2 对两册均抽中、2 对仅供水册抽中、2 对仅物业册抽中、2 对均未抽中
# -> n=8, a=4, b=4, k=2，P(共同抽中>=2) = 53/70 ≈ 0.757 < 0.9 -> 触发告警
BODY="$(python3 - "$BASE" <<'PY'
import json, sys, urllib.request
base = sys.argv[1]
get = lambda p: json.load(urllib.request.urlopen(base + p))
sizes = {r["code"]: r["size"] for r in get("/rosters")["rosters"]}
ws = [u["unit_id"] for u in get("/samples/water")["units"]]
ps = [u["unit_id"] for u in get("/samples/property")["units"]]
wu = [u for u in (f"W{i:04d}" for i in range(1, sizes["water"] + 1)) if u not in set(ws)]
pu = [u for u in (f"P{i:04d}" for i in range(1, sizes["property"] + 1)) if u not in set(ps)]
pairs = ([(ws[0], ps[0]), (ws[1], ps[1])]            # 两册均抽中
         + [(ws[2], pu[0]), (ws[3], pu[1])]          # 仅供水册抽中
         + [(wu[0], ps[2]), (wu[1], ps[3])]          # 仅物业册抽中
         + [(wu[2], pu[2]), (wu[3], pu[3])])         # 均未抽中
print(json.dumps({"base_audit_id": None, "threshold": 0.9,
                  "pairs": [{"water_unit": w, "property_unit": p} for w, p in pairs]},
                 ensure_ascii=False))
PY
)"
req POST /audits "$BODY"
AUDIT_ID="$(curl -sS "$BASE/audits/current" | python3 -c 'import sys,json;print(json.load(sys.stdin)["audit_id"])')"

echo
echo "== 11. 概率低于阈值 -> /estimate 暂停出数并报核查号（HTTP 409） =="
req GET /estimate

echo
echo "== 12. 凭核查号查询计数、概率（分数）和阈值 =="
req GET "/audits/$AUDIT_ID"
req GET /audits/current

echo
echo "== 13. 通过核查 -> 回到原估算规则（property:${P[1]} 仍缺结论，继续暂停） =="
req POST "/audits/$AUDIT_ID/pass"
req GET /estimate

echo
echo "== 14. 提交新核查（带当前核查号，阈值放宽到 0.5）-> 估算沿用上次入库的核查，不再因重合停发 =="
BODY2="$(python3 -c "import json,sys; d=json.loads(sys.argv[1]); d['base_audit_id']=$AUDIT_ID; d['threshold']=0.5; print(json.dumps(d))" "$BODY")"
req POST /audits "$BODY2"
req GET /estimate

echo
echo "== 15. 同一版重复提交（核查号已过期）-> 退回（HTTP 409），沿用已生效的决定 =="
req POST /audits "$BODY2"
req GET /audits/current

echo
echo "== 16. 补回结论 -> 正常出数 =="
req PUT "/conclusions/property/${P[1]}" '{"is_vacant": false, "investigator": "demo"}'
req GET /estimate

echo
echo "演示结束。"
