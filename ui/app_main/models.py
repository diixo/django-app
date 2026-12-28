from django.db import models
from django.urls import reverse


class Artist(models.Model):
    remote_id = models.PositiveBigIntegerField(unique=True)
    handle = models.CharField(max_length=100, unique=True, db_collation="nocase")
    name = models.CharField(max_length=250)
    avatar = models.ImageField(blank=True)
    following = models.BooleanField(default=False)
    next_page = models.PositiveIntegerField(default=1, null=True)
    last_sync = models.DateTimeField(null=True)

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse("app_main:artist", args=[self.handle])


class Artwork(models.Model):
    artist = models.ForeignKey(Artist, on_delete=models.CASCADE, related_name="artworks")
    uid = models.SlugField(max_length=80, unique=True)
    source_order = models.PositiveBigIntegerField(db_index=True)
    title = models.CharField(max_length=500)
    description = models.TextField(blank=True)
    image = models.ImageField()
    thumbnail = models.ImageField()
    width = models.PositiveIntegerField()
    height = models.PositiveIntegerField()

    class Meta:
        ordering = ["-source_order", "-id"]

    def __str__(self):
        return self.title

    def get_absolute_url(self):
        return reverse("app_main:artwork", args=[self.uid])


class ImportJob(models.Model):
    class Mode(models.TextChoices):
        FOLLOWING = "following", "Sync viix’s following list"
        ADD = "add", "Add artist"
        RECENT = "recent", "Refresh first page"
        NEXT = "next", "Import next page"
        FULL = "full", "Import all remaining pages"

    mode = models.CharField(max_length=12, choices=Mode.choices)
    handle = models.CharField(max_length=100, blank=True)
    # NULL for finished jobs. SQLite allows many NULLs but only one active job.
    active = models.BooleanField(unique=True, null=True, default=True)
    status = models.CharField(max_length=24, default="Queued")
    message = models.CharField(max_length=500, blank=True)
    added = models.PositiveIntegerField(default=0)
    skipped = models.PositiveIntegerField(default=0)
    cancel = models.BooleanField(default=False)
    started = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-id"]
