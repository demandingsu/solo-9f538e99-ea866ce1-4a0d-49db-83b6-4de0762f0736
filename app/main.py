"""FastAPI 入口：单孔岩芯补取定位服务。

启动：
    docker compose up --build
    或本地：pip install -r requirements.txt && uvicorn app.main:app --host 0.0.0.0 --port 8000

交互式演示文档：http://localhost:8000/docs

注意：所有路由均为同步函数，FastAPI 会把整个路由放到同一个线程池工作线程执行；
SQLite 连接在路由内通过 ``database.connection()`` 打开/关闭，保证线程亲和。
"""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI, Query
from fastapi.responses import JSONResponse

from . import config, database, seed, services
from .errors import ApiError
from .schemas import (
    CorrectionCreate,
    CorrectionOut,
    CorrectionPlanOut,
    HoleCreate,
    LocationResponse,
    SampleBatchCreate,
    SampleOut,
    SampleRegister,
    SegmentCreate,
    SegmentOut,
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    database.init_db()
    seed.seed_demo()
    yield


app = FastAPI(
    title=config.APP_TITLE,
    version=config.APP_VERSION,
    lifespan=lifespan,
    description=(
        "化验室按孔深补取岩芯的单孔定位服务。\n\n"
        "**区间约定**：整数毫米、含首不含尾 `[start, end)`；段内刻度从 0 起；"
        "孔深 = 芯段孔深起点 + 段内刻度。\n\n"
        "**补取流程（可在 /docs 直接 Try it out）**：\n"
        "1. `GET /api/v1/holes/ZK-01/location?start_mm=0&end_mm=1700` 查看缺芯/已取/可取；\n"
        "2. 在 `available` 区间中按 `box_no + segment_no + scale_*` 找实物刻度；\n"
        "3. `POST /api/v1/samples` 凭段号与刻度登记切样，碰到已取部分整笔退回；\n"
        "4. `POST .../depth-corrections/preview` 核对校深批次，"
        "再 `POST .../depth-corrections` 生效；重叠则整批退回；\n"
        "5. 校深生效后，已取位置按段内刻度自动换算到新孔深，重新查询即可。\n\n"
        "首次启动自动写入演示孔 `ZK-01`（3 个箱/段、3 条已取记录）。"
    ),
)


@app.exception_handler(ApiError)
async def api_error_handler(_request, exc: ApiError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": exc.code, "message": exc.message,
                           "details": exc.details}},
    )


@app.get("/health", tags=["系统"], summary="健康检查（含 SQLite 连通性）")
def health() -> dict[str, str]:
    with database.connection() as conn:
        conn.execute("SELECT 1").fetchone()
    return {"status": "ok", "service": "core-sampling-location",
            "version": config.APP_VERSION}


@app.get("/", tags=["系统"], summary="服务与入口信息")
def root() -> dict[str, str]:
    return {
        "service": config.APP_TITLE,
        "version": config.APP_VERSION,
        "docs": "/docs",
        "openapi": "/openapi.json",
        "api_prefix": config.API_PREFIX,
        "demo_hole": seed.DEMO_HOLE_CODE,
    }


# ---------------------------------------------------------------- 钻孔/箱

api = APIRouter(prefix=config.API_PREFIX, tags=["钻孔与岩芯箱"])


@api.get("/holes", summary="列出钻孔")
def get_holes() -> list[dict]:
    with database.connection() as conn:
        return services.list_holes(conn)


@api.post("/holes", status_code=201, summary="登记钻孔")
def post_hole(body: HoleCreate) -> dict:
    with database.connection() as conn:
        return services.create_hole(conn, body.code.strip(), body.name.strip())


@api.get("/holes/{hole_code}", summary="钻孔详情")
def get_hole(hole_code: str) -> dict:
    with database.connection() as conn:
        return dict(services.get_hole_or_404(conn, hole_code))


@api.get("/boxes", summary="列出岩芯箱")
def get_boxes() -> list[dict]:
    with database.connection() as conn:
        return services.list_boxes(conn)


@api.get("/boxes/{box_no}/segments",
         summary="按箱号查看箱内芯段（切样员找实物刻度）")
def get_box_segments(box_no: str) -> list[dict]:
    with database.connection() as conn:
        segments = services.list_segments(conn, box_no=box_no)
        if not segments:
            raise ApiError(404, "BOX_NOT_FOUND",
                           f"岩芯箱 {box_no} 没有登记芯段", {"box_no": box_no})
        return segments


