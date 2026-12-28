
from django.urls import path
from . import views

app_name = "app_main"

urlpatterns = [
    path("", views.main, name="main"),

    path("gallery", views.gallery, name="gallery"),

    path("dashboard", views.dashboard, name="dashboard"),
]
