# 水位计零点接续 API

同一断面换装水位计后，各台仪器零点不同，留下几份零点不同的观测档。本服务提供两类能力：

1. **逐时接续**（`POST /api/v1/join`）：把多台仪器（至多 **6** 台）在连续 UTC 整点
   （至多 **48** 个）上的读数（整数毫米）接成一条逐时水位序列，统一到**基准表**的零点。
2. **日均联编**（`/api/v1/daily/...`）：资料员按**档号**提交同一断面**相邻两日**的接续
   请求（每日 UTC 零点起 **25** 个整点，含次日零点），两日共用交界水位，分别接续后算出
   每小时水位与**日均水位**；支持按（整点, 表号）补正读数与版本查询，数据落盘、重启可查。

## 接续规则（两类接口共用）

- **基准表**：请求指定的 `reference_gauge`，全序列统一到它的零点。
- **换表**：旧表最后一个整点 `t` 与新表第一个整点 `t+1`，两台仪器都必须报数，且两次读数差
  相同：`old[t]-new[t] == old[t+1]-new[t+1]`。该共同差值 `d` 累加进零点修正
  `c_new = c_old + d`，新表读数加 `c_new` 即统一零点后的水位。
- **约束**：每段累计修正量绝对值不得超过 `limit_mm`（0~1000 mm）。
- **目标**：覆盖尽量多的整点；同等覆盖下换表次数最少。接不满时只报到最晚能接到的整点。

## 日均联编的约定

- **一份整档 = 一个 UTC 自然日**：读数自 `00:00:00Z` 至次日 `00:00:00Z`，共 **25** 个整点。
- **日均要用到次日零点**：一天最后一小时是 `23:00→24:00`，需次日零点水位才能取两端平均；
  这个 24:00 水位就是后一日的 00:00 水位，**相邻两日共用**（交界水位）。
- 两份**共用同一组表号与同一基准表**；交界处各表**原始读数必须一致**
  （前一日第 24 点 == 后一日第 0 点）。
- 沿用接续规则**分别接续**两日，接好后每小时取该小时**两端水位的平均数**（整点 `i` 与
  `i+1`），得到 **24** 个小时均值，再对 24 个小时均值求平均作为该日**日均**水位。
- 日均以 **0.1 mm** 为单位给出整数（`*_tenth_mm`，权威值）与浮点毫米值（`*_mm`）；小时均值
  恰好是 0.5 mm 的整数倍，故两端平均无舍入误差，仅日均对 24 项求平均时 Half-Up 舍入。
- **原子生效**：两日都接满**且**交界接续水位相同，读数与两日日均才一起入档；否则整份退回，不入档。
- **接不满**：退回 `409 daily_not_full`，给出 `date` 与 `first_unjoinable_utc`（首个接不到的整点）。
- **交界水位有出入**：退回 `409 crossing_level_mismatch`，`crossing_levels` 列出两侧水位与来源表。

### 补正

- 按（UTC 整点 `time_utc`, 表号 `gauge`）补正原始读数，成功后以新版本整体重算。
- **交界处的一笔补正两日共用**：写前一日第 24 点与后一日第 0 点（`patch.applied_to` 可见）。
- **补正失败沿用原档**：补正导致接不满或交界水位不一致时退回 `409 correction_failed`
  （`applied=false`、`previous_version`、`date`、`first_unjoinable_utc` 或两侧水位），
  **不新增版本**，上次生效的整档不受影响。
- **并发**：补正与生效在进程内串行，每次以上一次生效版本为基础，因此并发补正不同读数时，
  后生效的一笔**包含**先前已生效的补正。可用 `expected_version` 做乐观并发控制
  （不匹配返回 `409 version_conflict`）。
- **重算**：可查上次生效的整档（指定 `?version=N`）；其他档的补正照常生效。
- **持久化**：每个生效版本整体写入 `DAILY_STORE_PATH`（默认 `/srv/data/daily_archives.json`），
  Docker Compose 以命名卷挂载，重启/重建容器后仍可按档号查询。

