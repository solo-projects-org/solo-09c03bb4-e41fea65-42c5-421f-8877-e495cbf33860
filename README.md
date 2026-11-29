# 水位计零点接续 API

同一断面换装水位计后，各台仪器零点不同，留下几份零点不同的观测档。本服务把
多台仪器（至多 **6** 台）在连续 UTC 整点（至多 **48** 个）上的读数（整数毫米）
接成一条逐时水位序列，统一到**基准表**（首台仪器）的零点。

## 接续规则

- **基准表**：请求指定的 `reference_gauge`，它在首个整点必须有读数，全序列统一到它的零点。
- **换表**：旧表最后一个整点 `t` 与新表第一个整点 `t+1`，两台仪器都必须报数，
  且两次读数差相同：`old[t]-new[t] == old[t+1]-new[t+1]`。该共同差值 `d`
  累加进零点修正：`c_new = c_old + d`，新表读数加 `c_new` 即为统一零点后的水位
  （边界处水位自然衔接）。
- **约束**：每一段（每次换表后）的累计修正量绝对值不得超过 `limit_mm`（0~1000 mm）。
- **目标**：在约束内给出**换表次数最少**的全时段水位；接不满时只报到**最晚能接到的整点**
  （`status=partial`），并在同等覆盖下仍取换表次数最少者。

## 快速开始（Docker Compose）

```bash
docker compose up --build -d
curl -s http://localhost:8000/health        # {"status":"ok"}
```

交互式文档：<http://localhost:8000/docs>

## API

### `POST /api/v1/join`

请求体（JSON）：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `start_utc` | string | 首个整点的 ISO8601 时间（须带时区、分秒为 0），如 `2026-03-01T00:00:00Z` |
| `hours` | int | 连续整点个数，1~48 |
| `limit_mm` | int | 累计修正量上限，0~1000（毫米） |
| `reference_gauge` | string | 基准表名，须为 `gauges` 的键且首个整点有读数 |
| `gauges` | object | 1~6 台仪器：`{表名: [读数...]}`，数组长度 = `hours`，整数毫米，缺测用 `null` |

响应（JSON）：

| 字段 | 说明 |
| --- | --- |
| `status` | `full` 接满全时段；`partial` 只接到最晚可达整点 |
| `requested_hours` / `covered_hours` / `covered_until_utc` | 请求/已接续整点数与接续到的整点 |
| `switch_count` | 换表次数（同等覆盖下最少） |
| `series[]` | 逐时记录：`time_utc`、`gauge`（来源仪器）、`reading_mm`（原始读数）、`correction_mm`（累计修正）、`level_mm`（统一零点后水位 = 读数 + 修正） |
| `message` | 仅 `partial` 时出现，说明接续到的整点 |

校验失败返回 **422**，`detail` 为中文错误原因（小时数超限、表数超限、上限越界、
读数非整数、基准表首点缺测、起始时间非整点等）。

### `GET /health`、`GET /`

健康检查与服务信息（含约束常量）。

## 可试跑的请求

```bash
# 1) 全时段接通，1 次换表（G1 -> G2，修正 +500）
curl -s -X POST http://localhost:8000/api/v1/join \
  -H 'Content-Type: application/json' \
  --data @examples/full.json

# 2) 上限 400 < 读数差 500，换不了表：partial，只接到 03:00
curl -s -X POST http://localhost:8000/api/v1/join \
  -H 'Content-Type: application/json' \
  --data @examples/partial.json

# 3) 基准表中间缺测一小时：G1 -> G2 -> G1 两次换表，修正 -400 后回到 0
curl -s -X POST http://localhost:8000/api/v1/join \
  -H 'Content-Type: application/json' \
  --data @examples/two_switches.json

# 4) 校验失败示例（hours=49 > 48），返回 422
curl -s -X POST http://localhost:8000/api/v1/join \
  -H 'Content-Type: application/json' \
  -d '{"start_utc":"2026-03-01T00:00:00Z","hours":49,"limit_mm":500,
       "reference_gauge":"G1","gauges":{"G1":[1]}}'
```

示例 1 的响应（节选）：

```json
{
  "status": "full",
  "covered_hours": 6,
  "switch_count": 1,
  "series": [
    {"time_utc": "2026-03-01T02:00:00Z", "gauge": "G1", "reading_mm": 1002, "correction_mm": 0,   "level_mm": 1002},
    {"time_utc": "2026-03-01T03:00:00Z", "gauge": "G2", "reading_mm": 503,  "correction_mm": 500, "level_mm": 1003}
  ]
}
```

## 本地运行与测试（不用 Docker）

```bash
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000

# 核心算法单测（纯标准库，无需安装依赖）
python3 -m unittest tests.test_solver -v
```

## 设计说明

- `app/solver.py`：全部校验与接续逻辑，纯标准库。接续用按整点推进的动态规划，
  状态为 `(当前仪器, 累计修正量)`，值为最少换表次数；修正量为整数且 `|c| ≤ 1000`，
  每整点状态数 ≤ 6×2001，48 个整点内计算量可忽略。目标先取最晚可达整点，
  再取换表次数最少；平局按字典序取先到达者，结果确定。
- `app/main.py`：FastAPI 薄层，`POST /api/v1/join` 调 `solver.handle()`，
  `ValidationError` 映射为 422。
- `tests/test_solver.py`：18 个用例，含 300 组随机小案例与独立穷举搜索的交叉验证。

## 目录结构

```
app/main.py        FastAPI 入口与路由
app/solver.py      校验 + 接续动态规划（纯标准库）
tests/             单元测试（标准库 unittest）
examples/          可直接 --data 提交的示例请求
Dockerfile         python:3.11-slim 镜像
docker-compose.yml 单服务编排（含健康检查）
```
