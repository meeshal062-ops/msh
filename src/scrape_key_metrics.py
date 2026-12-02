from __future__ import annotations

from dataclasses import dataclass, asdict
from pathlib import Path
from datetime import datetime, timedelta
import re
from typing import Iterable

import pandas as pd
from playwright.sync_api import Page, sync_playwright

from config import Settings
from download_report import _click_by_text


def _debug_dump(page: Page, name: str, html: bool = False) -> None:
    """Save quick screenshot + visible text to output/ for GitHub artifact debugging.

    Full HTML dumps can be slow on Angular pages, so they are disabled by default.
    """
    out = Path("output")
    out.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", name)
    try:
        page.screenshot(path=str(out / f"{safe}.png"), full_page=False, timeout=3000)
    except Exception as exc:
        print(f"Could not save screenshot {safe}: {exc}", flush=True)
    try:
        (out / f"{safe}.txt").write_text(page.locator("body").inner_text(timeout=2000), encoding="utf-8")
    except Exception as exc:
        print(f"Could not save text {safe}: {exc}", flush=True)
    if html:
        try:
            (out / f"{safe}.html").write_text(page.content(), encoding="utf-8")
        except Exception as exc:
            print(f"Could not save html {safe}: {exc}", flush=True)


def _click_text_robust(page: Page, texts: Iterable[str], timeout: int = 12000) -> None:
    """Click by text using several strategies, including exact matching first.

    Exact matching is important in Syrve because the menu contains both "Reports" and
    "Reports 2.0". A loose text search for "Reports" may click the wrong section.
    """
    last_error = None
    for text in texts:
        if not text:
            continue
        strategies = [
            # Exact text first
            lambda t=text: page.get_by_text(t, exact=True).first.click(timeout=timeout),
            lambda t=text: page.locator(f"xpath=//*[normalize-space(.)={repr(text)}]").first.click(timeout=timeout),
            lambda t=text: page.get_by_role("button", name=re.compile(rf"^{re.escape(t)}$", re.I)).first.click(timeout=3000),
            # Then partial text
            lambda t=text: page.get_by_text(t, exact=False).first.click(timeout=timeout),
            lambda t=text: page.locator(f"text={t}").first.click(timeout=timeout),
            lambda t=text: page.get_by_role("button", name=re.compile(re.escape(t), re.I)).first.click(timeout=3000),
        ]
        for action in strategies:
            try:
                action()
                return
            except Exception as exc:
                last_error = exc
        # Last resort: JS click exact innerText first, then contains.
        try:
            clicked = page.evaluate(
                """(needle) => {
                    const n = String(needle).trim().toLowerCase();
                    const els = Array.from(document.querySelectorAll('button,a,div,span,li,md-list-item,mat-list-item,*'));
                    let el = els.find(e => (e.innerText || '').trim().toLowerCase() === n);
                    if (!el) el = els.find(e => (e.innerText || '').toLowerCase().includes(n));
                    if (el) { el.click(); return true; }
                    return false;
                }""",
                text,
            )
            if clicked:
                return
        except Exception as exc:
            last_error = exc
    raise RuntimeError(f"Could not click any of these texts: {list(texts)}. Last error: {last_error}")


def _click_reports_section(page: Page, timeout: int = 12000) -> None:
    """Click the legacy Reports section specifically, not Reports 2.0."""
    last_error = None
    # Try exact visible text "Reports".
    for locator in [
        page.get_by_text("Reports", exact=True),
        page.locator("xpath=//*[normalize-space(.)='Reports']"),
        page.get_by_text("التقارير", exact=True),
        page.locator("xpath=//*[normalize-space(.)='التقارير']"),
    ]:
        try:
            locator.first.click(timeout=timeout)
            return
        except Exception as exc:
            last_error = exc

    # If not visible, scroll the left menu downward and try again.
    try:
        page.evaluate("""() => {
            const candidates = Array.from(document.querySelectorAll('aside, nav, md-sidenav, mat-sidenav, div'));
            for (const el of candidates) {
              if ((el.innerText || '').includes('Reports 2.0') || (el.innerText || '').includes('Routine Restaurant')) {
                el.scrollTop = el.scrollHeight;
              }
            }
        }""")
        page.wait_for_timeout(800)
        page.get_by_text("Reports", exact=True).first.click(timeout=timeout)
        return
    except Exception as exc:
        last_error = exc

    raise RuntimeError(f"Could not click the legacy Reports section. Last error: {last_error}")


@dataclass
class ItemMetric:
    branch_code: str
    rank: int
    item_name: str
    qty: str


@dataclass
class BranchMetrics:
    branch_code: str
    sales: str = ""
    net_revenue: str = ""
    bills: str = ""
    average_spend: str = ""
    vat: str = ""
    discount: str = ""
    raw_text_file: str = ""


def _clean_value(value: str) -> str:
    return " ".join(value.replace("\u200f", "").replace("\u200e", "").split())


def _value_after_label(text: str, labels: Iterable[str]) -> str:
    """Extract the first visible value appearing after one of the labels."""
    for label in labels:
        pattern = rf"{re.escape(label)}\s*\n?\s*([^\n]+)"
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            line = _clean_value(match.group(1))
            line = re.split(r"\(|\+\d+%|-\d+%|↑|↓", line)[0].strip()
            return line
    return ""


