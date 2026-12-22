"""Document adapter: the chat-attachment spreadsheet renderer as a plugin.

`app.services.chat_attachments.spreadsheet_text` is a pure function of (bytes, media type,
character cap): it renders CSV/TSV/.xlsx as the tab-separated text Claude receives for an
attached spreadsheet. It is wrapped unchanged; the plugin adds the library's .xlsx archive guard
in front of it (macro, zip-bomb, DTD and sheet-count refusals) because openpyxl is otherwise
handed the bytes directly. Typed tables come from data.csv.parse / data.excel.parse instead."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field

from app.plugins.contract import Category, PluginContext, Strict
from app.plugins.library.common import fail, guard_xlsx, make
from app.plugins.library.ingestion import decode_base64
from app.plugins.library.types import INGEST, MAX_XLSX_BYTES
from app.services.chat_attachments import AttachmentError, spreadsheet_text

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class SpreadsheetTextInput(Strict):
    content_base64: str = Field(max_length=MAX_XLSX_BYTES * 4 // 3 + 64)
    media_type: Literal[
        "text/csv",
        "text/tab-separated-values",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ]


class SpreadsheetTextConfig(Strict):
    max_chars: int = Field(default=100_000, ge=100, le=1_000_000)


class SpreadsheetTextOutput(Strict):
    text: str
    rows: int


def spreadsheet_to_text(
    ctx: PluginContext, inp: SpreadsheetTextInput, cfg: SpreadsheetTextConfig
) -> SpreadsheetTextOutput:
    data = decode_base64(inp.content_base64, MAX_XLSX_BYTES)
    if inp.media_type == XLSX:
        guard_xlsx(data)
    elif b"\x00" in data:
        fail("binary_content", "text tables cannot contain NUL bytes")
    try:
        text, rows = spreadsheet_text(data, inp.media_type, cfg.max_chars)
    except AttachmentError as exc:
        fail(exc.code, exc.message)
    return SpreadsheetTextOutput(text=text, rows=rows)


def plugins() -> list[Any]:
    return [
        make(
            plugin_id="document.spreadsheet.text",
            name="Spreadsheet to text",
            description="Render a CSV, TSV or .xlsx file (base64) as tab-separated text, one "
            "section per sheet, cut at max_chars: exactly what an AI chat attachment sends.",
            category=Category.ingestion,
            capabilities={"document.extract.text"},
            input_model=SpreadsheetTextInput,
            config_model=SpreadsheetTextConfig,
            output_model=SpreadsheetTextOutput,
            handler=spreadsheet_to_text,
            limits=INGEST,
            wraps="app.services.chat_attachments:spreadsheet_text",
            deps=(("openpyxl", ">=3.1,<4"),),
            tests=("test_document_spreadsheet_text",),
            tags={"document"},
        ),
    ]
