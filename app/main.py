"""FastAPI 核算接口。

启动：``uvicorn app.main:app --host 0.0.0.0 --port 8000``
（容器中由 Dockerfile / docker-compose 启动）。
交互式文档：``/docs``（Swagger）、``/redoc``。
"""

from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager
from typing import Any, Optional

from fastapi import Depends, FastAPI, Query
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError

from . import config, demo, service
from .db import connect, get_revision, init_db
from .errors import ApiError
from .schemas import (
    ActivityCreate,
    BulkReadingCreate,
    CorrectionCreate,
    ReadingCreate,
    ReviewAction,
    SiteCreate,
)

API_PREFIX = "/api/v1"


@asynccontextmanager
async def lifespan(app: FastAPI):
    conn = connect()
    try:
        init_db(conn)
    finally:
        conn.close()
    yield


app = FastAPI(
    title="园区削峰响应净削减核算 API",
    version="1.0.0",
    description=(
        "保存可补报/更正的 UTC 小时电量与不跨日、互不重叠的整点响应活动；"
        "按场核算削峰量、反弹量与净削减量。缺实测或基准日凑不齐时返回 "
        "pending_verification（待核），暂不出数。"
    ),
    lifespan=lifespan,
)


def get_db():
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


@app.exception_handler(ApiError)
async def handle_api_error(request, exc: ApiError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": exc.code, "message": exc.message, "details": exc.details}},
    )


@app.exception_handler(RequestValidationError)
async def handle_validation(request, exc: RequestValidationError) -> JSONResponse:
    # 统一为项目的 error 信封；用 jsonable_encoder 处理 errors() 中可能内嵌的异常对象。
    return JSONResponse(
        status_code=422,
        content={
            "error": {
                "code": "request_validation_error",
                "message": "请求参数校验失败",
                "details": {"errors": jsonable_encoder(exc.errors())},
            }
        },
    )


@app.get("/", tags=["meta"])
def root() -> dict[str, Any]:
    return {
        "service": "park-peak-shaving-accounting",
        "version": app.version,
        "docs": "/docs",
        "api_prefix": API_PREFIX,
        "rules": {
            "time_basis": "UTC 整点小时桶；UTC 日历日/工作日",
            "baseline_days": config.BASELINE_DAYS_NEEDED,
            "recovery_max_hours": config.RECOVERY_MAX_HOURS,
        },
    }


@app.get("/health", tags=["meta"])
def health(conn: sqlite3.Connection = Depends(get_db)) -> dict[str, Any]:
    return {
        "status": "ok",
        "service": app.title,
        "version": app.version,
        "db_path": config.DB_PATH,
        "dataset_revision": get_revision(conn),
        "demo_endpoints_enabled": config.ENABLE_DEMO_ENDPOINTS,
    }


# --------------------------------------------------------------------------- #
# 场地
# --------------------------------------------------------------------------- #

@app.post(f"{API_PREFIX}/sites", tags=["sites"], status_code=201)
def create_site(body: SiteCreate, conn: sqlite3.Connection = Depends(get_db)) -> dict[str, Any]:
    return service.create_site(conn, body.site_id, body.name)


@app.get(f"{API_PREFIX}/sites", tags=["sites"])
def list_sites(conn: sqlite3.Connection = Depends(get_db)) -> dict[str, Any]:
    return {"sites": service.list_sites(conn)}


@app.get(f"{API_PREFIX}/sites/{{site_id}}", tags=["sites"])
def get_site(site_id: str, conn: sqlite3.Connection = Depends(get_db)) -> dict[str, Any]:
    return service.get_site(conn, site_id)


# --------------------------------------------------------------------------- #
# 响应活动
# --------------------------------------------------------------------------- #

@app.post(f"{API_PREFIX}/activities", tags=["activities"], status_code=201)
def create_activity(body: ActivityCreate, conn: sqlite3.Connection = Depends(get_db)) -> dict[str, Any]:
    return service.create_activity(
        conn,
        site_id=body.site_id,
        activity_date=body.activity_date,
        start_hour=body.start_hour,
        end_hour=body.end_hour,
        activity_id=body.activity_id,
        note=body.note,
    )