def _refresh_and_wait_for_dashboard(page: Page, branch_code: str) -> None:
    """Refresh dashboard widgets and wait until Key Metrics labels appear.

    Syrve often opens /dashboard/174327 with a blank canvas until the blue sync button is clicked
    or until widgets finish loading. Reading too early produces only menu text, hence dashes.
    """
    print(f"{branch_code}: refreshing dashboard widgets...", flush=True)
    try:
        # Make sure we are on the Key Metrics dashboard URL after changing stores.
        page.goto(page.url if "dashboard/174327" in page.url else "https://half-million-co.syrve.app/dashboard/index.html#/dashboard/174327", wait_until="domcontentloaded", timeout=20000)
        page.wait_for_timeout(2500)
    except Exception as exc:
        print(f"{branch_code}: dashboard goto skipped/failed: {exc}", flush=True)

    # Close store drawer if it is still open.
    for _ in range(2):
        try:
            txt = page.locator("body").inner_text(timeout=1500)
        except Exception:
            txt = ""
        if "Store" in txt and "CLOSE" in txt:
            try:
                page.get_by_text("CLOSE", exact=True).first.click(timeout=2000)
            except Exception:
                try:
                    page.keyboard.press("Escape")
                except Exception:
                    pass
            page.wait_for_timeout(2000)
        else:
            break

    # Click the blue sync/refresh button if available. It usually renders as material icon 'sync'.
    clicked_refresh = False
    for locator in [
        page.get_by_text("sync", exact=True),
        page.locator("mat-icon:has-text('sync')"),
        page.locator("button:has-text('sync')"),
    ]:
        try:
            locator.first.click(timeout=3000, force=True)
            clicked_refresh = True
            break
        except Exception:
            continue
    if not clicked_refresh:
        # Coordinate fallback: blue refresh button on top-right of content.
        try:
            page.mouse.click(1840, 105)
            clicked_refresh = True
        except Exception:
            pass
    print(f"{branch_code}: refresh clicked={clicked_refresh}", flush=True)

    # Wait until the dashboard contains one of the real KPI/chart labels.
    labels = ["المبيعات", "صافي الإيرادات", "BILLS", "Top 10 items", "Sales vs Forecast", "By Number Sold"]
    try:
        page.wait_for_function(
            """(labels) => {
                const t = document.body.innerText || '';
                return labels.some(l => t.includes(l));
            }""",
            labels,
            timeout=45000,
        )
        print(f"{branch_code}: dashboard widgets detected.", flush=True)
    except Exception as exc:
        print(f"{branch_code}: dashboard widgets were not detected in time: {exc}", flush=True)
        _debug_dump(page, f"{branch_code}_dashboard_no_widgets")


def _get_page_text_after_scroll(page: Page) -> str:
    """Scroll down so lazy-loaded widgets/charts render, then return page text."""
    page.evaluate("window.scrollTo(0, 0)")
    page.wait_for_timeout(700)
    previous_height = 0
    for _ in range(16):
        height = page.evaluate("document.body.scrollHeight")
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        page.wait_for_timeout(800)
        if height == previous_height:
            break
        previous_height = height
    page.evaluate("window.scrollTo(0, 0)")
    page.wait_for_timeout(500)
    return page.locator("body").inner_text(timeout=30000)


def _login_if_needed(page: Page, settings: Settings) -> None:
    page.goto(settings.syrve_url, wait_until="domcontentloaded")
    try:
        page.get_by_label("Username").fill(settings.syrve_username, timeout=10000)
        page.get_by_label("Password").fill(settings.syrve_password)
        page.get_by_role("button", name="Sign in").click()
        page.wait_for_load_state("domcontentloaded", timeout=15000)
    except Exception:
        print("Login form was not visible; continuing.")


