from django.contrib.auth.decorators import login_required, permission_required
from django.urls import path

from . import catalog_views, channel_views, styles, views, spoken

app_name = "reels"
urlpatterns = [
    path("workspaces/<str:scope>/", views.open_workspace, name="workspace"),
    path("batch/<uuid:value>/share/", views.share_batch, name="share_batch"),
    path("find-topics/", catalog_views.start, name="topic_start"),
    path("topics/<uuid:value>/", catalog_views.shortlist, name="topic_list"),
    path("topics/<uuid:value>/<int:topic_id>/selection/", catalog_views.remember, name="topic_select"),
    path("channels/", channel_views.monitors, name="channels"),
    path("channels/new/", channel_views.configure_monitor, name="channel_new"),
    path("channels/<int:pk>/", channel_views.channel_detail, name="channel_detail"),
    path("channels/<int:pk>/edit/", channel_views.configure_monitor, name="channel_edit"),
    path("channels/<int:pk>/actions/", channel_views.channel_action, name="channel_action"),
    path("spoken/",spoken.search,name="spoken"),
    path("preferences/transcript-layout/", views.transcript_layout, name="transcript_layout"),
    path("spoken/<int:doc_id>/play/",spoken.playback,name="spoken_play"),
    path("spoken/<int:doc_id>/clip/",spoken.create_clip,name="spoken_clip"),
    path("templates/", styles.library, name="templates"),
    path("templates/thumb/<str:key>/", styles.thumbnail, name="template_thumb"),
    path("templates/<uuid:template_id>/delete/", styles.remove, name="template_remove"),
    path("templates/new/", styles.editor, name="template_new"),
    path("templates/<uuid:template_id>/", styles.editor, name="template_edit"),
    path("templates/preview/", styles.graphic, name="template_preview"),
    path("style/<uuid:file_id>/", styles.editor, name="style_reel"),
    path("style/<uuid:file_id>/media/", styles.media, name="style_media"),
    path("", views.studio, name="studio"),
    path("batches/status/", views.batch_status, name="batch_status"),
    path("batch/<uuid:value>/actions/", views.batch_action, name="batch_action"),
    path("cover/<uuid:value>/", views.cover, name="cover"),
    path("batch/<uuid:value>/", views.detail, name="detail"),
    path("batch/<uuid:value>/picture/", views.picture_analysis, name="picture_analysis"),
    path("batch/<uuid:value>/finished-preview/",views.finished_preview,name="finished_preview"),
    path("batch/<uuid:value>/transcript/",spoken.for_batch,name="batch_transcript"),
    path("batch/<uuid:value>/source/", views.source_video, name="source"),
    path("batch/<uuid:value>/approve/", views.approve, name="approve"),
    path("batch/<uuid:value>/edits/", views.save_edits, name="edits"),
    path("batch/<uuid:value>/transcript-passages/", views.transcript_page, name="transcript_page"),
    path("batch/<uuid:value>/passage-excerpts/", views.passage_excerpts, name="passage_excerpts"),
    path("batch/<uuid:value>/topic/", views.topic_cut, name="topic"),
    path("batch/<uuid:value>/extend/", views.extend_topic, name="extend_topic"),
    path("batch/<uuid:value>/status/", views.editor_status, name="editor_status"),
    path("batch/<uuid:value>/strip/", views.filmstrip, name="strip"),
    path("batch/<uuid:value>/restore/", views.restore, name="restore"),
    path("batch/<uuid:value>/retry/", views.retry, name="retry"),
]

# Public reel playback uses the separately authorized sharing routes.
for route in urlpatterns:
    if route.name != "cover":  # Also used by the ordinary Drive file preview.
        route.callback = login_required(permission_required("reels.use_reel_studio", raise_exception=True)(route.callback))
