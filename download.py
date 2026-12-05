#!/usr/bin/env python3
"""Download GSI map PNG + PGW pairs via Playwright for rows in values.csv."""

from __future__ import annotations

import argparse
import csv
import shutil
import sys
import time
from pathlib import Path

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent
CSV_PATH = ROOT / "values.csv"
CSV_ENCODING = "cp932"
GSI_URL = (
    "https://maps.gsi.go.jp/#18/32.496529/130.631894/"
    "&base=ort&ls=ort&disp=1&vs=c1g1j0h0k0l0u0t0z0r0s0m0f1&d=m"
)
DEFAULT_OUT = ROOT / "00031_00040"
# Deliberate pacing waits are ~5x the original values to reduce GSI access rate.
PAGE_LOAD_WAIT_MS = 30000
IMAGE_READY_TIMEOUT_MS = 100 * 60 * 1000
DOWNLOAD_TIMEOUT_MS = 50 * 60 * 1000
GOTO_TIMEOUT_MS = 600000
# Fail fast on save dialog (no retries); large image gen still has a long timeout.
FILENAME_DIALOG_TIMEOUT_MS = 120000
TYPE_DELAY_MS = 175
SIZE_POLL_SLEEP_S = 1.5
SIZE_READY_TIMEOUT_S = 150.0
PRE_SAVE_CLICK_WAIT_MS = 5000
DEFAULT_ROW_SLEEP_S = 60.0


def read_rows(path: Path) -> list[list[str]]:
    with path.open(newline="", encoding=CSV_ENCODING) as f:
        return list(csv.reader(f))


def write_rows(path: Path, rows: list[list[str]]) -> None:
    with path.open("w", newline="", encoding=CSV_ENCODING) as f:
        csv.writer(f, lineterminator="\r\n").writerows(rows)


def is_done(row: list[str]) -> bool:
    return len(row) > 7 and row[7].strip() == "done"


def mark_done(rows: list[list[str]], row_id: str) -> None:
    if rows and rows[0] is not None:
        while len(rows[0]) < 8:
            rows[0].append("done" if len(rows[0]) == 7 else "")
        if len(rows[0]) >= 8 and rows[0][7].strip() == "":
            rows[0][7] = "done"
    for row in rows[1:]:
        if row and row[0] == row_id:
            while len(row) < 8:
                row.append("")
            row[7] = "done"
            return
    raise KeyError(f"ID {row_id} not found in CSV")


def fill_input(page, locator, value: str) -> None:
    """Focus/type/blur so GSI's _startCheck/_stopCheck updates the area layer."""
    locator.click()
    page.wait_for_timeout(500)
    locator.fill("")
    locator.type(str(value), delay=TYPE_DELAY_MS)
    page.wait_for_timeout(1250)
    locator.evaluate("el => el.blur()")
    page.wait_for_timeout(1000)


def wait_for_ok_size(
    dlg, min_side: int = 256, timeout_s: float = SIZE_READY_TIMEOUT_S
) -> tuple[int, int]:
    area_frame = dlg.locator(".gsi_threeddialog_content > div").nth(2)
    deadline = time.time() + timeout_s
    last = ("0", "0")
    while time.time() < deadline:
        spans = area_frame.locator("span")
        texts = spans.all_inner_texts()
        if len(texts) >= 2:
            last = (texts[0], texts[1])
            try:
                w, h = int(texts[0]), int(texts[1])
            except ValueError:
                w = h = 0
            ok = dlg.locator("a.threedareadialog_button")
            if w >= min_side and h >= min_side and ok.is_visible():
                return w, h
        time.sleep(SIZE_POLL_SLEEP_S)
    raise RuntimeError(f"size not ready (last={last})")