def _open_key_metrics(page: Page, settings: Settings) -> None:
    print("Opening Key Metrics page/menu...", flush=True)
    """Open Routine Restaurant Operation -> Reports -> Key Metrics.

    Syrve UI changes text/language and sometimes the report list is already expanded.
    This function tries multiple visible labels and saves debug artifacts if it fails.
    """
    try:
        page.wait_for_load_state("domcontentloaded", timeout=15000)
    except Exception:
        pass
    page.wait_for_timeout(3000)
    _debug_dump(page, "01_before_open_key_metrics")

    # If we are already inside Store Ops / Key Metrics, do nothing.
    try:
        if page.get_by_text("Key Metrics", exact=False).first.is_visible(timeout=3000):
            # It could be the menu item, but if the page title exists this is also fine.
            pass
    except Exception:
        pass

    try:
        _click_text_robust(page, [
            settings.syrve_main_menu_text,
            "Routine Restaurant Ope",
            "Routine Restaurant Operation",
            "Store Ops",
        ], timeout=15000)
        page.wait_for_timeout(2500)
        _debug_dump(page, "02_after_main_menu_click")

        # Try the report directly first. In some Syrve accounts the dashboard URL already opens
        # the Key Metrics dashboard and there is no separate "Key Metrics" menu item.
        try:
            _click_text_robust(page, [settings.syrve_report_name, "Key Metrics"], timeout=4000)
            page.wait_for_load_state("domcontentloaded", timeout=15000)
            page.wait_for_timeout(5000)
            _debug_dump(page, "04_key_metrics_opened_from_menu")
            print("Key Metrics opened from menu.", flush=True)
            return
        except Exception as first_exc:
            print(f"Key Metrics menu item was not visible; trying report sections. Details: {first_exc}")

        try:
            _click_reports_section(page, timeout=5000)
            page.wait_for_timeout(1000)
            _debug_dump(page, "03_after_reports_expand")
            _click_text_robust(page, [settings.syrve_report_name, "Key Metrics"], timeout=5000)
            page.wait_for_load_state("domcontentloaded", timeout=15000)
            page.wait_for_timeout(5000)
            _debug_dump(page, "04_key_metrics_opened_from_reports")
            print("Key Metrics opened from Reports section.", flush=True)
            return
        except Exception as second_exc:
            # Do NOT fail here. The supplied URL is already a dashboard URL (/dashboard/174327).
            # The artifact showed that the account menu does not contain Key Metrics, so we continue
            # with the currently opened dashboard and scrape whatever is visible after branch selection.
            print(f"Could not open Key Metrics from menu; continuing with current dashboard URL. Details: {second_exc}")
            try:
                page.goto(settings.syrve_url, wait_until="networkidle")
            except Exception:
                pass
            page.wait_for_timeout(5000)
            _debug_dump(page, "04_using_current_dashboard")
            print("Continuing with current dashboard.", flush=True)
            return
    except Exception:
        _debug_dump(page, "open_key_metrics_failed")
        raise


def _apply_report_date(page: Page, settings: Settings) -> str:
    """Return target report date.

    The Syrve dashboard opened by the supplied URL already shows the previous business date in
    GitHub Actions. To avoid accidentally moving two days back, we do not click date arrows here.
    If a fixed date picker is needed later, we can add it after seeing the date picker HTML.
    """
    target_date = datetime.now()
    if settings.report_date_mode.lower().strip() == "yesterday":
        target_date = target_date - timedelta(days=1)
    return target_date.strftime("%Y-%m-%d")

def _dismiss_onboarding_if_present(page: Page) -> None:
    """Dismiss any Syrve update / onboarding popup (e.g. 'Menu updated', 'Next', 'Got it')."""
    try:
        page.evaluate("""() => {
            // 1. Click Next/Got it/Close in a loop to step through any tour
            for (let i = 0; i < 6; i++) {
                const btns = Array.from(document.querySelectorAll('button, .mat-button, [role="button"], a, span, div'));
                const nextBtn = btns.find(b => {
                    const t = (b.innerText || '').trim().toLowerCase();
                    const r = b.getBoundingClientRect();
                    return r.width > 0 && r.height > 0 && (t === 'next' || t.startsWith('next') || t === 'got it' || t === 'dismiss' || t === 'close' || t === 'skip' || t === 'done' || t === 'finish' || t === 'حسناً' || t === 'التالي' || t === 'إغلاق' || t === 'تم');
                });
                if (nextBtn) {
                    nextBtn.click();
                }
            }
            // 2. Remove any remaining onboarding dialogs from DOM completely
            document.querySelectorAll('*').forEach(el => {
                const text = (el.innerText || '');
                if ((text.includes('Menu updated') || text.includes('New section structure') || text.includes('Search is now easier')) && el.tagName.toLowerCase() !== 'body' && el.tagName.toLowerCase() !== 'html') {
                    let top = el;
                    while (top && top.parentElement && top.parentElement !== document.body && !top.parentElement.classList?.contains('cdk-overlay-container')) {
                        top = top.parentElement;
                    }
                    if (top && top !== document.body) {
                        top.remove();
                    } else {
                        el.remove();
                    }
                }
            });
            // 3. Remove lingering backdrops if no store picker is active
            document.querySelectorAll('.cdk-overlay-backdrop').forEach(b => {
                const hasStoreDialog = !!document.querySelector('.resto-store-picker-dialog, resto-store-picker-dialog, mat-dialog-container:has-text("Stores"), mat-dialog-container:has-text("Selected ")');
                if (!hasStoreDialog) {
                    b.remove();
                }
            });
        }""")
    except Exception:
        pass


