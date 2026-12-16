"""Server-side DYMO label rendering, durable request coalescing and CUPS submission."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import os
import plistlib
import re
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import unquote, urlparse

import qrcode
from reportlab.lib.colors import black
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

from spoolman import env

logger = logging.getLogger(__name__)

LabelKind = Literal["spool", "filament"]
JobStatus = Literal["accepted", "failed", "uncertain"]

CUSTOM_40X30_PRESET = "custom-40x30"

PRESETS = {
    CUSTOM_40X30_PRESET: {"width_mm": 40.0, "height_mm": 30.0, "description": "Custom 40 x 30 mm"},
    "dymo-99010": {"width_mm": 89.0, "height_mm": 28.0, "description": "DYMO 99010 / S0722370"},
    "dymo-11352": {"width_mm": 54.0, "height_mm": 25.0, "description": "DYMO 11352 (unvalidated)"},
}

_TOKEN_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_JOB_ID_RE = re.compile(r"request id is\s+(\S+)", re.IGNORECASE)
_FONT_NAME = "SpoolmanDejaVu"
_FONT_BOLD_NAME = "SpoolmanDejaVu-Bold"
_FONT_REGISTERED = False
_LOCK = asyncio.Lock()
_MIN_FONT_SIZE = 5
_COMPACT_WIDTH_MM = 70
_GET_JOBS_TEST = """{
    NAME "Get all DYMO jobs for idempotency reconciliation"
    VERSION 2.0
    OPERATION Get-Jobs
    GROUP operation-attributes-tag
    ATTR charset attributes-charset utf-8
    ATTR naturalLanguage attributes-natural-language en
    ATTR uri printer-uri $uri
    ATTR keyword which-jobs all
    ATTR keyword requested-attributes job-id,job-name
    STATUS successful-ok
}
"""


@dataclass(frozen=True)
class DymoConfig:
    """Validated printer configuration sourced from environment variables."""

    printer_uri: str | None
    preset: str
    media: str
    allowed_media: tuple[str, ...]
    batch_limit: int
    qr_base_url: str
    timeout_seconds: float
    font_regular: Path
    font_bold: Path

    @property
    def enabled(self) -> bool:
        """Whether direct printing has a destination."""
        return bool(self.printer_uri)

    @property
    def host(self) -> str:
        """Return the CUPS server authority accepted by command-line clients."""
        if not self.printer_uri:
            raise ValueError("DYMO printer is not configured.")
        parsed = urlparse(self.printer_uri)
        default_port = 443 if parsed.scheme == "ipps" else 631
        hostname = parsed.hostname or ""
        if ":" in hostname:
            hostname = f"[{hostname}]"
        return f"{hostname}:{parsed.port or default_port}"

    @property
    def encryption_args(self) -> tuple[str, ...]:
        """Return the CUPS CLI flag required by an ipps destination."""
        if not self.printer_uri:
            return ()
        return ("-E",) if urlparse(self.printer_uri).scheme == "ipps" else ()

    @property
    def queue(self) -> str:
        """Return the single printer queue encoded in the configured URI."""
        if not self.printer_uri:
            raise ValueError("DYMO printer is not configured.")
        parsed = urlparse(self.printer_uri)
        marker = "/printers/"
        if marker not in parsed.path:
            raise ValueError("SPOOLMAN_DYMO_PRINTER_URI must end in /printers/<queue>.")
        queue = unquote(parsed.path.split(marker, 1)[1]).strip("/")
        if not queue or "/" in queue:
            raise ValueError("SPOOLMAN_DYMO_PRINTER_URI contains an invalid queue name.")
        return queue


@dataclass(frozen=True)
class LabelRecord:
    """The small, server-resolved record projection needed by the fixed label renderer."""

    id: int
    kind: LabelKind
    vendor: str
    name: str
    material: str
    metadata: str = ""
    material_type: str = ""
    rgb: str = ""
    td: str = ""
    purchase_date: str = ""
    nozzle_temp: int | None = None
    bed_temp: int | None = None


@dataclass
class StoredJob:
    """Durable result for one idempotency token."""

    request_token: str
    kind: LabelKind
    ordered_ids: list[int]
    status: JobStatus
    count: int
    ipp_job_id: str | None
    queue_status: str
    preset: str
    media: str
    created_at: str
    error: str | None = None
    reprint_of: str | None = None


def _positive_int(name: str, default: int) -> int:
    raw = os.getenv(name, str(default))
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer.") from exc
    if value < 1:
        raise ValueError(f"{name} must be at least 1.")
    return value


def get_config() -> DymoConfig:
    """Read and validate DYMO configuration without caching deployment state."""
    printer_uri = os.getenv("SPOOLMAN_DYMO_PRINTER_URI") or None
    if printer_uri:
        parsed = urlparse(printer_uri)
        if parsed.scheme not in {"ipp", "ipps"} or not parsed.hostname:
            raise ValueError("SPOOLMAN_DYMO_PRINTER_URI must be an ipp:// or ipps:// URI.")
    preset = os.getenv("SPOOLMAN_DYMO_PRESET", "dymo-99010")
    if preset not in PRESETS:
        raise ValueError(f"SPOOLMAN_DYMO_PRESET must be one of: {', '.join(PRESETS)}.")
    allowed_media = tuple(
        item.strip()
        for item in os.getenv("SPOOLMAN_DYMO_ALLOWED_MEDIA", "w79h252.2,w79h252,w72h154").split(",")
        if item.strip()
    )
    media = os.getenv("SPOOLMAN_DYMO_MEDIA", allowed_media[0] if allowed_media else "")
    if not allowed_media or media not in allowed_media:
        raise ValueError("SPOOLMAN_DYMO_MEDIA must be present in SPOOLMAN_DYMO_ALLOWED_MEDIA.")
    timeout_raw = os.getenv("SPOOLMAN_DYMO_TIMEOUT_SECONDS", "20")
    try:
        timeout = float(timeout_raw)
    except ValueError as exc:
        raise ValueError("SPOOLMAN_DYMO_TIMEOUT_SECONDS must be numeric.") from exc
    if timeout <= 0:
        raise ValueError("SPOOLMAN_DYMO_TIMEOUT_SECONDS must be positive.")
    base_url = os.getenv("SPOOLMAN_DYMO_QR_BASE_URL", "").rstrip("/")
    if printer_uri and not base_url:
        raise ValueError("SPOOLMAN_DYMO_QR_BASE_URL is required when DYMO printing is enabled.")
    regular = Path(os.getenv("SPOOLMAN_DYMO_FONT_REGULAR", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"))
    bold = Path(os.getenv("SPOOLMAN_DYMO_FONT_BOLD", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"))
    config = DymoConfig(
        printer_uri=printer_uri,
        preset=preset,
        media=media,
        allowed_media=allowed_media,
        batch_limit=_positive_int("SPOOLMAN_DYMO_BATCH_LIMIT", 50),
        qr_base_url=base_url,
        timeout_seconds=timeout,
        font_regular=regular,
        font_bold=bold,
    )
    if printer_uri:
        # Exercise path/queue validation eagerly so the UI never advertises a bad destination.
        _ = config.queue
    return config


def validate_request_token(token: str) -> None:
    """Reject unsafe or unbounded values before using a token in job metadata."""
    if not _TOKEN_RE.fullmatch(token):
        raise ValueError("request_token must be 1-128 ASCII letters, digits, or ._:- characters.")


def deduplicate_ids(ids: list[int]) -> list[int]:
    """Deduplicate record IDs while retaining the user's exact first-occurrence order."""
    return list(dict.fromkeys(ids))


