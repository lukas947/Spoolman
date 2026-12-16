"""DYMO rendering/submission behavior without a physical printer."""

# Test doubles deliberately accept arbitrary call signatures and exercise the
# private CUPS boundary directly.
# ruff: noqa: ANN001, ANN002, ANN003, ANN202, S105, SLF001

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from spoolman import dymo
from spoolman.api.v1 import dymo as dymo_api
from spoolman.database.database import get_db_session


@pytest.fixture(autouse=True)
def fresh_process_lock(monkeypatch) -> None:
    """Model a fresh app event loop for every isolated async unit test."""
    monkeypatch.setattr(dymo, "_LOCK", asyncio.Lock())

    async def immediate_render(*_args) -> bytes:
        return b"pdf"

    monkeypatch.setattr(dymo, "_render_pdf_async", immediate_render)


def font(filename: str) -> Path:
    for folder in ("liberation", "truetype/liberation", "truetype/liberation2", "TTF"):
        path = Path("/usr/share/fonts") / folder / filename
        if path.is_file():
            return path
    raise FileNotFoundError(filename)


def config(tmp_path: Path) -> dymo.DymoConfig:
    return dymo.DymoConfig(
        printer_uri="ipp://cups:631/printers/DYMO_400_99010",
        preset="dymo-99010",
        media="w79h252.2",
        allowed_media=("w79h252.2", "w79h252"),
        batch_limit=50,
        qr_base_url="http://spoolman.test:7912",
        timeout_seconds=1,
        font_regular=tmp_path / "regular.ttf",
        font_bold=tmp_path / "bold.ttf",
    )


def records(ids: list[int], kind: dymo.LabelKind = "spool") -> list[dymo.LabelRecord]:
    return [
        dymo.LabelRecord(
            id=record_id,
            kind=kind,
            vendor="Ångström Plast",
            name="Mörkröd — extra long filament name",
            material="PLA+",
            metadata="Purchased 2026-12-01",
        )
        for record_id in ids
    ]


def test_deduplicate_ids_preserves_first_occurrence_order() -> None:
    assert dymo.deduplicate_ids([8, 3, 8, 5, 3]) == [8, 3, 5]


def test_ipps_config_forces_cups_encryption_and_formats_ipv6(tmp_path: Path) -> None:
    current = replace(config(tmp_path), printer_uri="ipps://[2001:db8::1]/printers/secure")
    assert current.host == "[2001:db8::1]:443"
    assert current.queue == "secure"
    assert current.encryption_args == ("-E",)


def test_real_pdf_render_handles_qr_and_swedish_text(tmp_path: Path) -> None:
    rendered = dymo.render_pdf(
        records([7]),
        replace(
            config(tmp_path),
            font_regular=font("LiberationSans-Regular.ttf"),
            font_bold=font("LiberationSans-Bold.ttf"),
        ),
    )
    assert rendered.startswith(b"%PDF-")
    assert len(rendered) > 5_000


def test_twenty_distinct_spools_render_as_twenty_ordered_pages(tmp_path: Path) -> None:
    rendered = dymo.render_pdf(
        records(list(range(101, 121))),
        replace(
            config(tmp_path),
            font_regular=font("LiberationSans-Regular.ttf"),
            font_bold=font("LiberationSans-Bold.ttf"),
        ),
    )
    assert rendered.count(b"/Type /Page\n") == 20
    assert rendered.count(b"/MediaBox [ 0 0 79.37008 252.2835 ]") == 20


def test_custom_40x30_uses_30mm_across_the_roll(tmp_path: Path) -> None:
    current = replace(
        config(tmp_path),
        preset=dymo.CUSTOM_40X30_PRESET,
        font_regular=font("LiberationSans-Regular.ttf"),
        font_bold=font("LiberationSans-Bold.ttf"),
    )
    record = replace(
        records([34])[0],
        vendor="Bambu Lab",
        name="Matte Mandarin Orange (11300)",
        material="PLA",
        material_type="Matte",
        rgb="#F99963",
        td="3.2",
        purchase_date="2025-10-19",
    )
    rendered = dymo.render_pdf([record], current)
    assert rendered.count(b"/MediaBox [ 0 0 85.03937 113.3858 ]") == 1
    assert rendered.count(b"/Type /Page\n") == 1


