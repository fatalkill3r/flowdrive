import tempfile
from pathlib import Path
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase, Client, override_settings
from django.urls import reverse
from apps.accounts.services.rbac import ensure_roles
from apps.audit.models import AuditEvent
from apps.files.models import File, Folder


class AccountToolTests(TestCase):
    def setUp(self):
        ensure_roles()
        U = get_user_model()
        self.member = U.objects.create_user("target", password="old-test-pass")
        self.admin = U.objects.create_user("user-manager")
        self.system = U.objects.create_user("system-manager")
        self.root = U.objects.create_superuser("root", "", "old-root-pass")
        self.admin.groups.add(Group.objects.get(name="User Admin"))
        self.system.groups.add(Group.objects.get(name="System Admin"))

    def test_temporary_password_scope_and_sessions(self):
        old = Client()
        old.force_login(self.member)
        self.client.force_login(self.admin)
        url = lambda u: reverse("adminpanel:reset_password", args=[u.pk])
        for protected in [self.admin, self.system, self.root]:
            self.assertEqual(self.client.post(url(protected)).status_code, 403)
        response = self.client.post(url(self.member))
        temporary = response.context["temporary"]
        self.assertTrue(temporary)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertNotContains(self.client.get(url(self.member)), temporary)
        self.assertNotIn(temporary, str(list(AuditEvent.objects.values())))
        self.assertEqual(old.get(reverse("dashboard:home")).status_code, 302)
        self.assertTrue(old.login(username=self.member.username, password=temporary))
        self.assertRedirects(
            old.get(reverse("files:root")),
            reverse("accounts:change_password"),
            fetch_redirect_response=False,
        )
        old.post(
            reverse("accounts:change_password"),
            dict(old_password=temporary, new_password1="New-test-pass-5", new_password2="New-test-pass-5"),
        )
        self.assertEqual(old.get(reverse("files:root")).status_code, 200)
        self.client.force_login(self.system)
        self.assertEqual(self.client.post(url(self.admin)).status_code, 200)
        self.assertEqual(self.client.post(url(self.root)).status_code, 403)

    def test_file_browse_range_and_owner_scope(self):
        with tempfile.TemporaryDirectory() as tmp, override_settings(FILEBOX_STORAGE_ROOT=Path(tmp)):
            folder = Folder.objects.create(owner=self.member, name="Private")
            (Path(tmp) / "media").write_bytes(b"1234567")
            f = File.objects.create(
                owner=self.member,
                folder=folder,
                display_name="example.mp4",
                stored_name="media",
                storage_path="media",
                extension="mp4",
                mime_type="video/mp4",
                size=7,
                checksum="abcd",
            )
            url = lambda owner, action: reverse("adminpanel:user_file", args=[owner.pk, f.uuid, action])
            self.client.force_login(self.admin)
            self.assertEqual(self.client.get(url(self.member, "content")).status_code, 403)
            self.client.force_login(self.system)
            self.assertContains(
                self.client.get(reverse("adminpanel:user_folder", args=[self.member.pk, folder.uuid])),
                "example.mp4",
            )
            for _ in range(2):
                r = self.client.get(url(self.member, "content"), HTTP_RANGE="bytes=1-3")
                self.assertEqual(r.status_code, 206)
                self.assertEqual(b"".join(r.streaming_content), b"234")
            self.assertEqual(AuditEvent.objects.filter(event_type="ADMIN_FILE_CONTENT").count(), 1)
            self.assertEqual(self.client.get(url(self.admin, "download")).status_code, 404)
            folder.is_deleted = True
            folder.save()
            self.assertEqual(self.client.get(url(self.member, "content")).status_code, 404)
