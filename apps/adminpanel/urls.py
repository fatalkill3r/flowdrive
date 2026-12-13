from django.urls import path
from . import views
app_name="adminpanel"
from . import account_tools
urlpatterns=[
    path("users/<int:user_id>/password/", account_tools.reset, name="reset_password"),
    path("users/<int:user_id>/files/", account_tools.browse, name="user_files"),
    path("users/<int:user_id>/files/folder/<uuid:folder_id>/", account_tools.browse, name="user_folder"),
    path("users/<int:user_id>/files/item/<uuid:file_id>/<str:action>/", account_tools.item, name="user_file"),
path("",views.overview,name="overview"),path("users/",views.users,name="users"),path("users/create/",views.create_user,name="create_user"),path("users/<int:user_id>/",views.user_detail,name="user_detail"),path("users/<int:user_id>/quota/",views.set_quota,name="quota"),path("users/<int:user_id>/toggle/",views.toggle_user,name="toggle"),path("users/<int:user_id>/roles/",views.set_roles,name="set_roles"),path("roles/",views.roles,name="roles"),path("storage/",views.storage,name="storage"),path("files/",views.files_report,name="files"),path("sharing/",views.sharing_report,name="sharing"),path("audit/",views.audit,name="audit"),path("settings/",views.system_settings,name="settings")]
