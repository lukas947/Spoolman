"""DYMO batch-print API."""

import json
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from spoolman import dymo
from spoolman.database import filament as filament_db
from spoolman.database import spool as spool_db
from spoolman.database.database import get_db_session
from spoolman.database.models import FilamentField, SpoolField
from spoolman.exceptions import ItemNotFoundError

router = APIRouter(prefix="/dymo", tags=["dymo"])


class DymoPrintRequest(BaseModel):
    """A complete ordered batch; data is intentionally resolved again on the server."""

    kind: Literal["spool", "filament"]
    include_temperatures: bool = False
    ids: list[int] = Field(min_length=1)
    request_token: str = Field(min_length=1, max_length=128)
    reprint_of: str | None = Field(default=None, min_length=1, max_length=128)

    @field_validator("ids")
    @classmethod
    def positive_ids(cls, value: list[int]) -> list[int]:
        """Require real persisted record IDs."""
        if any(record_id < 1 for record_id in value):
            raise ValueError("All record IDs must be positive.")
        return value


class DymoConfigResponse(BaseModel):
    enabled: bool
    preset: str
    preset_description: str
    width_mm: float
    height_mm: float
    media: str
    allowed_media: list[str]
    batch_limit: int
    qr_base_url: str
    queue_status: str


class DymoPrintResponse(BaseModel):
    request_token: str
    kind: Literal["spool", "filament"]
    ordered_ids: list[int]
    status: Literal["accepted", "failed", "uncertain"]
    count: int
    ipp_job_id: str | None
    queue_status: str
    preset: str
    media: str
    created_at: str
    error: str | None


def _config() -> dymo.DymoConfig:
    try:
        return dymo.get_config()
    except ValueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/config")
async def config() -> DymoConfigResponse:
    """Return non-secret printer capabilities for UI enablement and review."""
    current = _config()
    preset = dymo.PRESETS[current.preset]
    return DymoConfigResponse(
        enabled=current.enabled,
        preset=current.preset,
        preset_description=str(preset["description"]),
        width_mm=float(preset["width_mm"]),
        height_mm=float(preset["height_mm"]),
        media=current.media,
        allowed_media=list(current.allowed_media),
        batch_limit=current.batch_limit,
        qr_base_url=current.qr_base_url,
        queue_status=await dymo.queue_status(current),
    )


def _extra_value(fields: list[SpoolField] | list[FilamentField], key: str) -> object:
    for field in fields:
        if field.key == key:
            try:
                return json.loads(field.value)
            except ValueError:
                return None
    return None


async def _resolve_records(
    request: DymoPrintRequest,
    ordered_ids: list[int],
    db: AsyncSession,
) -> list[dymo.LabelRecord]:
    records: list[dymo.LabelRecord] = []
    try:
        for record_id in ordered_ids:
            details: list[str] = []
            purchase_date = None
            if request.kind == "spool":
                spool = await spool_db.get_by_id(db, record_id)
                item = spool.filament
                purchase_date = _extra_value(spool.extra, "purchase_date")
                if isinstance(purchase_date, str) and purchase_date.strip():
                    details.append(f"Purchased {purchase_date.strip()}")
                elif spool.first_used:
                    details.append(f"First used {spool.first_used.date().isoformat()}")
                else:
                    details.append(f"Added {spool.registered.date().isoformat()}")
            else:
                item = await filament_db.get_by_id(db, record_id)
            factor = _extra_value(item.extra, "translucency_factor")
            if type(factor) in (int, float):
                details.append(f"Translucency {factor:g}")
            elif _extra_value(item.extra, "translucent") is True:
                details.append("Translucent")
            elif not details:
                details.append(f"{item.diameter:g} mm")
            material_type = _extra_value(item.extra, "material_type")
            palette = _extra_value(item.extra, "source_palette")
            colors = item.multi_color_hexes or item.color_hex
            rgb = ", ".join(f"#{color.strip().lstrip('#')}" for color in colors.split(",")) if colors else ""
            if not rgb and isinstance(palette, str):
                rgb = palette
            records.append(
                dymo.LabelRecord(
                    id=record_id,
                    kind=request.kind,
                    vendor=item.vendor.name if item.vendor else "",
                    name=item.name or "",
                    material=item.material or "",
                    metadata=" · ".join(details),
                    material_type=material_type if isinstance(material_type, str) else "",
                    rgb=rgb,
                    nozzle_temp=item.settings_extruder_temp if request.include_temperatures else None,
                    bed_temp=item.settings_bed_temp if request.include_temperatures else None,
                    td=f"{factor:g}" if type(factor) in (int, float) else "",
                    purchase_date=purchase_date.strip() if isinstance(purchase_date, str) else "",
                )
            )
    except ItemNotFoundError as exc:
        # No job has been persisted or submitted yet: the whole selection is atomic.
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return records


@router.post("/print")
async def print_batch(
    request: DymoPrintRequest,
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> DymoPrintResponse:
    """Validate, render and submit one CUPS job containing one page per distinct ID."""
    current = _config()
    if not current.enabled:
        raise HTTPException(status_code=503, detail="DYMO printing is not configured.")
    try:
        dymo.validate_request_token(request.request_token)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    ordered_ids = dymo.deduplicate_ids(request.ids)
    if len(ordered_ids) > current.batch_limit:
        raise HTTPException(status_code=413, detail=f"Batch exceeds configured limit of {current.batch_limit} labels.")
    records = await _resolve_records(request, ordered_ids, db)
    try:
        result = await dymo.submit(records, request.request_token, current, reprint_of=request.reprint_of)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return DymoPrintResponse(**vars(result))
