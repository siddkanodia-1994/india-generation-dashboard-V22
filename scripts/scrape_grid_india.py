"""
Scrape Grid India Daily PSP Report (Excel) and append to:
  - supply.csv        : Total energy met (MU)      — MOP_E!H8  (row: "Energy Met (MU)")
  - Peak Demand.csv   : Peak demand met (GW)        — MOP_E!H13 (row: "Maximum Demand Met…"), /1000
  - generation.csv    : Total generation, Thermal (derived), Renewable — MOP_E section G

The Excel file is published on grid-india.in for the *previous* day.
The DATA date is embedded in the Excel filename (not the upload/listing date).

Run pattern: idempotent, exits 0 on success OR if data already present, exits 2 if Excel
not yet published (GitHub Actions workflow retries every 30 min from 9am–11am IST).

Usage:
  python scrape_grid_india.py                  # yesterday (IST)
  python scrape_grid_india.py --date 2026-03-17
"""

import argparse
import csv
import io
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests

try:
    from curl_cffi import requests as curl_requests
    _USE_CURL = True
except ImportError:
    _USE_CURL = False

sys.path.insert(0, str(Path(__file__).parent))
from config import CSV_PATHS, GRID_INDIA_REPORTS_URL, GRID_INDIA_PDF_BASE

IST = timezone(timedelta(hours=5, minutes=30))

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-IN,en;q=0.9",
    "Content-Type": "application/json",
    "Origin": "https://grid-india.in",
    "Referer": "https://grid-india.in/en/reports/daily-psp-report",
}


# ── CSV helpers ────────────────────────────────────────────────────────────────

def _last_date_in_csv(path: str):
    p = Path(path)
    if not p.exists():
        return None
    with open(p, newline="") as f:
        rows = list(csv.reader(f))
    data_rows = [r for r in rows if r and not r[0].strip().lower().startswith("date")]
    if not data_rows:
        return None
    last = data_rows[-1][0].strip()
    try:
        d, m, y = last.split("/")
        y = int(y)
        if y < 100:
            y += 2000
        return date(y, int(m), int(d))
    except Exception:
        return None


def _fy_label(d: date) -> str:
    """Return Indian financial year label for a date, e.g. '2025-26'."""
    if d.month >= 4:
        return f"{d.year}-{str(d.year + 1)[2:]}"
    return f"{d.year - 1}-{str(d.year)[2:]}"


def _fy_labels_in_range(start: date, end: date) -> list:
    """Return sorted list of FY labels that overlap [start, end]."""
    labels = set()
    d = start
    while d <= end:
        lbl = _fy_label(d)
        labels.add(lbl)
        y = int(lbl.split("-")[0])
        d = date(y + 1, 4, 1)
    labels.add(_fy_label(end))
    return sorted(labels)


def _format_date(d: date) -> str:
    return d.strftime("%d/%m/%y")


def _append_csv(path: str, row: list) -> None:
    p = Path(path)
    # Ensure file ends with a newline before appending
    if p.exists() and p.stat().st_size > 0:
        with open(p, "rb") as f:
            f.seek(-1, 2)
            last_byte = f.read(1)
        if last_byte not in (b"\n", b"\r"):
            with open(p, "a") as f:
                f.write("\n")
    with open(p, "a", newline="") as f:
        csv.writer(f).writerow(row)


# ── Excel URL discovery via Grid India REST API ────────────────────────────────
def _api_post(url, json, headers, timeout=30):
    """POST helper that uses curl_cffi (Chrome TLS fingerprint) when available."""
    if _USE_CURL:
        return curl_requests.post(url, json=json, headers=headers,
                                  timeout=timeout, impersonate="chrome110",
                                  verify=False)
    return requests.post(url, json=json, headers=headers, timeout=timeout)


# Grid India exposes an undocumented REST API at webapi.grid-india.in that returns
# file listings. The CDN (webcdn.grid-india.in) serves files directly without any
# browser or IP restrictions. If the API is blocked (e.g. GitHub Actions IPs),
# _find_excel_url_via_playwright() is used as a fallback.

_GRID_API_FILE_URL = "https://webapi.grid-india.in/api/v1/file"
_GRID_CDN_BASE     = "https://webcdn.grid-india.in"


_SUPABASE_PROXY_URL = "https://jqxsgnvdnfyyeenqyqzs.supabase.co/functions/v1/grid-india-url"


