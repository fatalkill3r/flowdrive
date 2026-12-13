from django.contrib.auth import get_user_model, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import PasswordChangeForm
from django.db import transaction
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters


class TemporaryPasswordMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if (
            request.user.is_authenticated
            and request.user.profile.must_change_password
            and request.path not in (reverse("accounts:change_password"), reverse("accounts:logout"))
        ):
            return redirect("accounts:change_password")
        return self.get_response(request)


@login_required
@never_cache
@sensitive_post_parameters()
def change(request):
    form = PasswordChangeForm(request.user, request.POST or None)
    for field in form.fields.values():
        field.widget.attrs["class"] = "form-control"
    if request.method == "POST" and form.is_valid():
        if form.cleaned_data["old_password"] == form.cleaned_data["new_password1"]:
            form.add_error("new_password1", "Choose a different password.")
        else:
            previous = request.user.password
            user = form.save(commit=False)
            with transaction.atomic():
                if (
                    not get_user_model()
                    .objects.filter(pk=user.pk, password=previous)
                    .update(password=user.password)
                ):
                    return redirect("accounts:login")
                user.profile.must_change_password = False
                user.profile.save(update_fields=["must_change_password"])
            update_session_auth_hash(request, user)
            return redirect("dashboard:home")
    return render(request, "accounts/change_password.html", {"form": form})
