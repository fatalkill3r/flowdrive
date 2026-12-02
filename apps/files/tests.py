import base64, hashlib, io, tempfile
from pathlib import Path
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from .models import File, Folder

class FileManagementTests(TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.settings = override_settings(FILEBOX_STORAGE_ROOT=Path(self.temp.name))
        self.settings.enable()
        User = get_user_model(); self.alice=User.objects.create_user("alice", password="strong-pass-123"); self.bob=User.objects.create_user("bob", password="strong-pass-123")
    def tearDown(self): self.settings.disable(); self.temp.cleanup()
    def test_authentication_required(self):
        self.assertRedirects(self.client.get(reverse("files:root")), f"{reverse('accounts:login')}?next={reverse('files:root')}")
    def test_folder_creation(self):
        self.client.force_login(self.alice); response=self.client.post(reverse("files:create_folder"), {"name":"Projects"})
        self.assertEqual(response.status_code, 302); self.assertTrue(Folder.objects.filter(owner=self.alice, name="Projects").exists())
    def test_dashboard_and_file_browser_render(self):
        self.client.force_login(self.alice)
        self.assertContains(self.client.get(reverse("dashboard:home")), "Good")
        self.assertContains(self.client.get(reverse("files:root")), "This folder is empty")
    def test_sort_menu_exposes_field_and_direction_controls(self):
        self.client.force_login(self.alice);response=self.client.get(reverse("files:root"),{"sort":"created","direction":"desc"})
        self.assertContains(response,"Sort by");self.assertContains(response,"Ascending");self.assertContains(response,"Descending");self.assertContains(response,'sort=created&direction=asc&per_page=50')
    def test_duplicate_folder_names_are_rejected_case_insensitively(self):
        Folder.objects.create(owner=self.alice, name="Projects"); self.client.force_login(self.alice); self.client.post(reverse("files:create_folder"), {"name":"projects"})
        self.assertEqual(Folder.objects.filter(owner=self.alice).count(), 1)
    def test_folder_idor_is_denied(self):
        secret=Folder.objects.create(owner=self.bob,name="Private"); self.client.force_login(self.alice)
        self.assertEqual(self.client.get(reverse("files:folder", args=[secret.uuid])).status_code,404)
    def test_upload_stores_checksum_and_private_name(self):
        self.client.force_login(self.alice); content=b"hello FlowDrive"
        response=self.client.post(reverse("files:upload"), {"files":SimpleUploadedFile("report.txt",content,"text/plain")})
        self.assertEqual(response.status_code,200); item=File.objects.get(); self.alice.profile.refresh_from_db(); self.assertEqual(item.checksum,hashlib.sha256(content).hexdigest()); self.assertNotIn("report",item.storage_path); self.assertEqual(self.alice.profile.storage_used,len(content))
    def test_file_download_idor_is_denied(self):
        item=File.objects.create(owner=self.bob,display_name="secret.txt",stored_name="abc",storage_path="ab/abc",mime_type="text/plain",extension="txt",size=1,checksum="x"*64)
        self.client.force_login(self.alice); self.assertEqual(self.client.get(reverse("files:download",args=[item.uuid])).status_code,404)
    def test_file_soft_delete_updates_usage(self):
        self.client.force_login(self.alice); self.client.post(reverse("files:upload"), {"files":SimpleUploadedFile("a.txt",b"hello")}); item=File.objects.get()
        self.client.post(reverse("files:delete_file",args=[item.uuid])); item.refresh_from_db(); self.alice.profile.refresh_from_db(); self.assertTrue(item.is_deleted); self.assertIsNotNone(item.deleted_at); self.assertEqual(self.alice.profile.storage_used,5)
    def test_upload_respects_quota(self):
        self.alice.profile.storage_quota=3; self.alice.profile.save(); self.client.force_login(self.alice)
        response=self.client.post(reverse("files:upload"), {"files":SimpleUploadedFile("large.txt",b"1234")})
        self.assertEqual(response.status_code,400); self.assertFalse(File.objects.exists())
    def test_upload_accepts_more_than_one_hundred_files(self):
        self.client.force_login(self.alice); uploads=[SimpleUploadedFile(f"file-{index}.txt",b"x") for index in range(101)]
        response=self.client.post(reverse("files:upload"),{"files":uploads})
        self.assertEqual(response.status_code,200);self.assertEqual(File.objects.count(),101)
    def test_folder_upload_recreates_relative_directories(self):
        self.client.force_login(self.alice);uploads=[SimpleUploadedFile("one.txt",b"1"),SimpleUploadedFile("two.txt",b"2")]
        response=self.client.post(reverse("files:upload"),{"files":uploads,"relative_paths":["Photos/2026/one.txt","Photos/two.txt"]})
        self.assertEqual(response.status_code,200);photos=Folder.objects.get(name="Photos");year=Folder.objects.get(name="2026",parent=photos)
        self.assertTrue(File.objects.filter(display_name="one.txt",folder=year).exists());self.assertTrue(File.objects.filter(display_name="two.txt",folder=photos).exists())
    def test_image_grid_uses_private_thumbnail_endpoint(self):
        self.client.force_login(self.alice);png=base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
        self.client.post(reverse("files:upload"),{"files":SimpleUploadedFile("pixel.png",png,"image/png")});item=File.objects.get()
        page=self.client.get(reverse("files:root"));self.assertContains(page,reverse("files:thumbnail",args=[item.uuid]))
        thumbnail=self.client.get(reverse("files:thumbnail",args=[item.uuid]));self.assertEqual(thumbnail.status_code,200);self.assertTrue(thumbnail["Content-Type"].startswith("image/"))
    def test_code_and_csv_preview(self):
        self.client.force_login(self.alice)
        for name,content,expected in (("script.py",b"print('hello')",b"print(&#x27;hello&#x27;)"),("deploy.sh",b"#!/bin/sh\necho ready",b"echo ready"),("data.csv",b"name,value\nalpha,42",b"alpha")):
            self.client.post(reverse("files:upload"),{"files":SimpleUploadedFile(name,content)})
            item=File.objects.get(display_name=name);response=self.client.get(reverse("files:preview_content",args=[item.uuid]));self.assertEqual(response.status_code,200);self.assertIn(expected,response.content)
    def test_xlsx_and_docx_preview(self):
        from openpyxl import Workbook
        from docx import Document
        self.client.force_login(self.alice)
        workbook=Workbook();workbook.active.title="Metrics";workbook.active.append(["Name","Value"]);workbook.active.append(["Revenue",42]);xlsx=io.BytesIO();workbook.save(xlsx)
        document=Document();document.add_heading("Project brief",0);document.add_paragraph("FlowDrive document preview");docx=io.BytesIO();document.save(docx)
        for name,content,expected in (("report.xlsx",xlsx.getvalue(),b"Revenue"),("brief.docx",docx.getvalue(),b"FlowDrive document preview")):
            self.client.post(reverse("files:upload"),{"files":SimpleUploadedFile(name,content)})
            item=File.objects.get(display_name=name);response=self.client.get(reverse("files:preview_content",args=[item.uuid]));self.assertEqual(response.status_code,200);self.assertIn(expected,response.content)
