"""Keep one idle Chrome session alive in the local Selenium container.

This service only starts Chrome on about:blank and checks that the session remains
responsive. It does not navigate to, authenticate with, or interact with any website.
"""
from __future__ import annotations

import logging
import os
import signal
import time

from selenium import webdriver
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.chrome.options import Options

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("browser-keeper")

SELENIUM_URL = os.getenv("SELENIUM_URL", "http://chrome:4444")
RETRY_SECONDS = int(os.getenv("BROWSER_RETRY_SECONDS", "10"))
HEARTBEAT_SECONDS = int(os.getenv("BROWSER_HEARTBEAT_SECONDS", "30"))
stopping = False


def stop(_signum: int, _frame: object) -> None:
    global stopping
    stopping = True


signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGINT, stop)


def connect() -> webdriver.Remote:
    options = Options()
    options.add_argument("--no-first-run")
    options.add_argument("--no-default-browser-check")
    options.add_argument("--disable-session-crashed-bubble")
    options.add_argument("--disable-infobars")
    driver = webdriver.Remote(command_executor=SELENIUM_URL, options=options)
    driver.set_page_load_timeout(30)
    driver.get("about:blank")
    return driver


def main() -> None:
    driver: webdriver.Remote | None = None
    while not stopping:
        try:
            if driver is None:
                log.info("Connecting to local Chrome WebDriver at %s", SELENIUM_URL)
                driver = connect()
                log.info("Chrome session is running; initial page is about:blank")
            else:
                # A lightweight command keeps the WebDriver session active and
                # detects a crashed/unresponsive browser.
                _ = driver.current_url
                log.info("Chrome session healthy")
            time.sleep(HEARTBEAT_SECONDS)
        except WebDriverException:
            log.exception("Chrome session is unavailable; will reconnect")
            if driver is not None:
                try:
                    driver.quit()
                except WebDriverException:
                    pass
                driver = None
            time.sleep(RETRY_SECONDS)
    if driver is not None:
        try:
            driver.quit()
        except WebDriverException:
            log.exception("Error while closing Chrome during shutdown")
    log.info("Browser keeper stopped")


if __name__ == "__main__":
    main()
