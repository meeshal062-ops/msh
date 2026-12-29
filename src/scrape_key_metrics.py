import builtins
import functools
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable

import pandas as pd
from config import Settings
from playwright.sync_api import Page, sync_playwright

print = functools.partial(builtins.print, flush=True)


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


BRANCH_DISPLAY_NAMES = {
    "B26": "B26 - Buraydah Rehab",
    "B45": "B45 - Unaizah",
    "B60": "B60 - Hail",
    "B105": "B105 - Buraydah Farm",
    "B63": "B63 - Break station",
}


def _branch_display_name(branch_code: str, fallback: str = "") -> str:
    return BRANCH_DISPLAY_NAMES.get(branch_code.upper().strip(), fallback or branch_code)


def _clean_value(value: str) -> str:
    return " ".join(value.replace("\u200f", "").replace("\u200e", "").split())


def _value_after_label(text: str, labels: Iterable[str]) -> str:
    for label in labels:
        pattern = rf"(?:^|\n)\s*{re.escape(label)}\s*\n+\s*([^\n]+)"
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            line = _clean_value(match.group(1))
            line = re.split(r"\(|\+\d+%|-\d+%|↑|↓", line)[0].strip()
            if line:
                return line
    return ""


def _money_to_float(value: str) -> float:
    if not value:
        return 0.0
    cleaned = value.replace("ر.س", "").replace("SAR", "").replace("SR", "").replace(",", "").strip()
    match = re.search(r"[-+]?\d+(?:\.\d+)?", cleaned)
    if match:
        try:
            return float(match.group(0))
        except Exception:
            pass
    return 0.0


def _clean_int(val: str) -> int:
    digits = re.sub(r"\D", "", str(val or ""))
    return int(digits) if digits else 0


def _extract_metrics(text: str, branch_code: str, raw_text_path: Path) -> BranchMetrics:
    return BranchMetrics(
        branch_code=branch_code,
        sales=_value_after_label(text, ["SALES", "Sales", "المبيعات", "إجمالي المبيعات"]),
        net_revenue=_value_after_label(text, [
            "SALES EXCL. VAT", "Sales Excl. VAT", "Sales excl. VAT", "SALES EXCL VAT", "Sales Excl VAT",
            "NET REVENUE", "Net Revenue", "Net sales", "Net Sales", "صافي المبيعات", "صافي الإيرادات"
        ]),
        bills=_value_after_label(text, ["BILLS", "Bills", "Orders", "الفواتير", "عدد الفواتير"]),
        average_spend=_value_after_label(text, [
            "AVERAGE SPEND EXCL. VAT", "Average Spend Excl. VAT", "Average spend excl. VAT",
            "AVERAGE SPEND", "Average spend", "Avg spend", "متوسط الإنفاق"
        ]),
        vat=_value_after_label(text, ["VAT", "Tax", "الضريبة"]),
        discount=_value_after_label(text, ["DISCOUNTS", "Discounts", "Discount", "الخصم"]),
        raw_text_file=str(raw_text_path),
    )


def _dismiss_onboarding(page: Page) -> None:
    """Dismiss Syrve welcome / menu-update dialogs that block the dashboard."""
    for _ in range(12):
        try:
            body_text = page.locator("body").inner_text(timeout=3000)
        except Exception:
            return
        if "Menu Updated" not in body_text and "Welcome," not in body_text:
            return

        clicked = False
        for label in ("Next", "Skip", "Done", "Finish", "Got it", "Close", "التالي", "تخطي", "إغلاق", "تم"):
            button = page.locator(f"button:has-text('{label}')").first
            try:
                if button.is_visible(timeout=500):
                    print(f"Dismissing Syrve onboarding dialog with '{label}'...", flush=True)
                    button.click(timeout=5000)
                    page.wait_for_timeout(1200)
                    clicked = True
                    break
            except Exception:
                continue

        if not clicked:
            close_button = page.locator("[aria-label='Close'], [aria-label='close']").first
            try:
                if close_button.is_visible(timeout=500):
                    close_button.click(timeout=5000)
                    page.wait_for_timeout(1200)
                    clicked = True
            except Exception:
                pass

        if not clicked:
            print("Syrve onboarding dialog is visible but no dismiss button was found.", flush=True)
            return