def _state_path() -> Path:
    return env.get_data_dir() / "dymo-jobs.json"


def _load_jobs() -> dict[str, StoredJob]:
    path = _state_path()
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return {token: StoredJob(**job) for token, job in payload.get("jobs", {}).items()}
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
        logger.exception("Cannot read DYMO job state %s", path)
        raise RuntimeError("The persisted DYMO job state is unreadable; refusing a possible duplicate print.") from exc


def _save_jobs(jobs: dict[str, StoredJob]) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": 1, "jobs": {token: asdict(job) for token, job in jobs.items()}}
    fd, pending_name = tempfile.mkstemp(prefix=".dymo-jobs-", suffix=".json", dir=path.parent)
    pending = Path(pending_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)


def _register_fonts(config: DymoConfig) -> None:
    global _FONT_REGISTERED  # noqa: PLW0603
    if _FONT_REGISTERED:
        return
    if not config.font_regular.is_file() or not config.font_bold.is_file():
        raise RuntimeError("Configured DYMO DejaVu font files are missing.")
    pdfmetrics.registerFont(TTFont(_FONT_NAME, config.font_regular))
    pdfmetrics.registerFont(TTFont(_FONT_BOLD_NAME, config.font_bold))
    _FONT_REGISTERED = True


def _qr_url(record: LabelRecord, base_url: str) -> str:
    route = "spool" if record.kind == "spool" else "filament"
    return f"{base_url}/{route}/show/{record.id}"


