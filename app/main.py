"""FastAPI application: darkroom cutting/scanning release interface.

Open ``/docs`` for the interactive demo.  The demo flow is:

1. ``POST /rolls``                      register a roll and its cut-gap whitelist;
2. ``POST /rolls/{id}/cut-orders``      release one or more groups of cuts;
3. ``POST /cut-orders/{id}/report``     report cut / untouched, settling the gap;
4. ``POST /rolls/{id}/scans``           register a contiguous scan range;
5. ``POST /scans/{id}/complete``        finish scanning and close the ticket.

Sleeve storage (装套) flow:

6. ``POST /rolls/{id}/sleeve-loads``        shelve a whole 3--6 frame strip, get a voucher;
7. ``POST /sleeve-vouchers/{id}/moves``     move the strip to another slot (new voucher);
8. ``GET  /sleeve-vouchers/{id}/strips``    find the strips of the voucher's original
                                            frame range — works with old vouchers after
                                            re-cutting, re-shelving and restarts;
9. ``GET  /sleeve-slots``                   shelf overview with pending-check marks.
"""

from __future__ import annotations

import json
import os
from typing import Annotated

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from .db import Database
from .domain import DomainError
from .schemas import (
    CutOrderBatchCreate,
    CutOrderReport,
    RollCreate,
    ScanCreate,
    SleeveLoadCreate,
    SleeveMoveCreate,
)
from .services import ArchiveService

_KINDS = (
    ("report", "report"),
    ("cut-orders", "cut_order"),
    ("scans", "scan"),
    ("sleeve-loads", "sleeve_load"),
    ("moves", "sleeve_move"),
)


def _classify(request: Request) -> tuple[str, str | None]:
    path = request.url.path.rstrip("/")
    kind = "roll"
    for suffix, candidate in _KINDS:
        if path.endswith("/" + suffix):
            kind = candidate
            break
    ref = (
        request.path_params.get("order_id")
        or request.path_params.get("scan_id")
        or request.path_params.get("voucher_id")
        or request.path_params.get("roll_id")
    )
    return kind, ref


def _request_payload_check(body: bytes):
    try:
        return json.loads(body)
    except (ValueError, TypeError):
        return body.decode("utf-8", "replace")


def get_service(request: Request) -> ArchiveService:
    return request.app.state.service


Service = Annotated[ArchiveService, Depends(get_service)]


