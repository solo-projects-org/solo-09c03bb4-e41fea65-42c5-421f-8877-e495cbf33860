"""水位计零点接续核心逻辑（纯标准库实现，便于单元测试）。

业务背景
--------
同一断面换装水位计后，各台仪器零点不同，留下若干份零点不同的观测档。
本模块把多台仪器（至多 6 台）在连续 UTC 整点（至多 48 个）上的读数
（整数毫米）接成一条逐时水位序列：

* 基准表：提交方指定的、首个整点有读数的仪器，全序列统一到它的零点；
* 换表：边界两个整点（旧表最后一个整点 t、新表第一个整点 t+1）两台仪器
  都必须报数，且两次读数差相同，即 old[t]-new[t] == old[t+1]-new[t+1]；
  该共同差值 d 作为新一段的零点修正增量，累计修正 c_new = c_old + d，
  新表读数加 c_new 即统一到基准表零点（边界处水位自然衔接）；
* 约束：每一段（每次换表后）的累计修正量绝对值不得超过上限 limit_mm；
* 目标：覆盖尽量多的整点（最优为全时段）；同等覆盖下换表次数最少。
  接不满时只输出到最晚能接到的整点。

算法
----
按整点推进的动态规划：状态 = (当前仪器, 累计修正量)，值 = 最少换表次数。
读数与修正都是整数毫米，且 |c| <= limit_mm <= 1000，故每个整点的状态数
不超过 6 * 2001，最多 48 个整点，计算量可忽略。某时刻之后的可行转移只
取决于 (仪器, 累计修正量)，与到达路径无关，因此按状态合并并保留最小换
表次数是正确的。平局时按（仪器名, 修正量）字典序取先到达者，结果确定。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

MAX_HOURS = 48
MAX_GAUGES = 6
MIN_LIMIT_MM = 0
MAX_LIMIT_MM = 1000

__all__ = [
    "MAX_HOURS",
    "MAX_GAUGES",
    "MIN_LIMIT_MM",
    "MAX_LIMIT_MM",
    "ValidationError",
    "validate_payload",
    "join_series",
    "build_response",
    "handle",
    "validate_window",
    "validate_common_fields",
    "parse_start_utc",
    "format_utc_day",
    "is_int",
]


class ValidationError(ValueError):
    """请求数据不合法（API 层转为 HTTP 422）。"""


def is_int(value) -> bool:
    """严格整数（JSON 的 true/false 不算）。"""
    return isinstance(value, int) and not isinstance(value, bool)


def _parse_start_utc(text: str) -> datetime:
    raw = text.strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValidationError(f"start_utc 不是合法的 ISO8601 时间: {text!r}") from exc
    if dt.tzinfo is None:
        raise ValidationError("start_utc 必须携带时区，例如 2026-01-01T00:00:00Z")
    dt = dt.astimezone(timezone.utc)
    if dt.minute or dt.second or dt.microsecond:
        raise ValidationError("start_utc 必须是整点（分、秒为 0）")
    return dt


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_start_utc(text) -> datetime:
    """公开的整点 UTC 时间解析（供日均联编等模块复用）。"""
    if not isinstance(text, str):
        raise ValidationError("时间必须是 ISO8601 字符串，例如 2026-01-01T00:00:00Z")
    return _parse_start_utc(text)


def format_utc_day(dt: datetime) -> str:
    """格式化为 UTC 日期 YYYY-MM-DD。"""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d")


def _validate_gauge_matrix(gauges, hours: int) -> dict:
    """校验 gauges（表名 -> 长度等于 hours 的整数/null 数组），返回规范化读数。"""
    readings = {}
    for name, arr in gauges.items():
        if not isinstance(name, str) or not name.strip():
            raise ValidationError("仪器名必须是非空字符串")
        if not isinstance(arr, list) or len(arr) != hours:
            raise ValidationError(
                f"仪器 {name!r} 的读数数组长度必须等于 hours={hours}，缺测用 null"
            )
        vals = []
        for idx, v in enumerate(arr):
            if v is None:
                vals.append(None)
            elif is_int(v):
                vals.append(v)
            else:
                raise ValidationError(
                    f"仪器 {name!r} 第 {idx} 个整点的读数必须是整数毫米或 null"
                )
        readings[name] = vals
    return readings


def validate_common_fields(payload: dict) -> tuple[datetime, int, int, dict]:
    """校验 start_utc / hours / limit_mm / gauges 四个公共字段。"""
    start_raw = payload.get("start_utc")
    if not isinstance(start_raw, str):
        raise ValidationError("start_utc 必须是 ISO8601 字符串，例如 2026-01-01T00:00:00Z")
    start_dt = _parse_start_utc(start_raw)

    hours = payload.get("hours")
    if not is_int(hours) or not 1 <= hours <= MAX_HOURS:
        raise ValidationError(
            f"hours 必须是 1~{MAX_HOURS} 的整数（最多 {MAX_HOURS} 个连续 UTC 整点）"
        )

    limit_mm = payload.get("limit_mm")
    if not is_int(limit_mm) or not MIN_LIMIT_MM <= limit_mm <= MAX_LIMIT_MM:
        raise ValidationError(
            f"limit_mm 必须是 {MIN_LIMIT_MM}~{MAX_LIMIT_MM} 的整数（修正上限，毫米）"
        )

    gauges = payload.get("gauges")
    if not isinstance(gauges, dict) or not 1 <= len(gauges) <= MAX_GAUGES:
        raise ValidationError(f"gauges 必须包含 1~{MAX_GAUGES} 台仪器的读数数组")

    return start_dt, hours, limit_mm, _validate_gauge_matrix(gauges, hours)


def validate_window(payload) -> dict:
    """校验一个单日/单窗口（与 /join 同格式），供日均联编逐份复用。

    返回 {"start_dt", "hours", "limit_mm", "reference", "readings"}。
    """
    if not isinstance(payload, dict):
        raise ValidationError("请求体必须是 JSON 对象")
    start_dt, hours, limit_mm, readings = validate_common_fields(payload)
    reference = payload.get("reference_gauge")
    if not isinstance(reference, str) or reference not in readings:
        raise ValidationError("reference_gauge 必须是 gauges 中的一台仪器（基准表）")
    if readings[reference][0] is None:
        raise ValidationError(f"基准表 {reference!r} 在首个整点必须有读数")
    return {
        "start_dt": start_dt,
        "hours": hours,
        "limit_mm": limit_mm,
        "reference": reference,
        "readings": readings,
    }


def validate_payload(payload) -> dict:
    """校验 /join 请求体，返回规范化后的配置字典。不合法时抛 ValidationError。"""
    if not isinstance(payload, dict):
        raise ValidationError("请求体必须是 JSON 对象")
    return validate_window(payload)


def join_series(readings: dict, reference: str, hours: int, limit_mm: int) -> dict:
    """动态规划接续。

    返回 {"path": [(gauge, corr), ...] 逐整点的来源仪器与累计修正,
          "switches": 换表次数}。path 长度 = 能接到的整点数（>=1）。
    """
    names = sorted(readings)
    # dist: (gauge, corr) -> 到达该状态的最少换表次数（当前整点 t 上的前沿）
    dist = {(reference, 0): 0}
    parents = []  # parents[t]: 第 t+1 整点的状态 -> 第 t 整点的前驱状态
    last_hour = 0

    for t in range(hours - 1):
        nxt = {}
        parent = {}
        for (gauge, corr), cost in sorted(dist.items()):
            r_here = readings[gauge]
            r0, r1 = r_here[t], r_here[t + 1]
            # 1) 不换表：同一仪器下一整点仍有读数
            if r1 is not None:
                key = (gauge, corr)
                if key not in nxt or cost < nxt[key]:
                    nxt[key] = cost
                    parent[key] = (gauge, corr)
            # 2) 换表：边界两个整点两台仪器都报数，且两次读数差相同
            if r0 is None or r1 is None:
                continue
            for other in names:
                if other == gauge:
                    continue
                q = readings[other]
                q0, q1 = q[t], q[t + 1]
                if q0 is None or q1 is None:
                    continue
                if r0 - q0 != r1 - q1:
                    continue
                corr2 = corr + (r0 - q0)
                if abs(corr2) > limit_mm:
                    continue
                key = (other, corr2)
                new_cost = cost + 1
                if key not in nxt or new_cost < nxt[key]:
                    nxt[key] = new_cost
                    parent[key] = (gauge, corr)
        if not nxt:
            break
        parents.append(parent)
        dist = nxt
        last_hour = t + 1

    # 终点状态：换表最少；平局按（仪器名, 修正量）取字典序，保证确定性
    (gauge, corr), switches = min(
        dist.items(), key=lambda kv: (kv[1], kv[0][0], kv[0][1])
    )
    path = [(gauge, corr)] * (last_hour + 1)
    state = (gauge, corr)
    for t in range(last_hour, 0, -1):
        state = parents[t - 1][state]
        path[t - 1] = state
    return {"path": path, "switches": switches}


def build_response(cfg: dict, result: dict) -> dict:
    """把接续结果格式化为 API 响应体。"""
    start = cfg["start_dt"]
    readings = cfg["readings"]
    series = []
    for i, (gauge, corr) in enumerate(result["path"]):
        reading = readings[gauge][i]
        series.append(
            {
                "time_utc": _format_utc(start + timedelta(hours=i)),
                "gauge": gauge,
                "reading_mm": reading,
                "correction_mm": corr,
                "level_mm": reading + corr,
            }
        )
    covered = len(series)
    requested = cfg["hours"]
    full = covered == requested
    resp = {
        "status": "full" if full else "partial",
        "requested_hours": requested,
        "covered_hours": covered,
        "covered_until_utc": series[-1]["time_utc"],
        "switch_count": result["switches"],
        "reference_gauge": cfg["reference"],
        "limit_mm": cfg["limit_mm"],
        "series": series,
    }
    if not full:
        resp["message"] = (
            f"未能接满全时段（{covered}/{requested} 个整点），"
            f"仅接续到最晚可达整点 {series[-1]['time_utc']}"
        )
    return resp


def handle(payload) -> dict:
    """校验 + 接续 + 格式化，一次完成（API 层直接调用）。"""
    cfg = validate_payload(payload)
    result = join_series(cfg["readings"], cfg["reference"], cfg["hours"], cfg["limit_mm"])
    return build_response(cfg, result)
