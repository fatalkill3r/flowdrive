from django.urls import path

from . import views

app_name = "granth"
urlpatterns = [
    path("", views.index, name="index"),
    path("record/", views.capture, name="capture"),
    path("scan/", views.capture, {"bulk": True}, name="bulk"),
    path("review/", views.queue, name="queue"),
    path("review/<uuid:key>/", views.entry, name="entry"),
    path("edition/<int:pk>/", views.detail, name="detail"),
    path("edition/<int:pk>/edit/", views.edit, name="edit"),
    path("edition/<int:pk>/record/", views.new_count, name="count"),
    path("edition/<int:pk>/qr.png", views.qr, name="qr"),
    path("reference/<int:pk>/", views.source, name="source"),
    path("spreadsheets/", views.upload_sheet, name="upload"),
    path("spreadsheets/template.<str:fmt>", views.template, name="template"),
    path("reports/", views.reports, name="reports"),
    path("jobs/", views.jobs, name="jobs"),
    path("jobs/<uuid:key>/", views.batch, name="batch"),
    path("jobs/<uuid:key>/photos/", views.photos, name="photos"),
    path("jobs/<uuid:key>/download/", views.download, name="download"),
]
