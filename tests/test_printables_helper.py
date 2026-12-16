"""The desktop helper can only receive a job ticket and an official model page."""
import os
from pathlib import Path

import pytest

from scripts import printables_helper as helper


def test_protocol_and_target():
    ticket = "a" * 12 + "." + "b" * 48
    assert helper.ticket_from_link("pantryimport://open/" + ticket) == ticket
    for extra in ["?url=https://example.org", "/other", '" --flag', "."]:
        with pytest.raises(ValueError):
            helper.ticket_from_link("pantryimport://open/" + ticket + extra)
    assert helper.model_id("https://www.printables.com/model/1021148-dual-color-ant-trap/files") == "1021148"
    for url in ["https://www.printables.com.example.org/model/1/files",
                "https://www.printables.com@other.example/model/1/files",
                "http://www.printables.com/model/1/files", "https://www.printables.com/settings"]:
        with pytest.raises(ValueError):
            helper.model_id(url)


def test_download_with_offline_edge_fixture(monkeypatch):
    # Optional integration check using the Windows helper environment.
    if not any((Path(os.environ.get(root, "")) / "Microsoft/Edge/Application/msedge.exe").exists()
               for root in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA")):
        pytest.skip("Requires Windows Edge")
    sync = pytest.importorskip("playwright.sync_api")
    url = "https://www.printables.com/model/1021148-dual-color-ant-trap/files"
    received = []

    def receive(ticket, archive):
        received.append((ticket, archive.read()))

    def fixture(route):
        if route.request.url == url:
            route.fulfill(content_type="text/html",
                          body='<button onclick="location.href=\'/test.zip\'">All model files (1 MB)</button>')
        elif route.request.url == "https://www.printables.com/test.zip":
            route.fulfill(headers={"Content-Disposition": "attachment; filename=test.zip"},
                          content_type="application/zip", body=b"PK-test")
        else:
            route.abort()

    monkeypatch.setattr(helper, "call", receive)
    with sync.sync_playwright() as driver:
        browser = driver.chromium.launch(channel="msedge", headless=True)
        try:
            page = browser.new_page(accept_downloads=True)
            page.route("**/*", fixture)
            helper.fetch(page, url, "example")
        finally:
            browser.close()
    assert received == [("example", b"PK-test")]
