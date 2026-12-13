"""Exercise the production download, parser, and retained-rate handling."""

from datetime import UTC, date, datetime
from decimal import Decimal
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from custom_components.hvac_manager import coordinator
from custom_components.hvac_manager.nicor import PDF_LIMIT, seed_components


def distribution_pdf():
    writer = PdfWriter()
    page = writer.add_blank_page(600, 800)
    name = NameObject
    page[name("/Resources")] = DictionaryObject(
        {
            name("/Font"): DictionaryObject(
                {
                    name("/F1"): DictionaryObject(
                        {
                            name("/Type"): name("/Font"),
                            name("/Subtype"): name("/Type1"),
                            name("/BaseFont"): name("/Helvetica"),
                            name("/Encoding"): name("/WinAnsiEncoding"),
                        }
                    )
                }
            )
        }
    )
    content = DecodedStreamObject()
    content.set_data(
        rb"BT /F1 12 Tf 20 700 Td (Rate 1 Residential Service Distribution Charge 34.59\242 per therm Filed with the Illinois Commerce Commission Effective November 16, 2026) Tj ET"
    )
    page[name("/Contents")] = writer._add_object(content)
    buffer = BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


async def test_download_through_eof_and_keep_rates_on_failure(monkeypatch):
    valid = distribution_pdf()
    documents = [
        (valid[:-6], valid[-6:]),
        (b"x" * PDF_LIMIT, b"x"),
        (valid[:-6],),
        (b"%PDF-1.7\ninvalid\n%%EOF\n",),
    ]

    def request(_url):
        async def chunks(_size):
            for chunk in documents.pop(0):
                yield chunk

        context = MagicMock()
        context.__aenter__.return_value = SimpleNamespace(
            status=200,
            raise_for_status=Mock(),
            content=SimpleNamespace(iter_chunked=chunks),
        )
        return context

    async def executor(fn, *args):
        return fn(*args)

    monkeypatch.setattr(coordinator, "DOCUMENTS", {"distribution": "nicor-rate-1.pdf"})
    monkeypatch.setattr(
        coordinator, "async_get_clientsession", lambda _: SimpleNamespace(get=request)
    )
    issue_created, issue_deleted = Mock(), Mock()
    monkeypatch.setattr(coordinator.ir, "async_create_issue", issue_created)
    monkeypatch.setattr(coordinator.ir, "async_delete_issue", issue_deleted)
    manager = SimpleNamespace(
        hass=SimpleNamespace(async_add_executor_job=executor),
        gas_versions=seed_components(),
        gas_failures={"distribution"},
        refresh=Mock(),
        save_rates=AsyncMock(),
    )
    now = datetime(2026, 11, 14, tzinfo=UTC)
    await coordinator.Manager.update_gas(manager, now)
    assert len(manager.gas_versions) == len(seed_components())
    accepted = next(
        r
        for r in manager.gas_versions
        if r.component == "distribution" and r.retrieved_at == now
    )
    assert accepted.rate == Decimal(".3459")
    assert accepted.effective_from == date(2026, 11, 16)
    assert manager.gas_failures == set()
    assert issue_deleted.call_count == 1
    saved = manager.gas_versions
    for _ in range(3):
        await coordinator.Manager.update_gas(manager, now)
        assert manager.gas_versions == saved
        assert manager.gas_failures == {"distribution"}
        assert issue_deleted.call_count == 1
    assert issue_created.call_count == 3
    assert all(
        call.args[-1] == "nicor_distribution" for call in issue_created.call_args_list
    )
