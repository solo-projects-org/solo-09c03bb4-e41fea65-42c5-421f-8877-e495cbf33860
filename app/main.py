"""FastAPI 入口：水位计零点接续 API（含相邻两日日均联编）。

启动：uvicorn app.main:app --host 0.0.0.0 --port 8000
业务校验与接续逻辑都在 app.solver / app.daily（纯标准库）中，便于脱离框架单测。
"""

import os

from fastapi import Body, FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse

from app.daily import ArchiveError, DailyJoinStore, daily_validation_detail
from app.solver import MAX_GAUGES, MAX_HOURS, MAX_LIMIT_MM, ValidationError, handle


def _store_path() -> str:
    # Docker（compose）显式指定 /srv/data；本地裸跑默认写到 ./data
    return os.environ.get("DAILY_STORE_PATH", "data/daily_archives.json")


def _error(status: int, code: str, message: str, **extra):
    body = {"status": "rejected", "error": code, "message": message}
    body.update(extra)
    return JSONResponse(status_code=status, content=body)


def create_app(store: DailyJoinStore) -> FastAPI:
    app = FastAPI(
        title="水位计零点接续 API",
        version="1.1.0",
        description=(
            "同一断面多台水位计（零点不同）的逐时水位接续：按换表边界两台仪器"
            "共同的读数差推求零点修正，把各段读数统一到基准表零点；在修正上限"
            "（0~1000 mm）内给出换表次数最少的逐时水位序列，接不满时只报到"
            "最晚能接到的整点。另提供按档号提交相邻两日（各 25 个整点，含次日"
            "零点）的日均联编、读数补正与版本查询。"
        ),
    )

    @app.get("/", tags=["meta"])
    def root():
        return {
            "service": "water-level-join",
            "docs": "/docs",
            "constraints": {
                "max_hours": MAX_HOURS,
                "max_gauges": MAX_GAUGES,
                "max_limit_mm": MAX_LIMIT_MM,
                "daily_window_hours": 25,
                "daily_window_note": "每日 UTC 零点起 25 个整点（00:00~次日 00:00）",
            },
        }

    @app.get("/health", tags=["meta"])
    def health():
        return {"status": "ok"}

    @app.post("/api/v1/join", tags=["join"])
    def join(payload: dict = Body(...)):
        """接续多台水位计的逐时读数，返回统一零点后的逐时水位序列。"""
        try:
            return handle(payload)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    # -- 日均联编 -------------------------------------------------------
    @app.post("/api/v1/daily/archives", tags=["daily"], status_code=201)
    def submit_daily_archive(payload: dict = Body(...)):
        """按档号提交同一断面相邻两日（各 25 个整点）；两日一起生效。"""
        try:
            return store.submit(payload)
        except ValidationError as exc:
            structured = daily_validation_detail(payload)
            if structured is not None:
                return JSONResponse(
                    status_code=422,
                    content={
                        "status": "rejected",
                        "error": "boundary_readings_mismatch",
                        **structured,
                    },
                )
            return _error(422, "validation_error", str(exc))
        except ArchiveError as exc:
            return JSONResponse(status_code=exc.status, content=exc.to_dict())

    @app.post(
        "/api/v1/daily/archives/{archive_id}/corrections", tags=["daily"]
    )
    def correct_reading(archive_id: str, payload: dict = Body(...)):
        """按（UTC 整点, 表号）补正读数并重算；失败沿用原档，不新增版本。"""
        try:
            return store.correct(archive_id, payload)
        except ValidationError as exc:
            return _error(422, "validation_error", str(exc))
        except ArchiveError as exc:
            return JSONResponse(status_code=exc.status, content=exc.to_dict())

    @app.get("/api/v1/daily/archives/{archive_id}", tags=["daily"])
    def get_archive(archive_id: str, version: int | None = Query(default=None, ge=1)):
        """按档号（可指定历史 version）查询同版两日日均与交界水位。"""
        try:
            return store.get(archive_id, version)
        except ArchiveError as exc:
            return JSONResponse(status_code=exc.status, content=exc.to_dict())

    @app.get("/api/v1/daily/archives/{archive_id}/versions", tags=["daily"])
    def list_archive_versions(archive_id: str):
        """列出该档号所有已生效版本（提交与成功补正）。"""
        try:
            return store.list_versions(archive_id)
        except ArchiveError as exc:
            return JSONResponse(status_code=exc.status, content=exc.to_dict())

    return app


app = create_app(DailyJoinStore(_store_path()))


if __name__ == "__main__":  # pragma: no cover - 手工调试入口
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
