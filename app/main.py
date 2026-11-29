"""FastAPI 入口：水位计零点接续 API。

启动：uvicorn app.main:app --host 0.0.0.0 --port 8000
所有业务校验与接续逻辑都在 app.solver（纯标准库）中，便于脱离框架单测。
"""

from fastapi import Body, FastAPI, HTTPException

from app.solver import MAX_GAUGES, MAX_HOURS, MAX_LIMIT_MM, ValidationError, handle

app = FastAPI(
    title="水位计零点接续 API",
    version="1.0.0",
    description=(
        "同一断面多台水位计（零点不同）的逐时水位接续：按换表边界两台仪器"
        "共同的读数差推求零点修正，把各段读数统一到基准表零点；在修正上限"
        "（0~1000 mm）内给出换表次数最少的逐时水位序列，接不满时只报到"
        "最晚能接到的整点。"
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