def _find_excel_url_via_proxy(target_date: date):
    """
    Fallback: call the Supabase Edge Function proxy which forwards the Grid India
    API request from Supabase's infrastructure (not blocked like GitHub Actions IPs).
    The function uses the GoDaddy CA cert to handle Grid India's cert chain.
    """
    fy          = _fy_label(target_date)
    month       = target_date.strftime("%m")
    date_prefix = target_date.strftime("%d.%m.%y")

    print(f"[GRID] Trying Supabase proxy for {target_date}...")
    try:
        resp = requests.get(
            _SUPABASE_PROXY_URL,
            params={"fy": fy, "month": month, "date": date_prefix},
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        url = data.get("url")
        if url:
            print(f"[GRID] Supabase proxy found XLS URL: {url}")
            return url
        err = data.get("error", "no url returned")
        print(f"[GRID] Supabase proxy: {err}")
    except Exception as e:
        print(f"[GRID] Supabase proxy failed: {e}")

    return None


def _find_excel_url_via_cdn_probe(target_date: date):
    """
    Last-resort fallback: probe the CDN directly with parallel GET requests.
    The CDN (webcdn.grid-india.in) has no IP restrictions and is always accessible.
    URL format: https://webcdn.grid-india.in/files/grdw/{YYYY}/{MM}/{date_prefix}_NLDC_PSP_{N}.xls[x]
    N is unknown but observed up to 929; probing 1-1499 for safety margin.
    Both .xls and .xlsx extensions are tried (Grid India uses both).
    With 50 concurrent workers this typically completes in under 5 seconds.

    Grid India CDN organises files by *publish date*, not *data date*. End-of-month
    reports (e.g. June 30) are often published the next day (July 1) and therefore
    stored in the next month's CDN folder. We probe both the data-month folder and
    the following month's folder to handle this.
    """
    import concurrent.futures
    import threading

    date_prefix = target_date.strftime("%d.%m.%y")

    # Build candidate CDN base URLs: data month + next month (publish-date skew)
    def _base_for(yr, mo):
        return f"{_GRID_CDN_BASE}/files/grdw/{yr}/{mo:02d}/{date_prefix}_NLDC_PSP"

    next_month_date = (target_date.replace(day=1) + timedelta(days=32)).replace(day=1)
    candidate_bases = [
        _base_for(target_date.year, target_date.month),
        _base_for(next_month_date.year, next_month_date.month),
    ]

    print(f"[GRID] Probing CDN for {date_prefix} (N=1–1499, .xls/.xlsx, 50 workers, 2 month folders)...")

    found  = threading.Event()
    result = [None]

    def check(args):
        base, n = args
        if found.is_set():
            return
        for ext in (".xlsx", ".xls"):          # try .xlsx first (newer files)
            if found.is_set():
                return
            url = f"{base}_{n}{ext}"
            try:
                r = requests.get(url, timeout=5, allow_redirects=True, stream=True)
                r.close()
                if r.status_code == 200 and not found.is_set():
                    found.set()
                    result[0] = url
                    return
            except Exception:
                pass

    tasks = [(base, n) for base in candidate_bases for n in range(1, 1500)]
    with concurrent.futures.ThreadPoolExecutor(max_workers=50) as executor:
        executor.map(check, tasks)

    if result[0]:
        print(f"[GRID] CDN probe found: {result[0]}")
        return result[0]

    print(f"[GRID] CDN probe: no file found for {date_prefix}")
    return None


def _find_excel_url(target_date: date):
    """
    Discover the XLS download URL for target_date.

    On GitHub Actions, webapi.grid-india.in consistently resets SSL connections
    from cloud IPs (curl error 35), and the Supabase proxy calls the same blocked
    endpoint — so both are skipped. The CDN (webcdn.grid-india.in) has no IP
    restrictions and is used directly.

    Locally: try the API first (fastest when reachable), then CDN probe.
    """
    import os as _os

    if _os.environ.get("GITHUB_ACTIONS"):
        print(f"[GRID] GitHub Actions — skipping blocked API, probing CDN directly for {target_date}...")
        return _find_excel_url_via_cdn_probe(target_date)

    # ── Local path: API first, CDN probe as fallback ───────────────────────────
    fy           = _fy_label(target_date)
    month        = target_date.strftime("%m")
    date_prefix  = target_date.strftime("%d.%m.%y")

    print(f"[GRID] Querying Grid India API for {target_date} (FY={fy}, month={month})...")
    items = None
    for attempt in range(1, 4):  # up to 3 attempts
        try:
            resp = _api_post(
                _GRID_API_FILE_URL,
                json={"_source": "GRDW", "_type": "DAILY_PSP_REPORT",
                      "_fileDate": fy, "_month": month},
                headers=HEADERS,
                timeout=30,
            )
            resp.raise_for_status()
            items = resp.json().get("retData") or []
            break
        except Exception as e:
            print(f"[GRID] API error (attempt {attempt}/3): {e}")
            if attempt < 3:
                import time as _time
                _time.sleep(5 * attempt)  # 5s, 10s back-off

    if items is None:
        return _find_excel_url_via_cdn_probe(target_date)

    for item in items:
        fp = item.get("FilePath", "")
        if date_prefix in fp and fp.endswith(".xls"):
            url = f"{_GRID_CDN_BASE}/{fp}"
            print(f"[GRID] Found XLS: {url}")
            return url

    print(f"[GRID] No XLS found for {date_prefix} in API response ({len(items)} files).")
    return _find_excel_url_via_cdn_probe(target_date)


def _collect_all_excel_urls(start_date: date, end_date: date) -> dict:
    """
    Use Grid India REST API to collect {date: url} for all XLS files in [start_date, end_date].
    No browser required — works from any IP including GitHub Actions.
    """
    import re as _re

    # Build the set of (fy, month) pairs that overlap the date range
    fy_months = set()
    d = start_date.replace(day=1)
    while d <= end_date:
        fy_months.add((_fy_label(d), d.strftime("%m")))
        if d.month == 12:
            d = d.replace(year=d.year + 1, month=1)
        else:
            d = d.replace(month=d.month + 1)
    fy_months.add((_fy_label(end_date), end_date.strftime("%m")))

    print(f"[GRID-API] Collecting XLS URLs {start_date} → {end_date} "
          f"({len(fy_months)} FY-month buckets)...")

    url_map = {}
    for fy, month in sorted(fy_months):
        print(f"[GRID-API] Fetching FY={fy} month={month}...")
        try:
            resp = _api_post(
                _GRID_API_FILE_URL,
                json={"_source": "GRDW", "_type": "DAILY_PSP_REPORT",
                      "_fileDate": fy, "_month": month},
                headers=HEADERS,
                timeout=30,
            )
            resp.raise_for_status()
            items = resp.json().get("retData") or []
        except Exception as e:
            print(f"[GRID-API] Error for FY={fy} month={month}: {e}")
            continue

        for item in items:
            fp = item.get("FilePath", "")
            if not (fp.endswith(".xls") or fp.endswith(".xlsx")):
                continue
            title = item.get("Title_", "")
            m = _re.match(r"(\d{2})\.(\d{2})\.(\d{2})_", title)
            if m:
                day_, mon_, yr_ = int(m.group(1)), int(m.group(2)), 2000 + int(m.group(3))
                try:
                    file_date = date(yr_, mon_, day_)
                    if start_date <= file_date <= end_date:
                        url_map[file_date] = f"{_GRID_CDN_BASE}/{fp}"
                except ValueError:
                    pass

        print(f"[GRID-API] FY={fy} month={month}: total so far = {len(url_map)}")

    print(f"[GRID-API] Total XLS URLs collected: {len(url_map)}")
    return url_map


# ── Excel loading (supports both .xls and .xlsx) ──────────────────────────────

class _Cell:
    """Minimal cell wrapper so xlrd and openpyxl share the same interface."""
    __slots__ = ("value",)
    def __init__(self, value):
        self.value = value if value != "" else None


class _SheetAdapter:
    """
    Wraps either an openpyxl worksheet or an xlrd sheet so that
    callers can use .cell(row, column) with 1-based indices and .max_row.
    """
    def __init__(self, sheet, xlrd_mode: bool = False):
        self._s = sheet
        self._xlrd = xlrd_mode

    @property
    def max_row(self):
        return self._s.nrows if self._xlrd else self._s.max_row

    def cell(self, row: int, column: int):
        if self._xlrd:
            try:
                val = self._s.cell_value(row - 1, column - 1)
            except IndexError:
                val = None
            return _Cell(val)
        return self._s.cell(row=row, column=column)


def _open_sheet(excel_bytes: bytes, sheet_name: str):
    """
    Open an Excel file (either .xls or .xlsx) from bytes and return a
    _SheetAdapter for the named sheet, or None on failure.
    """
    # Try openpyxl first (xlsx)
    try:
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(excel_bytes), data_only=True)
        if sheet_name in wb.sheetnames:
            return _SheetAdapter(wb[sheet_name], xlrd_mode=False)
        print(f"[GRID] openpyxl: sheet '{sheet_name}' not found. Available: {wb.sheetnames}")
    except Exception:
        pass

    # Fall back to xlrd (xls)
    try:
        import xlrd
        wb = xlrd.open_workbook(file_contents=excel_bytes)
        ws = wb.sheet_by_name(sheet_name)
        return _SheetAdapter(ws, xlrd_mode=True)
    except Exception as e:
        print(f"[GRID] xlrd failed: {e}")

    return None