def save_named_download(page, trigger_locator, filename: str, dest: Path) -> Path:
    """Trigger one save once (no retries) and write the download to dest."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    page.wait_for_timeout(PRE_SAVE_CLICK_WAIT_MS)
    with page.expect_download(timeout=DOWNLOAD_TIMEOUT_MS) as download_info:
        trigger_locator.click()
        page.wait_for_selector(
            ".gsi-topmostwindow-container input.filename",
            timeout=FILENAME_DIALOG_TIMEOUT_MS,
        )
        name_input = page.locator(".gsi-topmostwindow-container input.filename")
        name_input.fill(filename)
        name_input.evaluate(
            "el => { el.dispatchEvent(new Event('input', {bubbles:true}));"
            " el.dispatchEvent(new Event('change', {bubbles:true}));"
            " el.dispatchEvent(new Event('blur', {bubbles:true})); }"
        )
        page.wait_for_timeout(1500)
        page.locator(
            ".gsi-topmostwindow-container a.normalbutton", has_text="保存"
        ).click()
    download = download_info.value
    download.save_as(dest)
    return dest


def process_row(page, row: list[str], out_dir: Path) -> tuple[Path, Path]:
    row_id, png_name, pgw_name, lat_s, lat_n, lon_w, lon_e = row[:7]
    print(f"[ID {row_id}] open map", flush=True)
    page.goto(GSI_URL, wait_until="domcontentloaded", timeout=GOTO_TIMEOUT_MS)
    page.wait_for_timeout(PAGE_LOAD_WAIT_MS)

    page.locator('a.gsi-header-tool-icon.withtitle[title="共有・保存"]').click()
    page.wait_for_timeout(2500)
    page.locator("a.save-image").click()
    page.wait_for_timeout(5000)

    page.locator('label[for="gsi_maptoimagedialog_modeselect_area"]').click()
    page.wait_for_timeout(3000)

    dlg = page.locator(".gsi_dialog").filter(has_text="画像にする範囲を選択")
    area_frame = dlg.locator(".gsi_threeddialog_content > div").nth(2)
    inputs = area_frame.locator("input[type=text]")
    if inputs.count() < 4:
        raise RuntimeError("expected 4 coordinate inputs")

    # Order: south, north, west, east (matches CSV / GSI _latRb,_latLt,_lngLt,_lngRb)
    for i, value in enumerate([lat_s, lat_n, lon_w, lon_e]):
        fill_input(page, inputs.nth(i), value)
        print(f"[ID {row_id}] input[{i}]={inputs.nth(i).input_value()}", flush=True)

    width, height = wait_for_ok_size(dlg)
    print(f"[ID {row_id}] size={width}x{height}", flush=True)

    dlg.locator("a.threedareadialog_button").click()
    print(f"[ID {row_id}] waiting for image generation...", flush=True)
    page.wait_for_selector(".gsi_maptoimage_window", timeout=IMAGE_READY_TIMEOUT_MS)
    page.wait_for_timeout(4000)

    # Uncheck overlays via labels (inputs are custom-styled / often "not visible").
    for checkbox_id in ("gsi_maptoimage_credit_check", "gsi_maptoimage_scaleline_check"):
        box = page.locator(f"#{checkbox_id}")
        if box.count() == 0:
            continue
        # Force-uncheck even when Playwright considers the input hidden.
        checked = box.evaluate("el => !!el.checked")
        if checked:
            page.locator(f'label[for="{checkbox_id}"]').click(force=True)
            page.wait_for_timeout(1000)
            # Fallback: set checked=false directly if label click did not stick.
            if box.evaluate("el => !!el.checked"):
                box.evaluate(
                    "el => { el.checked = false; el.dispatchEvent(new Event('change', {bubbles:true})); }"
                )
    credit_on = page.locator("#gsi_maptoimage_credit_check").evaluate("el => !!el.checked")
    scale_on = page.locator("#gsi_maptoimage_scaleline_check").evaluate("el => !!el.checked")
    print(f"[ID {row_id}] credit={credit_on} scale={scale_on}", flush=True)
    if credit_on or scale_on:
        raise RuntimeError("failed to uncheck credit/scale options")

    png_path = out_dir / png_name
    pgw_path = out_dir / pgw_name
    save_named_download(
        page,
        page.locator(".gsi_maptoimage_window a", has_text="画像を保存"),
        png_name,
        png_path,
    )
    print(f"[ID {row_id}] saved PNG {png_path} ({png_path.stat().st_size} bytes)", flush=True)

    save_named_download(
        page,
        page.locator(".gsi_maptoimage_window a", has_text="ワールドファイルを保存"),
        pgw_name,
        pgw_path,
    )
    print(f"[ID {row_id}] saved PGW {pgw_path} ({pgw_path.stat().st_size} bytes)", flush=True)

    # Reload before next row (per original procedure).
    page.reload(wait_until="domcontentloaded", timeout=GOTO_TIMEOUT_MS)
    page.wait_for_timeout(10000)
    return png_path, pgw_path


def select_targets(
    rows: list[list[str]], id_from: int, id_to: int
) -> list[list[str]]:
    targets = []
    for row in rows[1:]:
        if not row or not row[0].isdigit():
            continue
        rid = int(row[0])
        if id_from <= rid <= id_to:
            targets.append(row)
    return targets


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--from-id", type=int, default=31)
    parser.add_argument("--to-id", type=int, default=40)
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT,
        help="Directory to store PNG/PGW files",
    )
    parser.add_argument("--headed", action="store_true", help="Run non-headless Chromium")
    parser.add_argument(
        "--skip-done",
        action="store_true",
        default=True,
        help="Skip CSV rows already marked done (default: true)",
    )
    parser.add_argument("--no-skip-done", action="store_false", dest="skip_done")
    parser.add_argument(
        "--row-sleep-seconds",
        type=float,
        default=DEFAULT_ROW_SLEEP_S,
        help="Sleep this many seconds after each processed row (default: 60)",
    )
    parser.add_argument(
        "--continue-on-error",
        action="store_true",
        default=True,
        help="On failure, log and continue to the next row (default: true, no retries)",
    )
    parser.add_argument(
        "--no-continue-on-error",
        action="store_false",
        dest="continue_on_error",
    )
    args = parser.parse_args()

    rows = read_rows(CSV_PATH)
    targets = select_targets(rows, args.from_id, args.to_id)
    if not targets:
        print(f"No rows in ID range {args.from_id}-{args.to_id}", file=sys.stderr)
        return 1

    args.out_dir.mkdir(parents=True, exist_ok=True)
    print(f"Output dir: {args.out_dir}", flush=True)
    print(
        f"row_sleep={args.row_sleep_seconds}s continue_on_error={args.continue_on_error}",
        flush=True,
    )

    failures: list[str] = []
    pending_work = [
        row
        for row in targets
        if not (args.skip_done and is_done(row))
    ]

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=not args.headed,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        context = browser.new_context(
            accept_downloads=True,
            locale="ja-JP",
            viewport={"width": 1400, "height": 900},
        )
        page = context.new_page()

        for idx, row in enumerate(targets):
            row_id = row[0]
            if args.skip_done and is_done(row):
                print(f"[ID {row_id}] already done, skip", flush=True)
                continue

            failed = False
            try:
                png_path, pgw_path = process_row(page, row, args.out_dir)
                if not png_path.is_file() or png_path.stat().st_size < 100:
                    raise RuntimeError("PNG missing/too small")
                if not pgw_path.is_file() or pgw_path.stat().st_size < 10:
                    raise RuntimeError("PGW missing/too small")
                mark_done(rows, row_id)
                write_rows(CSV_PATH, rows)
                # Refresh in-memory done flag for this target object.
                while len(row) < 8:
                    row.append("")
                row[7] = "done"
                print(f"[ID {row_id}] marked done in values.csv", flush=True)
            except PlaywrightTimeoutError as exc:
                failed = True
                failures.append(row_id)
                print(f"[ID {row_id}] TIMEOUT: {exc}", file=sys.stderr, flush=True)
                if not args.continue_on_error:
                    context.close()
                    browser.close()
                    return 2
            except Exception as exc:
                failed = True
                failures.append(row_id)
                print(f"[ID {row_id}] ERROR: {exc}", file=sys.stderr, flush=True)
                if not args.continue_on_error:
                    context.close()
                    browser.close()
                    return 3

            if failed and args.continue_on_error:
                # Recreate page/context so one failure does not cascade; do not retry this ID.
                print(f"[ID {row_id}] recreating browser page (no retry)", flush=True)
                try:
                    context.close()
                except Exception:
                    pass
                try:
                    context = browser.new_context(
                        accept_downloads=True,
                        locale="ja-JP",
                        viewport={"width": 1400, "height": 900},
                    )
                    page = context.new_page()
                except Exception as reset_exc:
                    print(f"[ID {row_id}] browser recreate failed: {reset_exc}", flush=True)

            # Sleep between attempted rows (success or fail), except after the last one.
            is_last_pending = row is pending_work[-1] if pending_work else True
            if args.row_sleep_seconds > 0 and not is_last_pending:
                print(
                    f"[ID {row_id}] sleeping {args.row_sleep_seconds:.0f}s before next row"
                    + (" (after failure)" if failed else ""),
                    flush=True,
                )
                time.sleep(args.row_sleep_seconds)

        context.close()
        browser.close()

    if failures:
        print(f"Finished with failures (no retry): {', '.join(failures)}", flush=True)
    else:
        print("All requested rows finished.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
