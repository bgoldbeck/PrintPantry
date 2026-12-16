"""One-shot Windows Printables download for a single Print Pantry import."""

import http.client
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit


def ticket_from_link(link):
    match = re.fullmatch(r"pantryimport://open/([a-f0-9]{12}\.[a-f0-9]{48})/?", link)
    if not match:
        raise ValueError("Unexpected link")
    return match[1]


def call(ticket, *, archive=None, failed=False):
    # Fixed destination. No redirects, proxy, browser cookies or general API credentials.
    conn = http.client.HTTPConnection("192.168.1.140", 8484, timeout=90)
    headers = {"X-Pantry-Import": ticket}
    if failed:
        headers["X-Pantry-Result"] = "failed"
    if archive is not None:
        headers["Content-Type"] = "application/zip"
    try:
        conn.request("POST" if failed or archive is not None else "GET",
                     "/api/import-helper", body=archive, headers=headers)
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError("Import ticket rejected")
        return json.loads(response.read())
    finally:
        conn.close()


def model_id(url):
    parts = urlsplit(url)
    match = re.fullmatch(r"/model/([0-9]+)(?:-[^/]*)?/files/?", parts.path)
    if parts.scheme != "https" or parts.netloc != "www.printables.com" or not match:
        raise ValueError("Unexpected model address")
    return match[1]


def fetch(page, url, ticket):
    from playwright.sync_api import TimeoutError as ClickTimeout

    expected = model_id(url)
    downloads = []
    page.on("download", downloads.append)
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    button = page.get_by_role("button", name=re.compile("All model files", re.I))
    clicked = False
    until = time.monotonic() + 480
    while not downloads:
        if page.is_closed() or time.monotonic() >= until:
            raise TimeoutError("Download did not start")
        # Only touch the official bulk download button. Leave verification,
        # sign-in prompts and any site dialogs entirely to the person.
        if not clicked and button.count() == 1 and button.is_visible() and button.is_enabled():
            if model_id(page.url) != expected:
                raise ValueError("Model changed")
            try:
                button.click(timeout=3000)
            except ClickTimeout:
                pass  # A site dialog may be covering the button.
            clicked = True
        page.wait_for_timeout(400)
    download = downloads[0]
    if model_id(page.url) != expected or not download.suggested_filename.lower().endswith(".zip"):
        raise ValueError("Unexpected download")
    path = Path(download.path())
    if not 0 < path.stat().st_size <= 256 * 1024 * 1024:
        raise ValueError("Invalid archive size")
    with path.open("rb") as archive:
        call(ticket, archive=archive)


def main(link):
    ticket = ticket_from_link(link)
    url = call(ticket)["url"]
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as driver:
            browser = driver.chromium.launch(channel="msedge", headless=False)
            try:
                page = browser.new_page(accept_downloads=True, locale="en-US")
                fetch(page, url, ticket)
            finally:
                browser.close()
    except Exception:
        call(ticket, failed=True)
        raise


if __name__ == "__main__" and len(sys.argv) == 2:
    main(sys.argv[1])
