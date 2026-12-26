from django.urls import path

from . import views

app_name = "analytics"
urlpatterns = [
    path("", views.reels, name="reels"),
    path("reels/<uuid:key>/", views.reel, name="reel"),
    path("users/", views.users, name="users"),
    path("users/<int:user_id>/", views.users, name="user"),
    path("network/", views.network, name="network"),
    path("playback/", views.playback, name="playback"),
]
