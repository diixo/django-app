import json

from django.conf import settings
from django.shortcuts import render, redirect
from django.utils.text import slugify


def main(request):
    return render(request, "app_main/index.html", context={
        "title": "Diixo",
        "description": "Diixo description"})


def dashboard(request):
    return render(request, "app_main/dashboard.html", context={
        "title": "Diixo - Dashboard",
        "description": "Diixo dashboard description"})


def gallery(request):
    return render(request, "app_main/gallery.html", context={
        "title": "Diixo - Gallery",
        "description": "Diixo gallery description",
    })



def evaluations(request):
    return render(request, "app_main/evaluations.html", context={
        "title": "Diixo - Evaluations",
        "description": "Diixo evaluations list",
        "goal": "Evaluations list"
    })