def _login_if_needed(page: Page, settings: Settings) -> None:
    print(f"Navigating to {settings.syrve_url}...", flush=True)
    page.goto(settings.syrve_url, wait_until="networkidle", timeout=60000)
    page.wait_for_timeout(3000)

    user_input = page.locator("input[type='text'], input[formcontrolname='login'], input[name='login']").first
    if user_input.is_visible(timeout=3000):
        print("Logging in...", flush=True)
        user_input.fill(settings.syrve_username)
        page.locator("input[type='password']").first.fill(settings.syrve_password)
        page.locator("button[type='submit'], button:has-text('Sign in'), button:has-text('Login')").first.click()
        page.wait_for_timeout(8000)
        if page.locator("input[type='password']").first.is_visible(timeout=3000):
            raise RuntimeError("Syrve login did not complete; the login form is still visible.")

    _dismiss_onboarding(page)
    # Reload the dashboard after dismissing onboarding so branch/date controls load.
    page.goto(settings.syrve_url, wait_until="networkidle", timeout=60000)
    page.wait_for_timeout(3000)
    _dismiss_onboarding(page)


def _apply_report_date(page: Page, settings: Settings) -> str:
    now = datetime.now()
    target_dt = now - timedelta(days=1)
    if settings.report_date_mode:
        mode = settings.report_date_mode.strip()
        if mode.lower() == "today":
            target_dt = now
        elif mode.lower() == "yesterday":
            target_dt = now - timedelta(days=1)
        else:
            for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
                try:
                    target_dt = datetime.strptime(mode, fmt)
                    break
                except ValueError:
                    pass

    target_date_str = target_dt.strftime("%Y-%m-%d")
    target_year = target_dt.year

    def click_day_button() -> bool:
        res = page.evaluate("""() => {
            const els = Array.from(document.querySelectorAll('mat-button-toggle, button, [role="button"], div, span'));
            const dayEl = els.find(e => {
                const t = (e.innerText || e.textContent || '').trim();
                const r = e.getBoundingClientRect();
                return t === 'D' && r.top < 80 && r.width >= 12 && r.width <= 75 && r.height >= 12;
            });
            if (dayEl) {
                const target = dayEl.closest('button') || dayEl.closest('mat-button-toggle') || dayEl;
                target.click();
                return {ok: true};
            }
            return {ok: false};
        }""")
        return bool(res and res.get("ok"))

    for _ in range(3):
        click_day_button()
        page.wait_for_timeout(500)

    for _ in range(25):
        date_info = page.evaluate("""() => {
            const els = Array.from(document.querySelectorAll('header *, mat-toolbar *, .top-bar *, *'));
            const dateEl = els.find(e => {
                if (e.children.length > 0) return false;
                const t = (e.innerText || e.textContent || '').trim();
                const r = e.getBoundingClientRect();
                const hasMonth = /\\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\\b/i.test(t);
                const hasDateDigits = /\\d{1,2}/.test(t);
                const hasRange = /[—–]/.test(t);
                const isStore = t.includes('B60') || t.includes('B63') || t.includes('B45') || t.includes('B26') || t.includes('B105') || t.includes('WH');
                return r.top < 80 && r.height >= 10 && r.width >= 20 && !isStore && ((hasMonth && hasDateDigits) || hasRange);
            });
            if (!dateEl) return null;
            const r = dateEl.getBoundingClientRect();
            return { text: (dateEl.innerText || '').trim(), y: r.y, height: r.height, left: r.left, right: r.right };
        }""")

        if not date_info:
            click_day_button()
            page.wait_for_timeout(800)
            continue

        current_date_text = date_info["text"]
        if "—" in current_date_text or "–" in current_date_text:
            click_day_button()
            page.wait_for_timeout(800)
            continue

        dt_vis = None
        m_alpha = re.search(r"(\d{1,2})\s+([A-Za-z]{3})(?:\s*'?(\d{2,4}))?", current_date_text)
        if m_alpha:
            day = int(m_alpha.group(1))
            month_str = m_alpha.group(2)
            yr = int(m_alpha.group(3)) if m_alpha.group(3) else target_year
            if yr < 100:
                yr += 2000
            try:
                dt_vis = datetime.strptime(f"{day} {month_str} {yr}", "%d %b %Y")
            except Exception:
                pass

        if not dt_vis:
            page.wait_for_timeout(800)
            continue

        diff_days = (target_dt.date() - dt_vis.date()).days
        if diff_days == 0:
            break
        elif diff_days > 0:
            page.mouse.click(date_info["right"] + 25, date_info["y"] + (date_info["height"] / 2))
            page.wait_for_timeout(900)
        else:
            page.mouse.click(date_info["left"] - 25, date_info["y"] + (date_info["height"] / 2))
            page.wait_for_timeout(900)

    return target_date_str