# ── Excel parsing helpers ──────────────────────────────────────────────────────

def _find_row_in_col(ws: _SheetAdapter, keyword: str, col: int = 1, start: int = 1, max_scan: int = 200):
    """
    Like _find_row but searches an arbitrary column (1-indexed).
    Useful for sections whose labels are not in column A.
    """
    kw = keyword.lower()
    end = min(start + max_scan, ws.max_row + 1)
    for r in range(start, end):
        val = str(ws.cell(row=r, column=col).value or "").strip().lower()
        if kw in val:
            return r
    return None


def _excel_time_to_str(val) -> str:
    """Convert an Excel time value to HH:MM string.
    xlrd returns time as a float (fraction of day); openpyxl returns datetime.time.
    Strings and None are handled gracefully.
    """
    if val is None:
        return ""
    # datetime.time from openpyxl
    try:
        import datetime as _dt
        if isinstance(val, _dt.time):
            return val.strftime("%H:%M")
    except Exception:
        pass
    # float from xlrd: fraction of a 24-hour day
    if isinstance(val, float) and 0.0 <= val <= 1.0:
        total_min = int(round(val * 24 * 60))
        h, m = divmod(total_min, 60)
        return f"{h:02d}:{m:02d}"
    return str(val).strip()


def _find_row(ws: _SheetAdapter, keyword: str, start: int = 1, max_scan: int = 200):
    """
    Scan column A from start to start+max_scan for a cell whose string value
    contains keyword (case-insensitive). Returns the row number or None.
    """
    kw = keyword.lower()
    end = min(start + max_scan, ws.max_row + 1)
    for r in range(start, end):
        val = str(ws.cell(row=r, column=1).value or "").strip().lower()
        if kw in val:
            return r
    return None


def _find_row_after(ws: _SheetAdapter, keyword: str, start: int, max_scan: int = 20):
    """Like _find_row but starts at start+1 (for anchored section searches)."""
    return _find_row(ws, keyword, start=start + 1, max_scan=max_scan)


def _cell_float(ws: _SheetAdapter, row: int, col: int):
    """Return float value of cell or None."""
    if row is None:
        return None
    try:
        v = ws.cell(row=row, column=col).value
        if v is None:
            return None
        return float(str(v).replace(",", "").strip())
    except (ValueError, TypeError):
        return None


