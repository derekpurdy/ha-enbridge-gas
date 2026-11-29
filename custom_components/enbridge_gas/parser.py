"""Parse Enbridge billing exports and prepare hourly external statistics."""

import csv
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from decimal import Decimal, InvalidOperation
from io import BytesIO, StringIO
import re
from typing import TypedDict
import xml.etree.ElementTree as ET
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile

from openpyxl import load_workbook
from openpyxl.utils.datetime import from_excel
from openpyxl.utils.exceptions import InvalidFileException

MAX_PERIODS = 2_000
MAX_STATISTIC_HOURS = 100_000
MAX_XLSX_EXPANDED_BYTES = 20 * 1024 * 1024
MAX_XLSX_ARCHIVE_ENTRIES = 1_000
XLSX_XML_UNSAFE_DECLARATION = re.compile(
    rb"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE
)
XLSX_ROW_BLOCK = re.compile(
    rb"(<(?:[A-Za-z_][A-Za-z0-9_.-]*:)?row(?=[\s>])[^>]*>)"
    rb"(.*?)"
    rb"(</(?:[A-Za-z_][A-Za-z0-9_.-]*:)?row\s*>)",
    re.DOTALL,
)
XLSX_CELL_BLOCK = re.compile(
    rb"(<(?:[A-Za-z_][A-Za-z0-9_.-]*:)?c(?=[\s>])[^>]*>)"
    rb"(.*?)"
    rb"(</(?:[A-Za-z_][A-Za-z0-9_.-]*:)?c\s*>)",
    re.DOTALL,
)
XLSX_TYPE_ATTRIBUTE = re.compile(rb"\bt\s*=")
XLSX_INLINE_STRING = re.compile(
    rb"<(?:[A-Za-z_][A-Za-z0-9_.-]*:)?is(?=[\s>])"
)
XML_UNSAFE_DECLARATION = re.compile(
    r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE
)

FIELD_ALIASES = {
    "start": {"billedfrom", "billingfrom", "periodstart", "fromdate"},
    "end": {"billedto", "billingto", "periodend", "todate"},
    "consumption": {
        "consumptionm3",
        "gasconsumptionm3",
        "gasusage",
        "consumption",
        "volume",
    },
}


class ExportError(ValueError):
    """An uploaded export is invalid or cannot be interpreted."""


@dataclass(frozen=True)
class BillingPeriod:
    """A billed usage total and its inclusive billing dates."""

    start: date
    end: date
    consumption_m3: Decimal


class HourlyStatistic(TypedDict):
    """A cumulative gas statistic at the start of an hour."""

    start: datetime
    sum: float


def parse_export(
    filename: str, contents: str | bytes
) -> list[BillingPeriod]:
    """Parse a supported Enbridge CSV, XML, or XLSX export."""
    if not contents.strip():
        raise ExportError("The selected file is empty")
    extension = filename.lower().rsplit(".", 1)[-1]
    if extension == "csv" and isinstance(contents, str):
        periods = _parse_csv(contents)
    elif extension == "xml" and isinstance(contents, str):
        periods = _parse_xml(contents)
    elif extension == "xlsx" and isinstance(contents, bytes):
        periods = _parse_xlsx(contents)
    else:
        raise ExportError("Choose an Enbridge CSV, XML, or XLSX export")

    return _validate_periods(periods)