@app.get(f"{API_PREFIX}/activities", tags=["activities"])
def list_activities(
    site_id: Optional[str] = None,
    activity_date: Optional[str] = None,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    return {"activities": service.list_activities(conn, site_id, activity_date)}


@app.get(f"{API_PREFIX}/activities/{{activity_id}}", tags=["activities"])
def get_activity(activity_id: str, conn: sqlite3.Connection = Depends(get_db)) -> dict[str, Any]:
    return service.activity_dict(service.get_activity_row(conn, activity_id))


@app.delete(f"{API_PREFIX}/activities/{{activity_id}}", tags=["activities"])
def delete_activity(activity_id: str, conn: sqlite3.Connection = Depends(get_db)) -> dict[str, Any]:
    return service.delete_activity(conn, activity_id)


# --------------------------------------------------------------------------- #
# 电量：上报 / 补报 / 更正 / 复核
# --------------------------------------------------------------------------- #

@app.post(f"{API_PREFIX}/readings", tags=["readings"], status_code=201)
def submit_reading(body: ReadingCreate, conn: sqlite3.Connection = Depends(get_db)) -> dict[str, Any]:
    return service.submit_reading(
        conn,
        site_id=body.site_id,
        hour=body.hour,
        kwh=body.kwh,
        report_type=body.report_type,
        submitted_by=body.submitted_by,
        note=body.note,
    )


@app.post(f"{API_PREFIX}/readings/bulk", tags=["readings"], status_code=201)
def submit_readings_bulk(
    body: BulkReadingCreate,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    return service.submit_readings_bulk(conn, [r.model_dump() for r in body.readings])


@app.get(f"{API_PREFIX}/readings", tags=["readings"])
def list_readings(
    site_id: str = Query(..., description="场地 ID"),
    start: Optional[str] = Query(None, description="起始小时键（含），UTC ISO"),
    end: Optional[str] = Query(None, description="结束小时键（含），UTC ISO"),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    from .timeutil import parse_hour

    start_key = parse_hour(start) if start else None
    end_key = parse_hour(end) if end else None
    return {"site_id": site_id, "readings": service.list_readings(conn, site_id, start_key, end_key)}


@app.post(f"{API_PREFIX}/corrections", tags=["reviews"], status_code=201)
def submit_correction(body: CorrectionCreate, conn: sqlite3.Connection = Depends(get_db)) -> dict[str, Any]:
    return service.submit_correction(
        conn,
        site_id=body.site_id,
        hour=body.hour,
        kwh=body.kwh,
        submitted_by=body.submitted_by,
        note=body.note,
    )


@app.post(f"{API_PREFIX}/reviews/{{report_id}}/approve", tags=["reviews"])
def approve_review(
    report_id: str, body: ReviewAction, conn: sqlite3.Connection = Depends(get_db)
) -> dict[str, Any]:
    return service.review_report(
        conn,
        report_id,
        approve=True,
        reviewed_by=body.reviewed_by,
        note=body.note or None,
    )


@app.post(f"{API_PREFIX}/reviews/{{report_id}}/reject", tags=["reviews"])
def reject_review(
    report_id: str, body: ReviewAction, conn: sqlite3.Connection = Depends(get_db)
) -> dict[str, Any]:
    return service.review_report(
        conn,
        report_id,
        approve=False,
        reviewed_by=body.reviewed_by,
        note=(body.reason or body.note or None),
    )


@app.get(f"{API_PREFIX}/reports", tags=["reviews"])
def list_reports(
    site_id: Optional[str] = None,
    hour: Optional[str] = None,
    state: Optional[str] = Query(None, pattern="^(none|pending|approved|rejected)$"),
    limit: int = Query(500, ge=1, le=2000),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    from .timeutil import parse_hour

    hour_key = parse_hour(hour) if hour else None
    return {
        "reports": service.list_reports(
            conn, site_id=site_id, hour=hour_key, state=state, limit=limit
        )
    }


@app.get(f"{API_PREFIX}/reviews", tags=["reviews"])
def list_reviews(
    state: str = Query("pending", pattern="^(pending|approved|rejected|none)$"),
    site_id: Optional[str] = None,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    return {"reviews": service.list_reports(conn, site_id=site_id, state=state)}


# --------------------------------------------------------------------------- #
# 核算
# --------------------------------------------------------------------------- #

@app.get(
    f"{API_PREFIX}/sites/{{site_id}}/activities/{{activity_id}}/accounting",
    tags=["accounting"],
)
def accounting_for_activity(
    site_id: str, activity_id: str, conn: sqlite3.Connection = Depends(get_db)
) -> dict[str, Any]:
    """单场活动核算（主接口）。每次调用持久化一条核算记录。"""
    return service.compute_accounting(conn, site_id, activity_id, persist=True)


@app.get(f"{API_PREFIX}/accounting", tags=["accounting"])
def accounting_query(
    site_id: str = Query(...),
    activity_id: str = Query(...),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    """等价于按场地+活动路径的核算接口，便于脚本使用查询参数。"""
    return service.compute_accounting(conn, site_id, activity_id, persist=True)


@app.get(f"{API_PREFIX}/sites/{{site_id}}/accounting", tags=["accounting"])
def accounting_for_site(site_id: str, conn: sqlite3.Connection = Depends(get_db)) -> dict[str, Any]:
    """按场汇总：返回该场地全部活动的核算结果（不逐条落库）。"""
    service.ensure_site(conn, site_id)
    activities = service.list_activities(conn, site_id=site_id)
    results = [
        service.compute_accounting(conn, site_id, a["activity_id"], persist=False)
        for a in activities
    ]
    summary = [
        {
            "activity_id": r["activity"]["activity_id"],
            "activity_date": r["activity"]["activity_date"],
            "status": r["status"],
            "metrics": r["metrics"],
            "pending_reasons": r["pending_reasons"],
            "accounting_run_id": r.get("accounting_run_id"),
        }
        for r in results
    ]
    return {"site_id": site_id, "activity_count": len(results), "accounting": summary, "details": results}


@app.get(f"{API_PREFIX}/accounting/runs", tags=["accounting"])
def list_accounting_runs(
    site_id: Optional[str] = None,
    limit: int = Query(50, ge=1, le=500),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    return {"runs": service.list_accounting_runs(conn, site_id, limit)}


@app.get(f"{API_PREFIX}/accounting/runs/{{run_id}}", tags=["accounting"])
def get_accounting_run(run_id: int, conn: sqlite3.Connection = Depends(get_db)) -> dict[str, Any]:
    return service.get_accounting_run(conn, run_id)


# --------------------------------------------------------------------------- #
# 演示数据（仅在 ENABLE_DEMO_ENDPOINTS=1 时开放）
# --------------------------------------------------------------------------- #

@app.post(f"{API_PREFIX}/admin/load-demo", tags=["admin"])
def load_demo(conn: sqlite3.Connection = Depends(get_db)) -> dict[str, Any]:
    if not config.ENABLE_DEMO_ENDPOINTS:
        raise ApiError(
            403,
            "demo_endpoints_disabled",
            "演示数据接口未启用（设置环境变量 ENABLE_DEMO_ENDPOINTS=1 后重启）",
        )
    return demo.load_demo(conn)