def _parse_mop_e(ws: _SheetAdapter) -> dict:
    """
    Parse the MOP_E sheet and return a dict with keys:
      supply_mu, peak_demand_gw, total_gen_mu, renewable_mu, thermal_mu,
      solar_peak_gw, solar_peak_time, nonsolar_peak_gw, nonsolar_peak_time
    Missing values are absent from the dict.
    """
    result = {}
    H = 8  # column index for "All India" / Total column

    # ── Supply (Energy Met MU) ────────────────────────────────────────────────
    r = _find_row(ws, "energy met")
    if r:
        v = _cell_float(ws, r, H)
        if v is not None:
            result["supply_mu"] = round(v, 0)
            print(f"[GRID] Supply (row {r}): {result['supply_mu']} MU")
        else:
            print(f"[GRID] WARNING: 'Energy Met' found at row {r} but H{r} is empty/non-numeric")
    else:
        print("[GRID] WARNING: 'Energy Met' header not found in MOP_E column A")

    # ── Peak Demand (MW → GW) ─────────────────────────────────────────────────
    r = _find_row(ws, "maximum demand met")
    if r:
        v = _cell_float(ws, r, H)
        if v is not None:
            result["peak_demand_gw"] = round(v / 1000, 2)
            print(f"[GRID] Peak Demand (row {r}): {v} MW → {result['peak_demand_gw']} GW")
        else:
            print(f"[GRID] WARNING: 'Maximum Demand Met' found at row {r} but H{r} is empty")
    else:
        print("[GRID] WARNING: 'Maximum Demand Met' header not found in MOP_E column A")

    # ── Total Generation ──────────────────────────────────────────────────────
    # Anchored: find the section header first, then "Total" within 20 rows
    section_row = _find_row(ws, "G. Sourcewise generation (Gross)")
    if section_row is None:
        section_row = _find_row(ws, "Sourcewise generation")  # fallback partial
    if section_row:
        total_row = _find_row_after(ws, "Total", start=section_row, max_scan=20)
        if total_row:
            v = _cell_float(ws, total_row, H)
            if v is not None:
                result["total_gen_mu"] = round(v, 0)
                print(f"[GRID] Total Generation (row {total_row}): {result['total_gen_mu']} MU")
            else:
                print(f"[GRID] WARNING: Total row {total_row} found but H value is empty")
        else:
            print(f"[GRID] WARNING: 'Total' not found within 20 rows of section row {section_row}")
    else:
        print("[GRID] WARNING: 'G. Sourcewise generation' section not found")

    # ── Renewable (RES) ───────────────────────────────────────────────────────
    r = _find_row(ws, "RES (Wind, Solar, Biomass")
    if r:
        v = _cell_float(ws, r, H)
        if v is not None:
            result["renewable_mu"] = round(v, 0)
            print(f"[GRID] Renewable (row {r}): {result['renewable_mu']} MU")
        else:
            print(f"[GRID] WARNING: RES row {r} found but H value is empty")
    else:
        print("[GRID] WARNING: 'RES (Wind, Solar, Biomass' row not found in MOP_E")

    # ── Thermal = Total − Renewable (derived, balancing figure) ──────────────
    if "total_gen_mu" in result and "renewable_mu" in result:
        result["thermal_mu"] = round(result["total_gen_mu"] - result["renewable_mu"], 0)
        print(f"[GRID] Thermal (derived): {result['thermal_mu']} MU")

    # ── Solar / Non-Solar Hour Peak Demand ────────────────────────────────────
    # Section header is in col E (≈E92): "All India Peak Demand and shortage at Solar and Non-Solar Hour"
    # Solar row ≈ E94 (keyword "solar hr"), Non-Solar row ≈ E95 (keyword "non solar hr")
    # F col = Max Demand Met (MW), H col = time of peak
    E = 5   # column E
    F = 6   # column F — Max Demand Met (MW)
    TH = 8  # column H — time of peak (reuse, distinct from H above)
    section_row = _find_row_in_col(ws, "all india peak demand and shortage", col=E, start=80, max_scan=30)
    if section_row:
        solar_row    = _find_row_in_col(ws, "solar hr",      col=E, start=section_row + 1, max_scan=8)
        nonsolar_row = _find_row_in_col(ws, "non-solar hr",  col=E, start=section_row + 1, max_scan=8)

        if solar_row:
            v = _cell_float(ws, solar_row, F)
            if v is not None:
                result["solar_peak_gw"] = round(v / 1000, 2)
            result["solar_peak_time"] = _excel_time_to_str(ws.cell(row=solar_row, column=TH).value)
            print(f"[GRID] Solar Peak (row {solar_row}): {result.get('solar_peak_gw')} GW @ {result.get('solar_peak_time')}")
        else:
            print("[GRID] WARNING: 'solar hr' row not found in col E")

        if nonsolar_row:
            v = _cell_float(ws, nonsolar_row, F)
            if v is not None:
                result["nonsolar_peak_gw"] = round(v / 1000, 2)
            result["nonsolar_peak_time"] = _excel_time_to_str(ws.cell(row=nonsolar_row, column=TH).value)
            print(f"[GRID] Non-Solar Peak (row {nonsolar_row}): {result.get('nonsolar_peak_gw')} GW @ {result.get('nonsolar_peak_time')}")
        else:
            print("[GRID] WARNING: 'non solar hr' row not found in col E")
    else:
        print("[GRID] WARNING: Solar/Non-Solar peak section not found in MOP_E col E")

    return result


