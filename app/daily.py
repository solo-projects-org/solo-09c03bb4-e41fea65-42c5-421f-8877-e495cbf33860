"""日均联编：同一断面相邻两日的接续与日均水位（纯标准库核心）。

业务约定
--------
* 一份「整档」= 一个 UTC 自然日，逐时读数自 00:00:00Z 至次日 00:00:00Z，
  共 25 个整点。相邻两日（前一日 D、后一日 D+1）各交一份 25 点窗口。
* 日均水位要用到次日零点：日 D 的最后一小时是 23:00→24:00，须有次日零点
  水位才能取该小时两端平均；这个 24:00 水位就是日 D+1 的 00:00 水位，
  两日共用（交界水位）。
* 两份共用同一组表号与同一基准表；交界处（D+1 00:00Z）各表原始读数须一致。
* 沿用原接续规则（app.solver.join_series）分别接续两日；接好后每个整点有一个
  统一零点水位。每小时取该小时两端水位（整点 i 与 i+1）的平均，得到 24 个
  小时均值，再对 24 个小时均值求平均作为该日日均。
* 两日都接满且交界接续水位相同，读数与两日日均才一起生效（原子入档）。
* 接不满 → 退回，指出日期与首个接不到的整点；交界水位有出入 → 退回，
  列出两侧水位。补正失败 → 沿用原档（不新增版本）。

补正
----
* 按（UTC 整点, 表号）补正原始读数；交界处的一笔补正同时写入前一日第 24 点
  与后一日第 0 点，两日共用。
* 补正与生效在进程内串行；每次补正以上一次生效版本为基础，因此并发补正
  不同读数时，后生效的一笔天然包含先前已生效的补正。
* 每次生效版本整体持久化到 JSON 文件，重启后可按档号查询。

精度
----
原始读数与修正均为整数毫米。小时均值以「0.1 mm」为单位：两端水位之和
（毫米）乘以 5 恰为整数；日均取 24 个小时均值的平均，四舍五入（Half-Up）
到 0.1 mm。响应中的 `*_tenth_mm` 字段为权威整数，避免浮点误差。
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timedelta, timezone

from app.solver import (
    MAX_GAUGES,
    ValidationError,
    is_int,
    validate_common_fields,
    format_utc_day,
    join_series,
    parse_start_utc,
)

DAY_HOURS = 24
WINDOW_HOURS = DAY_HOURS + 1  # 00:00~次日 00:00，共 25 个整点
CROSSING_INDEX = DAY_HOURS
TENTHS_PER_MM = 10

CODE_NOT_FULL = "daily_not_full"
CODE_CROSSING_MISMATCH = "crossing_level_mismatch"
CODE_CORRECTION_FAILED = "correction_failed"
CODE_NOT_FOUND = "archive_not_found"
CODE_CONFLICT = "version_conflict"
CODE_VALIDATION = "validation_error"

__all__ = [
    "DAY_HOURS",
    "WINDOW_HOURS",
    "CROSSING_INDEX",
    "ArchiveError",
    "DailyJoinStore",
    "validate_daily_payload",
    "compute_day_levels",
    "daily_validation_detail",
]


class ArchiveError(Exception):
    """日均联编业务错误：带错误码、HTTP 状态与退回详情。"""

    def __init__(self, code: str, message: str, status: int = 409, detail=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.detail = detail or {}

    def to_dict(self) -> dict:
        body = {"status": "rejected", "error": self.code, "message": self.message}
        body.update(self.detail)
        return body


# ---------------------------------------------------------------------------
# 请求校验
# ---------------------------------------------------------------------------

_DAY_KEYS = (
    ("previous_day", "前一日（previous_day）", 0),
    ("current_day", "后一日（current_day）", 1),
)


def _parse_utc_day(text) -> datetime:
    if not isinstance(text, str):
        raise ValidationError("date 必须是 YYYY-MM-DD 字符串")
    try:
        day = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise ValidationError("date 必须是合法的 YYYY-MM-DD（UTC 日期）") from exc
    if day.strftime("%Y-%m-%d") != text:
        raise ValidationError("date 必须是合法的 YYYY-MM-DD（UTC 日期）")
    return day


def _prepare_section(raw, defaults: dict, role: str) -> dict:
    if not isinstance(raw, dict):
        raise ValidationError(f"{role} 必须是包含整日读数的 JSON 对象")
    section = dict(raw)
    for key in ("limit_mm", "reference_gauge"):
        if key not in section and key in defaults:
            section[key] = defaults[key]
    return section


def _validate_day_section(
    raw, defaults: dict, role: str, want_date: str
) -> dict:
    section = _prepare_section(raw, defaults, role)
    start = parse_start_utc(section.get("start_utc"))
    if start.hour or start.minute or start.second or start.microsecond:
        raise ValidationError(f"{role}的 start_utc 必须是 UTC 零点（00:00:00Z）")
    if format_utc_day(start) != want_date:
        raise ValidationError(
            f"{role}的 start_utc 日期应为其所属自然日 {want_date}（UTC 零点）"
        )
    if section.get("hours") != WINDOW_HOURS:
        raise ValidationError(
            f"{role}的 hours 必须为 {WINDOW_HOURS}"
            f"（UTC 零点起含 {WINDOW_HOURS} 个整点：00:00~次日 00:00）"
        )
    start_dt, hours, limit_mm, readings = validate_common_fields(section)
    reference = section.get("reference_gauge")
    if not isinstance(reference, str) or reference not in readings:
        raise ValidationError(f"{role}的 reference_gauge 必须是 gauges 中的一台仪器")
    return {
        "date": want_date,
        "start_dt": start_dt,
        "hours": hours,
        "limit_mm": limit_mm,
        "reference": reference,
        "readings": readings,
    }


def validate_daily_payload(payload) -> dict:
    """校验整份相邻两日提交，返回内部规范化结构。"""
    if not isinstance(payload, dict):
        raise ValidationError("请求体必须是 JSON 对象")

    for key in ("archive_id", "section", "date", "previous_day", "current_day"):
        if key not in payload:
            raise ValidationError(f"缺少字段 {key!r}")

    archive_id = payload.get("archive_id")
    if not isinstance(archive_id, str) or not archive_id.strip():
        raise ValidationError("archive_id（档号）必须是非空字符串")
    section_name = payload.get("section")
    if not isinstance(section_name, str) or not section_name.strip():
        raise ValidationError("section（断面）必须是非空字符串")

    first_day = _parse_utc_day(payload.get("date"))
    previous_date = format_utc_day(first_day)
    current_date = format_utc_day(first_day + timedelta(days=1))

    defaults = {}
    if "limit_mm" in payload:
        defaults["limit_mm"] = payload["limit_mm"]
    if "reference_gauge" in payload:
        defaults["reference_gauge"] = payload["reference_gauge"]

    pair = {}
    expected = {
        "previous_day": (previous_date, "前一日（previous_day）"),
        "current_day": (current_date, "后一日（current_day）"),
    }
    for key, (want_date, role) in expected.items():
        pair[key] = _validate_day_section(payload.get(key), defaults, role, want_date)

    # 共用同一组表号、同一基准表
    prev, cur = pair["previous_day"], pair["current_day"]
    if prev["reference"] != cur["reference"]:
        raise ValidationError("相邻两日的 reference_gauge（基准表）必须相同")
    if set(prev["readings"]) != set(cur["readings"]):
        raise ValidationError("相邻两日必须使用同一组表号（gauges 键集合一致）")
    if not 1 <= len(prev["readings"]) <= MAX_GAUGES:
        raise ValidationError(f"gauges 必须包含 1~{MAX_GAUGES} 台仪器")

    # 交界处各表原始读数须一致：前一日第 24 点 == 后一日第 0 点
    boundary_time = cur["start_dt"]
    boundary_text = boundary_time.strftime("%Y-%m-%dT%H:%M:%SZ")
    mismatches = []
    for gauge in sorted(prev["readings"]):
        a = prev["readings"][gauge][CROSSING_INDEX]
        b = cur["readings"][gauge][0]
        if a != b:
            mismatches.append(
                {"gauge": gauge, "previous_day_reading_mm": a, "current_day_reading_mm": b}
            )
    if mismatches:
        detail = "；".join(
            f"仪器 {m['gauge']!r} 前一日报 {m['previous_day_reading_mm']!r}、"
            f"后一日报 {m['current_day_reading_mm']!r}"
            for m in mismatches
        )
        raise ValidationError(
            f"交界处（{boundary_text}）各表原始读数须一致：{detail}"
        )

    return {
        "archive_id": archive_id.strip(),
        "section": section_name.strip(),
        "date": previous_date,
        "pair": pair,
        "boundary_time_utc": boundary_text,
        "boundary_mismatches": mismatches,
    }


def daily_validation_detail(payload):
    """若请求通过了基础校验但交界原始读数不一致，返回结构化明细；否则 None。

    供 HTTP 层把「交界原始读数不一致」退回为可机读的字段（而非仅错误文本）。
    """
    try:
        validate_daily_payload(payload)
    except ValidationError as exc:
        text = str(exc)
        if "原始读数须一致" not in text:
            return None
        # 重新解析两日窗口以取得逐表两侧读数（校验已确认其余字段合法）
        try:
            first_day = _parse_utc_day(payload.get("date"))
            previous_date = format_utc_day(first_day)
            current_date = format_utc_day(first_day + timedelta(days=1))
            prev = _validate_day_section(
                payload.get("previous_day"),
                {k: payload[k] for k in ("limit_mm", "reference_gauge") if k in payload},
                "前一日（previous_day）",
                previous_date,
            )
            cur = _validate_day_section(
                payload.get("current_day"),
                {k: payload[k] for k in ("limit_mm", "reference_gauge") if k in payload},
                "后一日（current_day）",
                current_date,
            )
        except ValidationError:
            return None
        mismatches = []
        for gauge in sorted(prev["readings"]):
            a = prev["readings"][gauge][CROSSING_INDEX]
            b = cur["readings"][gauge][0]
            if a != b:
                mismatches.append(
                    {
                        "gauge": gauge,
                        "previous_day_reading_mm": a,
                        "current_day_reading_mm": b,
                    }
                )
        return {
            "archive_id": payload.get("archive_id"),
            "date": previous_date,
            "boundary_time_utc": cur["start_dt"].strftime("%Y-%m-%dT%H:%M:%SZ"),
            "boundary_mismatches": mismatches,
            "message": text,
        }
    return None


# ---------------------------------------------------------------------------
# 接续与日均
# ---------------------------------------------------------------------------


def _join_window(section: dict, archive_id: str | None) -> list[dict]:
    """接一份 25 点窗口，返回逐整点记录；接不满则抛 ArchiveError。"""
    reference = section["reference"]
    if section["readings"][reference][0] is None:
        first_missing = section["start_dt"]
        missing_text = first_missing.strftime("%Y-%m-%dT%H:%M:%SZ")
        raise ArchiveError(
            CODE_NOT_FULL,
            f"{section['date']} 未能接满 {WINDOW_HOURS} 个整点"
            f"（0/{WINDOW_HOURS}），首个接不到的整点为 {missing_text}"
            f"（基准表 {reference!r} 首点缺测）",
            status=409,
            detail={
                "archive_id": archive_id,
                "date": section["date"],
                "covered_hours": 0,
                "requested_hours": WINDOW_HOURS,
                "first_unjoinable_utc": missing_text,
            },
        )
    result = join_series(
        section["readings"], reference, section["hours"], section["limit_mm"]
    )
    path = result["path"]
    if len(path) != WINDOW_HOURS:
        covered = len(path)
        first_missing = section["start_dt"] + timedelta(hours=covered)
        missing_text = first_missing.strftime("%Y-%m-%dT%H:%M:%SZ")
        raise ArchiveError(
            CODE_NOT_FULL,
            f"{section['date']} 未能接满 {WINDOW_HOURS} 个整点"
            f"（{covered}/{WINDOW_HOURS}），首个接不到的整点为 {missing_text}",
            status=409,
            detail={
                "archive_id": archive_id,
                "date": section["date"],
                "covered_hours": covered,
                "requested_hours": WINDOW_HOURS,
                "first_unjoinable_utc": missing_text,
            },
        )
    rows = []
    for i, (gauge, corr) in enumerate(path):
        reading = section["readings"][gauge][i]
        rows.append(
            {
                "hour_index": i,
                "time_utc": (section["start_dt"] + timedelta(hours=i)).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
                "gauge": gauge,
                "reading_mm": reading,
                "correction_mm": corr,
                "level_mm": reading + corr,
            }
        )
    return rows


def _round_half_up_div(numerator: int, denominator: int) -> int:
    """整数除法，Half-Up（远离零）四舍五入。denominator > 0。"""
    if numerator >= 0:
        return (2 * numerator + denominator) // (2 * denominator)
    return -((-2 * numerator + denominator) // (2 * denominator))


def compute_day_levels(rows: list[dict]) -> dict:
    """由 25 点逐时水位算 24 个小时均值与日均（0.1 mm 整数）。"""
    levels = [row["level_mm"] for row in rows]
    hourly = []
    for i in range(DAY_HOURS):
        # 两端水位均值：毫米和 × 10 / 2 = 毫米和 × 5，恰为整数（0.1 mm）
        hourly.append(
            {
                "start_utc": rows[i]["time_utc"],
                "end_utc": rows[i + 1]["time_utc"],
                "mean_level_tenth_mm": (levels[i] + levels[i + 1]) * 5,
            }
        )
    total = sum(h["mean_level_tenth_mm"] for h in hourly)
    daily_tenths = _round_half_up_div(total, DAY_HOURS)
    return {
        "hourly_mean_level_tenth_mm": [h["mean_level_tenth_mm"] for h in hourly],
        "hourly": hourly,
        "daily_mean_level_tenth_mm": daily_tenths,
        "daily_mean_level_mm": daily_tenths / TENTHS_PER_MM,
    }


def _compute(cfg: dict) -> dict:
    """计算两日接续与日均；任何一项不满足即抛 ArchiveError（不入档）。"""
    archive_id = cfg["archive_id"]
    daily = []
    series = []
    crossing_sides = []
    for key, _role, _offset in _DAY_KEYS:
        section = cfg["pair"][key]
        rows = _join_window(section, archive_id)
        levels = compute_day_levels(rows)
        crossing = rows[CROSSING_INDEX] if key == "previous_day" else rows[0]
        crossing_sides.append(
            {
                "date": section["date"],
                "time_utc": crossing["time_utc"],
                "level_mm": crossing["level_mm"],
                "gauge": crossing["gauge"],
                "reading_mm": crossing["reading_mm"],
                "correction_mm": crossing["correction_mm"],
            }
        )
        daily.append(
            {
                "date": section["date"],
                "window_start_utc": section["start_dt"].strftime("%Y-%m-%dT%H:%M:%SZ"),
                "window_end_utc": (section["start_dt"] + timedelta(hours=CROSSING_INDEX))
                .strftime("%Y-%m-%dT%H:%M:%SZ"),
                "daily_mean_level_tenth_mm": levels["daily_mean_level_tenth_mm"],
                "daily_mean_level_mm": levels["daily_mean_level_mm"],
                "hourly_mean_level_tenth_mm": levels["hourly_mean_level_tenth_mm"],
                "hourly": levels["hourly"],
            }
        )
        series.append({"date": section["date"], "points": rows})

    # 两日口径算出的交界接续水位必须相同
    level_prev = crossing_sides[0]["level_mm"]
    level_cur = crossing_sides[1]["level_mm"]
    if level_prev != level_cur:
        raise ArchiveError(
            CODE_CROSSING_MISMATCH,
            "交界水位不一致："
            f"前一日口径 {level_prev} mm，后一日口径 {level_cur} mm",
            status=409,
            detail={
                "archive_id": archive_id,
                "date": cfg["date"],
                "crossing_time_utc": crossing_sides[0]["time_utc"],
                "crossing_levels": crossing_sides,
            },
        )

    return {
        "crossing_time_utc": crossing_sides[0]["time_utc"],
        "crossing_level_mm": level_prev,
        "crossing_levels": crossing_sides,
        "daily": daily,
        "series": series,
    }


# ---------------------------------------------------------------------------
# 版本存储
# ---------------------------------------------------------------------------


def _serialize_cfg(cfg: dict) -> dict:
    pair = {}
    for key, section in cfg["pair"].items():
        pair[key] = {
            "date": section["date"],
            "start_utc": section["start_dt"].strftime("%Y-%m-%dT%H:%M:%SZ"),
            "hours": section["hours"],
            "limit_mm": section["limit_mm"],
            "reference": section["reference"],
            "readings": section["readings"],
        }
    return {
        "archive_id": cfg["archive_id"],
        "section": cfg["section"],
        "date": cfg["date"],
        "pair": pair,
    }


def _cfg_from_entry(entry: dict) -> dict:
    pair = {}
    for key, section in entry["config"]["pair"].items():
        pair[key] = {
            "date": section["date"],
            "start_dt": parse_start_utc(section["start_utc"]),
            "hours": section["hours"],
            "limit_mm": section["limit_mm"],
            "reference": section["reference"],
            "readings": {k: list(v) for k, v in section["readings"].items()},
        }
    return {
        "archive_id": entry["archive_id"],
        "section": entry["section"],
        "date": entry["date"],
        "pair": pair,
    }


def _entry_response(entry: dict, versions_count: int, include_config: bool) -> dict:
    computed = entry["computed"]
    resp = {
        "status": "applied",
        "archive_id": entry["archive_id"],
        "section": entry["section"],
        "date": entry["date"],
        "version": entry["version"],
        "versions_count": versions_count,
        "kind": entry["kind"],
        "crossing_time_utc": computed["crossing_time_utc"],
        "crossing_level_mm": computed["crossing_level_mm"],
        "crossing_levels": computed["crossing_levels"],
        "daily": computed["daily"],
        "series": computed["series"],
    }
    if entry.get("patch"):
        resp["patch"] = entry["patch"]
    if include_config:
        resp["config"] = entry["config"]
    return resp


class DailyJoinStore:
    """按档号保存已生效的日均联编版本，原子落盘，重启可查。"""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.RLock()
        self._archives: dict[str, list[dict]] = {}
        self._load()

    # -- 持久化 ---------------------------------------------------------
    def _load(self) -> None:
        if not os.path.exists(self.path):
            return
        with open(self.path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        archives = raw.get("archives") if isinstance(raw, dict) else None
        if not isinstance(archives, dict):
            raise RuntimeError(f"日均联编存储文件格式错误: {self.path}")
        self._archives = archives

    def _persist(self) -> None:
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        tmp = f"{self.path}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"archives": self._archives}, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)

    # -- 内部 -----------------------------------------------------------
    def _versions(self, archive_id: str) -> list[dict]:
        return self._archives.get(archive_id, [])

    def _latest(self, archive_id: str):
        versions = self._versions(archive_id)
        return versions[-1] if versions else None

    def _append(self, cfg: dict, computed: dict, kind: str, patch=None) -> dict:
        versions = self._archives.setdefault(cfg["archive_id"], [])
        entry = {
            "version": len(versions) + 1,
            "archive_id": cfg["archive_id"],
            "section": cfg["section"],
            "date": cfg["date"],
            "kind": kind,
            "patch": patch,
            "computed": computed,
            "config": _serialize_cfg(cfg),
        }
        versions.append(entry)
        try:
            self._persist()
        except OSError:
            # 落盘失败则回滚内存，保证内存与磁盘一致
            versions.pop()
            if not versions:
                self._archives.pop(cfg["archive_id"], None)
            raise
        return entry

    # -- 对外 -----------------------------------------------------------
    def submit(self, payload) -> dict:
        cfg = validate_daily_payload(payload)
        with self._lock:
            computed = _compute(cfg)
            entry = self._append(cfg, computed, "submit")
            return _entry_response(entry, len(self._versions(entry["archive_id"])), False)

    def correct(self, archive_id: str, payload) -> dict:
        with self._lock:
            latest = self._latest(archive_id)
            if latest is None:
                raise ArchiveError(
                    CODE_NOT_FOUND, f"档号 {archive_id!r} 尚无日均联编记录", status=404
                )
            patch = self._validate_correction(latest, payload)
            cfg = _cfg_from_entry(latest)
            applied_to = _apply_correction(cfg, patch)
            patch["applied_to"] = applied_to
            try:
                computed = _compute(cfg)
            except ArchiveError as exc:
                detail = dict(exc.detail or {})
                detail.update(
                    {
                        "archive_id": archive_id,
                        "previous_version": latest["version"],
                        "applied": False,
                        "patch": patch,
                    }
                )
                raise ArchiveError(
                    CODE_CORRECTION_FAILED,
                    "补正未生效（沿用原档）：" + exc.message,
                    status=409,
                    detail=dict(detail, reason=exc.code),
                ) from exc
            entry = self._append(cfg, computed, "correction", patch)
            return _entry_response(entry, len(self._versions(archive_id)), True)

    def get(self, archive_id: str, version=None) -> dict:
        with self._lock:
            versions = self._versions(archive_id)
            if not versions:
                raise ArchiveError(
                    CODE_NOT_FOUND, f"档号 {archive_id!r} 尚无日均联编记录", status=404
                )
            if version is None:
                entry = versions[-1]
            else:
                matches = [v for v in versions if v["version"] == version]
                if not matches:
                    raise ArchiveError(
                        CODE_NOT_FOUND,
                        f"档号 {archive_id!r} 没有版本 {version}",
                        status=404,
                    )
                entry = matches[0]
            return _entry_response(entry, len(versions), True)

    def list_versions(self, archive_id: str) -> dict:
        with self._lock:
            versions = self._versions(archive_id)
            if not versions:
                raise ArchiveError(
                    CODE_NOT_FOUND, f"档号 {archive_id!r} 尚无日均联编记录", status=404
                )
            return {
                "archive_id": archive_id,
                "versions_count": len(versions),
                "versions": [
                    {
                        "version": v["version"],
                        "kind": v["kind"],
                        "date": v["date"],
                        "crossing_level_mm": v["computed"]["crossing_level_mm"],
                        "daily": [
                            {
                                "date": d["date"],
                                "daily_mean_level_tenth_mm": d[
                                    "daily_mean_level_tenth_mm"
                                ],
                            }
                            for d in v["computed"]["daily"]
                        ],
                    }
                    for v in versions
                ],
            }

    # -- 补正校验 -------------------------------------------------------
    def _validate_correction(self, latest: dict, payload) -> dict:
        if not isinstance(payload, dict):
            raise ArchiveError(CODE_VALIDATION, "请求体必须是 JSON 对象", status=422)
        expected = payload.get("expected_version")
        if expected is not None:
            if not is_int(expected):
                raise ArchiveError(
                    CODE_VALIDATION, "expected_version 必须是整数", status=422
                )
            if expected != latest["version"]:
                raise ArchiveError(
                    CODE_CONFLICT,
                    f"版本冲突：当前生效版本为 {latest['version']}，请求基于 {expected}",
                    status=409,
                    detail={
                        "archive_id": latest["archive_id"],
                        "expected_version": expected,
                        "current_version": latest["version"],
                    },
                )

        time_text = payload.get("time_utc")
        if not isinstance(time_text, str):
            raise ArchiveError(
                CODE_VALIDATION, "time_utc 必须是整点 ISO8601 字符串", status=422
            )
        try:
            when = parse_start_utc(time_text)
        except ValidationError as exc:
            raise ArchiveError(CODE_VALIDATION, str(exc), status=422) from exc

        gauge = payload.get("gauge")
        if not isinstance(gauge, str) or not gauge.strip():
            raise ArchiveError(
                CODE_VALIDATION, "gauge（表号）必须是非空字符串", status=422
            )
        readings = latest["config"]["pair"]["previous_day"]["readings"]
        if gauge not in readings:
            raise ArchiveError(
                CODE_VALIDATION,
                f"档号 {latest['archive_id']!r} 不含表号 {gauge!r}",
                status=422,
            )
        reading = payload.get("reading_mm")
        if reading is not None and not is_int(reading):
            raise ArchiveError(
                CODE_VALIDATION,
                "reading_mm 必须是整数毫米，或 null 置为缺测",
                status=422,
            )
        # 补正整点必须落在两日窗口覆盖的 UTC 整点内
        start_prev = parse_start_utc(
            latest["config"]["pair"]["previous_day"]["start_utc"]
        )
        end_cur = parse_start_utc(
            latest["config"]["pair"]["current_day"]["start_utc"]
        ) + timedelta(hours=CROSSING_INDEX)
        if not (start_prev <= when <= end_cur) or when.timestamp() % 3600 != 0:
            raise ArchiveError(
                CODE_VALIDATION,
                f"time_utc 必须是 {start_prev.strftime('%Y-%m-%dT%H:%M:%SZ')} 至 "
                f"{end_cur.strftime('%Y-%m-%dT%H:%M:%SZ')} 之间的整点",
                status=422,
            )
        prev_readings = latest["config"]["pair"]["previous_day"]["readings"]
        prev_index = int((when - start_prev).total_seconds() // 3600)
        if 0 <= prev_index <= CROSSING_INDEX:
            previous_reading = prev_readings[gauge][prev_index]
        else:
            # 仅后一日窗口覆盖的整点（D+1 01:00 之后）
            cur_start = start_prev + timedelta(days=1)
            cur_index = int((when - cur_start).total_seconds() // 3600)
            previous_reading = latest["config"]["pair"]["current_day"]["readings"][
                gauge
            ][cur_index]
        return {
            "time_utc": when.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "gauge": gauge,
            "reading_mm": reading,
            "previous_reading_mm": previous_reading,
        }


def _apply_correction(cfg: dict, patch: dict) -> list[dict]:
    """把一笔（整点, 表号）补正写入所有覆盖该整点的日窗口。"""
    when = parse_start_utc(patch["time_utc"])
    applied_to = []
    for key, _role, _offset in _DAY_KEYS:
        section = cfg["pair"][key]
        delta = when - section["start_dt"]
        offset = int(delta.total_seconds() // 3600)
        if offset < 0 or offset > CROSSING_INDEX:
            continue
        section["readings"][patch["gauge"]][offset] = patch["reading_mm"]
        applied_to.append(
            {
                "target": key,
                "date": section["date"],
                "hour_index": offset,
                "time_utc": when.strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        )
    return applied_to
