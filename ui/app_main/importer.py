import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import requests
from django.db import IntegrityError, OperationalError, close_old_connections, transaction
from django.utils import timezone

from .ddg import ImportProblem, StopImport, next_page, parse_following, parse_gallery, parse_profile, profile_handle
from .models import Artist, Artwork, ImportJob
from .source import Source, saved_dimensions, save_webp

logger = logging.getLogger(__name__)
Mode = ImportJob.Mode


class Cancelled(Exception):
    pass


def write_with_retry(operation, *args, **kwargs):
    """Retry a single database operation after its transaction has rolled back."""
    delays = (0.25, 0.5, 1, 2)
    for attempt in range(len(delays) + 1):
        try:
            return operation(*args, **kwargs)
        except OperationalError as exc:
            if not str(exc).lower().startswith(("database is locked", "database table is locked",
                                                "database schema is locked", "database is busy")):
                raise
            if attempt == len(delays):
                raise StopImport("Database is busy. Resume to retry the unfinished page.") from exc
            logger.warning("SQLite busy, retrying write in %s s", delays[attempt])
            time.sleep(delays[attempt])


def active_job():
    return ImportJob.objects.filter(
        active=True, updated__gte=timezone.now() - timedelta(minutes=10)
    ).first()


@transaction.atomic
def create_job(mode, handle):
    ImportJob.objects.filter(active=True, updated__lt=timezone.now() - timedelta(minutes=10)).update(
        active=None, status="Interrupted", message="The previous import stopped responding."
    )
    return ImportJob.objects.create(mode=mode, handle=handle)


def queue_job(mode, handle=""):
    if mode not in Mode.values:
        raise ImportProblem("Unknown import mode.")
    if handle or mode == Mode.ADD:
        handle = profile_handle(handle)
    if mode == Mode.FOLLOWING:
        handle = ""
    if handle and mode != Mode.ADD and not Artist.objects.filter(handle=handle).exists():
        raise ImportProblem("Add this artist first.")
    try:
        return write_with_retry(create_job, mode, handle)
    except IntegrityError:
        raise ImportProblem("An import is already running.") from None