## 快速开始（Docker Compose）

```bash
docker compose up --build -d
curl -s http://localhost:8000/health        # {"status":"ok"}
```

交互式文档：<http://localhost:8000/docs>

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/v1/join` | 逐时接续（无状态） |
| POST | `/api/v1/daily/archives` | 按档号提交相邻两日，接续 + 日均，一起生效（201） |
| POST | `/api/v1/daily/archives/{id}/corrections` | 按（整点, 表号）补正并重算 |
| GET | `/api/v1/daily/archives/{id}?version=N` | 查同版两日日均、交界水位与逐时明细（默认最新） |
| GET | `/api/v1/daily/archives/{id}/versions` | 列出该档号所有已生效版本 |
| GET | `/health`、`/` | 健康检查与服务信息 |

### `POST /api/v1/daily/archives`

请求体：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `archive_id` | string | 档号，非空，作为版本归档键 |
| `section` | string | 断面名（记录用） |
| `date` | string | 前一日（UTC 日期 `YYYY-MM-DD`），后一日自动为其次日 |
| `previous_day` / `current_day` | object | 每日窗口，格式同 `/join`；`hours` 必须为 **25**，`start_utc` 必须是该日的 `T00:00:00Z` |
| `limit_mm` / `reference_gauge` | — | 可提到顶层作为两日默认值 |

每日窗口为 `start_utc`、`hours=25`、`limit_mm`、`reference_gauge`、`gauges`（表号 ->
25 个整数/null）。两日 `gauges` 键集合与 `reference_gauge` 必须相同；交界处各表原始读数
必须一致，否则返回 `422 boundary_readings_mismatch`，`boundary_mismatches[]` 逐表列出两侧
读数与交界整点（同表 `null`/缺测不视为不一致）。

响应（201）：

| 字段 | 说明 |
| --- | --- |
| `status` / `version` / `kind` | `applied`、生效版本号、`submit`/`correction` |
| `crossing_time_utc` / `crossing_level_mm` | 交界整点（次日 00:00Z）与两日共用的交界水位 |
| `crossing_levels[]` | 两侧口径的交界水位明细（日期、来源表、原始读数、修正、水位） |
| `daily[]` | 两日各一条：`date`、窗口起止、`daily_mean_level_tenth_mm`/`_mm`、`hourly_mean_level_tenth_mm[]`、`hourly[]`（24 个小时：起止整点与两端平均水位） |
| `series[]` | 两日各一条逐整点明细 `points[]`：`time_utc`、`gauge`、`reading_mm`、`correction_mm`、`level_mm`，每日 25 点（00:00~次日 00:00） |

### `POST /api/v1/daily/archives/{id}/corrections`

请求体：`time_utc`（整点）、`gauge`（表号）、`reading_mm`（整数或 `null` 置缺测）、
可选 `expected_version`。成功返回同上的最新版本（含 `patch.applied_to`）。

### 错误码

| HTTP | `error` | 场景 |
| --- | --- | --- |
| 422 | `validation_error` | 字段缺失/类型错、窗口不足 25 点、表号或基准表不一致、起始非零点等 |
| 422 | `boundary_readings_mismatch` | 交界处某表两日原始读数不一致（附 `boundary_mismatches`） |
| 404 | `archive_not_found` | 档号或版本不存在 |
| 409 | `daily_not_full` | 某日接不满 25 点（附 `date`、`first_unjoinable_utc`、`covered_hours`） |
| 409 | `crossing_level_mismatch` | 两日接续口径算出的交界水位不同（附 `crossing_levels` 两侧水位） |
| 409 | `correction_failed` | 补正未生效（沿用原档），`reason` 指明是接不满还是交界不一致 |
| 409 | `version_conflict` | `expected_version` 与当前生效版本不符 |

## 可试跑的请求

```bash
# 1) 提交同一断面相邻两日（G1/G2 换表），两日一起生效
curl -s -X POST http://localhost:8000/api/v1/daily/archives \
  -H 'Content-Type: application/json' --data @examples/daily_submit.json

