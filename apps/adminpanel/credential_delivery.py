import csv
import secrets
import smtplib

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.mail import EmailMessage
from django.core.validators import validate_email
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse


def temporary_password():
    return "T" + secrets.token_urlsafe(21)


def validate_delivery(method, username, address, password):
    if method not in ("manual", "email", "csv"):
        raise ValueError("Choose a credential delivery method.")
    if method == "email":
        try:
            validate_email(address)
        except ValidationError:
            raise ValueError("Enter a valid account email address for email delivery.") from None
    if method == "csv" and any(
        value and (value[0].isspace() or value[0] in "=+-@") for value in (username, address, password)
    ):
        raise ValueError("A credential starts with a spreadsheet formula character or whitespace. Choose email or on-screen delivery.")


def deliver(request, account, password, method):
    # This response is the only place where the application can export the issued password.
    path = reverse("accounts:login")
    public = settings.FLOWDRIVE_PUBLIC_URL
    if public:
        prefix = (settings.FORCE_SCRIPT_NAME or "").rstrip("/")
        login_url = public.rstrip("/") + (path[len(prefix):] if prefix and path.startswith(prefix + "/") else path)
    else:
        login_url = request.build_absolute_uri(path)
    if method == "csv":
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = 'attachment; filename="dhruvdrive-credentials.csv"'
        writer = csv.writer(response, quoting=csv.QUOTE_ALL)
        writer.writerow(["Username", "Email", "Temporary password", "Sign-in URL"])
        writer.writerow([account.username, account.email, password, login_url])
        return response
    error = ""
    if method == "email":
        try:
            sent = EmailMessage(
                "Your DhruvDrive sign-in details",
                f"Sign in to DhruvDrive at {login_url}\n\nUsername: {account.username}\nTemporary password: {password}\n\nChoose a new password when prompted after sign-in.",
                settings.DEFAULT_FROM_EMAIL, [account.email],
            ).send()
        except (smtplib.SMTPException, OSError):
            sent = 0
        if sent:
            messages.success(request, f"Sign-in details submitted to the mail server for {account.email}.")
            return redirect("adminpanel:user_detail", account.pk)
        error = "Mail delivery could not be confirmed. Give the user the temporary password below."
    return render(request, "adminpanel/reset.html", {"account": account, "temporary": password, "delivery_error": error})