def _fit_text(
    canvas: Canvas,
    text: str,
    x: float,
    y: float,
    max_width: float,
    size: float,
    *,
    bold: bool = False,
) -> None:
    font = _FONT_BOLD_NAME if bold else _FONT_NAME
    while size > _MIN_FONT_SIZE and pdfmetrics.stringWidth(text, font, size) > max_width:
        size -= 0.5
    if pdfmetrics.stringWidth(text, font, size) > max_width:
        suffix = "…"
        while text and pdfmetrics.stringWidth(text + suffix, font, size) > max_width:
            text = text[:-1]
        text += suffix
    canvas.setFont(font, size)
    canvas.drawString(x, y, text)


def _draw_qr(canvas: Canvas, url: str, qr_x: float, qr_y: float, qr_size: float) -> None:
    # Draw square modules directly in the PDF, including the four-module quiet
    # zone in the matrix dimensions. CUPS rasterizes the page once for the head.
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_H, border=4)
    qr.add_data(url)
    qr.make(fit=True)
    matrix = qr.get_matrix()
    step = qr_size / len(matrix)
    modules = canvas.beginPath()
    for row_index, row in enumerate(reversed(matrix)):
        for column_index, dark in enumerate(row):
            if dark:
                modules.rect(qr_x + column_index * step, qr_y + row_index * step, step, step)
    canvas.setFillColor(black)
    canvas.drawPath(modules, fill=1, stroke=0)


def _draw_swatch(canvas: Canvas, record: LabelRecord, config: DymoConfig) -> None:
    # Full-width headings above a 16 mm QR including its four-module quiet zone.
    _draw_qr(canvas, _qr_url(record, config.qr_base_url), 22 * mm, 3 * mm, 16 * mm)
    color = record.name.removeprefix(f"{record.material_type} ") if record.material_type else record.name
    material = " · ".join(filter(None, (record.material, record.material_type)))
    x = 5 * mm
    _fit_text(canvas, record.vendor or "Unknown brand", x, 24.5 * mm, 33 * mm, 9, bold=True)
    _fit_text(canvas, color or record.rgb or "Unknown color", x, 20 * mm, 33 * mm, 10, bold=True)
    lines = [material or "Unknown material"]
    if color and record.rgb:
        lines.append(record.rgb)
    if record.nozzle_temp:
        lines.append(f"Nozzle {record.nozzle_temp} °C")
    if record.bed_temp:
        lines.append(f"Bed {record.bed_temp} °C")
    lines.append(f"#{record.id}")
    for index, line in enumerate(lines):
        _fit_text(canvas, line, x, (16 - 3 * index) * mm, 17 * mm, 7.5 if index == 0 else 6.5, bold=index == 0)


def _draw_custom_40x30(canvas: Canvas, record: LabelRecord) -> None:
    color = record.name.removeprefix(f"{record.material_type} ") if record.material_type else record.name
    lines = (
        record.vendor or "Unknown brand",
        " · ".join(filter(None, (record.material, record.material_type))) or "Unknown material",
        color or "Unknown color",
        f"RGB {record.rgb or '—'}",
        f"TD {record.td or '—'}",
        f"Purchased {record.purchase_date or '—'}",
    )
    canvas.setFillColor(black)
    for index, line in enumerate(lines):
        _fit_text(canvas, line, 5 * mm, (24.5 - index * 3.8) * mm, 33 * mm, 9.5 if index == 0 else 8, bold=index == 0)


