from django import template

from apps.reels.access import eligible

register = template.Library()


@register.filter
def can_make_reels(item, user):
    return user.has_perm("reels.use_reel_studio") and eligible(user, item)


@register.inclusion_tag("reels/batch_menu.html", takes_context=True)
def batch_menu(context, job):
    labels = {
        "more": "Find more clips", "draft": "Return to draft", "retry": "Retry batch",
        "restore": "Restore preview", "cancel": "Cancel batch", "delete": "Delete draft",
        "archive": "Archive", "unarchive": "Return to history",
    }
    return {
        "job": job, "items": labels.items(), "available": getattr(job, "available_actions", []),
        "csrf_token": context.get("csrf_token"),
    }
