import csv
import io
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase
from django.urls import reverse

from apps.accounts.services.rbac import assign_roles


class CredentialDeliveryTests(TestCase):
    def setUp(self):
        self.manager = get_user_model().objects.create_user("user-manager")
        assign_roles(None,self.manager,["User Admin"])
        self.client.force_login(self.manager)
        self.form = dict(username="new-editor", email="editor@example.org", roles=["Member","Reel Studio"],
                         quota_gb="5", is_active="on")
        self.create = reverse("adminpanel:create_user")

    def test_csv_and_first_sign_in(self):
        response = self.client.post(self.create, {**self.form, "delivery":"csv"})
        self.assertEqual(response["Content-Type"], "text/csv; charset=utf-8")
        self.assertIn("no-store",response["Cache-Control"])
        row = next(csv.DictReader(io.StringIO(response.content.decode())))
        account = get_user_model().objects.get(username=row["Username"])
        self.assertTrue(account.has_perm("reels.use_reel_studio"))
        password = row["Temporary password"]
        self.assertTrue(account.check_password(password))
        self.client.logout()
        self.assertTrue(self.client.login(username=account.username,password=password))
        self.assertRedirects(self.client.get(reverse("reels:studio")),reverse("accounts:change_password"))
        changed = "New-Personal-Test-38!asdf"
        self.client.post(reverse("accounts:change_password"),dict(old_password=password,new_password1=changed,new_password2=changed))
        self.assertEqual(self.client.get(reverse("reels:studio")).status_code,200)
        account.refresh_from_db()
        self.assertFalse(account.check_password(password))
        self.assertFalse(account.profile.must_change_password)

    def test_mail_reset_and_failure_recovery(self):
        self.client.post(self.create, {**self.form, "delivery":"email"})
        account = get_user_model().objects.get(username=self.form["username"])
        self.assertEqual(len(mail.outbox),1)
        self.assertEqual(mail.outbox[0].to,[account.email])
        old = mail.outbox[0].body.split("Temporary password: ")[1].splitlines()[0]
        self.assertTrue(account.check_password(old))
        reset = reverse("adminpanel:reset_password",args=[account.pk])
        with patch("apps.adminpanel.credential_delivery.EmailMessage.send",side_effect=OSError):
            response = self.client.post(reset,{"delivery":"email"})
        self.assertContains(response,"Mail delivery could not be confirmed")
        account.refresh_from_db()
        self.assertTrue(account.check_password(response.context["temporary"]))
        self.assertFalse(account.check_password(old))

    def test_missing_address_and_role_escalation(self):
        response = self.client.post(self.create,{**self.form, "email":"", "delivery":"email"})
        self.assertContains(response,"valid account email")
        self.assertFalse(get_user_model().objects.filter(username=self.form["username"]).exists())
        self.client.post(self.create,{**self.form,"delivery":"csv","roles":["System Admin"]})
        user = get_user_model().objects.get(username=self.form["username"])
        self.assertFalse(user.has_perm("reels.use_reel_studio"))
        self.assertFalse(user.has_perm("adminpanel.manage_roles"))
