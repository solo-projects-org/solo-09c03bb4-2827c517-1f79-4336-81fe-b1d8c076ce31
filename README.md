# 两册空置住房估计 API

供水、物业两册各自独立、等概率、册内不放回地抽取了一批住房。本服务用
**Horvitz–Thompson 估计**（入样概率倒数加总）估计两册覆盖的**空置住房总数**，
支持调查员录入/更正空置结论、补登/撤销一对一同址对应，并在数据不完整或
矛盾时暂停出数并列出涉及的抽中编号。

## 估计方法

- 名册 `r` 的全量住房数 `N_r`、抽中数 `n_r` 固定，单套入样概率 `p_r = n_r / N_r`。
- 按**一对一同址对应**把两册的住房归户，每户只计一次。户的入样概率
  `π = 1 − ∏(1 − p_r)`（`r` 取该户出现的所有名册）：
  - 只在一册出现的户：`π = p_r`；
  - 同址对应表明户在两册（哪怕只在一册抽中）：`π = 1 − (1−p_供水)(1−p_物业)`。
- 估计值 = 所有**已核实为空置的入样户**的 `1/π` 之和；未入样的户不参与。
- **暂停出数**（HTTP 409）：任一入样住房缺结论，或同址各册结论相反；
  响应中列出涉及的抽中编号（`missing_conclusions` / `conflicts`）。
- 估计只查询入样明细（`samples`/`conclusions`）与涉及入样住房的同址记录。

## 并发与一致性

- SQLite **WAL** 模式：读不阻塞写、写不阻塞读，查询与更正可并行。
- 每次查询包在一个显式**读事务**里：一次查询看到同一**已提交状态**（快照）。
- 更正用 `BEGIN IMMEDIATE` 写事务，提交即生效。
- 每请求一条连接；SQLite 单写者，多写串行（见"限制"）。

## 数据模型（SQLite）

| 表 | 内容 |
|---|---|
| `rosters` | 两份名册（`water` 供水 / `property` 物业） |
| `roster_units` | 两册**固定**的全量住房编号 |
| `samples` | 两册**固定**的抽中名单（建库时以固定种子等概率不放回抽取） |
| `conclusions` | 调查员录入/更正的空置结论（仅限抽中名单内住房） |
| `links` | 一对一同址对应（两侧各自唯一，跨名册） |

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 健康检查 |
| GET | `/rosters` | 名册规模、抽中数、入样概率 |
| GET | `/samples/{roster}` | 抽中名单及各自结论 |
| PUT | `/conclusions/{roster}/{unit_id}` | 录入/更正结论 `{"is_vacant": bool, "investigator": str?}` |
| DELETE | `/conclusions/{roster}/{unit_id}` | 清除一条结论 |
| GET | `/links` | 同址对应列表 |
| POST | `/links` | 补登同址对应 `{"roster1","unit1","roster2","unit2"}`；重复挂接 409、同册 400、编号不存在 404 |
| DELETE | `/links/{roster}/{unit_id}` | 撤销涉及该住房的同址对应 |
| GET | `/estimate` | 出数：200 返回估计与分户明细；409 返回缺结论/冲突的抽中编号 |

交互式文档：服务启动后访问 `/docs`。

## 运行

### Docker Compose（推荐）

```bash
docker compose up -d --build
curl http://127.0.0.1:8000/rosters
```

数据持久化在命名卷 `vacancy-data`；环境变量 `SEED`、`WATER_SIZE`、
`WATER_SAMPLE`、`PROPERTY_SIZE`、`PROPERTY_SAMPLE` 可覆盖种子与名册规模
（仅首次建库生效）。删除卷即重置：`docker compose down -v`。

### 本地

```bash
pip install -r requirements.txt
uvicorn app.asgi:app --host 0.0.0.0 --port 8000   # 默认库文件 ./data/vacancy.db
```

### API 演示

服务启动后（全新数据库）执行：

```bash
./demo.sh            # 或 BASE=http://host:8000 ./demo.sh
```

演示流程：批量录入结论 → 更正为空置 → 补登同址对应 → 一对一约束被拒(409) →
缺结论暂停出数(409) → 结论相反仍暂停(409) → 更正后正常出数 →
撤销对应后估计变化 → 清除结论再次暂停(409)。

### 自测

```bash
pip install -r requirements-dev.txt
pytest tests/ -q
```

12 个用例：估计值手算核对（含同址未抽中影响 π）、缺结论/冲突暂停、
结论录入/更正/清除、同址对应一对一约束与校验、固定名册种子、
WAL 下读事务快照与并发写隔离。

## 限制与未完成项

- SQLite 单写者：并发写串行提交，适合调查队内并发量；更大规模需换
  客户端-服务器型数据库（接口层无需改动）。
- 估计为点估计，未输出方差/置信区间。
- 未实现鉴权与操作审计（`investigator` 仅为自报字段）。
- 名册与抽中名单在首次建库时以固定种子生成，之后视为固定；不提供
  修改名册/名单的 API（按需求设计）。