class Importer:
    def __init__(self, job, output=None):
        self.job = job
        self.output = output
        self.warnings = 0
        self.warning = ""

    def progress(self, message, status="Running"):
        job = self.job
        current = ImportJob.objects.filter(pk=job.pk, active=True, cancel=False)
        if not write_with_retry(
            current.update,
            updated=timezone.now(), message=message[:500], status=status, added=job.added,
            skipped=job.skipped
        ):
            raise Cancelled
        if self.output and job.message != message and not message.endswith("…"):
            self.output(message)
        job.message = message

    def finish(self, status, message):
        self.job.status = status
        self.job.active = None
        self.job.message = message[:500]
        write_with_retry(self.job.save, update_fields=["active", "status", "message", "added", "skipped", "updated"])

    def sync_profile(self, profile, following=False):
        attrs = {"handle": profile.handle, "name": profile.name}
        if following:
            attrs["following"] = True
        artist, created = write_with_retry(
            Artist.objects.update_or_create, remote_id=profile.remote_id, defaults=attrs
        )
        if profile.avatar and "default-profile" not in profile.avatar:
            name = f"avatars/{artist.remote_id}.webp"
            if not artist.avatar or not artist.avatar.storage.exists(name):
                try:
                    avatar = self.source.image(profile.avatar, avatar=True)
                    artist.avatar = save_webp(avatar, name, 160)
                    write_with_retry(artist.save, update_fields=["avatar"])
                except StopImport:
                    raise
                except (ImportProblem, requests.RequestException, OSError) as exc:
                    self.warn(f"{artist.name} avatar", exc)
        return artist, created

    def warn(self, item, exc):
        self.warnings += 1
        self.warning = f"{item}: {exc}"[:240]
        logger.warning("%s", self.warning)

    def following(self):
        number, seen = 1, set()
        while number:
            self.progress(f"Reading viix’s following list · page {number}")
            soup = self.source.page("/u/viix/following", number)
            for profile in parse_following(soup):
                if profile.remote_id in seen:
                    continue
                seen.add(profile.remote_id)
                self.progress(f"Adding {profile.name}…")
                self.sync_profile(profile, following=True)
            number = next_page(soup, number)
        previous = Artist.objects.filter(following=True).exclude(remote_id__in=seen)
        write_with_retry(previous.update, following=False)
        return f"Synced {len(seen)} profiles from viix’s following list."

    def prepare_picture(self, artist, picture):
        found = Artwork.objects.filter(uid=picture.uid).first()
        if found and found.artist_id != artist.pk:
            raise ImportProblem("Artwork belongs to another artist.")
        fields = dict(artist=artist, title=picture.title, description=picture.description,
                      source_order=picture.order)
        if found and found.image.storage.exists(found.image.name) and found.thumbnail.storage.exists(found.thumbnail.name):
            if (found.title, found.description, found.source_order) != (
                picture.title, picture.description, picture.order
            ):
                write_with_retry(Artwork.objects.filter(pk=found.pk).update, **fields)
            return None
        return self.pool.submit(self.download, artist, picture, fields)

    def download(self, artist, picture, fields):
        folder = f"art/{artist.remote_id}/{picture.uid}"
        fields["image"] = folder + ".webp"
        fields["thumbnail"] = folder + "-thumb.webp"
        # A previous attempt may have written the files just before SQLite was locked.
        size = saved_dimensions(fields["image"], fields["thumbnail"])
        if size is None:
            image = self.source.image(picture.url)
            save_webp(image, fields["image"], 1600)
            size = image.size
            save_webp(image, fields["thumbnail"], 480)
        fields["width"], fields["height"] = size
        return fields

    def gallery(self, artist, first_soup=None):
        resume = self.job.mode in (Mode.NEXT, Mode.FULL)
        page = artist.next_page if resume else 1
        while page:
            label = f"{artist.name} · page {page}"
            self.progress(label)
            soup = first_soup if first_soup is not None else self.source.page(f"/u/{artist.handle}", page)
            first_soup = None
            pictures = parse_gallery(soup, artist.remote_id)
            following = next_page(soup, page)
            failures = 0
            # At most three downloads in flight. Keep all SQLite writes on this thread.
            for i in range(0, len(pictures), 3):
                self.progress(f"{label} · {i + 1}/{len(pictures)}…")
                batch = [(pic, self.prepare_picture(artist, pic)) for pic in pictures[i:i + 3]]
                for picture, task in batch:
                    if task is None:
                        self.job.skipped += 1
                        continue
                    try:
                        fields = task.result()
                        write_with_retry(Artwork.objects.update_or_create, uid=picture.uid, defaults=fields)
                        self.job.added += 1
                    except StopImport:
                        raise
                    except (OSError, requests.RequestException, ImportProblem) as exc:
                        self.warn(f"{artist.handle}/{picture.uid}", exc)
                        failures += 1
                if failures >= 3:
                    break
            if failures:
                # A retry reuses the files that succeeded and retries the missing ones.
                return
            if artist.next_page == page:
                artist.next_page = following
            artist.last_sync = timezone.now()
            write_with_retry(artist.save, update_fields=["last_sync", "next_page"])
            if self.job.mode != Mode.FULL:
                return
            page = following

    def execute(self):
        job = self.job
        if job.mode == Mode.FOLLOWING:
            return self.following()
        if job.mode == Mode.ADD:
            self.progress(f"Looking up {job.handle}…")
            soup = self.source.page(f"/u/{job.handle}")
            artist, created = self.sync_profile(parse_profile(soup))
            job.handle = artist.handle
            write_with_retry(job.save, update_fields=["handle"])
            self.gallery(artist, soup)
            return f"{artist.name} {'added' if created else 'updated'}."
        # Full imports continue with the most recently checkpointed unfinished artist.
        artists = Artist.objects.order_by("-last_sync" if job.mode == Mode.FULL else "last_sync", "id")
        if job.handle:
            artists = artists.filter(handle=job.handle)
        if job.mode in (Mode.NEXT, Mode.FULL):
            artists = artists.filter(next_page__isnull=False)
        count = 0
        for artist in artists:
            try:
                self.gallery(artist)
                count += 1
            except ImportProblem as exc:
                if job.handle or isinstance(exc, StopImport):
                    raise
                self.warn(artist.name, exc)
        if count == 1:
            return "Processed 1 profile."
        return f"Processed {count} profiles." if count else "No galleries to update."

    def run(self):
        try:
            with Source(self.progress) as self.source, ThreadPoolExecutor(max_workers=3) as self.pool:
                result = self.execute()
            if self.warnings:
                self.finish("Partial", f"{result} {self.warnings} issues. Last: {self.warning}")
            else:
                self.finish("Done", result)
        except Cancelled:
            self.finish("Stopped", "Saved images are available. You can resume this import.")
        except ImportProblem as exc:
            self.finish("Stopped", str(exc))
        except requests.RequestException as exc:
            self.finish("Stopped", f"Network problem ({type(exc).__name__}). Please try again.")
        except Exception:
            logger.exception("Import failed")
            self.finish("Failed", "Unexpected import error. Check the server log.")


def run_job(pk):
    close_old_connections()
    try:
        Importer(ImportJob.objects.get(pk=pk, active=True)).run()
    finally:
        close_old_connections()
