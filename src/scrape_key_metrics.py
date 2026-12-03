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
        pattern = rf"(?:^|\n)\s*{re.escape(label)}\s*\n+\s*([^\n]+)"
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            line = _clean_value(match.group(1))
            line = re.split(r"\(|\+\d+%|-\d+%|↑|↓", line)[0].strip()
            if line:
                return line
    return ""


def _refresh_and_wait_for_dashboard(page: Page, branch_code: str) -> None:
    """Refresh dashboard widgets and wait until Key Metrics labels appear.

    Syrve often opens with a blank canvas until the blue sync button is clicked
    or until widgets finish loading.
    """
    print(f"{branch_code}: refreshing dashboard widgets...", flush=True)
    _dismiss_onboarding_if_present(page)

    # Click the blue sync/refresh button if available. It usually renders as material icon 'sync'.
    clicked_refresh = False
    for locator in [
        page.get_by_text("sync", exact=True),
        page.locator("mat-icon:has-text('sync')"),
        page.locator("button:has-text('sync')"),
    ]:
        try:
            locator.first.click(timeout=2000, force=True)
            clicked_refresh = True
            break
        except Exception:
            continue
    if not clicked_refresh:
        try:
            page.evaluate("""() => {
                const icons = Array.from(document.querySelectorAll('mat-icon, button, div, span'));
                const sync = icons.find(i => (i.innerText || '').trim() === 'sync' && i.getBoundingClientRect().width > 0);
                if (sync) sync.click();
            }""")
            clicked_refresh = True
        except Exception:
            pass
    print(f"{branch_code}: refresh clicked={clicked_refresh}", flush=True)

    # Wait for dashboard widgets or data to appear
    page.wait_for_timeout(4000)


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
        page.wait_for_timeout(3000)
    except Exception:
        print("Login form was not visible; continuing.")

    # After login, ensure we navigate directly to the target Key Metrics dashboard URL
    if "rgm/dashboard" not in page.url and "storeops" not in page.url:
        print(f"Navigating to exact dashboard URL after login: {settings.syrve_url}", flush=True)
        try:
            page.goto(settings.syrve_url, wait_until="domcontentloaded", timeout=20000)
            page.wait_for_timeout(3000)
        except Exception as exc:
            print(f"Goto {settings.syrve_url} warning: {exc}", flush=True)


def _open_key_metrics(page: Page, settings: Settings) -> None:
    print("Checking Key Metrics page...", flush=True)
    try:
        page.wait_for_load_state("domcontentloaded", timeout=15000)
    except Exception:
        pass
    page.wait_for_timeout(2000)
    _dismiss_onboarding_if_present(page)

    # 1. If URL or page is already on Key Metrics / Store Ops dashboard, return immediately
    if "rgm/dashboard" in page.url or "storeops" in page.url:
        print(f"Already on Key Metrics dashboard ({page.url}).", flush=True)
        return

    try:
        print(f"Navigating to {settings.syrve_url}...", flush=True)
        page.goto(settings.syrve_url, wait_until="domcontentloaded", timeout=20000)
        page.wait_for_timeout(3000)
        return
    except Exception as exc:
        print(f"Goto error: {exc}", flush=True)

    _debug_dump(page, "04_after_open_key_metrics")