def test_qr_targets_use_verified_record_routes(tmp_path: Path) -> None:
    current = config(tmp_path)
    assert dymo._qr_url(records([7])[0], current.qr_base_url) == "http://spoolman.test:7912/spool/show/7"
    assert dymo._qr_url(records([4], "filament")[0], current.qr_base_url) == (
        "http://spoolman.test:7912/filament/show/4"
    )


def test_long_swedish_text_is_ellipsized_inside_available_width(tmp_path: Path) -> None:
    current = replace(
        config(tmp_path),
        font_regular=font("LiberationSans-Regular.ttf"),
        font_bold=font("LiberationSans-Bold.ttf"),
    )
    dymo._register_fonts(current)

    class FakeCanvas:
        drawn = ""

        def setFont(self, *_args) -> None:  # noqa: N802
            pass

        def drawString(self, _x, _y, text) -> None:  # noqa: N802
            self.drawn = text

    canvas = FakeCanvas()
    dymo._fit_text(canvas, "Ångström mörkröd " * 20, 0, 0, 80, 8, bold=True)
    assert canvas.drawn.endswith("…")
    assert dymo.pdfmetrics.stringWidth(canvas.drawn, dymo._FONT_BOLD_NAME, dymo._MIN_FONT_SIZE) <= 80


@pytest.mark.parametrize("token", ["", "contains space", "å", "x" * 129])
def test_request_token_validation_rejects_unsafe_values(token: str) -> None:
    with pytest.raises(ValueError, match="request_token"):
        dymo.validate_request_token(token)