def create_app(database_path: str | None = None) -> FastAPI:
    app = FastAPI(
        title="暗房剪片放行接口",
        description=(
            "把底片卷剪成每段 3–6 格；登记须保持相连的画格扫描范围，扫完销单。"
            "剪下的整条片条装套入槽、凭条换槽；重剪后凭旧凭条查新片条现址。"
            "并发申请按同一套规则串行裁决，拒绝时返回原因且保留原记录。"
        ),
        version="1.1.0",
    )
    app.state.database = Database(database_path)
    app.state.service = ArchiveService(app.state.database)

    @app.exception_handler(DomainError)
    async def handle_domain_error(request: Request, error: DomainError) -> JSONResponse:
        # Keep an audit record of refused requests; state changes were rolled back.
        body = await request.body()
        kind, reference = _classify(request)
        service = request.app.state.service
        service.audit_rejection(kind, reference, _request_payload_check(body), error)
        return JSONResponse(
            status_code=error.status,
            content={"detail": error.detail, "code": error.code},
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_error(_: Request, error: StarletteHTTPException) -> JSONResponse:
        return JSONResponse(
            status_code=error.status_code,
            content={"detail": error.detail, "code": f"http_{error.status_code}"},
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(_: Request, error: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "detail": "请求参数不合法",
                "code": "request_validation_error",
                "errors": [
                    {"loc": list(item.get("loc", [])), "msg": item.get("msg", "")}
                    for item in error.errors()
                ],
            },
        )

    @app.get("/health", tags=["运维"], summary="健康检查")
    def health() -> dict:
        return {"status": "ok"}

    @app.post("/rolls", status_code=201, tags=["剪单"], summary="登记底片卷与可下剪格缝")
    def create_roll(payload: RollCreate, service: Service) -> dict:
        return service.create_roll(payload).as_dict()

    @app.get("/rolls/{roll_id}", tags=["剪单"], summary="查看底片卷与各格缝状态")
    def get_roll(roll_id: str, service: Service) -> dict:
        return service.get_roll(roll_id).as_dict()

    @app.get("/rolls/{roll_id}/pieces", tags=["扫描"], summary="查看当前可扫描的合规片段")
    def list_pieces(roll_id: str, service: Service) -> dict:
        return service.list_scan_orderable_pieces(roll_id)

    @app.post("/rolls/{roll_id}/cut-orders", status_code=201, tags=["剪单"],
              summary="领剪：成组发单，一次可发一组或多组剪口")
    def create_cut_orders(roll_id: str, payload: CutOrderBatchCreate, service: Service) -> dict:
        orders = service.release_and_create_cut_orders(roll_id, payload.orders)
        return {"orders": orders}

    @app.get("/cut-orders/{order_id}", tags=["剪单"], summary="查看剪单")
    def get_cut_order(order_id: str, service: Service) -> dict:
        return service.get_cut_order(order_id)

    @app.post("/cut-orders/{order_id}/report", tags=["剪单"],
              summary="凭单回报：已剪 cut 或未动 untouched（首次有效回报为准）")
    def report_cut_order(order_id: str, payload: CutOrderReport, service: Service) -> dict:
        return service.report_cut_order(order_id, payload.roll_id, payload.outcome)

    @app.post("/rolls/{roll_id}/scans", status_code=201, tags=["扫描"],
              summary="扫描登记：登记须保持相连的画格范围")
    def create_scan(roll_id: str, payload: ScanCreate, service: Service) -> dict:
        if payload.roll_id != roll_id:
            raise DomainError(409, "路径中的底片卷与请求体不一致", "scan_roll_mismatch")
        return service.create_scan(payload)

    @app.get("/scans/{scan_id}", tags=["扫描"], summary="查看扫描申请")
    def get_scan(scan_id: str, service: Service) -> dict:
        return service.get_scan(scan_id)

    @app.get("/audit/attempts", tags=["运维"], summary="查看被拒申请及原因（原记录保留）")
    def list_attempts(service: Service, ref: str | None = None) -> dict:
        return {"attempts": service.list_attempts(ref)}

    @app.post("/scans/{scan_id}/complete", tags=["扫描"], summary="扫完销单")
    def complete_scan(scan_id: str, service: Service) -> dict:
        return service.complete_scan(scan_id)

    @app.post("/rolls/{roll_id}/sleeve-loads", status_code=201, tags=["装套"],
              summary="装套：把按实剪边界划出的 3–6 格整条放入槽位，发新凭条")
    def load_sleeve(roll_id: str, payload: SleeveLoadCreate, service: Service) -> dict:
        if payload.roll_id != roll_id:
            raise DomainError(409, "路径中的底片卷与请求体不一致", "sleeve_roll_mismatch")
        return service.load_sleeve(payload)

    @app.post("/sleeve-vouchers/{voucher_id}/moves", status_code=201, tags=["装套"],
              summary="换槽：凭当前凭条换槽，发新凭条；凭条过期或目标槽已占时退回")
    def move_strip(voucher_id: str, payload: SleeveMoveCreate, service: Service) -> dict:
        return service.move_strip(voucher_id, payload)

    @app.get("/sleeve-vouchers/{voucher_id}", tags=["装套"], summary="查看凭条")
    def get_voucher(voucher_id: str, service: Service) -> dict:
        return service.get_voucher(voucher_id)

    @app.get("/sleeve-vouchers/{voucher_id}/strips", tags=["装套"],
             summary="凭（旧）凭条查原格号范围内各片条的现址与待归位状态")
    def find_strips_by_voucher(voucher_id: str, service: Service) -> dict:
        return service.find_strips_by_voucher(voucher_id)

    @app.get("/sleeve-slots", tags=["装套"], summary="槽位总览：在架片条与待核标记")
    def list_slots(service: Service) -> dict:
        return service.list_slots()

    return app


app = create_app(os.environ.get("CUTROLL_DATABASE_PATH"))