# ── Statewise demand helpers ──────────────────────────────────────────────────

# Keywords that indicate a row is a regional subtotal / header, not a state
_SUBTOTAL_KEYWORDS = ("region", "total", "all india", "northern", "western",
                      "southern", "eastern", "north eastern", "islands")


def _extract_statewise(ws: "_SheetAdapter"):
    """
    Read rows 21–59 from MOP_E sheet:
      Column B (index 2) = state name
      Column E (index 5) = Energy Met (MU)

    Skips rows that are regional subtotals/headers.
    Returns (states_dict, h8_total) where h8_total is the All-India Energy Met total
    (column H of the "Energy Met" row; was H8 until Oct 2026). Used for validation
    here and stored in the CSV's all_india_h8 column.
    """
    states = {}
    for r in range(21, 60):
        name_raw = ws.cell(row=r, column=2).value   # column B = entity/state name
        val_raw  = ws.cell(row=r, column=5).value   # column E = Energy Met (MU)
        if name_raw is None or val_raw is None:
            continue
        name = str(name_raw).strip()
        if not name:
            continue
        # Skip subtotal/header rows
        nl = name.lower()
        if any(kw in nl for kw in _SUBTOTAL_KEYWORDS):
            continue
        try:
            mu = float(str(val_raw).replace(",", "").strip())
        except (ValueError, TypeError):
            continue
        if mu <= 0:
            continue
        states[name] = round(mu, 2)

    # All-India Energy Met (MU), column H of the row labelled "Energy Met".
    # Historically this was always H8, but Grid India inserted a row above it in
    # early Oct 2026, so H8 started holding Peak Shortage (MW) instead. Locate the
    # row by its label (same lookup _parse_mop_e uses for supply.csv).
    energy_row = _find_row(ws, "energy met")
    total_h8 = _cell_float(ws, energy_row, 8) if energy_row else None
    if energy_row is None:
        print("[GRID-STATE] WARNING: 'Energy Met' row not found; All-India total left blank.")

    if not states:
        print("[GRID-STATE] WARNING: No statewise data extracted from rows 21–59.")
        return states, total_h8

    # Validation: sum of states ≈ H8 (All-India total energy met)
    if total_h8:
        state_sum = sum(states.values())
        diff_pct  = abs(state_sum - total_h8) / total_h8 * 100
        if diff_pct > 5:
            print(f"[GRID-STATE] WARNING: State sum ({state_sum:.0f} MU) differs from "
                  f"H8 ({total_h8:.0f} MU) by {diff_pct:.1f}%")
        else:
            print(f"[GRID-STATE] State sum {state_sum:.0f} MU ≈ H8 {total_h8:.0f} MU "
                  f"({diff_pct:.1f}% diff). OK.")

    print(f"[GRID-STATE] Extracted {len(states)} states.")
    return states, total_h8


def _append_statewise_csv(path: str, date_str: str, states: dict, h8_total=None) -> None:
    """
    Append one row of statewise supply to statewise_demand.csv (wide format).
    Header row (first row): date, <state1>, <state2>, ..., all_india_h8
    Data rows: DD/MM/YY, val1, val2, ..., h8_value

    If the file doesn't exist, creates it with header derived from `states` + all_india_h8.
    If `all_india_h8` column is missing from an existing file, adds it (one-time migration).
    If new states appear that aren't in the existing header, logs a warning and skips them.
    """
    import csv as _csv
    from pathlib import Path as _Path

    p = _Path(path)
    H8_COL = "all_india_h8"

    if not p.exists():
        # First write: create header + data row
        sorted_states = sorted(states.keys())
        with open(p, "w", newline="") as f:
            w = _csv.writer(f)
            w.writerow(["date"] + sorted_states + [H8_COL])
            h8_val = round(h8_total, 2) if h8_total else ""
            w.writerow([date_str] + [states.get(s, "") for s in sorted_states] + [h8_val])
        print(f"[GRID-STATE] Created {p.name} with {len(sorted_states)} state columns + {H8_COL}.")
        return

    # Read existing header
    with open(p, newline="") as f:
        reader = _csv.reader(f)
        try:
            header = next(reader)
        except StopIteration:
            header = []

    if not header or header[0].lower() != "date":
        print(f"[GRID-STATE] WARNING: {p.name} has unexpected header. Skipping write.")
        return

    # One-time migration: add all_india_h8 column if missing
    if H8_COL not in header:
        print(f"[GRID-STATE] Migrating {p.name}: adding '{H8_COL}' column to header.")
        with open(p, newline="") as f:
            all_rows = list(_csv.reader(f))
        all_rows[0] = all_rows[0] + [H8_COL]  # extend header
        with open(p, "w", newline="") as f:
            _csv.writer(f).writerows(all_rows)
        header = all_rows[0]

    existing_cols = header[1:]  # everything after "date"

    # Auto-migrate: add new state columns before the h8 column (insert before last col)
    existing_states = [c for c in existing_cols if c != H8_COL]
    new_states = sorted(s for s in states if s not in existing_states)
    if new_states:
        print(f"[GRID-STATE] New states detected — adding columns: {new_states}")
        with open(p, newline="") as f:
            all_rows = list(_csv.reader(f))
        h8_idx = all_rows[0].index(H8_COL) if H8_COL in all_rows[0] else len(all_rows[0])
        all_rows[0][h8_idx:h8_idx] = new_states          # insert names in header
        for row in all_rows[1:]:                          # empty values in data rows only
            row[h8_idx:h8_idx] = [""] * len(new_states)
        with open(p, "w", newline="") as f:
            _csv.writer(f).writerows(all_rows)
        header = all_rows[0]
        existing_cols = header[1:]
        existing_states = [c for c in existing_cols if c != H8_COL]

    # Ensure trailing newline before appending
    if p.stat().st_size > 0:
        with open(p, "rb") as f:
            f.seek(-1, 2)
            if f.read(1) not in (b"\n", b"\r"):
                with open(p, "a") as f2:
                    f2.write("\n")

    h8_val = round(h8_total, 2) if h8_total else ""
    row_vals = [date_str] + [states.get(s, "") for s in existing_states] + [h8_val]
    with open(p, "a", newline="") as f:
        _csv.writer(f).writerow(row_vals)


