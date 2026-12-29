import builtins
import functools
import time
from datetime import datetime
from pathlib import Path

from config import Settings, validate
from pdf_report import build_pdf_report
from scrape_key_metrics import scrape_key_metrics
from send_email import send_email
from send_whatsapp import send_whatsapp_media, send_whatsapp_text

print = functools.partial(builtins.print, flush=True)


def main() -> None:
    print("Starting Syrve report automation...")
    settings = Settings()
    validate(settings)
    print("Settings validated. Opening Syrve and scraping data...")

    output_dir = Path("output")
    # Retry transient Syrve/browser failures inside this run instead of
    # waiting for the next scheduled attempt.
    for attempt in range(1, 3):
        try:
            report_file, html, plain_text = scrape_key_metrics(settings, output_dir)
            break
        except Exception as exc:
            if attempt == 2:
                raise
            print(f"Scraping attempt {attempt} failed: {exc}. Retrying in 45 seconds...")
            time.sleep(45)
    print("Scraping finished. Preparing delivery...")

    today = datetime.now().strftime("%Y-%m-%d")
    subject = f"Key Metrics Report - Previous Business Day - {today}"

    (output_dir / "whatsapp_report.txt").write_text(plain_text, encoding="utf-8")
    pdf_file = build_pdf_report(html, output_dir, "sales_dashboard.pdf")
    print(f"PDF dashboard generated: {pdf_file}")

    if settings.report_delivery_mode == "muse":
        print("Report summary is ready for Muse WhatsApp delivery.")
        print(plain_text)
        return

    whatsapp_error = None
    whatsapp_sent = False

    if settings.whatsapp_enabled:
        try:
            message = f"{subject}\n\nAttached: PDF Sales Dashboard."
            print("Sending WhatsApp PDF dashboard...")
            send_whatsapp_media(settings, message, pdf_file)
            whatsapp_sent = True
        except Exception as exc:
            whatsapp_error = exc
            print(f"WhatsApp PDF delivery failed: {exc}")
            try:
                print("Trying WhatsApp text fallback...")
                send_whatsapp_text(settings, f"{subject}\n\n" + plain_text[:3000])
                whatsapp_sent = True
                whatsapp_error = None
            except Exception as text_exc:
                whatsapp_error = text_exc
                print(f"WhatsApp text fallback also failed: {text_exc}")

    email_sent = False

    if settings.email_enabled:
        try:
            print("Sending email report because EMAIL_ENABLED=true...")
            send_email(settings, subject, html, pdf_file)
            email_sent = True
        except Exception as exc:
            print(f"Email delivery failed: {exc}")
            # If WhatsApp already delivered the report, do not fail the whole
            # workflow: failing here would skip the sent marker and cause the
            # next scheduled run to send WhatsApp again.
            if not whatsapp_sent:
                raise

    if whatsapp_error and settings.email_fallback_enabled and not email_sent:
        fallback_subject = f"[WhatsApp failed] {subject}"
        fallback_html = html + f"<p><b>Note:</b> WhatsApp delivery failed, so this report was sent by email. Error: {whatsapp_error}</p>"
        print("Sending fallback email because WhatsApp failed...")
        send_email(settings, fallback_subject, fallback_html, pdf_file)
        email_sent = True

    if whatsapp_error and not email_sent:
        raise whatsapp_error

    if not whatsapp_sent and not email_sent:
        raise RuntimeError("Report was generated but no delivery channel sent it.")

    print(f"Report automation completed. whatsapp_sent={whatsapp_sent}, email_sent={email_sent}")


if __name__ == "__main__":
    main()