# ---------------------------------------------------------------- 芯段登记

segment_router = APIRouter(prefix=config.API_PREFIX, tags=["芯段登记"])


@segment_router.get("/segments", response_model=list[SegmentOut],
                    summary="列出芯段（可按孔/箱过滤）")
def get_segments(hole_code: str | None = Query(default=None),
                 box_no: str | None = Query(default=None)) -> list[dict]:
    with database.connection() as conn:
        return services.list_segments(conn, hole_code=hole_code, box_no=box_no)


@segment_router.post("/segments", response_model=SegmentOut, status_code=201,
                     summary="登记芯段（箱号/唯一段号/实长/孔深起点，同孔不得重叠）")
def post_segment(body: SegmentCreate) -> dict:
    with database.connection() as conn:
        return services.register_segment(conn, body)


@segment_router.get("/segments/{segment_no}", response_model=SegmentOut,
                    summary="芯段详情及其切样记录")
def get_segment(segment_no: str) -> dict:
    with database.connection() as conn:
        return services.get_segment_detail(conn, segment_no)


# ---------------------------------------------------------------- 切样登记

sample_router = APIRouter(prefix=config.API_PREFIX, tags=["切样登记"])


@sample_router.get("/samples", response_model=list[SampleOut],
                   summary="列出切样记录（带当前孔深换算）")
def get_samples(segment_no: str | None = Query(default=None),
                hole_code: str | None = Query(default=None)) -> list[dict]:
    with database.connection() as conn:
        return services.list_samples(conn, segment_no=segment_no, hole_code=hole_code)


@sample_router.post("/samples", response_model=SampleOut, status_code=201,
                    summary="登记一笔已切芯料（段号 + 段内刻度区间）")
def post_sample(body: SampleRegister) -> dict:
    with database.connection() as conn:
        created = services.register_samples(conn, SampleBatchCreate(items=[body]))
        return created[0]


@sample_router.post("/samples/batch", status_code=201,
                    summary="成批登记切样；任一区间碰到已取部分则整笔退回")
def post_samples_batch(body: SampleBatchCreate) -> dict:
    with database.connection() as conn:
        created = services.register_samples(conn, body)
        return {"count": len(created), "created": created}


# ---------------------------------------------------------------- 补取定位

location_router = APIRouter(prefix=config.API_PREFIX, tags=["补取定位"])


@location_router.get("/holes/{hole_code}/location",
                     response_model=LocationResponse,
                     summary="按起止孔深返回缺芯/已取/可取区间")
def get_location(hole_code: str,
                 start_mm: int = Query(ge=0, description="查询起点孔深（含，毫米）"),
                 end_mm: int = Query(ge=1, description="查询终点孔深（不含，毫米）")) -> dict:
    with database.connection() as conn:
        return services.compute_location(conn, hole_code, start_mm, end_mm)


# ---------------------------------------------------------------- 校深批次

correction_router = APIRouter(prefix=config.API_PREFIX, tags=["孔深校正"])


@correction_router.post("/holes/{hole_code}/depth-corrections/preview",
                        response_model=CorrectionPlanOut,
                        summary="核对校深批次（只试算不落库；重叠返回 conflicts）")
def preview_depth_correction(hole_code: str, body: CorrectionCreate) -> dict:
    with database.connection() as conn:
        return services.preview_correction(conn, hole_code, body)


@correction_router.post("/holes/{hole_code}/depth-corrections",
                        response_model=CorrectionOut, status_code=201,
                        summary="校深批次生效；出现重叠则整批退回")
def apply_depth_correction(hole_code: str, body: CorrectionCreate) -> dict:
    with database.connection() as conn:
        return services.apply_correction(conn, hole_code, body)


@correction_router.get("/holes/{hole_code}/depth-corrections",
                       response_model=list[CorrectionOut],
                       summary="校深批次历史")
def list_depth_corrections(hole_code: str) -> list[dict]:
    with database.connection() as conn:
        return services.list_corrections(conn, hole_code)


@correction_router.get("/depth-corrections/{correction_id}",
                       response_model=CorrectionOut,
                       summary="校深批次详情")
def get_depth_correction(correction_id: int) -> dict:
    with database.connection() as conn:
        return services.get_correction(conn, correction_id)


app.include_router(api)
app.include_router(segment_router)
app.include_router(sample_router)
app.include_router(location_router)
app.include_router(correction_router)
