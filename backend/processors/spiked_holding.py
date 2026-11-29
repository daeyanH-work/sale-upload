"""Processor for Spiked Holding (4-file workflow).

Spiked Holding uploads up to 4 independent files in one go, each
processed and renamed independently:

1. Sale file              (csv -> csv)   process_sale
2. Employee file          (csv -> csv)   process_employee
3. Attendance file        (xlsx -> xlsx) process_attendance
4. Activation Detail file (csv -> csv)   process_activation
"""

import csv
import re
import pandas as pd
from io import BytesIO
from datetime import datetime, timedelta

from .base import _read_file

CSV_MEDIA_TYPE = "text/csv"
XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

# ── Sale file: final 48-column output schema (order matters) ────────────
SALE_OUTPUT_COLUMNS = [
    "marketid", "custno", "company", "item", "itmdesc", "serial", "qty",
    "price", "minprice", "cost", "discount", "realprice", "taxable",
    "taxamount", "pptax", "subtotal", "profit", "adduser", "name",
    "lastname", "invno", "adddate", "custno1", "acttype", "arstat",
    "paytype", "prodline", "category", "subcategory", "paymentsku",
    "cashpaid", "creditcardpaid", "debitcardpaid", "financedpaid",
    "checkpaid", "otherpaid", "artraniid", "armastiid", "firstname",
    "lastname1", "tangible", "serialized", "stationid", "manufacturer",
    "color", "state", "region", "principle",
]

# ── Activation Detail Report: final 32-column output schema ─────────────
ACTIVATION_OUTPUT_COLUMNS = [
    "marketid", "storeid", "company", "custid", "invno", "serial", "item",
    "mobile", "actdate", "account", "ported", "portptn", "reference",
    "sim", "reference1", "custname", "promoname", "linetype", "status",
    "source", "plantype", "accounttype", "term", "prodline", "itmdesc",
    "username", "acttype", "plancode", "plantype1", "grouptype",
    "plandesc", "mrc",
]


def _date_str(selected_date: str, offset_days: int = 0) -> str:
    """Return selected_date (+ offset_days) formatted as MMDDYYYY."""
    try:
        dt = datetime.strptime(selected_date, "%Y-%m-%d") + timedelta(days=offset_days)
        return dt.strftime("%m%d%Y")
    except (ValueError, TypeError):
        return selected_date.replace("-", "")


# Numeric columns that must be written without a trailing ".0" / ".00"
SALE_NUMERIC_COLUMNS = [
    "qty", "price", "minprice", "cost", "discount", "realprice", "taxamount",
    "pptax", "subtotal", "profit", "invno", "cashpaid", "creditcardpaid",
    "debitcardpaid", "financedpaid", "checkpaid", "otherpaid",
]
ACTIVATION_NUMERIC_COLUMNS = ["portptn", "reference", "reference1", "mrc"]
# Never quoted in the portal export. Quoting `actdate` makes the SQL bulk
# insert fail with a type mismatch.
ACTIVATION_UNQUOTED_COLUMNS = {"actdate", "ported", "mrc"}


def _read_csv_as_text(contents: bytes) -> tuple:
    """
    Read a CSV with every value kept as the exact text in the file. Letting
    pandas guess types turns 135 into 135.0 and drops leading zeros.
    Return (df, encoding) so the output can be written in the same encoding.
    """
    for encoding in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            df = pd.read_csv(
                BytesIO(contents), encoding=encoding, dtype=str, keep_default_na=False
            )
            return df, "utf-8" if encoding == "utf-8-sig" else encoding
        except UnicodeDecodeError:
            continue
    raise ValueError("Could not decode CSV file. Try saving it as UTF-8.")


def _trim_decimal_zeros(series: pd.Series) -> pd.Series:
    """135.00 -> 135, 12.50 -> 12.5. Anything that isn't a decimal is untouched."""
    def fix(val):
        if re.fullmatch(r"-?\d+\.\d+", val):
            return val.rstrip("0").rstrip(".")
        return val
    return series.apply(fix)


def _zero_if_not_numeric(series: pd.Series) -> pd.Series:
    is_number = pd.to_numeric(series, errors="coerce").notna()
    return series.where(is_number, "0")


def _zero_if_alpha(series: pd.Series) -> pd.Series:
    def fix(val):
        if re.search(r"[A-Za-z]", val):
            return "0"
        return val
    return series.apply(fix)


def _to_datetime_string(series: pd.Series) -> pd.Series:
    """Format as M/D/YYYY H:MM (no zero padding); invalid values become blank."""
    parsed = pd.to_datetime(series, errors="coerce", format="mixed")
    return parsed.apply(
        lambda d: "" if pd.isna(d)
        else f"{d.month}/{d.day}/{d.year} {d.hour}:{d.minute:02d}"
    )


def _to_csv_bytes(df: pd.DataFrame, quoting: int, encoding: str) -> bytes:
    buf = BytesIO()
    # The loader requires CRLF; pandas would otherwise write LF on Linux.
    df.to_csv(buf, index=False, quoting=quoting, lineterminator="\r\n", encoding=encoding)
    return buf.getvalue()