def _select_branch(page: Page, branch_code: str, all_branch_codes: list[str] | None = None) -> None:
    """Select exactly one store/branch in Syrve's multi-select Store drawer or Modal dialog.

    Syrve's store picker can appear as a side drawer (144+ items, CLOSE button) or a modal dialog
    (Selected 1 of 138, Apply/Cancel buttons). If we only tick B60 while another branch is already
    ticked, the dashboard becomes multi-store aggregated. We clear known selected stores first,
    tick the requested branch, then press Apply / CLOSE.
    """
    if not branch_code:
        return
    branch_code = branch_code.upper().strip()
    all_branch_codes = [c.upper().strip() for c in (all_branch_codes or []) if c.strip()]
    clear_codes = []
    for c in ["WH005", "B111", *all_branch_codes, branch_code]:
        if c and c not in clear_codes:
            clear_codes.append(c)

    print(f"Selecting branch {branch_code}...", flush=True)
    _dismiss_onboarding_if_present(page)

    def search_store(code: str) -> None:
        ok = page.evaluate(
            """(code) => {
                const dialogContainers = Array.from(document.querySelectorAll(
                    'mat-dialog-container, [role="dialog"], resto-store-picker-dialog, .store-picker-dialog, .cdk-overlay-pane, .mat-drawer.mat-drawer-opened, .mat-drawer'
                )).filter(c => {
                    const r = c.getBoundingClientRect();
                    const s = window.getComputedStyle(c);
                    const text = (c.innerText || '');
                    const isStoreModal = text.includes('Selected ') || text.includes('Stores') || text.includes('Store') || text.includes('Apply') || text.includes('WH005') || text.includes('B01');
                    return isStoreModal && r.width > 50 && r.height > 50 && s.display !== 'none' && s.visibility !== 'hidden';
                });

                let input = null;
                for (const dlg of dialogContainers) {
                    const inputs = Array.from(dlg.querySelectorAll('input')).filter(i => {
                        const r = i.getBoundingClientRect();
                        const s = window.getComputedStyle(i);
                        return r.width > 20 && r.height > 10 && s.visibility !== 'hidden' && s.display !== 'none' && !i.disabled && !i.readOnly;
                    });
                    if (inputs.length > 0) {
                        input = inputs[0];
                        break;
                    }
                }

                if (!input) {
                    const allInputs = Array.from(document.querySelectorAll('input')).filter(i => {
                        const r = i.getBoundingClientRect();
                        const s = window.getComputedStyle(i);
                        const attr = (i.placeholder + ' ' + (i.getAttribute('aria-label') || '') + ' ' + i.className + ' ' + i.id).toLowerCase();
                        if (attr.includes('global') || attr.includes('quick-search') || i.closest('.search-container') || i.closest('.global-search')) return false;
                        return r.width > 20 && r.height > 10 && s.visibility !== 'hidden' && s.display !== 'none' && !i.disabled && !i.readOnly;
                    });
                    input = allInputs[0];
                }

                if (!input) return {ok: false, count: 0, visible: 0};

                input.focus();
                const nativeSetter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value')?.set;
                if (nativeSetter) {
                    nativeSetter.call(input, '');
                } else {
                    input.value = '';
                }
                input.dispatchEvent(new Event('input', {bubbles: true}));
                input.dispatchEvent(new Event('change', {bubbles: true}));

                if (code) {
                    if (nativeSetter) {
                        nativeSetter.call(input, code);
                    } else {
                        input.value = code;
                    }
                    input.dispatchEvent(new InputEvent('input', {bubbles: true, data: code}));
                    input.dispatchEvent(new Event('input', {bubbles: true}));
                    input.dispatchEvent(new Event('change', {bubbles: true}));
                    input.dispatchEvent(new KeyboardEvent('keyup', {bubbles: true, key: 'Enter'}));
                }
                return {ok: true, matchedInput: input.placeholder || input.className};
            }""",
            code,
        )
        print(f"{branch_code}: search {code} result: {ok}", flush=True)
        if not ok or not ok.get("ok"):
            raise RuntimeError(f"Could not search store {code}. Result={ok}")
        page.wait_for_timeout(900)

    def set_checkbox(code: str, desired: bool) -> dict:
        """Set checkbox for a store row using real mouse coordinates."""
        result = page.evaluate(
            """({code, desired}) => {
                const c = String(code).toLowerCase();
                const dialogContainers = Array.from(document.querySelectorAll(
                    'mat-dialog-container, [role="dialog"], resto-store-picker-dialog, .store-picker-dialog, .cdk-overlay-pane, .mat-drawer.mat-drawer-opened, .mat-drawer'
                )).filter(d => {
                    const r = d.getBoundingClientRect();
                    const s = window.getComputedStyle(d);
                    const text = (d.innerText || '');
                    return (text.includes('Selected ') || text.includes('Stores') || text.includes('Store') || text.includes('Apply') || text.includes('WH005') || text.includes('B01')) &&
                        r.width > 50 && r.height > 50 && s.display !== 'none' && s.visibility !== 'hidden';
                });
                const searchRoot = dialogContainers[0] || document;

                const all = Array.from(searchRoot.querySelectorAll('div,li,section,mat-checkbox,label,span,mat-list-item,tr'));
                let rows = all.map(e => {
                    const text = (e.innerText || '').trim();
                    const r = e.getBoundingClientRect();
                    const style = window.getComputedStyle(e);
                    const visible = r.width > 0 && r.height > 0 && style.visibility !== 'hidden' && style.display !== 'none';
                    return {e, text, r, area: r.width * r.height, visible};
                }).filter(o => {
                    if (!o.visible) return false;
                    const txt = o.text.toLowerCase();
                    if (txt.includes('no results') || txt.includes('not found') || txt.includes('لا توجد نتائج')) return false;
                    const hasCode = txt.includes(c);
                    return hasCode && o.area > 50 && o.area < 250000 && o.r.height >= 14 && o.r.height <= 120;
                });

                rows.sort((a,b) => {
                    const as = a.text.toLowerCase().startsWith(c) ? 0 : 1;
                    const bs = b.text.toLowerCase().startsWith(c) ? 0 : 1;
                    if (as !== bs) return as - bs;
                    return b.r.width - a.r.width;
                });
                const row = rows[0];
                if (!row) return {found: false, changed: false, reason: 'row_not_found'};
                row.e.scrollIntoView({block: 'center', inline: 'center'});
                const rr = row.e.getBoundingClientRect();

                // Find checkbox visually aligned with the row or inside it.
                const boxes = Array.from(searchRoot.querySelectorAll('input[type="checkbox"], [role="checkbox"], mat-checkbox, .mat-mdc-checkbox, mat-pseudo-checkbox, .mat-checkbox, .mdc-checkbox'))
                    .map(e => {
                        const r = e.getBoundingClientRect();
                        const style = window.getComputedStyle(e);
                        return {e, r, visible: r.width > 0 && r.height > 0 && style.display !== 'none' && style.visibility !== 'hidden', area: r.width * r.height};
                    })
                    .filter(o => o.visible && (row.e.contains(o.e) || Math.abs((o.r.y + o.r.height / 2) - (rr.y + rr.height / 2)) < 32));

                boxes.sort((a, b) => {
                    const inA = row.e.contains(a.e) ? 0 : 1;
                    const inB = row.e.contains(b.e) ? 0 : 1;
                    if (inA !== inB) return inA - inB;
                    const as = (a.r.width <= 45 && a.r.height <= 45) ? 0 : 1;
                    const bs = (b.r.width <= 45 && b.r.height <= 45) ? 0 : 1;
                    if (as !== bs) return as - bs;
                    if (a.area !== b.area) return a.area - b.area;
                    return a.r.x - b.r.x;
                });
                const box = boxes[0];

                let checked = false;
                if (box) {
                    const e = box.e;
                    if ('checked' in e) checked = !!e.checked;
                    else if (e.getAttribute('aria-checked') != null) checked = e.getAttribute('aria-checked') === 'true';
                    else checked = /checked|selected|mat-mdc-checkbox-checked|mdc-checkbox--selected|mat-checkbox-checked/.test(String(e.className || '')) || !!e.querySelector('input:checked,.mdc-checkbox--selected,.mat-mdc-checkbox-checked,.mat-checkbox-checked');
                } else {
                    checked = /checked|selected|mat-mdc-checkbox-checked|mdc-checkbox--selected/.test(String(row.e.className || '')) || !!row.e.querySelector('input:checked,.mdc-checkbox--selected,.mat-mdc-checkbox-checked');
                }
                return {
                    found: true,
                    desired,
                    checked,
                    needsClick: checked !== desired,
                    text: row.text.slice(0, 120),
                    row: {x: rr.x, y: rr.y, w: rr.width, h: rr.height},
                    box: box ? {x: box.r.x, y: box.r.y, w: box.r.width, h: box.r.height} : null,
                    boxes: boxes.slice(0, 3).map(o => ({x: o.r.x, y: o.r.y, w: o.r.width, h: o.r.height}))
                };
            }""",
            {"code": code, "desired": desired},
        )
        print(f"{branch_code}: inspect {code} -> {desired}: {result}", flush=True)
        if result.get("found") and result.get("needsClick"):
            box = result.get("box")
            row = result.get("row") or {}
            if box:
                cx = float(box["x"]) + float(box["w"]) / 2
                cy = float(box["y"]) + float(box["h"]) / 2
            else:
                # Checkbox is at the left side of the row.
                cx = float(row.get("x", 1490)) + 14
                cy = float(row.get("y", 500)) + float(row.get("h", 44)) / 2
            print(f"{branch_code}: mouse clicking checkbox for {code} at ({cx:.1f},{cy:.1f})", flush=True)
            page.mouse.click(cx, cy)
            page.wait_for_timeout(500)

            # Check if it toggled; only click fallback if state did not change
            still_needs = page.evaluate("""({code, desired}) => {
                const c = String(code).toLowerCase();
                const all = Array.from(document.querySelectorAll('mat-checkbox, .mat-mdc-checkbox, input[type="checkbox"], tr, div, li, [role="row"]'));
                const match = all.find(e => (e.innerText || '').toLowerCase().includes(c) && e.getBoundingClientRect().width > 0 && e.getBoundingClientRect().height > 0 && e.getBoundingClientRect().height < 100);
                if (!match) return false;
                const cb = match.querySelector('input[type="checkbox"]') || match.querySelector('mat-checkbox') || match;
                let checked = false;
                if ('checked' in cb) checked = !!cb.checked;
                else if (cb.getAttribute('aria-checked') != null) checked = cb.getAttribute('aria-checked') === 'true';
                else checked = /checked|selected|mat-mdc-checkbox-checked/.test(cb.className || '');
                return checked !== desired;
            }""", {"code": code, "desired": desired})

            if still_needs:
                print(f"{branch_code}: mouse click did not change {code}; triggering JS fallback click", flush=True)
                page.evaluate("""({code}) => {
                    const c = String(code).toLowerCase();
                    const all = Array.from(document.querySelectorAll('mat-checkbox, .mat-mdc-checkbox, input[type="checkbox"], tr, div, li, [role="row"]'));
                    const match = all.find(e => (e.innerText || '').toLowerCase().includes(c) && e.getBoundingClientRect().width > 0 && e.getBoundingClientRect().height > 0 && e.getBoundingClientRect().height < 100);
                    if (match) {
                        const cb = match.querySelector('input[type="checkbox"]') || match.querySelector('mat-checkbox') || match;
                        cb.click();
                    }
                }""", {"code": code})
                page.wait_for_timeout(500)
            result["changed"] = True
        else:
            result["changed"] = False
        return result

    try:
        print(f"{branch_code}: saving before-click debug...", flush=True)
        _debug_dump(page, f"branch_{branch_code}_before_click")

        print(f"{branch_code}: opening location selector...", flush=True)
        _dismiss_onboarding_if_present(page)

        opened = False
        for selector in [
            "resto-store-selector .store-picker",
            "resto-store-selector",
            ".store-picker",
            "button:has(mat-icon:has-text('storefront'))",
            "mat-icon:has-text('storefront')",
            ".storefront",
            ".store-name",
            "[data-cy='store-picker']",
            "[data-qa='store-selector']",
        ]:
            try:
                page.locator(selector).first.click(timeout=3000, force=True)
                page.wait_for_timeout(2000)
                body_text = page.locator("body").inner_text(timeout=3000)
                if any(k in body_text for k in ["Store", "Stores", "CLOSE", "Close", "Apply", "All", "B60", "B01", "WH005", "Selected "]):
                    opened = True
                    print(f"{branch_code}: opened selector using {selector}", flush=True)
                    break
            except Exception as exc:
                print(f"{branch_code}: selector {selector} did not open location page: {exc}", flush=True)

        if not opened:
            # Fallback: click storefront element via JS
            try:
                clicked_js = page.evaluate("""() => {
                    const all = Array.from(document.querySelectorAll('mat-icon, button, div, span'));
                    const storeIcon = all.find(e => (e.innerText || '').trim() === 'storefront' && e.getBoundingClientRect().width > 0);
                    if (storeIcon) {
                        (storeIcon.closest('button') || storeIcon.closest('.store-picker') || storeIcon.parentElement || storeIcon).click();
                        return true;
                    }
                    return false;
                }""")
                if clicked_js:
                    page.wait_for_timeout(2000)
                    opened = True
            except Exception:
                pass

        if not opened:
            raise RuntimeError("Location selector did not open; cannot choose branch")

        _debug_dump(page, f"branch_{branch_code}_select_location_opened")

        # Clear known stores first, then tick the requested one.
        for code in clear_codes:
            search_store(code)
            set_checkbox(code, False)
        search_store(branch_code)
        selected = set_checkbox(branch_code, True)
        if not selected.get("found"):
            # Fallback: clear search and try scrolling container
            print(f"{branch_code}: not found after search, clearing search and retrying...", flush=True)
            search_store("")
            page.wait_for_timeout(800)
            selected = set_checkbox(branch_code, True)

        if not selected.get("found"):
            raise RuntimeError(f"Could not find requested branch {branch_code}")

        _debug_dump(page, f"branch_{branch_code}_after_checkbox")

        _dismiss_onboarding_if_present(page)

        print(f"{branch_code}: closing/applying store selector...", flush=True)
        closed = page.evaluate("""() => {
            const btns = Array.from(document.querySelectorAll('resto-store-picker-dialog button, [role="dialog"] button, mat-dialog-container button, .store-picker-dialog button, button'));
            const apply = btns.find(b => {
                const t = (b.innerText || '').trim().toLowerCase();
                const r = b.getBoundingClientRect();
                return (t === 'apply' || t === 'close' || t === 'تطبيق' || t === 'إغلاق') && r.width > 0 && r.height > 0 && !b.disabled;
            });
            if (apply) {
                apply.click();
                apply.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true, view: window}));
                return true;
            }
            return false;
        }""")
        if closed:
            print(f"{branch_code}: closed/applied selector via direct JS button click", flush=True)

        if not closed:
            for locator in [
                page.get_by_role("button", name=re.compile(r"^(apply|تطبيق)$", re.I)),
                page.locator("button:has-text('Apply')"),
                page.locator("button:has-text('APPLY')"),
                page.locator("button:has-text('تطبيق')"),
                page.get_by_text("Apply", exact=True),
                page.get_by_text("APPLY", exact=True),
                page.get_by_text("تطبيق", exact=True),
                page.get_by_role("button", name=re.compile(r"^(close|إغلاق)$", re.I)),
                page.get_by_text("CLOSE", exact=True),
                page.get_by_text("Close", exact=True),
                page.locator("button:has-text('CLOSE')"),
                page.locator("button:has-text('Close')"),
                page.locator("button:has-text('إغلاق')"),
            ]:
                try:
                    if locator.first.is_visible(timeout=1000):
                        locator.first.click(timeout=3000, force=True)
                        closed = True
                        print(f"{branch_code}: closed/applied selector using locator", flush=True)
                        break
                except Exception:
                    continue

        page.wait_for_timeout(2000)
        # Ensure modal/dialog/drawer is closed
        for _ in range(5):
            dialog_open = page.evaluate("""() => {
                const dlg = document.querySelector('mat-dialog-container, resto-store-picker-dialog, [role="dialog"], .store-picker-dialog, .mat-drawer.mat-drawer-opened');
                if (dlg && dlg.getBoundingClientRect().width > 0 && dlg.getBoundingClientRect().height > 0) return true;
                const text = document.body.innerText || '';
                return text.includes('Selected ') && (text.includes('Apply') || text.includes('Cancel'));
            }""")
            if not dialog_open:
                break
            print(f"{branch_code}: dialog still open; clicking Apply via JS / pressing Escape...", flush=True)
            page.evaluate("""() => {
                const btns = Array.from(document.querySelectorAll('button'));
                const apply = btns.find(b => {
                    const t = (b.innerText || '').trim().toLowerCase();
                    return (t === 'apply' || t === 'close' || t === 'تطبيق' || t === 'إغلاق') && !b.disabled;
                });
                if (apply) apply.click();
            }""")
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass
            page.wait_for_timeout(1000)

        page.wait_for_timeout(2000)

        try:
            body_after = page.locator("body").inner_text(timeout=3000)
        except Exception:
            body_after = ""
        print(f"{branch_code}: header/body starts with: {body_after[:220]!r}", flush=True)
        if "2 of 131" in body_after or "3 of 131" in body_after or "4 of 131" in body_after or "5 of 131" in body_after:
            print(f"{branch_code}: WARNING multiple stores still selected. Dashboard may aggregate/blank.", flush=True)
        print(f"{branch_code}: selected; saving quick debug...", flush=True)
        _debug_dump(page, f"branch_{branch_code}_selected")
        print(f"{branch_code}: branch step finished.", flush=True)
    except Exception:
        print(f"{branch_code}: branch selection failed; saving failure debug...", flush=True)
        _debug_dump(page, f"branch_{branch_code}_failed")
        raise