def _select_branch(page: Page, branch_code: str, all_branch_codes: list[str] | None = None) -> None:
    branch_code = branch_code.upper().strip()
    page.mouse.click(350, 25)
    page.wait_for_timeout(1500)

    page.evaluate("""(code) => {
        const c = String(code).toUpperCase().trim();
        const all = Array.from(document.querySelectorAll('mat-option, [role="option"], .mat-menu-item, .mat-list-item, button, div, span'));
        const matching = all.filter(el => {
            const t = (el.innerText || '').toUpperCase().trim();
            const r = el.getBoundingClientRect();
            return r.width > 20 && r.height >= 15 && (t.startsWith(c + ' ') || t.startsWith(c + ',') || t.startsWith(c + '-'));
        });
        if (matching.length > 0) {
            matching[0].click();
        }
    }""", branch_code)
    page.wait_for_timeout(2500)


def scrape_key_metrics(settings: Settings, output_dir: Path) -> tuple[Path, str, str]:
    output_dir.mkdir(parents=True, exist_ok=True)
    branch_codes = [b.strip().upper() for b in settings.branch_codes.split(",") if b.strip()]
    if not branch_codes:
        raise RuntimeError("BRANCH_CODES is empty; no branches to scrape.")
    results: list[BranchMetrics] = []
    report_date = ""

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(locale="ar-SA", viewport={"width": 1920, "height": 1080})
        page = context.new_page()

        _login_if_needed(page, settings)

        for branch_code in branch_codes:
            _dismiss_onboarding(page)
            _select_branch(page, branch_code, branch_codes)
            report_date = _apply_report_date(page, settings)
            page.wait_for_timeout(3000)

            text = page.locator("body").inner_text()
            if "Menu Updated" in text or "Welcome," in text:
                _dismiss_onboarding(page)
                page.goto(settings.syrve_url, wait_until="networkidle", timeout=60000)
                page.wait_for_timeout(3000)
                _dismiss_onboarding(page)
                _select_branch(page, branch_code, branch_codes)
                report_date = _apply_report_date(page, settings)
                page.wait_for_timeout(3000)
                text = page.locator("body").inner_text()
            raw_text_path = output_dir / f"raw_text_{branch_code}.txt"
            raw_text_path.write_text(text, encoding="utf-8")
            metrics = _extract_metrics(text, branch_code, raw_text_path)
            print(
                f"{branch_code}: date={report_date} net_revenue={metrics.net_revenue!r} "
                f"bills={metrics.bills!r} average_spend={metrics.average_spend!r}",
                flush=True,
            )
            results.append(metrics)

        context.close()
        browser.close()

    if results and all(not r.net_revenue and not r.bills for r in results):
        raise RuntimeError(
            "No Key Metrics values were extracted for any branch. "
            "Failing this run so it can retry instead of sending an empty report."
        )

    total_net = sum(_money_to_float(r.net_revenue) for r in results)
    total_bills = sum(_clean_int(r.bills) for r in results)
    target = float(settings.sales_target or 67059)
    target_achievement = (total_net / target * 100) if target else 0
    target_gap = total_net - target

    sorted_by_net = sorted(results, key=lambda x: _money_to_float(x.net_revenue), reverse=True)
    best_branch = sorted_by_net[0] if sorted_by_net else None
    lowest_branch = sorted_by_net[-1] if sorted_by_net else None
    max_net = _money_to_float(best_branch.net_revenue) if best_branch else 0.0

    branch_cards = "".join(
        f"""
        <div style="border:1px solid #e5e7eb; border-radius:14px; padding:12px; background:#ffffff;">
          <div style="font-weight:bold; color:#111827;">{_branch_display_name(m.branch_code)}</div>
          <div style="font-size:18px; font-weight:bold; margin-top:6px; color:#111827;">{_money_to_float(m.net_revenue):,.2f} SAR</div>
          <div style="height:7px; background:#f3f4f6; border-radius:999px; overflow:hidden; margin-top:8px;">
            <div style="width:{((_money_to_float(m.net_revenue) / max_net) * 100) if max_net else 0:.1f}%; height:7px; background:#2563eb;"></div>
          </div>
        </div>
        """
        for m in sorted_by_net
    )

    rows = "".join(
        f"<tr><td><b>{_branch_display_name(m.branch_code)}</b></td><td><b>{_money_to_float(m.net_revenue):,.2f} SAR</b></td><td>{_clean_int(m.bills):,}</td><td>{_money_to_float(m.average_spend):,.2f} SAR</td></tr>"
        for m in results
    )
    avg_total = (total_net / total_bills) if total_bills else 0.0
    total_row = f"""
        <tr style="font-weight: bold; background: #ecfdf5;">
          <td>Total</td>
          <td>{total_net:,.2f} SAR</td>
          <td>{total_bills:,}</td>
          <td>{avg_total:,.2f} SAR</td>
        </tr>
    """

    html = f"""
    <div style="font-family: Arial, sans-serif; line-height: 1.7">
      <h2>Sales Dashboard</h2>
      <p><b>Business date:</b> {report_date}</p>

      <div style="display:grid; grid-template-columns: 1.1fr 1.2fr; gap:12px; margin:18px 0;">
        <div style="background:#ecfdf5; border:1px solid #a7f3d0; border-radius:16px; padding:15px;">
          <div style="font-size:12px; color:#047857; font-weight:bold;">TOTAL NET SALES</div>
          <div style="font-size:28px; font-weight:bold; color:#064e3b; margin-top:4px;">{total_net:,.2f} SAR</div>
        </div>
        <div style="background:#ecfdf5; border:1px solid #a7f3d0; border-radius:16px; padding:15px;">
          <div style="font-size:12px; color:#047857; font-weight:bold;">TARGET ACHIEVEMENT</div>
          <div style="font-size:28px; font-weight:bold; color:#047857;">{target_achievement:.2f}%</div>
          <div style="font-size:11px; color:#6b7280;">Gap: {target_gap:+,.2f} SAR</div>
        </div>
      </div>

      <div style="display:grid; grid-template-columns: repeat(5, 1fr); gap:10px; margin-bottom:18px;">
        {branch_cards}
      </div>

      <table border="1" cellpadding="8" cellspacing="0" style="border-collapse: collapse; width:100%;">
        <tr style="background:#f3f4f6;">
          <th>Branch</th>
          <th>Net Sales</th>
          <th>Orders (Bills)</th>
          <th>Avg. Order</th>
        </tr>
        {rows}
        {total_row}
      </table>
    </div>
    """

    plain_text = f"Sales Dashboard - {report_date}\nTotal Net Sales: {total_net:,.2f} SAR\nOrders: {total_bills:,}"
    report_path = output_dir / "key_metrics_summary.xlsx"
    pd.DataFrame([asdict(r) for r in results]).to_excel(report_path, index=False)

    return report_path, html, plain_text