def _apply_report_date(page: Page, settings: Settings) -> str:
    """Select the exact report date using the 'Select date' popup modal on each branch."""
    now = datetime.now()
    target_dt = now - timedelta(days=1)
    if settings.report_date_mode:
        mode = settings.report_date_mode.strip()
        if mode.lower() == "today":
            target_dt = now
        elif mode.lower() == "yesterday":
            target_dt = now - timedelta(days=1)
        else:
            for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y", "%Y/%m/%d"):
                try:
                    target_dt = datetime.strptime(mode, fmt)
                    break
                except ValueError:
                    pass

    target_date_str = target_dt.strftime("%Y-%m-%d")
    target_day = target_dt.day
    target_month_abbr = target_dt.strftime("%b")
    target_month_full = target_dt.strftime("%B")
    target_year = target_dt.year
    print(f"Setting report date via popup to target: {target_date_str} ({target_day} {target_month_abbr} {target_year})...", flush=True)

    # 1. Switch to Day view 'D' if available in period switcher
    try:
        page.evaluate("""() => {
            const btns = Array.from(document.querySelectorAll('button, a, div, span, md-button, mat-button, [role="button"]'));
            const dayBtn = btns.find(b => (b.innerText || '').trim() === 'D' && b.getBoundingClientRect().width > 0 && b.getBoundingClientRect().top < 100);
            if (dayBtn) {
                const target = dayBtn.closest('button') || dayBtn.closest('[role="button"]') || dayBtn;
                target.click();
            }
        }""")
        page.wait_for_timeout(800)
    except Exception:
        pass

    # 2. Click on the date text in the top bar to open the 'Select date' popup
    popup_opened = False
    try:
        popup_opened = page.evaluate("""() => {
            const els = Array.from(document.querySelectorAll('header button, header div, header span, .top-bar button, .top-bar div, .top-bar span, .header button, .header div, .header span, button, div, span'));
            const dateEl = els.find(e => {
                const t = (e.innerText || '').trim();
                const r = e.getBoundingClientRect();
                return r.top < 100 && r.left >= 70 && r.left <= 850 && r.width >= 35 && (
                    /[A-Za-z]{3}/.test(t) || /\\d{1,2}[/-]\\d{1,2}/.test(t)
                ) && !t.includes('Store Ops') && !t.includes('Key Metrics') && !t.includes('Sign out') && !t.includes('Inventory');
            });
            if (dateEl) {
                const clickTarget = dateEl.closest('button') || dateEl.closest('[role="button"]') || dateEl;
                clickTarget.click();
                return true;
            }
            return false;
        }""")
        page.wait_for_timeout(1500)
    except Exception as exc:
        print(f"Error clicking date text in header: {exc}", flush=True)

    _debug_dump(page, "after_click_date_header")

    # 3. Inside the 'Select date' / calendar popup:
    try:
        # 3a. If 'Yesterday' / 'أمس' preset is available in popup, try clicking it
        preset_clicked = page.evaluate("""() => {
            const btns = Array.from(document.querySelectorAll('mat-dialog-container button, [role="dialog"] button, .modal button, md-dialog button, mat-dialog-container div, [role="dialog"] div, span, a'));
            const targetPreset = btns.find(b => {
                const t = (b.innerText || '').trim().toLowerCase();
                const r = b.getBoundingClientRect();
                return r.width > 0 && r.height > 0 && (
                    t === 'yesterday' || t === 'أمس' || t === 'اليوم السابق'
                );
            });
            if (targetPreset) {
                targetPreset.click();
                return true;
            }
            return false;
        }""")
        print(f"Yesterday preset clicked in popup: {preset_clicked}", flush=True)

        if not preset_clicked:
            # 3b. Navigate month in calendar if needed (e.g. from Nov to Dec)
            for _ in range(6):
                cal_month_info = page.evaluate("""() => {
                    const els = Array.from(document.querySelectorAll('mat-calendar-header, .mat-calendar-period-button, .mat-calendar-header, .calendar-header, mat-dialog-container, [role="dialog"], resto-date-picker'));
                    for (const el of els) {
                        const t = (el.innerText || '').trim();
                        if (t) return t;
                    }
                    return document.body.innerText;
                }""")
                
                if target_month_abbr.lower() in cal_month_info.lower() or target_month_full.lower() in cal_month_info.lower():
                    print(f"Calendar month matches target: {target_month_abbr}", flush=True)
                    break
                else:
                    print(f"Target month {target_month_abbr} not visible yet; clicking next month in calendar...", flush=True)
                    page.evaluate("""() => {
                        const nextBtns = Array.from(document.querySelectorAll('.mat-calendar-next-button, .next-month, button[aria-label*="Next month"], mat-dialog-container button, [role="dialog"] button'));
                        const btn = nextBtns.find(b => {
                            const t = (b.innerText || '').trim();
                            const aria = (b.getAttribute('aria-label') || '').toLowerCase();
                            return aria.includes('next') || t === 'chevron_right' || t === '>' || t === 'arrow_forward';
                        });
                        if (btn) btn.click();
                    }""")
                    page.wait_for_timeout(800)

            # 3c. Click the target day number inside the calendar / dialog
            clicked_day = page.evaluate("""(dayNum) => {
                const strDay = String(dayNum);
                const padDay = strDay.padStart(2, '0');
                
                const cells = Array.from(document.querySelectorAll('mat-calendar-body-cell, .mat-calendar-body-cell, td, .calendar-day, mat-dialog-container button, [role="dialog"] button, [role="gridcell"]'));
                const cell = cells.find(c => {
                    const t = (c.innerText || '').trim();
                    const r = c.getBoundingClientRect();
                    return (t === strDay || t === padDay) && r.width > 0 && r.height > 0 && r.top > 50;
                });
                if (cell) {
                    const target = cell.closest('button') || cell.closest('[role="button"]') || cell;
                    target.click();
                    return true;
                }
                return false;
            }""", target_day)
            print(f"Target day {target_day} clicked in calendar: {clicked_day}", flush=True)
            page.wait_for_timeout(1000)

        # 3d. Click OK / Apply / Save / Ok / موافق button if present in dialog
        clicked_ok = page.evaluate("""() => {
            const btns = Array.from(document.querySelectorAll('mat-dialog-container button, [role="dialog"] button, .modal button, md-dialog button, button, [role="button"]'));
            const okBtn = btns.find(b => {
                const t = (b.innerText || '').trim().toLowerCase();
                const r = b.getBoundingClientRect();
                return r.width > 0 && r.height > 0 && (
                    t === 'ok' || t === 'apply' || t === 'save' || t === 'select' ||
                    t === 'موافق' || t === 'تطبيق' || t === 'حفظ'
                );
            });
            if (okBtn) {
                okBtn.click();
                return true;
            }
            return false;
        }""")
        print(f"Clicked OK/Apply button in date popup: {clicked_ok}", flush=True)
        page.wait_for_timeout(1500)
    except Exception as exc:
        print(f"Date popup interaction warning: {exc}", flush=True)

    _debug_dump(page, "after_date_popup_applied")

    # 4. Final verification of visible date in top bar
    try:
        final_date_text = page.evaluate("""() => {
            const els = Array.from(document.querySelectorAll('header button, header div, header span, .top-bar div, .top-bar span, .header div, .header span, button, span, div'));
            const dateEl = els.find(e => {
                const t = (e.innerText || '').trim();
                const r = e.getBoundingClientRect();
                return r.top < 100 && r.left >= 70 && r.left <= 850 && r.width >= 30 && (
                    /[A-Za-z]{3}/.test(t) || /\\d{1,2}[/-]\\d{1,2}/.test(t)
                );
            });
            return dateEl ? (dateEl.innerText || '').trim() : '';
        }""")
        print(f"Final verified header date for branch: '{final_date_text}'", flush=True)
    except Exception:
        pass

    return target_date_str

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
    clear_codes = [c for c in ["WH005", "B111", *all_branch_codes] if c and c != branch_code]

    print(f"Selecting branch {branch_code}...", flush=True)
    _dismiss_onboarding_if_present(page)

    def search_store(code: str) -> None:
        _dismiss_onboarding_if_present(page)
        ok = page.evaluate(
            """(code) => {
                const dlgs = Array.from(document.querySelectorAll(
                    'mat-dialog-container, resto-store-picker-dialog, [role="dialog"], .store-picker-dialog, .cdk-overlay-pane, .mat-drawer.mat-drawer-opened, .mat-drawer'
                )).filter(c => {
                    const text = (c.innerText || '');
                    return (text.includes('Selected ') || text.includes('Stores') || text.includes('Store') || text.includes('Apply') || text.includes('WH005') || text.includes('B01'));
                });
                const dlg = dlgs[0];
                if (!dlg) return {ok: false, reason: 'store_dialog_not_found'};

                const inputs = Array.from(dlg.querySelectorAll('input')).filter(i => {
                    const r = i.getBoundingClientRect();
                    return r.width > 20 && r.height > 10 && !i.disabled && !i.readOnly;
                });
                if (inputs.length === 0) return {ok: false, reason: 'store_input_not_found'};
                const input = inputs[0];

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
        page.wait_for_timeout(700)

    def set_checkbox(code: str, desired: bool) -> dict:
        """Set checkbox for a store row using direct DOM click."""
        _dismiss_onboarding_if_present(page)
        result = page.evaluate(
            """({code, desired}) => {
                const c = String(code).toUpperCase().trim();
                const dlgs = Array.from(document.querySelectorAll('mat-dialog-container, resto-store-picker-dialog, [role="dialog"], .store-picker-dialog, .mat-drawer.mat-drawer-opened, .mat-drawer'));
                const dlg = dlgs.find(d => (d.innerText || '').includes('Stores') || (d.innerText || '').includes('Selected '));
                if (!dlg) return {found: false, reason: 'dialog_not_found'};

                const items = Array.from(dlg.querySelectorAll('resto-store-list-item, .store-list-item, mat-list-item, tr, [role="row"], li, div')).filter(el => {
                    const t = (el.innerText || '').toUpperCase();
                    const r = el.getBoundingClientRect();
                    return t.includes(c) && r.width > 50 && r.height > 10 && r.height < 90;
                });

                const checkboxes = Array.from(dlg.querySelectorAll('mat-checkbox, .mat-mdc-checkbox, input[type="checkbox"], [role="checkbox"], .mdc-checkbox, mat-pseudo-checkbox')).filter(cb => {
                    const r = cb.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                });

                let targetCheckbox = null;
                if (items.length > 0) {
                    targetCheckbox = items[0].querySelector('mat-checkbox, .mat-mdc-checkbox, input[type="checkbox"], [role="checkbox"], .mdc-checkbox, mat-pseudo-checkbox') || items[0];
                } else if (checkboxes.length > 0) {
                    targetCheckbox = checkboxes[checkboxes.length - 1];
                }

                if (!targetCheckbox) return {found: false, reason: 'checkbox_not_found'};

                const headerText = dlg.innerText || '';
                const isZeroSelected = headerText.includes('Selected 0 of') || headerText.includes('Select at least one store');
                const isOneSelected = headerText.includes('Selected 1 of');

                let currentlyChecked = false;
                if (isZeroSelected) currentlyChecked = false;
                else if (targetCheckbox.getAttribute('aria-checked') != null) currentlyChecked = targetCheckbox.getAttribute('aria-checked') === 'true';
                else if ('checked' in targetCheckbox) currentlyChecked = !!targetCheckbox.checked;
                else currentlyChecked = /checked|selected/.test(targetCheckbox.className || '');

                if (currentlyChecked !== desired) {
                    targetCheckbox.click();
                    return {found: true, desired, wasChecked: currentlyChecked, clicked: true};
                }
                return {found: true, desired, wasChecked: currentlyChecked, clicked: false};
            }""",
            {"code": code, "desired": desired},
        )
        print(f"{branch_code}: set_checkbox {code} -> {desired}: {result}", flush=True)
        page.wait_for_timeout(600)
        return result

    try:
        print(f"{branch_code}: saving before-click debug...", flush=True)
        _debug_dump(page, f"branch_{branch_code}_before_click")

        print(f"{branch_code}: opening location selector...", flush=True)
        _dismiss_onboarding_if_present(page)

        opened = False

        # 1. Click the store button in the top bar (top < 100px, left between 70px and 600px)
        try:
            opened_js = page.evaluate("""() => {
                const elements = Array.from(document.querySelectorAll('header button, header div, header span, header [role="button"], mat-toolbar button, .top-bar button, .top-bar div, button, div, span'));
                const cand = elements.find(el => {
                    const t = (el.innerText || '').trim();
                    const r = el.getBoundingClientRect();
                    return r.top < 100 && r.left >= 70 && r.left <= 600 && r.width >= 35 && r.height >= 18 && (
                        t.includes('WH') || t.includes('B0') || t.includes('B1') || t.includes('B2') ||
                        t.includes('B3') || t.includes('B4') || t.includes('B5') || t.includes('B6') ||
                        t.includes('B7') || t.includes('B8') || t.includes('B9') || t.includes('Al Khobar') ||
                        t.includes('Hail') || t.includes('Unaizah') || t.includes('Buraidah') ||
                        t.includes('Break') || t.includes('Store') || t.includes('storefront')
                    ) && !t.includes('Store Ops') && !t.includes('Key Metrics');
                });
                if (cand) {
                    const btn = cand.closest('button') || cand.closest('[role="button"]') || cand;
                    btn.click();
                    return {ok: true, text: (btn.innerText || cand.innerText || '').trim()};
                }
                return {ok: false};
            }""")
            if opened_js and opened_js.get("ok"):
                page.wait_for_timeout(1500)
                body_text = page.locator("body").inner_text(timeout=2000)
                if any(k in body_text for k in ["Select location", "Stores", "CLOSE", "Close", "Apply", "All", "B60", "B01", "WH005", "Selected "]):
                    opened = True
                    print(f"{branch_code}: opened selector via topbar store button: {opened_js}", flush=True)
        except Exception:
            pass

        # 2. Try candidate store texts
        if not opened:
            for name_candidate in ["Al Khobar WH", "Al Khobar", "WH005", *all_branch_codes]:
                try:
                    loc = page.locator(f"text={name_candidate}").first
                    if loc.is_visible(timeout=1000):
                        loc.click(timeout=2000, force=True)
                        page.wait_for_timeout(1500)
                        body_text = page.locator("body").inner_text(timeout=2000)
                        if any(k in body_text for k in ["Select location", "Stores", "CLOSE", "Close", "Apply", "All", "B60", "B01", "Selected ", "WH005"]):
                            opened = True
                            print(f"{branch_code}: opened selector by clicking store text '{name_candidate}'", flush=True)
                            break
                except Exception:
                    continue

        # 3. Try standard store selectors
        if not opened:
            for selector in [
                "resto-store-selector .store-picker",
                "resto-store-selector",
                ".store-picker",
                "button:has(mat-icon:has-text('storefront'))",
                "mat-icon:has-text('storefront')",
                ".storefront",
                ".store-name",
                ".store-select",
                "[data-cy='store-picker']",
                "[data-qa='store-selector']",
                "header button",
                "mat-toolbar button",
            ]:
                try:
                    loc = page.locator(selector).first
                    if loc.is_visible(timeout=1000):
                        loc.click(timeout=3000, force=True)
                        page.wait_for_timeout(1500)
                        body_text = page.locator("body").inner_text(timeout=2000)
                        if any(k in body_text for k in ["Select location", "Store", "Stores", "CLOSE", "Close", "Apply", "All", "B60", "B01", "WH005", "Selected "]):
                            opened = True
                            print(f"{branch_code}: opened selector using {selector}", flush=True)
                            break
                except Exception as exc:
                    pass

        if not opened:
            raise RuntimeError("Location selector did not open; cannot choose branch")

        _debug_dump(page, f"branch_{branch_code}_select_location_opened")

        # 1. Check if the opened menu is a direct single-select location list (e.g. "Select location")
        clicked_direct = page.evaluate("""(code) => {
            const c = String(code).toUpperCase().trim();
            const all = Array.from(document.querySelectorAll('mat-option, [role="option"], .mat-menu-item, .mat-list-item, button, a, li, div, span'));
            const matching = all.filter(el => {
                const t = (el.innerText || '').toUpperCase().trim();
                const r = el.getBoundingClientRect();
                return r.width > 20 && r.height >= 15 && r.height <= 70 && t.length < 80 && (
                    t.startsWith(c + ' ') ||
                    t.startsWith(c + ',') ||
                    t.startsWith(c + '-') ||
                    t.startsWith(c + '\t') ||
                    t === c
                );
            });
            if (matching.length > 0) {
                // Pick the specific innermost element with the shortest text
                matching.sort((a, b) => (a.innerText || '').length - (b.innerText || '').length);
                const target = matching[0];
                target.scrollIntoView?.();
                target.click();
                return {ok: true, text: (target.innerText || '').trim()};
            }
            return {ok: false};
        }""", branch_code)

        if clicked_direct and clicked_direct.get("ok"):
            print(f"{branch_code}: selected branch directly from location dropdown: {clicked_direct}", flush=True)
            page.wait_for_timeout(2500)
            _debug_dump(page, f"branch_{branch_code}_selected")
            print(f"{branch_code}: branch step finished.", flush=True)
            return

        # 2. Multi-select dialog variant: uncheck any currently checked stores in the dialog
        uncheck_res = page.evaluate("""() => {
            const dlgs = Array.from(document.querySelectorAll('mat-dialog-container, resto-store-picker-dialog, [role="dialog"], .store-picker-dialog, .mat-drawer.mat-drawer-opened, .mat-drawer'));
            const dlg = dlgs.find(d => (d.innerText || '').includes('Stores') || (d.innerText || '').includes('Selected '));
            if (!dlg) return {ok: false};
            const checkedBoxes = Array.from(dlg.querySelectorAll('mat-checkbox.mat-mdc-checkbox-checked, mat-checkbox.mat-checkbox-checked, input[type="checkbox"]:checked, [aria-checked="true"]'));
            for (const cb of checkedBoxes) {
                cb.click();
            }
            return {ok: true, uncheckedCount: checkedBoxes.length};
        }""")
        print(f"{branch_code}: uncheck existing stores: {uncheck_res}", flush=True)
        page.wait_for_timeout(600)

        # 3. Search for the target branch
        search_store(branch_code)
        page.wait_for_timeout(800)

        # 4. Check the target branch in the search results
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
        sales=_value_after_label(text, ["SALES", "Sales", "المبيعات", "إجمالي المبيعات"]),
        net_revenue=_value_after_label(text, ["NET REVENUE", "Net Revenue", "Net sales", "Net Sales", "صافي الإيرادات"]),
        bills=_value_after_label(text, ["BILLS", "Bills", "Orders", "الفواتير", "عدد الفواتير"]),
        average_spend=_value_after_label(text, ["AVERAGE SPEND", "Average spend", "Avg spend", "Avg. spend", "متوسط الإنفاق"]),
        vat=_value_after_label(text, ["VAT", "Tax", "ضريبة القيمة المضافة", "الضريبة"]),
        discount=_value_after_label(text, ["DISCOUNTS", "Discounts", "Discount", "الخصم", "خصم", "خصومات"]),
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


BRANCH_DISPLAY_NAMES = {
    "B26": "B26 - Buraydah Rehab",
    "B45": "B45 - Unaizah",
    "B60": "B60 - Hail",
    "B105": "B105 - Buraydah Farm",
    "B63": "B63 - Break station",
}


def _branch_display_name(branch_code: str, fallback: str = "") -> str:
    return BRANCH_DISPLAY_NAMES.get(branch_code.upper().strip(), fallback or branch_code)


def _money_to_float(value: str) -> float:
    if not value:
        return 0.0
    cleaned = re.sub(r"[^\d.]", "", value.replace(",", ""))
    try:
        return float(cleaned)
    except Exception:
        return 0.0


def _format_plain_text(report_date: str, metrics: list[BranchMetrics], items: list[ItemMetric], sales_target: float = 67059) -> str:
    """Format WhatsApp report in clean English."""
    lines = [
        "Sales Dashboard Report - Previous Business Day",
        f"Business date: {report_date}",
        "",
    ]

    total_sales = sum(_money_to_float(m.sales) for m in metrics)
    total_net = sum(_money_to_float(m.net_revenue) for m in metrics)
    total_bills = sum(int(re.sub(r"\D", "", m.bills) or 0) for m in metrics)
    total_discount = sum(_money_to_float(m.discount) for m in metrics)
    target_achievement = (total_net / sales_target * 100) if sales_target else 0
    target_gap = total_net - sales_target

    if total_sales or total_net:
        lines.extend([
            "Overall Summary",
            f"Total Net Sales: {total_net:,.2f} SAR",
            f"Sales Target: {sales_target:,.2f} SAR",
            f"Target Achievement: {target_achievement:.2f}%",
            f"Target Gap: {target_gap:+,.2f} SAR",
            f"Total Orders (Bills): {total_bills:,}",
            f"Total Discount: {total_discount:,.2f} SAR",
            "",
            "=" * 34,
        ])

    by_branch_items: dict[str, list[ItemMetric]] = {}
    for item in items:
        by_branch_items.setdefault(item.branch_code, []).append(item)

    for m in metrics:
        branch_title = _branch_display_name(m.branch_code)
        lines.extend([
            f"Branch: {branch_title}",
            f"Net Sales: {m.net_revenue or '-'} SAR",
            f"Gross Sales: {m.sales or '-'} SAR",
            f"Orders (Bills): {m.bills or '-'}",
            f"Average Order Amount: {m.average_spend or '-'} SAR",
            f"Discount Amount: {m.discount or '-'} SAR",
            f"VAT: {m.vat or '-'} SAR",
        ])
        branch_items = by_branch_items.get(m.branch_code, [])
        if branch_items:
            lines.append("Top Products by Quantity:")
            for item in branch_items[:5]:
                lines.append(f"  {item.rank}. {item.item_name} ({item.qty})")
        lines.append("-" * 30)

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

        # 1. Open Key Metrics report first
        _open_key_metrics(page, settings)

        for branch_code in branch_codes:
            # 2. Select the branch in the store selector
            _select_branch(page, branch_code, branch_codes)

            # 3. Ensure the date for this branch is the exact target date (yesterday)
            report_date = _apply_report_date(page, settings)

            # 4. Refresh widgets and wait for data
            _refresh_and_wait_for_dashboard(page, branch_code)

            print(f"{branch_code}: scraping visible dashboard text...", flush=True)
            text = _get_page_text_after_scroll(page)
            raw_text_path = output_dir / f"raw_text_{branch_code}.txt"
            raw_text_path.write_text(text, encoding="utf-8")
            metrics = _extract_metrics(text, branch_code, raw_text_path)
            print(f"{branch_code}: extracting top items...", flush=True)
            branch_items = _extract_top_items_by_qty_from_svg(page, branch_code)

            # Debug dump if completely empty
            if not any([metrics.sales, metrics.net_revenue, metrics.bills, metrics.average_spend, metrics.vat, metrics.discount]) and not branch_items:
                _debug_dump(page, f"{branch_code}_no_metrics_extracted")
                print(f"Warning: No metrics parsed for {branch_code}")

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

    total_net = sum(_money_to_float(r.net_revenue) for r in results)
    total_sales = sum(_money_to_float(r.sales) for r in results)
    total_bills = sum(int(re.sub(r"\D", "", r.bills) or 0) for r in results)
    total_discount = sum(_money_to_float(r.discount) for r in results)
    target = float(settings.sales_target or 67059)
    target_achievement = (total_net / target * 100) if target else 0
    target_gap = total_net - target
    target_color = "#047857" if target_achievement >= 100 else "#b45309"
    target_bg = "#ecfdf5" if target_achievement >= 100 else "#fffbeb"
    target_border = "#a7f3d0" if target_achievement >= 100 else "#fde68a"

    sorted_by_net = sorted(results, key=lambda x: _money_to_float(x.net_revenue), reverse=True)
    best_branch = sorted_by_net[0] if sorted_by_net else None
    lowest_branch = sorted_by_net[-1] if sorted_by_net else None
    max_net = _money_to_float(best_branch.net_revenue) if best_branch else 0.0
    target_progress = min(max(target_achievement, 0), 130)
    progress_width = min(target_progress, 100)

    plain_text = _format_plain_text(report_date, results, all_items, target)

    branch_cards = "".join(
        f"""
        <div style="border:1px solid #e5e7eb; border-radius:14px; padding:12px; background:#ffffff;">
          <div style="display:flex; justify-content:space-between; align-items:center;">
            <div style="font-weight:bold; color:#111827;">{_branch_display_name(m.branch_code)}</div>
          </div>
          <div style="font-size:18px; font-weight:bold; margin-top:6px; color:#111827;">{m.net_revenue or '-'} SAR</div>
          <div style="height:7px; background:#f3f4f6; border-radius:999px; overflow:hidden; margin-top:8px;">
            <div style="width:{((_money_to_float(m.net_revenue) / max_net) * 100) if max_net else 0:.1f}%; height:7px; background:#2563eb;"></div>
          </div>
          <div style="font-size:10px; color:#6b7280; margin-top:5px;">Share vs highest branch</div>
        </div>
        """
        for m in sorted_by_net
    )

    rows = "".join(
        f"<tr><td><b>{_branch_display_name(m.branch_code)}</b></td><td><b>{m.net_revenue}</b></td><td>{m.sales}</td><td>{m.bills}</td><td>{m.average_spend}</td><td>{m.discount}</td><td>{m.vat}</td></tr>"
        for m in results
    )
    total_row = f"""
        <tr style="font-weight: bold; background: #ecfdf5;">
          <td>Total</td>
          <td>{total_net:,.2f}</td>
          <td>{total_sales:,.2f}</td>
          <td>{total_bills:,}</td>
          <td>-</td>
          <td>{total_discount:,.2f}</td>
          <td>-</td>
        </tr>
    """
    html = f"""
    <div style="font-family: Arial, sans-serif; line-height: 1.7">
      <h2 style="margin-bottom:4px;">Sales Dashboard</h2>
      <p style="margin-top:0; color:#6b7280;"><b>Business date:</b> {report_date}</p>

      <div style="display:grid; grid-template-columns: 1.1fr 1.2fr; gap:12px; margin:18px 0;">
        <div style="background:#ecfdf5; border:1px solid #a7f3d0; border-radius:16px; padding:15px;">
          <div style="font-size:12px; color:#047857; font-weight:bold; text-transform:uppercase;">Total Net Sales</div>
          <div style="font-size:28px; font-weight:bold; color:#064e3b; margin-top:4px;">{total_net:,.2f} SAR</div>
        </div>
        <div style="background:{target_bg}; border:1px solid {target_border}; border-radius:16px; padding:15px;">
          <div style="font-size:12px; color:{target_color}; font-weight:bold; text-transform:uppercase;">Target Achievement</div>
          <div style="display:flex; align-items:flex-end; gap:8px;"><div style="font-size:28px; font-weight:bold; color:{target_color};">{target_achievement:.2f}%</div><div style="font-size:11px; color:#6b7280; padding-bottom:5px;">of {target:,.2f} SAR</div></div>
          <div style="height:9px; background:#f3f4f6; border-radius:999px; overflow:hidden; margin-top:8px;"><div style="height:9px; width:{progress_width:.1f}%; background:{target_color};"></div></div>
          <div style="font-size:11px; color:#6b7280; margin-top:4px;">Gap: {target_gap:+,.2f} SAR</div>
        </div>
      </div>

      <div style="display:grid; grid-template-columns: 1fr 1fr; gap:12px; margin: 10px 0 18px;">
        <div style="background:#f8fafc; border:1px solid #e2e8f0; border-radius:14px; padding:12px;"><div style="font-size:11px; color:#64748b; font-weight:bold; text-transform:uppercase;">Best Branch</div><div style="font-size:18px; font-weight:bold; color:#0f172a;">{_branch_display_name(best_branch.branch_code) if best_branch else '-'}</div><div style="font-size:12px; color:#475569;">{best_branch.net_revenue if best_branch else '-'} SAR</div></div>
        <div style="background:#f8fafc; border:1px solid #e2e8f0; border-radius:14px; padding:12px;"><div style="font-size:11px; color:#64748b; font-weight:bold; text-transform:uppercase;">Lowest Branch</div><div style="font-size:18px; font-weight:bold; color:#0f172a;">{_branch_display_name(lowest_branch.branch_code) if lowest_branch else '-'}</div><div style="font-size:12px; color:#475569;">{lowest_branch.net_revenue if lowest_branch else '-'} SAR</div></div>
      </div>

      <h3 style="margin-bottom:8px;">Branch Performance Snapshot</h3>
      <div style="display:grid; grid-template-columns: repeat(5, 1fr); gap:10px; margin-bottom:18px;">
        {branch_cards}
      </div>

      <h3 style="margin-bottom:8px;">Detailed Branch Table</h3>
      <table border="1" cellpadding="8" cellspacing="0" style="border-collapse: collapse; width:100%;">
        <tr style="background:#f3f4f6;">
          <th>Branch</th>
          <th>Net Sales</th>
          <th>Gross Sales</th>
          <th>Orders (Bills)</th>
          <th>Avg. Order</th>
          <th>Discount</th>
          <th>VAT</th>
        </tr>
        {rows}
        {total_row}
      </table>
    </div>
    """
    return report_path, html, plain_text