def _draw_page(canvas: Canvas, record: LabelRecord, config: DymoConfig, width_mm: float, height_mm: float) -> None:
    width = width_mm * mm
    height = height_mm * mm
    compact = width_mm < _COMPACT_WIDTH_MM
    # Leave extra clearance on the left after the physical 99010 test clipped
    # the first characters.
    margin = (2.2 if compact else 8) * mm
    qr_size = (20 if compact else 23) * mm
    qr_x = width - 2.2 * mm - qr_size
    qr_y = (height - qr_size) / 2
    available = qr_x - 2 * mm - margin

    _draw_qr(canvas, _qr_url(record, config.qr_base_url), qr_x, qr_y, qr_size)

    id_text = f"#{record.id}" if record.kind == "spool" else f"FILAMENT #{record.id}"
    _fit_text(canvas, id_text, margin, height - 8.5 * mm, available, 20 if not compact else 13, bold=True)

    title = " · ".join(part for part in (record.vendor, record.name) if part) or "Unnamed filament"
    _fit_text(canvas, title, margin, height - 14.2 * mm, available, 8.5 if not compact else 7.2, bold=True)
    material = record.material or "Material not set"
    _fit_text(canvas, material, margin, height - 18.3 * mm, available, 7.5 if not compact else 6.5)

    if record.metadata:
        _fit_text(canvas, record.metadata, margin, height - 23 * mm, available, 7.5 if not compact else 6.5)


def render_pdf(records: list[LabelRecord], config: DymoConfig) -> bytes:
    """Render one exact-size PDF page per record, in the supplied order."""
    if not records:
        raise ValueError("At least one record is required.")
    _register_fonts(config)
    preset = PRESETS[config.preset]
    # The DYMO PPD exposes roll media as portrait (e.g. 99010 is 79x252 pt),
    # even though a label is read landscape. Match that page orientation exactly
    # and rotate only the logical drawing coordinate system.
    size = (preset["height_mm"] * mm, preset["width_mm"] * mm)
    output = io.BytesIO()
    canvas = Canvas(output, pagesize=size, pageCompression=1, invariant=1)
    canvas.setTitle("Spoolman DYMO batch")
    for record in records:
        canvas.saveState()
        canvas.translate(preset["height_mm"] * mm, 0)
        canvas.rotate(90)
        if config.preset == CUSTOM_40X30_PRESET:
            if record.kind == "filament":
                _draw_swatch(canvas, record, config)
            else:
                _draw_custom_40x30(canvas, record)
        else:
            _draw_page(canvas, record, config, preset["width_mm"], preset["height_mm"])
        canvas.restoreState()
        canvas.showPage()
    canvas.save()
    return output.getvalue()


async def _render_pdf_async(records: list[LabelRecord], config: DymoConfig) -> bytes:
    """Keep CPU-heavy PDF/font work off the API event loop."""
    return await asyncio.to_thread(render_pdf, records, config)


async def _run(*args: str, timeout: float) -> tuple[int, str, str]:
    process = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except TimeoutError:
        process.kill()
        await process.communicate()
        raise
    return process.returncode or 0, stdout.decode(errors="replace").strip(), stderr.decode(errors="replace").strip()


async def queue_status(config: DymoConfig) -> str:
    """Return a compact CUPS queue state without exposing connection details."""
    if not config.enabled:
        return "not-configured"
    try:
        code, stdout, stderr = await _run(
            "lpstat",
            *config.encryption_args,
            "-h",
            config.host,
            "-p",
            config.queue,
            timeout=min(config.timeout_seconds, 5),
        )
    except (TimeoutError, OSError):
        return "unreachable"
    if code != 0:
        return f"unavailable: {(stderr or stdout)[:180]}"
    return stdout[:240] or "available"


async def _reconcile(config: DymoConfig, title: str) -> str | None:
    """Find a possibly accepted timed-out job by its unique CUPS title."""
    if not config.printer_uri:
        return None
    # lpstat asks CUPS for job-name but deliberately omits it from both its
    # normal and long output. Query Get-Jobs directly with ipptool so a timeout
    # can be reconciled against the exact hashed title before any resend.
    with tempfile.NamedTemporaryFile(mode="w", prefix="spoolman-dymo-jobs-", suffix=".test") as test:
        test.write(_GET_JOBS_TEST)
        test.flush()
        try:
            code, stdout, _ = await _run(
                "ipptool",
                "-X",
                "-T",
                "5",
                config.printer_uri,
                test.name,
                timeout=5,
            )
        except (TimeoutError, OSError):
            return None
    if code != 0:
        return None
    try:
        report = plistlib.loads(stdout.encode())
    except (plistlib.InvalidFileException, ValueError):
        logger.warning("Cannot parse ipptool job history while reconciling %s", title)
        return None
    for test_result in report.get("Tests", []):
        for attributes in test_result.get("ResponseAttributes", []):
            if attributes.get("job-name") == title and isinstance(attributes.get("job-id"), int):
                return f"{config.queue}-{attributes['job-id']}"
    return None