def _to_activation_csv_bytes(df: pd.DataFrame, encoding: str) -> bytes:
    """
    Write the activation report in the portal export's own style: unquoted
    header, every value quoted except ACTIVATION_UNQUOTED_COLUMNS, CRLF.
    (The csv module can't choose quoting per column.)
    """
    def quote(val: str) -> str:
        return '"' + val.replace('"', '""') + '"'

    quoted = [col not in ACTIVATION_UNQUOTED_COLUMNS for col in df.columns]
    lines = [",".join(df.columns)]
    for row in df.itertuples(index=False, name=None):
        lines.append(",".join(quote(v) if q else v for v, q in zip(row, quoted)))
    return ("\r\n".join(lines) + "\r\n").encode(encoding)


def process_sale(contents: bytes, filename: str, selected_date: str) -> tuple:
    """
    Sale file transformations:

    1. Strip whitespace from all column names.
    2. Ensure all 48 output columns exist (add empty if missing).
    3. Reorder to the exact 48-column schema.
    4. Remove commas from `itmdesc`.
    5. Replace non-numeric `taxamount` values with 0.
    6. Replace non-numeric `invno` values with 0.
    7. Format `adddate` as M/D/YYYY H:MM (invalid -> blank).
    8. Replace `cashpaid` values containing letters with 0.
    9. Trim trailing decimal zeros from numeric columns (135.00 -> 135).
    10. Write CRLF line endings, quoting only fields that need it.
    11. Return (csv_bytes, 'SalesDetailReport_MMDDYYYY.csv', media_type, before, after).
    """
    df, encoding = _read_csv_as_text(contents)
    before_count = len(df.columns)

    df.columns = [str(c).strip() for c in df.columns]

    for col in SALE_OUTPUT_COLUMNS:
        if col not in df.columns:
            df[col] = ""

    df = df[SALE_OUTPUT_COLUMNS].copy()

    df["itmdesc"] = df["itmdesc"].str.replace(",", "", regex=False)
    df["taxamount"] = _zero_if_not_numeric(df["taxamount"])
    df["invno"] = _zero_if_not_numeric(df["invno"])
    df["adddate"] = _to_datetime_string(df["adddate"])
    df["cashpaid"] = _zero_if_alpha(df["cashpaid"])
    for col in SALE_NUMERIC_COLUMNS:
        df[col] = _trim_decimal_zeros(df[col])

    after_count = len(df.columns)
    output_filename = f"SalesDetailReport_{_date_str(selected_date)}.csv"
    return _to_csv_bytes(df, quoting=csv.QUOTE_MINIMAL, encoding=encoding), output_filename, CSV_MEDIA_TYPE, before_count, after_count


def process_employee(contents: bytes, filename: str, selected_date: str) -> tuple:
    """
    Employee file: rename only, content unchanged.
    Return (raw_bytes, 'Employee_MMDDYYYY.CSV', media_type, before, after).
    """
    try:
        column_count = len(_read_file(contents, filename).columns)
    except Exception:
        column_count = None

    output_filename = f"Employee_{_date_str(selected_date)}.CSV"
    return contents, output_filename, CSV_MEDIA_TYPE, column_count, column_count


def process_attendance(contents: bytes, filename: str, selected_date: str) -> tuple:
    """
    Attendance file: rename only, content unchanged, dated 2 days
    before the selected date.
    Return (raw_bytes, 'AttendanceReport_MMDDYYYY.xlsx', media_type, before, after).
    """
    try:
        column_count = len(_read_file(contents, filename).columns)
    except Exception:
        column_count = None

    output_filename = f"AttendanceReport_{_date_str(selected_date, offset_days=-2)}.xlsx"
    return contents, output_filename, XLSX_MEDIA_TYPE, column_count, column_count


def process_activation(contents: bytes, filename: str, selected_date: str) -> tuple:
    """
    Activation Detail Report transformations:

    1. Strip whitespace from all column names.
    2. Ensure all 32 output columns exist (add empty if missing).
    3. Reorder to the exact 32-column schema.
    4. Validate `actdate` — any non-blank value that isn't a valid date
       raises a ValueError naming the offending row(s).
    5. Trim trailing decimal zeros from numeric columns (45.00 -> 45).
    6. Write CRLF line endings with the portal export's quoting: all values
       quoted except actdate, ported and mrc; header unquoted.
    7. Return (csv_bytes, 'ActivationDetailReport_MMDDYYYY.csv', media_type, before, after).
    """
    df, encoding = _read_csv_as_text(contents)
    before_count = len(df.columns)

    df.columns = [str(c).strip() for c in df.columns]

    for col in ACTIVATION_OUTPUT_COLUMNS:
        if col not in df.columns:
            df[col] = ""

    df = df[ACTIVATION_OUTPUT_COLUMNS].copy()

    parsed_actdate = pd.to_datetime(df["actdate"], errors="coerce", format="mixed")
    is_blank = df["actdate"].str.strip() == ""
    invalid_mask = parsed_actdate.isna() & ~is_blank
    if invalid_mask.any():
        # +2: DataFrame index is 0-based and the header takes row 1 in the file
        details = [
            f"row {idx + 2}: invalid date '{df.at[idx, 'actdate']}'"
            for idx in df.index[invalid_mask]
        ]
        raise ValueError(
            "Activation Detail Report: invalid 'actdate' values — " + "; ".join(details)
        )

    for col in ACTIVATION_NUMERIC_COLUMNS:
        df[col] = _trim_decimal_zeros(df[col])

    after_count = len(df.columns)
    output_filename = f"ActivationDetailReport_{_date_str(selected_date)}.csv"
    return _to_activation_csv_bytes(df, encoding), output_filename, CSV_MEDIA_TYPE, before_count, after_count
