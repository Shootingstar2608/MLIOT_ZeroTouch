"""Owner C: specialized, task-scoped data tools."""
from ..contracts import ToolContext, ToolResult, ToolSpec
from .exports import write_output
from .operations import OPERATION_FIELDS, run_operation
from .spreadsheets import inspect_workbook

_PATH = {"type": "string", "minLength": 1, "maxLength": 4096}


def _object(properties: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": properties, "required": required,
            "additionalProperties": False}


def build_tools(ctx: ToolContext) -> list[ToolSpec]:
    """Registration is side-effect-free; all work happens via the task context."""
    async def inspect(args: dict) -> ToolResult:
        return ToolResult(True, await inspect_workbook(ctx, **args))

    async def write(args: dict) -> ToolResult:
        return ToolResult(True, await write_output(ctx, **args))

    async def operation(args: dict) -> ToolResult:
        return ToolResult(True, await run_operation(ctx, **args))

    return [
        ToolSpec(
            "file_inspect_workbook",
            "Inspect an XLSX inside the task without modifying it. Returns sheets, "
            "dimensions, bounded values/types/formats and merged cell information. "
            "Chart sheets return metadata. Use sheet and cell_range (A1:B10) for a worksheet "
            "preview. Formula cells return their formula text. Respect the task's permitted inputs.",
            _object({"path": _PATH, "sheet": {"type": "string", "minLength": 1},
                     "cell_range": {"type": "string", "minLength": 1, "maxLength": 32},
                     "max_rows": {"type": "integer", "minimum": 1, "maximum": 50},
                     "max_columns": {"type": "integer", "minimum": 1, "maximum": 30}},
                    ["path"]), inspect, timeout_sec=35.0),
        ToolSpec(
            "file_write_output",
            "Write and reopen a JSON, CSV or XLSX file under /app/output; never edit "
            "source inputs. JSON data is the output object itself. CSV data has "
            "headers:[strings], rows:[[scalar or null]], optional delimiter and "
            "encoding (utf-8 or utf-8-sig). XLSX data has updates:[{sheet,cell,value,"
            "formula?:boolean}], optional source_path (template), or sheets:[names] "
            "for creation. Omit formula or set false for literal strings; true for "
            "intentional formulas. Existing sheets are preserved when using source_path. "
            "Verify task-specific requirements separately; use shell for large transforms.",
            _object({"path": _PATH, "format_name": {"type": "string",
                                                    "enum": ["json", "csv", "xlsx"]},
                     "data": {"type": "object"}}, ["path", "format_name", "data"]),
            write, timeout_sec=35.0),
        ToolSpec(
            "file_run_operation",
            "Inspect/list/read/copy files, read UTF-8 text or gzip logs, write UTF-8 "
            "config/text, or inspect and selectively extract ZIP/TAR archives. "
            "All operations require arguments.path. inspect_file optionally sha256; "
            "list_files optionally limit, recursive; read_text/inspect_config optionally "
            "max_chars, offset; write_text requires text; copy_file requires destination; "
            "inspect_archive optionally limit; extract_archive requires destination "
            "and exact members list from archive inspection. Writes only under "
            "/app/output; never overwrite protected sources. Choose members using "
            "the task's rules, not by extracting the entire archive blindly.",
            _object({
                "operation": {"type": "string", "enum": list(OPERATION_FIELDS)},
                "arguments": _object({
                    "path": _PATH, "destination": _PATH,
                    "sha256": {"type": "boolean"}, "recursive": {"type": "boolean"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    "max_chars": {"type": "integer", "minimum": 1, "maximum": 6000},
                    "offset": {"type": "integer", "minimum": 0, "maximum": 1_000_000},
                    "text": {"type": "string", "maxLength": 30_000},
                    "members": {"type": "array", "minItems": 1, "maxItems": 100,
                                "uniqueItems": True, "items": {"type": "string",
                                                               "minLength": 1,
                                                               "maxLength": 4096}},
                }, ["path"]),
            }, ["operation", "arguments"]), operation, timeout_sec=35.0),
    ]
