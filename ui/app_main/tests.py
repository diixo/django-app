from pathlib import Path
from tempfile import TemporaryDirectory
from threading import get_ident
from types import SimpleNamespace
from unittest.mock import Mock, patch

from bs4 import BeautifulSoup
from django.db import OperationalError, connection
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from PIL import Image

from .ddg import ImportProblem, StopImport, next_page, parse_gallery, profile_handle
from .importer import Importer, queue_job, write_with_retry
from .models import Artist, Artwork, ImportJob
from .source import Source


def soup(markup):
    return BeautifulSoup(markup, "html.parser")


def card(uid, owner=17, order=20):
    return f"""
        <div class="item" ddg-type="dream" ddg-uid="{uid}">
          <img class="light-gallery-item" data-src="https://img-v3.deepdreamgenerator.com/{owner}/{uid}.jpg"
               data-sub-html="&lt;a&gt;Sea &amp; sky&lt;/a&gt;">
          <a class="share-pinterest" href="https://pinterest.com/?description=Blue+water"></a>
          <button class="report-button" objectid="{order}"></button>
        </div>"""


PROFILE = """
    <h1>Anna</h1><button follow-id="17"></button>
    <link rel="canonical" href="https://deepdreamgenerator.com/u/anna">
"""
FOLLOWING = """
    <div class="user-card"><div class="title"><a href="/u/anna">Anna</a></div>
    <button follow-id="17"></button></div>
"""
NEXT = '<ul class="pagination"><li><a href="/u/anna?page=2" rel="next">Next</a></li></ul>'


class ParsingTests(SimpleTestCase):
    def test_user_input(self):
        for profile in ["@anna", "anna", "/u/anna/", "https://deepdreamgenerator.com/u/anna?page=3"]:
            self.assertEqual(profile_handle(profile), "anna")
        self.assertEqual(profile_handle("17"), "17")
        for bad in ["", "..", "/u/anna/followers", "https://other.example/u/anna",
                    "https://deepdreamgenerator.com@other.example/u/anna", "https://deepdreamgenerator.com/login"]:
            with self.subTest(profile=bad), self.assertRaises(ImportProblem):
                profile_handle(bad)

    def test_only_matching_grid_cards(self):
        body = soup(f"""
            <a href="/ddream/unrelated">Other recommendation</a>{card('outside')}
            <div class="gallery">{card('first')}{card('first')}{card('another', 99)}</div>{NEXT}
        """)
        pictures = parse_gallery(body, 17)
        self.assertEqual([p.uid for p in pictures], ["first"])
        self.assertEqual(pictures[0].description, "Blue water")
        self.assertEqual(pictures[0].title, "Sea & sky")
        self.assertEqual(next_page(body, 1), 2)
        with self.assertRaises(ImportProblem):
            next_page(body, 2)
        with self.assertRaises(ImportProblem):
            parse_gallery(soup("<form>Log in</form>"), 17)

    def test_unexpected_download_locations_are_rejected(self):
        with Source(None) as source, self.assertRaises(ImportProblem):
            source.image("https://example.com/17/img.jpg")

    def test_login_progress_runs_outside_browser_worker(self):
        main_thread = get_ident()
        updates = []
        def progress(message, status="Running"):
            self.assertEqual(get_ident(), main_thread)
            updates.append(status)

        redirect = SimpleNamespace(status_code=302, is_redirect=True, headers={"Location": "/login"})
        with Source(progress) as source, patch.object(source.http, "get", return_value=redirect), \
                patch.object(source, "browser_page", side_effect=[None, "<div class='gallery'></div>"]), \
                patch.object(source, "signed_in", return_value=True):
            result = source.page("/u/anna", 2)
            self.assertIsNotNone(result.select_one(".gallery"))
        self.assertEqual(updates, ["Sign in", "Running"])


class GalleryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.artist = Artist.objects.create(remote_id=17, handle="anna", name="Anna")
        Artwork.objects.bulk_create([
            Artwork(artist=cls.artist, uid=f"img{i}", title=f"Sea {i}", width=100, height=100,
                    image="img.webp", thumbnail="sm.webp", source_order=i)
            for i in range(50)
        ])

    def test_gallery_pages_and_return(self):
        for url in ["/gallery", "/u/anna"]:
            result = self.client.get(url + "?q=Sea")
            self.assertEqual(len(result.context["page"]), 48)
            self.assertContains(result, "q=Sea&amp;page=2")
            self.assertContains(result, 'href="/ddream/img2?')
            result = self.client.get(url + "?page=2")
            self.assertEqual(len(result.context["page"]), 2)
        detail = self.client.get("/ddream/img1?from=artist&q=Sea")
        self.assertEqual(detail.context["previous"].uid, "img2")
        self.assertEqual(detail.context["following"].uid, "img0")
        self.assertContains(detail, "/u/anna?page=2&amp;q=Sea#art-img1")
        self.assertEqual(self.client.get("/u/missing").status_code, 404)
        self.assertEqual(self.client.get("/ddream/missing").status_code, 404)

    def test_users_search_and_import_form(self):
        self.assertContains(self.client.get("/users?q=@anna"), "/u/anna")
        self.assertContains(self.client.get("/?q=none"), "No users found")
        self.assertContains(self.client.get("/import?artist=anna"), 'value="anna" selected')
        self.assertEqual(self.client.get("/import/start").status_code, 405)
        self.assertEqual(self.client.post("/import/start", {"mode": "full"}, REMOTE_ADDR="192.0.2.1").status_code, 403)
        with patch("app_main.views.Thread") as thread:
            self.client.post("/import/start", {"mode": "add", "profile": "https://elsewhere.test/u/jim"})
            thread.assert_not_called()
            self.client.post("/import/start", {"mode": "add", "profile": "@jim"})
            thread.return_value.start.assert_called_once()
            job = ImportJob.objects.get()
            self.assertEqual(job.handle, "jim")
            with self.assertRaises(ImportProblem):
                queue_job("following")
            self.client.post("/import/start", {"mode": "stop", "job": job.pk})
            job.refresh_from_db()
            self.assertTrue(job.cancel)

    def test_polling_import_does_not_write(self):
        queue_job("full")
        with CaptureQueriesContext(connection) as sql:
            response = self.client.get("/import")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(all(q["sql"].lstrip().upper().startswith("SELECT") for q in sql))


class ImportTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.media = self.settings(MEDIA_ROOT=temp.name)
        self.media.enable()
        self.addCleanup(self.media.disable)
        self.pages = {("/u/viix/following", 1): soup(FOLLOWING + FOLLOWING),
                      ("/u/anna", 1): soup(PROFILE + f'<div class="gallery">{card("a")}</div>' + NEXT),
                      ("/u/anna", 2): soup(f'<div class="gallery">{card("b", order=19)}</div>')}
        self.pages["/u/17", 1] = self.pages["/u/anna", 1]

    def run_import(self, mode, handle="", error=None):
        job = queue_job(mode, handle)
        with patch.object(Source, "page", side_effect=lambda url, n=1: self.pages[url, n]), \
                patch.object(Source, "image", side_effect=error or (lambda url: Image.new("RGB", (600, 300)))):
            Importer(job).run()
        job.refresh_from_db()
        self.assertFalse(job.active)
        return job

    def test_sync_then_add_by_id_and_refresh(self):
        self.run_import("following")
        job = self.run_import("add", "17")
        self.assertEqual(job.handle, "anna")
        self.assertEqual(job.added, 1)
        self.assertEqual(Artist.objects.count(), 1)
        self.assertTrue(Artist.objects.get().following)
        self.assertEqual(Artist.objects.get().next_page, 2)
        work = Artwork.objects.get()
        self.assertTrue(Path(work.image.path).exists())
        with Image.open(work.thumbnail.path) as im:
            self.assertEqual(im.size, (480, 240))
        job = self.run_import("recent", "anna")
        self.assertEqual((job.added, job.skipped), (0, 1))
        self.assertEqual(self.run_import("next", "anna").added, 1)
        self.assertIsNone(Artist.objects.get().next_page)
        self.assertEqual(Artwork.objects.count(), 2)
        self.assertEqual(self.run_import("full").added, 0)

    def test_partial_page_can_be_retried(self):
        self.run_import("following")
        with self.assertLogs("app_main.importer", level="WARNING"):
            result = self.run_import("full", "anna", ImportProblem("offline"))
        self.assertEqual(result.status, "Partial")
        self.assertEqual(Artist.objects.get().next_page, 1)
        self.assertEqual(self.run_import("full", "anna").added, 2)
        self.assertIsNone(Artist.objects.get().next_page)

    def test_multiple_following_pages_preserve_manual_artists(self):
        manual = Artist.objects.create(remote_id=999, handle="manual", name="Manual")
        second = FOLLOWING.replace('17', '18').replace('anna', 'bella').replace('Anna', 'Bella')
        self.pages["/u/viix/following", 1] = soup(FOLLOWING + NEXT)
        self.pages["/u/viix/following", 2] = soup(FOLLOWING + second)
        self.run_import("following")
        self.assertEqual(Artist.objects.filter(following=True).count(), 2)
        manual.refresh_from_db()
        self.assertFalse(manual.following)
        self.pages["/u/viix/following", 1] = soup(FOLLOWING)
        self.run_import("following")
        self.assertEqual(Artist.objects.count(), 3)
        self.assertFalse(Artist.objects.get(handle="bella").following)

    def test_cancellation_and_limits_leave_next_page_unchanged(self):
        self.run_import("following")
        job = queue_job("next", "anna")
        ImportJob.objects.filter(pk=job.pk).update(cancel=True)
        with patch.object(Source, "page") as fetch:
            Importer(job).run()
            fetch.assert_not_called()
        self.assertEqual(job.status, "Stopped")
        result = self.run_import("next", "anna", StopImport("Low disk space"))
        self.assertEqual(result.status, "Stopped")
        self.assertEqual(Artist.objects.get().next_page, 1)
        self.assertFalse(Artwork.objects.exists())

    def test_refresh_repairs_missing_file_without_duplicate(self):
        self.run_import("add", "anna")
        work = Artwork.objects.get()
        work.thumbnail.delete(save=False)
        self.run_import("recent", "anna")
        repaired = Artwork.objects.get()
        self.assertEqual(repaired.pk, work.pk)
        self.assertTrue(Path(repaired.thumbnail.path).exists())

    def test_temporary_lock_retries_only_the_database_write(self):
        self.run_import("following")
        original = Artwork.objects.update_or_create
        writes = []

        def busy_once(*args, **kwargs):
            writes.append(kwargs["uid"])
            if len(writes) == 1:
                raise OperationalError("database is locked")
            return original(*args, **kwargs)

        with patch.object(Artwork.objects, "update_or_create", side_effect=busy_once), \
                patch("app_main.importer.time.sleep"), self.assertLogs("app_main.importer"):
            job = self.run_import("next", "anna")
        self.assertEqual(writes, ["a", "a"])
        self.assertEqual((job.status, job.added, Artwork.objects.count()), ("Done", 1, 1))
        self.assertEqual(Artist.objects.get().next_page, 2)

    def test_lock_exhaustion_keeps_page_and_reuses_completed_files(self):
        self.run_import("following")
        with patch.object(Artwork.objects, "update_or_create", side_effect=OperationalError("database is locked")), \
                patch("app_main.importer.time.sleep"), self.assertLogs("app_main.importer"):
            job = self.run_import("next", "anna")
        self.assertEqual(job.status, "Stopped")
        self.assertEqual(Artist.objects.get().next_page, 1)
        self.assertFalse(Artwork.objects.exists())
        job = self.run_import("next", "anna", AssertionError("Unexpected image download"))
        self.assertEqual((job.status, job.added, Artwork.objects.count()), ("Done", 1, 1))
        self.assertEqual(Artist.objects.get().next_page, 2)

    def test_unrelated_database_error_is_not_retried(self):
        operation = Mock(side_effect=OperationalError("disk I/O error"))
        with self.assertRaisesMessage(OperationalError, "disk I/O error"):
            write_with_retry(operation)
        operation.assert_called_once()
