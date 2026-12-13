from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission


def studio_user(*args, **kwargs):
    users = get_user_model().objects
    if not users.filter(is_superuser=True).exists():
        users.create_superuser("studio-custodian", password=None)
    user = users.create_user(*args, **kwargs)
    group, _ = Group.objects.get_or_create(name="Reel Studio")
    group.permissions.add(Permission.objects.get(content_type__app_label="reels", codename="use_reel_studio"))
    user.groups.add(group)
    return user