# 2) 交界处补正一笔（两日共用），版本 +1
curl -s -X POST http://localhost:8000/api/v1/daily/archives/B-001/corrections \
  -H 'Content-Type: application/json' --data @examples/daily_correction.json

# 3) 查最新 / 查上次生效的整档 / 列版本
curl -s http://localhost:8000/api/v1/daily/archives/B-001
curl -s 'http://localhost:8000/api/v1/daily/archives/B-001?version=1'
curl -s http://localhost:8000/api/v1/daily/archives/B-001/versions

# 4) 接不满：退回并指出日期与首个接不到的整点（409 daily_not_full）
curl -s -X POST http://localhost:8000/api/v1/daily/archives \
  -H 'Content-Type: application/json' --data @examples/daily_not_full.json

# 5) 原逐时接续接口
curl -s -X POST http://localhost:8000/api/v1/join \
  -H 'Content-Type: application/json' --data @examples/full.json
```

示例 1 的响应（节选，`previous_day` 为 2026-03-01）：

```json
{
  "status": "applied",
  "archive_id": "A-001",
  "version": 1,
  "crossing_time_utc": "2026-03-02T00:00:00Z",
  "crossing_level_mm": 1024,
  "daily": [
    {"date": "2026-03-01", "window_start_utc": "2026-03-01T00:00:00Z",
     "window_end_utc": "2026-03-02T00:00:00Z",
     "daily_mean_level_tenth_mm": 10120, "daily_mean_level_mm": 1012.0,
     "hourly": [{"start_utc": "2026-03-01T00:00:00Z",
                 "end_utc": "2026-03-01T01:00:00Z",
                 "mean_level_tenth_mm": 10005}, "... 共 24 条 ..."]},
    {"date": "2026-03-02", "daily_mean_level_tenth_mm": 10360, "daily_mean_level_mm": 1036.0}
  ]
}
```

## 本地运行与测试（不用 Docker）

```bash
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000

# 全部单测（核心逻辑纯标准库；API 测试需 fastapi/httpx）
python3 -m unittest tests.test_solver tests.test_daily tests.test_api -v
```

## 设计说明

- `app/solver.py`：原逐时接续校验与动态规划。状态 `(当前仪器, 累计修正量)`，值最少换表次数；
  修正量为整数且 `|c| ≤ 1000`，每整点状态数 ≤ 6×2001，48 整点内计算量可忽略。抽出
  `validate_common_fields` / `parse_start_utc` 供日均模块复用。
- `app/daily.py`：日均联编核心（纯标准库）。校验相邻两日窗口（25 点、同表号同基准表、
  交界原始读数一致），复用 `join_series` 分别接续，校验两日交界水位一致后计算小时均值与
  日均；`DailyJoinStore` 以档号保存版本，加锁串行补正/生效，原子写 JSON（临时文件 + fsync
  + rename），写失败回滚内存。
- `app/main.py`：FastAPI 薄层，`create_app(store)` 便于测试注入临时存储；业务错误映射为
  带 `error` 码的 JSON（422 校验、404 未找到、409 接不满/交界不一致/补正失败/版本冲突）。
- `tests/`：`test_solver.py`（原 18 例，含随机穷举交叉验证）、`test_daily.py`（两日接续、
  日均算式、补正、并发、持久化）、`test_api.py`（HTTP 往返与错误码）。

## 目录结构

```
app/main.py        FastAPI 入口与路由
app/solver.py      逐时接续校验 + 动态规划（纯标准库）
app/daily.py       日均联编、补正、版本持久化（纯标准库）
tests/             单元测试（标准库 unittest）
examples/          可直接 --data 提交的示例请求（逐时 + 日均）
Dockerfile         python:3.11-slim 镜像（数据目录 /srv/data）
docker-compose.yml 单服务编排（命名卷 daily-data 持久化 + 健康检查）
```