# ── Demand Source (TimeSeries) ────────────────────────────────────────────────

def _round_to_15min(time_str: str) -> str:
    """Round a 'H:MM' or 'HH:MM' string to the nearest 15-min boundary.
    Uses true nearest rounding (not floor) so e.g. 15:40 → 15:45, 23:55 → 0:00.
    """
    try:
        h, m = map(int, time_str.split(":"))
        total_min = h * 60 + m
        rounded = round(total_min / 15) * 15
        rh, rm = divmod(rounded, 60)
        return f"{rh % 24}:{rm:02d}"
    except Exception:
        return time_str


def _parse_time_series(ws: "_SheetAdapter", target_date: "date") -> dict:
    """
    Read the TimeSeries sheet (96 rows of 15-min data).
    Returns {time_str: {source: mw_value}} for each row.
    Data rows start at row 5 (1-based); headers are rows 1-4.
    Pre-June-1-2026 layout  (1-based): TIME=1, TOTAL=3, NUCLEAR=4, WIND=5, SOLAR=6,
    HYDRO=7, GAS=8, THERMAL=9, STORAGE=10 (PSP+BESS), OTHERS=11
    From June-1-2026: a new col D (STORAGE DEMAND PSP&BESS) shifts every source col by +1.
    """
    if target_date >= date(2026, 6, 1):
        SOURCE_COLS = {
            "nuclear": 5, "wind": 6, "solar": 7,
            "hydro": 8, "gas": 9, "thermal": 10, "storage": 11, "others": 12,
        }
    else:
        SOURCE_COLS = {
            "nuclear": 4, "wind": 5, "solar": 6,
            "hydro": 7, "gas": 8, "thermal": 9, "storage": 10, "others": 11,
        }
    ts = {}
    for r in range(5, ws.max_row + 1):
        raw_val = ws.cell(row=r, column=1).value
        if raw_val is None:
            continue
        time_str = _excel_time_to_str(raw_val) if not isinstance(raw_val, str) else str(raw_val).strip()
        if not time_str or time_str.lower() in ("time", ""):
            continue
        sources = {}
        for src, col in SOURCE_COLS.items():
            cell_val = ws.cell(row=r, column=col).value
            try:
                val = float(cell_val) if cell_val is not None else 0.0
                # Col 11 (Others) was used for total demand in pre-2026 PSP Excel formats.
                # Cap at 20 GW (20000 MW) to guard against the format-change boundary.
                if src == "others" and val > 20000:
                    val = 0.0
                sources[src] = val
            except (ValueError, TypeError):
                sources[src] = 0.0
        ts[time_str] = sources
    return ts


_DS_HEADER = [
    "date",
    "solar_time",
    "solar_nuclear_gw", "solar_wind_gw", "solar_solar_gw", "solar_hydro_gw",
    "solar_gas_gw", "solar_thermal_gw", "solar_storage_gw", "solar_others_gw",
    "nonsolar_time",
    "nonsolar_nuclear_gw", "nonsolar_wind_gw", "nonsolar_solar_gw", "nonsolar_hydro_gw",
    "nonsolar_gas_gw", "nonsolar_thermal_gw", "nonsolar_storage_gw", "nonsolar_others_gw",
]


def _write_demand_source_csv(
    target_date: "date",
    solar_time: str,
    nonsolar_time: str,
    ts_data: dict,
) -> bool:
    csv_path = CSV_PATHS["demand_source"]
    date_str = _format_date(target_date)

    p = Path(csv_path)
    if p.exists():
        with open(p, newline="") as f:
            for row in csv.reader(f):
                if row and row[0].strip() == date_str:
                    print(f"[GRID-SRC] {date_str} already in demand_source.csv — skipping.")
                    return True

    def _gw(src_dict, key):
        return round(src_dict.get(key, 0.0) / 1000, 2)

    solar_key    = _round_to_15min(solar_time)    if solar_time    else ""
    nonsolar_key = _round_to_15min(nonsolar_time) if nonsolar_time else ""

    solar_src    = ts_data.get(solar_key, {})
    nonsolar_src = ts_data.get(nonsolar_key, {})

    if solar_key and not solar_src:
        print(f"[GRID-SRC] WARNING: No TimeSeries row for solar_key={solar_key!r}; available={sorted(ts_data)[:5]}")
    if nonsolar_key and not nonsolar_src:
        print(f"[GRID-SRC] WARNING: No TimeSeries row for nonsolar_key={nonsolar_key!r}")

    row = [
        date_str, solar_time,
        _gw(solar_src, "nuclear"), _gw(solar_src, "wind"), _gw(solar_src, "solar"),
        _gw(solar_src, "hydro"), _gw(solar_src, "gas"), _gw(solar_src, "thermal"),
        _gw(solar_src, "storage"), _gw(solar_src, "others"),
        nonsolar_time,
        _gw(nonsolar_src, "nuclear"), _gw(nonsolar_src, "wind"), _gw(nonsolar_src, "solar"),
        _gw(nonsolar_src, "hydro"), _gw(nonsolar_src, "gas"), _gw(nonsolar_src, "thermal"),
        _gw(nonsolar_src, "storage"), _gw(nonsolar_src, "others"),
    ]

    write_header = not p.exists() or p.stat().st_size == 0
    with open(csv_path, "a", newline="") as f:
        w = csv.writer(f)
        if write_header:
            w.writerow(_DS_HEADER)
        w.writerow(row)

    print(f"[GRID-SRC] Wrote demand source for {date_str}: solar@{solar_key}, nonsolar@{nonsolar_key}")
    return True