def _parse_csv(contents: str) -> list[BillingPeriod]:
    """Read periods from Enbridge's invoice CSV columns."""
    contents = contents.lstrip("\ufeff")
    try:
        dialect = csv.Sniffer().sniff(contents[:8192], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel

    reader = csv.reader(StringIO(contents), dialect)
    headers = next(reader, None)
    if not headers:
        raise ExportError("The CSV file does not contain a header row")

    field_indexes = _resolve_fields(
        {_normalize(header): index for index, header in enumerate(headers)}
    )
    periods = []
    for row in reader:
        if not any(value.strip() for value in row):
            continue
        values = {
            field: row[index].strip() if index < len(row) else ""
            for field, index in field_indexes.items()
        }
        periods.append(_period_from_values(values))
    return periods


def _parse_xml(contents: str) -> list[BillingPeriod]:
    """Read XML records with direct billing-date and consumption fields."""
    if XML_UNSAFE_DECLARATION.search(contents):
        raise ExportError(
            "XML documents with DTD or entity declarations are not allowed"
        )

    try:
        root = ET.fromstring(contents)
    except ET.ParseError as err:
        raise ExportError("The XML file is not well formed") from err

    candidates = []
    for node in root.iter():
        values = {
            _normalize(child.tag.rsplit("}", 1)[-1]): "".join(
                child.itertext()
            ).strip()
            for child in node
        }
        if _has_required_fields(values):
            candidates.append(values)

    if not candidates:
        raise ExportError(
            "XML records must contain Billed From, Billed To, "
            "and Consumption M3 fields"
        )

    return [
        _period_from_values(_resolve_values(values)) for values in candidates
    ]


def _parse_xlsx(contents: bytes) -> list[BillingPeriod]:
    """Read the first worksheet containing the expected billing columns."""
    contents = _repair_xlsx_metadata(contents)

    try:
        workbook = load_workbook(
            BytesIO(contents), read_only=True, data_only=True
        )
    except (
        BadZipFile,
        ET.ParseError,
        InvalidFileException,
        KeyError,
        OSError,
        ValueError,
    ) as err:
        raise ExportError("The XLSX file is not a valid Excel workbook") from err

    try:
        for worksheet in workbook.worksheets:
            for header_row_number, row in enumerate(
                worksheet.iter_rows(max_row=100, values_only=True), start=1
            ):
                headers = {
                    _normalize(str(value)): index
                    for index, value in enumerate(row)
                    if value is not None
                }
                try:
                    field_indexes = _resolve_fields(headers)
                except ExportError:
                    continue

                periods = []
                for values in worksheet.iter_rows(
                    min_row=header_row_number + 1, values_only=True
                ):
                    if not any(
                        value is not None and str(value).strip()
                        for value in values
                    ):
                        continue
                    fields = {
                        field: _xlsx_value(
                            values[index] if index < len(values) else None,
                            workbook.epoch,
                            field,
                        )
                        for field, index in field_indexes.items()
                    }
                    periods.append(_period_from_values(fields))
                return periods
    finally:
        workbook.close()

    raise ExportError(
        "XLSX worksheets must include Billed From, Billed To, "
        "and Consumption M3 columns"
    )


def _repair_xlsx_metadata(contents: bytes) -> bytes:
    """Reconstruct absent row and cell metadata when consistently missing."""
    try:
        with ZipFile(BytesIO(contents)) as archive:
            entries = archive.infolist()
            if (
                len(entries) > MAX_XLSX_ARCHIVE_ENTRIES
                or sum(entry.file_size for entry in entries)
                > MAX_XLSX_EXPANDED_BYTES
            ):
                raise ExportError("The XLSX workbook contains too much data")
            output = BytesIO()
            repaired = False
            with ZipFile(output, "w", ZIP_DEFLATED) as normalized:
                for entry in entries:
                    part = archive.read(entry.filename)
                    if entry.filename.lower().endswith((".xml", ".rels")):
                        if XLSX_XML_UNSAFE_DECLARATION.search(part):
                            raise ExportError(
                                "XLSX documents with DTD or entity "
                                "declarations are not allowed"
                            )
                    if (
                        entry.filename.startswith("xl/worksheets/")
                        and entry.filename.endswith(".xml")
                    ):
                        part, changed = _repair_xlsx_worksheet(part)
                        repaired = repaired or changed
                    normalized.writestr(entry, part)
            if repaired:
                return output.getvalue()
    except (BadZipFile, RuntimeError) as err:
        raise ExportError("The XLSX file is not a valid Excel workbook") from err

    return contents


def _repair_xlsx_worksheet(contents: bytes) -> tuple[bytes, bool]:
    """Repair rows and cells only when all their references are absent."""
    try:
        root = ET.fromstring(contents)
    except ET.ParseError as err:
        raise ExportError("The XLSX workbook contains malformed XML") from err

    sheet_data = next(
        (
            element
            for element in root.iter()
            if element.tag.rsplit("}", 1)[-1] == "sheetData"
        ),
        None,
    )
    if sheet_data is None:
        return contents, False

    rows = [
        row
        for row in sheet_data
        if row.tag.rsplit("}", 1)[-1] == "row"
    ]
    cells_by_row = [
        [cell for cell in row if cell.tag.rsplit("}", 1)[-1] == "c"]
        for row in rows
    ]
    cells = [cell for row_cells in cells_by_row for cell in row_cells]
    if (
        not rows
        or not cells
        or any("r" in row.attrib for row in rows)
        or any("r" in cell.attrib for cell in cells)
        or len({len(row_cells) for row_cells in cells_by_row}) != 1
    ):
        return contents, False

    row_blocks = list(XLSX_ROW_BLOCK.finditer(contents))
    if len(row_blocks) != len(rows):
        return contents, False
    if any(
        len(XLSX_CELL_BLOCK.findall(row_match.group(2))) != len(row_cells)
        for row_match, row_cells in zip(row_blocks, cells_by_row)
    ):
        return contents, False

    row_number = 0
    changed = False

    def add_attribute(tag: bytes, name: bytes, value: str) -> bytes:
        return tag[:-1] + b" " + name + b'="' + value.encode("ascii") + b'">'

    def column_name(number: int) -> str:
        name = ""
        while number:
            number, remainder = divmod(number - 1, 26)
            name = chr(65 + remainder) + name
        return name

    def repair_row(match: re.Match[bytes]) -> bytes:
        nonlocal row_number, changed
        opening, body, closing = match.groups()
        row_number += 1
        opening = add_attribute(opening, b"r", str(row_number))

        column_number = 0

        def repair_cell(cell_match: re.Match[bytes]) -> bytes:
            nonlocal column_number, changed
            cell_opening, cell_body, cell_closing = cell_match.groups()
            column_number += 1
            cell_opening = add_attribute(
                cell_opening,
                b"r",
                f"{column_name(column_number)}{row_number}",
            )
            if (
                XLSX_INLINE_STRING.search(cell_body)
                and not XLSX_TYPE_ATTRIBUTE.search(cell_opening)
            ):
                cell_opening = add_attribute(
                    cell_opening, b"t", "inlineStr"
                )
            changed = True
            return cell_opening + cell_body + cell_closing

        body = XLSX_CELL_BLOCK.sub(repair_cell, body)
        return opening + body + closing

    normalized = XLSX_ROW_BLOCK.sub(repair_row, contents)
    return (normalized, True) if changed else (contents, False)


def _xlsx_value(value: object, epoch: datetime, field: str) -> str:
    """Convert spreadsheet cell values to the parser's text representation."""
    if field in {"start", "end"}:
        if isinstance(value, datetime):
            return value.date().isoformat()
        if isinstance(value, date):
            return value.isoformat()
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            try:
                excel_date = from_excel(value, epoch)
            except (OverflowError, TypeError, ValueError) as err:
                raise ExportError("An XLSX billing date is invalid") from err
            if isinstance(excel_date, datetime):
                return excel_date.date().isoformat()
            if isinstance(excel_date, date):
                return excel_date.isoformat()
            raise ExportError("An XLSX billing date is invalid")
    return "" if value is None else str(value)


def _normalize(value: str) -> str:
    """Normalize a CSV header or XML tag for alias matching."""
    return re.sub(r"[^a-z0-9]", "", value.casefold())


def _has_required_fields(values: dict[str, object]) -> bool:
    """Return whether a mapping contains all required bill fields."""
    return all(
        any(alias in values for alias in aliases)
        for aliases in FIELD_ALIASES.values()
    )


def _resolve_fields(headers: dict[str, int]) -> dict[str, int]:
    """Map required field names to CSV column positions."""
    result = {}
    for field, aliases in FIELD_ALIASES.items():
        match = next(
            (headers[alias] for alias in aliases if alias in headers),
            None,
        )
        if match is None:
            raise ExportError(
                "CSV headers must include Billed From, Billed To, "
                "and Consumption M3"
            )
        result[field] = match
    return result


def _resolve_values(values: dict[str, str]) -> dict[str, str]:
    """Map XML child tags to the required bill fields."""
    result = {}
    for field, aliases in FIELD_ALIASES.items():
        match = next(
            (values[alias] for alias in aliases if alias in values),
            None,
        )
        if match is None:
            raise ExportError(
                "An XML billing record is missing a required field"
            )
        result[field] = match
    return result


def _period_from_values(values: dict[str, str]) -> BillingPeriod:
    """Validate a parsed row and convert it to a billing period."""
    start = _parse_date(values["start"])
    end = _parse_date(values["end"])
    consumption = _parse_consumption(values["consumption"])
    if end < start:
        raise ExportError("A billing period ends before it starts")
    return BillingPeriod(start, end, consumption)


def _parse_date(value: str) -> date:
    """Parse Enbridge's month/day/year dates and ISO dates."""
    value = value.strip()
    try:
        return date.fromisoformat(value)
    except ValueError:
        try:
            return datetime.strptime(value, "%m/%d/%Y").date()
        except ValueError as err:
            raise ExportError(f"Invalid billing date: {value}") from err


def _parse_consumption(value: str) -> Decimal:
    """Parse a nonnegative gas volume in cubic metres."""
    cleaned = value.casefold().replace("m³", "").replace("m3", "")
    cleaned = cleaned.replace(",", "").strip()
    try:
        consumption = Decimal(cleaned)
    except InvalidOperation as err:
        raise ExportError(
            "A billing row has an invalid Consumption M3 value"
        ) from err
    if not consumption.is_finite() or consumption < 0:
        raise ExportError(
            "Consumption M3 values must be finite and nonnegative"
        )
    return consumption


def _validate_periods(periods: list[BillingPeriod]) -> list[BillingPeriod]:
    """Sort periods and reject empty, excessive, or overlapping exports."""
    if not periods:
        raise ExportError("No billing periods were found in the selected file")
    if len(periods) > MAX_PERIODS:
        raise ExportError(
            f"Exports may contain at most {MAX_PERIODS} billing periods"
        )

    periods.sort(key=lambda period: (period.start, period.end))
    for previous, current in zip(periods, periods[1:]):
        if current.start <= previous.end:
            raise ExportError(
                "Billing periods overlap or contain duplicate dates"
            )
    return periods


def build_hourly_statistics(
    periods: list[BillingPeriod], local_timezone: tzinfo
) -> list[HourlyStatistic]:
    """Spread each total evenly across local dates and each date's hours."""
    statistics: list[HourlyStatistic] = []
    cumulative = Decimal(0)

    for period in periods:
        day_count = (period.end - period.start).days + 1
        daily_consumption = period.consumption_m3 / day_count

        for day_offset in range(day_count):
            local_start = datetime.combine(
                period.start + timedelta(days=day_offset),
                time.min,
                local_timezone,
            )
            local_end = datetime.combine(
                period.start + timedelta(days=day_offset + 1),
                time.min,
                local_timezone,
            )
            start_utc = local_start.astimezone(timezone.utc)
            end_utc = local_end.astimezone(timezone.utc)
            hours = int((end_utc - start_utc).total_seconds() // 3600)
            if len(statistics) + hours > MAX_STATISTIC_HOURS:
                raise ExportError(
                    "This export spans too many hours to import in one upload"
                )

            hourly_consumption = daily_consumption / hours
            for hour in range(hours):
                cumulative += hourly_consumption
                statistics.append(
                    {
                        "start": start_utc + timedelta(hours=hour),
                        "sum": float(cumulative),
                    }
                )

    return statistics