@pytest.mark.asyncio
async def test_concurrent_duplicate_token_submits_once_and_persists(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SPOOLMAN_DIR_DATA", str(tmp_path))
    submit_count = 0

    monkeypatch.setattr(dymo, "queue_status", lambda *_: asyncio.sleep(0, result="idle"))

    async def fake_submit(*_args):
        nonlocal submit_count
        submit_count += 1
        await asyncio.sleep(0.01)
        return "accepted", "DYMO_400_99010-42", None

    monkeypatch.setattr(dymo, "_submit_pdf", fake_submit)
    batch = records([9, 4, 12])
    first, second = await asyncio.gather(
        dymo.submit(batch, "same-token", config(tmp_path)),
        dymo.submit(batch, "same-token", config(tmp_path)),
    )

    assert submit_count == 1
    assert first == second
    assert first.ordered_ids == [9, 4, 12]
    assert first.ipp_job_id == "DYMO_400_99010-42"
    assert (tmp_path / "dymo-jobs.json").is_file()

    # A later process would have no in-memory cache; the JSON record alone
    # prevents a resend after an app restart.
    third = await dymo.submit(batch, "same-token", config(tmp_path))
    assert third == first
    assert submit_count == 1


@pytest.mark.asyncio
async def test_token_cannot_be_reused_for_different_selection(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SPOOLMAN_DIR_DATA", str(tmp_path))
    monkeypatch.setattr(dymo, "queue_status", lambda *_: asyncio.sleep(0, result="idle"))
    monkeypatch.setattr(
        dymo,
        "_submit_pdf",
        lambda *_: asyncio.sleep(0, result=("accepted", "queue-1", None)),
    )
    await dymo.submit(records([1]), "fixed-token", config(tmp_path))
    with pytest.raises(ValueError, match="different selection"):
        await dymo.submit(records([2]), "fixed-token", config(tmp_path))


@pytest.mark.asyncio
async def test_timeout_without_reconciliation_is_uncertain(monkeypatch, tmp_path: Path) -> None:
    calls = 0

    async def fake_run(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TimeoutError
        return 0, "not a plist", ""

    monkeypatch.setattr(dymo, "_run", fake_run)
    status, job_id, error = await dymo._submit_pdf(b"pdf", config(tmp_path), "timeout-token")
    assert status == "uncertain"
    assert job_id is None
    assert "timed out" in (error or "")


@pytest.mark.asyncio
async def test_offline_queue_fails_without_automatic_resend(monkeypatch, tmp_path: Path) -> None:
    calls = 0

    async def offline(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        return 1, "", "Unable to connect to CUPS"

    monkeypatch.setattr(dymo, "_run", offline)
    status, job_id, error = await dymo._submit_pdf(b"pdf", config(tmp_path), "offline-token")
    assert (status, job_id) == ("failed", None)
    assert error == "Unable to connect to CUPS"
    assert calls == 1


@pytest.mark.asyncio
async def test_timeout_reconciles_matching_queue_job(monkeypatch, tmp_path: Path) -> None:
    calls = 0

    async def fake_run(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TimeoutError
        title = "spoolman-dymo-" + dymo.hashlib.sha256(b"reconcile-token").hexdigest()[:16]
        return (
            0,
            f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple Computer//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict><key>Tests</key><array><dict>
<key>ResponseAttributes</key><array><dict>
<key>job-id</key><integer>77</integer><key>job-name</key><string>{title}</string>
</dict></array></dict></array></dict></plist>""",
            "",
        )

    monkeypatch.setattr(dymo, "_run", fake_run)
    status, job_id, error = await dymo._submit_pdf(b"pdf", config(tmp_path), "reconcile-token")
    assert (status, job_id, error) == ("accepted", "DYMO_400_99010-77", None)


@pytest.mark.asyncio
async def test_reconcile_ignores_different_job_title(monkeypatch, tmp_path: Path) -> None:
    async def fake_run(*_args, **_kwargs):
        return (
            0,
            """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple Computer//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict><key>Tests</key><array><dict>
<key>ResponseAttributes</key><array><dict>
<key>job-id</key><integer>78</integer><key>job-name</key><string>another-job</string>
</dict></array></dict></array></dict></plist>""",
            "",
        )

    monkeypatch.setattr(dymo, "_run", fake_run)
    assert await dymo._reconcile(config(tmp_path), "wanted-job") is None


@pytest.mark.asyncio
async def test_uncertain_job_is_persisted_before_cups_and_reconciled_on_retry(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SPOOLMAN_DIR_DATA", str(tmp_path))
    monkeypatch.setattr(dymo, "queue_status", lambda *_: asyncio.sleep(0, result="idle"))

    async def crash_after_possible_acceptance(*_args):
        raise RuntimeError("process would have stopped here")

    monkeypatch.setattr(dymo, "_submit_pdf", crash_after_possible_acceptance)
    with pytest.raises(RuntimeError, match="stopped"):
        await dymo.submit(records([6]), "crash-window", config(tmp_path))

    stored = dymo._load_jobs()["crash-window"]
    assert stored.status == "uncertain"
    assert stored.queue_status == "submission-started"

    monkeypatch.setattr(
        dymo,
        "_reconcile",
        lambda *_: asyncio.sleep(0, result="DYMO_400_99010-91"),
    )
    result = await dymo.submit(records([6]), "crash-window", config(tmp_path))
    assert result.status == "accepted"
    assert result.ipp_job_id == "DYMO_400_99010-91"


@pytest.mark.asyncio
async def test_new_token_is_an_explicit_subset_reprint(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SPOOLMAN_DIR_DATA", str(tmp_path))
    submitted: list[list[int]] = []
    monkeypatch.setattr(dymo, "queue_status", lambda *_: asyncio.sleep(0, result="idle"))

    async def fake_submit(_pdf, _config, token):
        submitted.append([1, 3] if token == "subset-token" else [1, 2, 3])
        return "accepted", f"queue-{len(submitted)}", None

    monkeypatch.setattr(dymo, "_submit_pdf", fake_submit)
    await dymo.submit(records([1, 2, 3]), "original-token", config(tmp_path))
    result = await dymo.submit(records([1, 3]), "subset-token", config(tmp_path))
    assert result.ordered_ids == [1, 3]
    assert submitted == [[1, 2, 3], [1, 3]]


@pytest.mark.asyncio
async def test_explicit_reprint_checks_uncertain_original_queue_first(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SPOOLMAN_DIR_DATA", str(tmp_path))
    monkeypatch.setattr(dymo, "queue_status", lambda *_: asyncio.sleep(0, result="idle"))
    submissions: list[str] = []

    async def fake_submit(_pdf, _config, token):
        submissions.append(token)
        if token == "original":
            return "uncertain", None, "timed out"
        return "accepted", "queue-2", None

    reconciliations: list[str] = []

    async def fake_reconcile(_config, title):
        reconciliations.append(title)

    monkeypatch.setattr(dymo, "_submit_pdf", fake_submit)
    monkeypatch.setattr(dymo, "_reconcile", fake_reconcile)
    batch = records([1, 2])
    await dymo.submit(batch, "original", config(tmp_path))
    result = await dymo.submit(batch, "explicit-reprint", config(tmp_path), reprint_of="original")

    assert reconciliations == [dymo._job_title("original")]
    assert submissions == ["original", "explicit-reprint"]
    assert result.reprint_of == "original"
    assert result.status == "accepted"


def test_api_deduplicates_order_and_returns_job_result(monkeypatch, tmp_path: Path) -> None:
    current = config(tmp_path)
    token = "api-token"
    monkeypatch.setattr(dymo, "get_config", lambda: current)
    resolved = records([8, 3, 5])
    resolve_mock = AsyncMock(return_value=resolved)
    monkeypatch.setattr(dymo_api, "_resolve_records", resolve_mock)
    submit_mock = AsyncMock(
        return_value=dymo.StoredJob(
            request_token=token,
            kind="spool",
            ordered_ids=[8, 3, 5],
            status="accepted",
            count=3,
            ipp_job_id="DYMO_400_99010-42",
            queue_status="idle",
            preset="dymo-99010",
            media="w79h252.2",
            created_at="2026-12-13T00:00:00+00:00",
        )
    )
    monkeypatch.setattr(dymo, "submit", submit_mock)

    app = FastAPI()
    app.include_router(dymo_api.router)

    async def fake_db():
        yield object()

    app.dependency_overrides[get_db_session] = fake_db
    with TestClient(app) as client:
        response = client.post(
            "/dymo/print",
            json={"kind": "spool", "ids": [8, 3, 8, 5, 3], "request_token": token},
        )

    assert response.status_code == 200
    assert response.json()["ordered_ids"] == [8, 3, 5]
    assert response.json()["ipp_job_id"] == "DYMO_400_99010-42"
    assert resolve_mock.await_args.args[1] == [8, 3, 5]
    assert [record.id for record in submit_mock.await_args.args[0]] == [8, 3, 5]


def test_api_rejects_invalid_selection_before_submission(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(dymo, "get_config", lambda: config(tmp_path))
    submit_mock = AsyncMock()
    monkeypatch.setattr(dymo, "submit", submit_mock)
    app = FastAPI()
    app.include_router(dymo_api.router)

    async def fake_db():
        yield object()

    app.dependency_overrides[get_db_session] = fake_db

    with TestClient(app) as client:
        response = client.post(
            "/dymo/print",
            json={"kind": "spool", "ids": [1, 0], "request_token": "invalid-selection"},
        )

    assert response.status_code == 422
    submit_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_swatch_temperatures_are_opt_in(monkeypatch) -> None:
    item = dymo_api.filament_db.models.Filament(
        id=4, name="Blå", material="PLA", diameter=1.75, settings_extruder_temp=215, settings_bed_temp=60
    )
    monkeypatch.setattr(dymo_api.filament_db, "get_by_id", AsyncMock(return_value=item))
    request = dymo_api.DymoPrintRequest(kind="filament", ids=[4], request_token="preview")  # noqa: S106
    [plain] = await dymo_api._resolve_records(request, [4], AsyncMock())
    request.include_temperatures = True
    [detailed] = await dymo_api._resolve_records(request, [4], AsyncMock())
    assert plain.nozzle_temp is None
    assert plain.bed_temp is None
    assert detailed == replace(plain, nozzle_temp=215, bed_temp=60)


def test_filament_swatch_batch(monkeypatch, tmp_path: Path) -> None:
    current = replace(
        config(tmp_path),
        preset=dymo.CUSTOM_40X30_PRESET,
        media="Custom.30x40mm",
        font_regular=font("LiberationSans-Regular.ttf"),
        font_bold=font("LiberationSans-Bold.ttf"),
    )
    urls = []
    draw = dymo._draw_qr

    def capture(canvas, url, *args) -> None:
        urls.append(url)
        draw(canvas, url, *args)

    monkeypatch.setattr(dymo, "_draw_qr", capture)
    batch = records(dymo.deduplicate_ids([8, 2, 8, 4]), "filament")
    batch[0] = replace(batch[0], nozzle_temp=215, bed_temp=60, rgb="#0022FF")
    rendered = dymo.render_pdf(batch, current)
    assert rendered.count(b"/MediaBox [ 0 0 85.03937 113.3858 ]") == len(batch)
    assert urls == [f"{current.qr_base_url}/filament/show/{i}" for i in (8, 2, 4)]