# ── Average Daily Demand (TimeSeries daily averages) ─────────────────────────

def _compute_daily_averages(ws: "_SheetAdapter", target_date: "date") -> dict:
    """
    Average all 96 15-min rows in the TimeSeries sheet.
    Returns {key: avg_gw} for total + 8 sources.
    Pre-June-1-2026 layout  (1-based): TOTAL=3, NUCLEAR=4, WIND=5, SOLAR=6,
    HYDRO=7, GAS=8, THERMAL=9, STORAGE=10, OTHERS=11
    From June-1-2026: new col D shifts every source col by +1.
    """
    if target_date >= date(2026, 6, 1):
        COLS = {
            "total": 3, "nuclear": 5, "wind": 6, "solar": 7,
            "hydro": 8, "gas": 9, "thermal": 10, "storage": 11, "others": 12,
        }
    else:
        COLS = {
            "total": 3, "nuclear": 4, "wind": 5, "solar": 6,
            "hydro": 7, "gas": 8, "thermal": 9, "storage": 10, "others": 11,
        }
    sums = {k: 0.0 for k in COLS}
    count = 0
    for r in range(5, ws.max_row + 1):
        time_val = ws.cell(row=r, column=1).value
        if time_val is None:
            continue
        time_str = _excel_time_to_str(time_val) if not isinstance(time_val, str) else str(time_val).strip()
        if not time_str or time_str.lower() == "time":
            continue
        for key, col in COLS.items():
            cell_val = ws.cell(row=r, column=col).value
            try:
                val = float(cell_val) if cell_val is not None else 0.0
                # Col 11 (Others) was used for total demand in pre-2026 PSP Excel formats.
                if key == "others" and val > 20000:
                    val = 0.0
                sums[key] += val
            except (ValueError, TypeError):
                pass
        count += 1
    if count == 0:
        return {}
    return {k: round(sums[k] / count / 1000, 2) for k in COLS}


_AVG_HEADER = [
    "date",
    "nuclear_avg_gw", "wind_avg_gw", "solar_avg_gw", "hydro_avg_gw",
    "gas_avg_gw", "thermal_avg_gw", "storage_avg_gw", "others_avg_gw",
    "total_avg_gw",
]


def _write_avg_daily_demand_csv(target_date: "date", avg_data: dict) -> bool:
    csv_path = CSV_PATHS["avg_daily_demand"]
    date_str = _format_date(target_date)

    p = Path(csv_path)
    if p.exists():
        with open(p, newline="") as f:
            for row in csv.reader(f):
                if row and row[0].strip() == date_str:
                    print(f"[AVG] {date_str} already in average_daily_demand.csv — skipping.")
                    return True

    row = [date_str] + [
        avg_data.get(k, 0.0) for k in [
            "nuclear", "wind", "solar", "hydro",
            "gas", "thermal", "storage", "others", "total",
        ]
    ]
    write_header = not p.exists() or p.stat().st_size == 0
    with open(csv_path, "a", newline="") as f:
        w = csv.writer(f)
        if write_header:
            w.writerow(_AVG_HEADER)
        w.writerow(row)

    print(f"[AVG] Wrote avg daily demand for {date_str}: total_avg={avg_data.get('total', 0):.2f} GW")
    return True


# ── Main ──────────────────────────────────────────────────────────────────────

