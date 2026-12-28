from threading import Thread
from urllib.parse import urlencode

from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Count, Prefetch, Q
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from .ddg import ImportProblem
from .importer import active_job, queue_job, run_job
from .models import Artist, Artwork, ImportJob

PAGE_SIZE = 48
USERS_PER_PAGE = 24


def paginate(request, items, size=PAGE_SIZE):
    page = Paginator(items, size).get_page(request.GET.get("page", "1"))
    return {"page": page, "pages": page.paginator.get_elided_page_range(page.number, on_each_side=1)}


def main(request):
    query = request.GET.get("q", "").strip()[:150]
    artists = Artist.objects.annotate(total=Count("artworks")).order_by("id").prefetch_related(
        Prefetch("artworks", queryset=Artwork.objects.only("artist_id", "thumbnail")[:3], to_attr="covers")
    )
    if query:
        artists = artists.filter(Q(name__icontains=query) | Q(handle__icontains=query.lstrip("@")))
    return render(request, "app_main/index.html", {
        "title": "Users", "q": query, "art_count": Artwork.objects.count(),
        "active_job": active_job(),
        **paginate(request, artists, USERS_PER_PAGE),
    })


def dashboard(request):
    return render(request, "app_main/dashboard.html", context={
        "title": "Diixo - Dashboard",
        "description": "Diixo dashboard description"})


def evaluations(request):
    return render(request, "app_main/evaluations.html", context={
        "title": "Diixo - Evaluations",
        "description": "Diixo evaluations list",
        "goal": "Evaluations list"
    })


def work_list(query, artist=None):
    items = Artwork.objects.select_related("artist")
    if artist:
        items = items.filter(artist=artist)
    if query:
        items = items.filter(Q(title__icontains=query) | Q(artist__name__icontains=query)
                             | Q(artist__handle__icontains=query.lstrip("@")))
    return items


def gallery(request, handle=None):
    artist = get_object_or_404(Artist, handle=handle) if handle else None
    users_page = Artist.objects.filter(pk__lt=artist.pk).count() // USERS_PER_PAGE + 1 if artist else 1
    query = request.GET.get("q", "").strip()[:150]
    return render(request, "app_main/gallery.html", {
        "title": artist.name if artist else "Gallery", "artist": artist, "q": query,
        "users_page": users_page,
        "active_job": active_job(),
        **paginate(request, work_list(query, artist)),
    })


def artwork(request, uid):
    item = get_object_or_404(Artwork.objects.select_related("artist"), uid=uid)
    all_artists = request.GET.get("from") == "gallery"
    query = request.GET.get("q", "").strip()[:150]
    items = work_list(query, None if all_artists else item.artist)
    previous = items.filter(Q(source_order__gt=item.source_order)
                            | Q(source_order=item.source_order, pk__gt=item.pk))
    following = items.filter(Q(source_order__lt=item.source_order)
                             | Q(source_order=item.source_order, pk__lt=item.pk))
    return render(request, "app_main/artwork.html", {
        "title": item.title, "work": item, "all_artists": all_artists, "q": query,
        "previous": previous.last(), "following": following.first(),
        "back_page": previous.count() // PAGE_SIZE + 1,
    })


def imports(request):
    active = active_job()
    artists = Artist.objects.order_by("name")
    requested = request.GET.get("artist")
    selected = artists.filter(handle=requested).first() if requested else None
    return render(request, "app_main/imports.html", {
        "title": "Import", "active_job": active, "artists": artists,
        "history": ImportJob.objects.filter(active=None)[:8],
        "selected": selected,
    })


@require_POST
def start_import(request):
    # A browser may open on the host, so only allow local users to start jobs.
    if request.META.get("REMOTE_ADDR") not in ("127.0.0.1", "::1"):
        return HttpResponseForbidden("Imports are only available on the local computer.")
    mode = request.POST.get("mode")
    if mode == "stop":
        job_id = request.POST.get("job", "")
        if job_id.isdecimal() and len(job_id) <= 18:
            ImportJob.objects.filter(active=True, pk=job_id).update(cancel=True)
    else:
        try:
            job = queue_job(mode, request.POST.get("profile", ""))
        except ImportProblem as exc:
            messages.error(request, str(exc))
            if mode == ImportJob.Mode.ADD:
                return redirect("app_main:main")
        else:
            Thread(target=run_job, args=(job.pk,), daemon=True).start()
            if job.handle:
                return redirect(reverse("app_main:imports") + "?" + urlencode({"artist": job.handle}))
    return redirect("app_main:imports")