def _extract_metrics(text: str, branch_code: str, raw_text_path: Path) -> BranchMetrics:
    return BranchMetrics(
        branch_code=branch_code,
        sales=_value_after_label(text, ["المبيعات", "Sales"]),
        net_revenue=_value_after_label(text, ["صافي الإيرادات", "Net Revenue", "Net sales"]),
        bills=_value_after_label(text, ["BILLS", "Bills", "الفواتير"]),
        average_spend=_value_after_label(text, ["متوسط الإنفاق", "Average spend", "Avg spend"]),
        vat=_value_after_label(text, ["ضريبة القيمة المضافة", "VAT", "Tax"]),
        discount=_value_after_label(text, ["خصم", "Discount"]),
        raw_text_file=str(raw_text_path),
    )


def _extract_top_items_by_qty_from_svg(page: Page, branch_code: str) -> list[ItemMetric]:
    """Extract Top 10 items by quantity from the rendered chart text.

    The chart in your screenshot is rendered as SVG text. We collect visible SVG text values near the
    'By Number Sold' section and pair item names with numeric quantities. This is heuristic but works
    well for this Syrve chart shape.
    """
    # Ensure the Top 10 chart is rendered.
    try:
        page.get_by_text("Top 10 items").scroll_into_view_if_needed(timeout=8000)
        page.wait_for_timeout(1000)
    except Exception:
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        page.wait_for_timeout(1000)

    svg_texts = page.locator("svg text").all_inner_texts()
    cleaned = [_clean_value(t) for t in svg_texts if _clean_value(t)]

    # Drop axis/legend/title labels. Keep Arabic/English item labels and numeric bar labels.
    ignored = {
        "Top 10 items", "By Number Sold", "By Revenue (with VAT)",
        "Sales by Item, qty", "Sales by item, value",
    }
    candidates = [t for t in cleaned if t not in ignored]

    # The qty chart usually appears before the revenue chart. We only need first 10 item-name + qty pairs.
    # Remove axis ticks like 0, 100, 200, 300, 400.
    no_axis = [t for t in candidates if not re.fullmatch(r"[\d,]+(?:\.\d+)?", t) or int(t.replace(",", "")) not in {0, 100, 200, 300, 400, 500}]

    names: list[str] = []
    qtys: list[str] = []
    for t in no_axis:
        if re.fullmatch(r"[\d,]+(?:\.\d+)?", t):
            qtys.append(t)
        else:
            # Avoid revenue chart labels after we already have enough names and quantities.
            if len(names) < 10:
                names.append(t)
        if len(names) >= 10 and len(qtys) >= 10:
            break

    items: list[ItemMetric] = []
    for idx, (name, qty) in enumerate(zip(names[:10], qtys[:10]), start=1):
        items.append(ItemMetric(branch_code=branch_code, rank=idx, item_name=name, qty=qty))
    return items