def scrape_grid_india(target_date=None, excel_url=None, force=False) -> bool:
    """
    Returns True on success. Raises SystemExit(2) if Excel not yet published.

    excel_url: optional pre-fetched URL (skips Playwright discovery).
    force: skip the idempotency check (use during backfill for gap-filling).
    """
    if target_date is None:
        target_date = datetime.now(IST).date() - timedelta(days=1)

    if not force:
        # Idempotency: check supply.csv as representative; all CSVs are written together
        last = _last_date_in_csv(CSV_PATHS["supply"])
        if last and last >= target_date:
            # Also check solar-nonsolar, statewise, and demand_source separately (may lag if newly added)
            last_sn = _last_date_in_csv(CSV_PATHS["demand_solar_nonsolar"])
            last_sw = _last_date_in_csv(CSV_PATHS["statewise_demand"])
            last_ds = _last_date_in_csv(CSV_PATHS["demand_source"])
            if (last_sn and last_sn >= target_date
                    and last_sw and last_sw >= target_date
                    and last_ds and last_ds >= target_date):
                print(f"[GRID] Data for {target_date} already present in all CSVs. Skipping.")
                return True
            # Supply already written but some CSVs missing — proceed to (re-)extract
            print(f"[GRID] Supply up to date but some CSVs need {target_date}. Proceeding.")


    print(f"[GRID] Looking for Excel file for {target_date}...")

    if excel_url is None:
        excel_url = _find_excel_url(target_date)
    if excel_url is None:
        print(f"[GRID] Excel not yet available for {target_date}. Will retry.")
        sys.exit(2)  # GitHub Actions retry signal

    print(f"[GRID] Downloading: {excel_url}")
    try:
        r = requests.get(excel_url, headers=HEADERS, timeout=60)
        r.raise_for_status()
        excel_bytes = r.content
    except Exception as e:
        print(f"[GRID] Failed to download Excel: {e}")
        return False

    ws = _open_sheet(excel_bytes, "MOP_E")
    if ws is None:
        print("[GRID] ERROR: Could not open MOP_E sheet from workbook.")
        return False

    data = _parse_mop_e(ws)
    if not data:
        print("[GRID] ERROR: Could not extract any data from MOP_E sheet.")
        return False

    date_str = _format_date(target_date)
    wrote_any = False

    # Write supply.csv
    if "supply_mu" in data:
        _append_csv(CSV_PATHS["supply"], [date_str, data["supply_mu"]])
        wrote_any = True
    else:
        print("[GRID] WARNING: supply_mu missing — not writing to supply.csv")

    # Write Peak Demand.csv
    if "peak_demand_gw" in data:
        _append_csv(CSV_PATHS["demand"], [date_str, data["peak_demand_gw"]])
        wrote_any = True
    else:
        print("[GRID] WARNING: peak_demand_gw missing — not writing to Peak Demand.csv")

    # Write generation.csv (Date, Total, Coal/Thermal, Renewable)
    if "total_gen_mu" in data:
        thermal  = data.get("thermal_mu", "")
        renewabl = data.get("renewable_mu", "")
        _append_csv(CSV_PATHS["generation"], [date_str, data["total_gen_mu"], thermal, renewabl])
        wrote_any = True
    else:
        print("[GRID] WARNING: total_gen_mu missing — not writing to generation.csv")

    # Write Peak Demand Solar-NonSolar.csv
    if "solar_peak_gw" in data or "nonsolar_peak_gw" in data:
        sn_path = CSV_PATHS["demand_solar_nonsolar"]
        if not Path(sn_path).exists():
            _append_csv(sn_path, ["date", "solar_gw", "solar_time", "nonsolar_gw", "nonsolar_time"])
        _append_csv(sn_path, [
            date_str,
            data.get("solar_peak_gw", ""),
            data.get("solar_peak_time", ""),
            data.get("nonsolar_peak_gw", ""),
            data.get("nonsolar_peak_time", ""),
        ])
        wrote_any = True
        print(f"[GRID] Solar-NonSolar Peak: solar={data.get('solar_peak_gw')} GW, "
              f"nonsolar={data.get('nonsolar_peak_gw')} GW")
    else:
        print("[GRID] WARNING: solar/nonsolar peak missing — not writing to Peak Demand Solar-NonSolar.csv")

    # Write statewise_demand.csv
    statewise, h8_total = _extract_statewise(ws)
    if statewise:
        # Only write if date not already present in statewise CSV
        last_sw = _last_date_in_csv(CSV_PATHS["statewise_demand"])
        if not last_sw or last_sw < target_date:
            _append_statewise_csv(CSV_PATHS["statewise_demand"], date_str, statewise, h8_total)
            wrote_any = True
        else:
            print(f"[GRID-STATE] Statewise data for {target_date} already present. Skipping.")
    else:
        print("[GRID-STATE] WARNING: No statewise data extracted — skipping statewise CSV.")

    # Write demand_source.csv and average_daily_demand.csv from TimeSeries sheet
    solar_time    = data.get("solar_peak_time", "")
    nonsolar_time = data.get("nonsolar_peak_time", "")
    ts_ws = _open_sheet(excel_bytes, "TimeSeries")
    if ts_ws is not None:
        if solar_time or nonsolar_time:
            ts_data = _parse_time_series(ts_ws, target_date)
            _write_demand_source_csv(target_date, solar_time, nonsolar_time, ts_data)
            wrote_any = True
        else:
            print("[GRID-SRC] WARNING: No solar/nonsolar peak times — skipping demand_source.csv.")
        try:
            avg_data = _compute_daily_averages(ts_ws, target_date)
            if avg_data:
                _write_avg_daily_demand_csv(target_date, avg_data)
                wrote_any = True
        except Exception as e:
            print(f"[AVG] WARNING: avg_daily_demand write failed: {e}")
    else:
        print("[GRID-SRC] WARNING: Could not open TimeSeries sheet — skipping demand_source + avg_daily_demand.")

    if wrote_any:
        print(f"[GRID] Done for {target_date}.")
        return True

    print("[GRID] ERROR: No CSV rows written.")
    return False


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--date", help="Target date YYYY-MM-DD (default: yesterday IST)")
    args = parser.parse_args()

    target = None
    if args.date:
        target = date.fromisoformat(args.date)

    success = scrape_grid_india(target)
    sys.exit(0 if success else 1)
