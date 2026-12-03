"""Processor for ITM Wireless."""

import pandas as pd
from datetime import datetime


def process(df: pd.DataFrame, selected_date: str) -> tuple:
    """
    ITM Wireless: rename only, no content changes. The caller returns the
    uploaded bytes unchanged (see RAW_PASSTHROUGH_CLIENTS in base.py).

    Return (df, 'ITM_Wireless_MTD_Sales_-_Rebiz_MMDDYYYY-MMDDYYYY.csv').
    The filename spans month-to-date: 1st of the selected month → selected date.
    """
    try:
        dt = datetime.strptime(selected_date, "%Y-%m-%d")
        start_str = dt.replace(day=1).strftime("%m%d%Y")
        end_str = dt.strftime("%m%d%Y")
        date_range = f"{start_str}-{end_str}"
    except (ValueError, TypeError):
        date_range = selected_date.replace("-", "")

    output_filename = f"ITM_Wireless_MTD_Sales_-_Rebiz_{date_range}.csv"
    return df, output_filename