def _format_plain_text(report_date: str, metrics: list[BranchMetrics], items: list[ItemMetric]) -> str:
    lines = [f"تقرير Key Metrics - اليوم السابق", f"التاريخ: {report_date}", ""]
    by_branch_items: dict[str, list[ItemMetric]] = {}
    for item in items:
        by_branch_items.setdefault(item.branch_code, []).append(item)

    for m in metrics:
        lines.extend([
            f"الفرع: {m.branch_code}",
            f"إجمالي المبيعات: {m.sales or '-'}",
            f"صافي الإيرادات: {m.net_revenue or '-'}",
            f"عدد الفواتير/BILLS: {m.bills or '-'}",
            f"متوسط الإنفاق: {m.average_spend or '-'}",
            f"VAT: {m.vat or '-'}",
            f"الخصم: {m.discount or '-'}",
            "أكثر 10 أصناف مبيعًا حسب الكمية:",
        ])
        branch_items = by_branch_items.get(m.branch_code, [])
        if branch_items:
            for item in branch_items:
                lines.append(f"{item.rank}. {item.item_name} - {item.qty}")
            lines.append(f"أقل صنف ضمن قائمة Top 10: {branch_items[-1].item_name} - {branch_items[-1].qty}")
        else:
            lines.append("لم يتم استخراج الأصناف من الرسم.")
        lines.append("-" * 35)
    return "\n".join(lines)


