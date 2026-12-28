"""Fetch public content directly. Use a short-lived interactive Chrome for login-only pages."""
import re
import shutil
import time
from threading import Lock, local
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit

import requests
from bs4 import BeautifulSoup
from django.conf import settings
from PIL import Image, ImageOps
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .ddg import SITE, ImportProblem, StopImport


def http_client():
    session = requests.Session()
    retries = Retry(total=2, backoff_factor=1.5, allowed_methods={"GET"},
                    status_forcelist=(502, 503, 504), respect_retry_after_header=False)
    session.mount("https://", HTTPAdapter(max_retries=retries))
    return session


class Source:
    def __init__(self, progress):
        self.progress = progress
        self.http = http_client()
        self.local = local()
        self.sessions = []
        self.lock = Lock()
        self.worker = None
        self.playwright = None
        self.last_request = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.http.close()
        for session in self.sessions:
            session.close()
        if self.worker:
            try:
                self.worker.submit(self.close_browser).result()
            finally:
                self.worker.shutdown()

    def close_browser(self):
        if self.playwright:
            self.playwright.stop()

    def throttle(self):
        with self.lock:
            time.sleep(max(0, self.last_request + 0.25 - time.monotonic()))
            self.last_request = time.monotonic()

    def page(self, path, number=1):
        url = SITE + path + (f"?page={number}" if number > 1 else "")
        self.throttle()
        if not self.worker:
            try:
                response = self.http.get(url, timeout=(8, 25), allow_redirects=False,
                                         headers={"Connection": "close"})
            except requests.RequestException as exc:
                raise ImportProblem(f"Could not load {path} ({type(exc).__name__}).") from exc
            if response.status_code == 200:
                return BeautifulSoup(response.content, "html.parser")
            if not response.is_redirect or urlsplit(response.headers["Location"]).path != "/login":
                if response.status_code == 429:
                    raise StopImport("Rate limited. Wait before resuming.")
                raise ImportProblem(f"Cannot read {path} (HTTP {response.status_code}).")
            self.worker = ThreadPoolExecutor(max_workers=1)
        # Keep Playwright's event loop off the thread doing synchronous ORM work.
        body = self.worker.submit(self.browser_page, url).result()
        if body is None:
            deadline = time.monotonic() + 900
            while time.monotonic() < deadline:
                self.progress("Sign in to Deep Dream Generator in the separate Chrome window.", "Sign in")
                if self.worker.submit(self.signed_in).result():
                    break
            else:
                raise StopImport("Sign-in timed out. Resume the import to try again.")
            self.progress("Checking gallery access…")
            body = self.worker.submit(self.browser_page, url).result()
            if body is None:
                raise StopImport("The site still requires sign-in. Resume the import to retry.")
        return BeautifulSoup(body, "html.parser")

    def signed_in(self):
        from playwright.sync_api import Error

        try:
            self.tab.wait_for_timeout(1800)
            target = urlsplit(self.tab.url)
            return (target.netloc == "deepdreamgenerator.com"
                    and not target.path.startswith(("/login", "/password", "/auth")))
        except Error as exc:
            raise StopImport("Chrome closed. Resume the import to retry.") from exc

    def browser_page(self, url):
        from playwright.sync_api import Error, sync_playwright

        try:
            if not self.playwright:
                self.playwright = sync_playwright().start()
                browser = self.playwright.chromium.launch(
                    channel="chrome", headless=False, chromium_sandbox=True
                )
                self.tab = browser.new_page(accept_downloads=False)
            tab = self.tab
            response = tab.goto(url, wait_until="domcontentloaded", timeout=45000)
            if urlsplit(tab.url).path.startswith("/login"):
                return None
            if tab.url != url or not response or response.status != 200:
                raise StopImport("The gallery did not open. Check access and resume the import.")
            return tab.content()
        except Error as exc:
            raise StopImport("Chrome closed or unavailable. Resume the import to retry.") from exc

    def image(self, url, avatar=False):
        target = urlsplit(url)
        if avatar:
            valid = target.netloc == "deepdreamgenerator.com" and target.path.startswith("/storage/profile_photos/")
        else:
            valid = (target.netloc == "b2-backblaze-stackpath.b-cdn.net"
                     or re.fullmatch(r"img(?:-v\d+)?\.deepdreamgenerator\.com", target.netloc))
        if target.scheme != "https" or not valid:
            raise ImportProblem("Unexpected image location.")
        self.throttle()
        if not hasattr(self.local, "http"):
            self.local.http = http_client()
            self.sessions.append(self.local.http)
        with self.local.http.get(url, timeout=(8, 25), stream=True, allow_redirects=False) as response:
            if response.status_code == 429:
                raise StopImport("Rate limited. Wait before resuming.")
            if response.status_code != 200:
                raise ImportProblem(f"Image unavailable (HTTP {response.status_code}).")
            data = BytesIO()
            for chunk in response.iter_content(65536):
                data.write(chunk)
                if data.tell() > 25 * 1024**2:
                    raise ImportProblem("Image exceeds 25 MiB.")
        data.seek(0)
        with Image.open(data, formats=["JPEG", "WEBP", "PNG", "GIF"]) as image:
            if image.width * image.height > 40_000_000:
                raise ImportProblem("Image exceeds 40 megapixels.")
            image.draft("RGB", (1600, 1600))
            return ImageOps.exif_transpose(image).convert("RGB")


def saved_dimensions(image_name, thumbnail_name):
    root = Path(settings.MEDIA_ROOT)
    if not (root / image_name).is_file() or not (root / thumbnail_name).is_file():
        return None
    try:
        with Image.open(root / image_name, formats=["WEBP"]) as image, \
                Image.open(root / thumbnail_name, formats=["WEBP"]) as thumb:
            image.load()
            thumb.load()
            return image.size
    except OSError:
        return None


def save_webp(image, name, size):
    path = Path(settings.MEDIA_ROOT) / name
    path.parent.mkdir(exist_ok=True, parents=True)
    if shutil.disk_usage(path.parent).free < 5 * 1024**3:
        raise StopImport("Import stopped to keep 5 GiB free on the media drive.")
    image.thumbnail((size, size), Image.Resampling.LANCZOS)
    temp = path.with_suffix(".tmp")
    try:
        image.save(temp, format="WEBP", quality=84, method=3)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
    return name
