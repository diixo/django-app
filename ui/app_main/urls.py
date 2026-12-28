
from django.urls import path
from . import views

app_name = "app_main"

urlpatterns = [
    path("", views.main, name="main"),
    path("users", views.main, name="users"),
    path("gallery", views.gallery, name="gallery"),
    path("u/<str:handle>", views.gallery, name="artist"),
    path("ddream/<slug:uid>", views.artwork, name="artwork"),
    path("import", views.imports, name="imports"),
    path("import/start", views.start_import, name="start_import"),

    path("dashboard", views.dashboard, name="dashboard"),
]