def scrape_key_metrics(settings: Settings, output_dir: Path) -> tuple[Path, str, str]:
    output_dir.mkdir(parents=True, exist_ok=True)
    branch_codes = [b.strip().upper() for b in settings.branch_codes.split(",") if b.strip()]
    results: list[BranchMetrics] = []
    all_items: list[ItemMetric] = []
    report_date = ""

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(locale="ar-SA", viewport={"width": 1920, "height": 1080})
        page = context.new_page()
        page.set_default_timeout(12000)

        _login_if_needed(page, settings)
        report_date = _apply_report_date(page, settings)

        for branch_code in branch_codes:
            # Select the branch first. Some branches expose the legacy Reports -> Key Metrics menu,
            # while the default branch may expose only Reports 2.0.
            _select_branch(page, branch_code, branch_codes)
            _open_key_metrics(page, settings)
            _refresh_and_wait_for_dashboard(page, branch_code)
            print(f"{branch_code}: scraping visible dashboard text...", flush=True)
            text = _get_page_text_after_scroll(page)
            raw_text_path = output_dir / f"raw_text_{branch_code}.txt"
            raw_text_path.write_text(text, encoding="utf-8")
            metrics = _extract_metrics(text, branch_code, raw_text_path)
            print(f"{branch_code}: extracting top items...", flush=True)
            branch_items = _extract_top_items_by_qty_from_svg(page, branch_code)

            # Fail fast instead of sending misleading dashes. This means the dashboard widgets did not load
            # or we are not on the real Key Metrics page.
            if not any([metrics.sales, metrics.net_revenue, metrics.bills, metrics.average_spend, metrics.vat, metrics.discount]) and not branch_items:
                _debug_dump(page, f"{branch_code}_no_metrics_extracted")
                raise RuntimeError(
                    f"No Key Metrics values were extracted for {branch_code}. "
                    "The page visible to automation does not contain sales widgets. "
                    "Use the exact URL of the Key Metrics page after it shows numbers, or switch to Reports 2.0/Sales by Product as the data source."
                )

            results.append(metrics)
            all_items.extend(branch_items)
            print(f"{branch_code}: done.", flush=True)

        context.close()
        browser.close()

    df = pd.DataFrame([asdict(r) for r in results])
    items_df = pd.DataFrame([asdict(i) for i in all_items])
    report_path = output_dir / "key_metrics_summary.xlsx"
    with pd.ExcelWriter(report_path, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name="Key Metrics")
        items_df.to_excel(writer, index=False, sheet_name="Top Items Qty")

    plain_text = _format_plain_text(report_date, results, all_items)
    rows = "".join(
        f"<tr><td>{r.branch_code}</td><td>{r.sales}</td><td>{r.net_revenue}</td><td>{r.bills}</td><td>{r.average_spend}</td><td>{r.vat}</td><td>{r.discount}</td></tr>"
        for r in results
    )
    items_html = "".join(
        f"<tr><td>{i.branch_code}</td><td>{i.rank}</td><td>{i.item_name}</td><td>{i.qty}</td></tr>"
        for i in all_items
    )
    html = f"""
    <div dir="rtl" style="font-family: Arial, sans-serif; line-height: 1.7">
      <h2>تقرير Key Metrics - اليوم السابق</h2>
      <p><b>التاريخ:</b> {report_date}</p>
      <h3>ملخص الفروع</h3>
      <table border="1" cellpadding="8" cellspacing="0" style="border-collapse: collapse">
        <tr><th>الفرع</th><th>إجمالي المبيعات</th><th>صافي الإيرادات</th><th>Bills</th><th>متوسط الإنفاق</th><th>VAT</th><th>الخصم</th></tr>
        {rows}
      </table>
      <h3>أكثر 10 أصناف مبيعًا حسب الكمية</h3>
      <table border="1" cellpadding="8" cellspacing="0" style="border-collapse: collapse">
        <tr><th>الفرع</th><th>الترتيب</th><th>الصنف</th><th>الكمية</th></tr>
        {items_html}
      </table>
      <p>ملاحظة: الأقل هنا هو آخر صنف داخل قائمة Top 10 المعروضة في Syrve، وليس أقل صنف من جميع الأصناف إلا إذا وفر النظام تقريرًا شاملًا بكل الأصناف.</p>
    </div>
    """
    return report_path, html, plain_text