def _job_title(token: str) -> str:
    """Return the stable, non-secret CUPS title used for queue reconciliation."""
    digest = hashlib.sha256(token.encode()).hexdigest()[:16]
    return f"spoolman-dymo-{digest}"


async def _refresh_uncertain_job(
    jobs: dict[str, StoredJob],
    job: StoredJob,
    config: DymoConfig,
) -> None:
    """Reconcile and persist an uncertain job without ever resubmitting it."""
    if job.status != "uncertain":
        return
    reconciled = await _reconcile(config, _job_title(job.request_token))
    if reconciled:
        job.status = "accepted"
        job.ipp_job_id = reconciled
        job.error = None
    job.queue_status = await queue_status(config)
    _save_jobs(jobs)


async def _submit_pdf(pdf: bytes, config: DymoConfig, token: str) -> tuple[JobStatus, str | None, str | None]:
    title = _job_title(token)
    with tempfile.NamedTemporaryFile(prefix="spoolman-dymo-", suffix=".pdf") as handle:
        handle.write(pdf)
        handle.flush()
        args = (
            "lp",
            *config.encryption_args,
            "-h",
            config.host,
            "-d",
            config.queue,
            "-t",
            title,
            "-n",
            "1",
            "-o",
            f"media={config.media}",
            "-o",
            "fit-to-page=false",
            "-o",
            "scaling=100",
            handle.name,
        )
        try:
            code, stdout, stderr = await _run(*args, timeout=config.timeout_seconds)
        except TimeoutError:
            reconciled = await _reconcile(config, title)
            if reconciled:
                return "accepted", reconciled, None
            return "uncertain", None, "IPP submission timed out; queue reconciliation found no matching job."
        except OSError as exc:
            return "failed", None, f"CUPS client could not start: {exc}"
    if code != 0:
        return "failed", None, (stderr or stdout or "CUPS rejected the job")[:500]
    match = _JOB_ID_RE.search(stdout)
    return "accepted", match.group(1) if match else None, None


async def submit(
    records: list[LabelRecord],
    request_token: str,
    config: DymoConfig,
    *,
    reprint_of: str | None = None,
) -> StoredJob:
    """Coalesce a token durably and submit at most one CUPS job for it.

    An uncertain record is written before the process can reach CUPS. This errs
    on the safe side if the app dies in the small window around submission: the
    same token will reconcile the queue, but will never silently print twice.
    """
    validate_request_token(request_token)
    if reprint_of is not None:
        validate_request_token(reprint_of)
    ordered_ids = [record.id for record in records]
    kind = records[0].kind
    async with _LOCK:
        jobs = _load_jobs()
        existing = jobs.get(request_token)
        if existing:
            if existing.kind != kind or existing.ordered_ids != ordered_ids:
                raise ValueError("request_token was already used for a different selection.")
            await _refresh_uncertain_job(jobs, existing, config)
            return existing

        if reprint_of is not None:
            original = jobs.get(reprint_of)
            if original is None:
                raise ValueError("reprint_of does not identify a stored DYMO job.")
            if original.kind != kind or original.ordered_ids != ordered_ids:
                raise ValueError("reprint_of must identify the same ordered selection.")
            # The user explicitly requested a reprint, but we still inspect
            # CUPS first and update the old audit record before resubmitting.
            await _refresh_uncertain_job(jobs, original, config)

        # Rendering cannot reach the printer, so a failure remains safe to retry
        # with the same token and should not create a durable job record.
        pdf = await _render_pdf_async(records, config)
        created_at = datetime.now(timezone.utc).isoformat()
        result = StoredJob(
            request_token=request_token,
            kind=kind,
            ordered_ids=ordered_ids,
            status="uncertain",
            count=len(records),
            ipp_job_id=None,
            queue_status="submission-started",
            preset=config.preset,
            media=config.media,
            created_at=created_at,
            error="Submission started; reconcile the CUPS queue before any resend.",
            reprint_of=reprint_of,
        )
        jobs[request_token] = result
        _save_jobs(jobs)

        status, job_id, error = await _submit_pdf(pdf, config, request_token)
        result.status = status
        result.ipp_job_id = job_id
        result.queue_status = await queue_status(config)
        result.error = error
        _save_jobs(jobs)
        return result
