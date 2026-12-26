import csv
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from openpyxl import Workbook, load_workbook
from PIL import Image

from apps.accounts.services.rbac import ensure_roles
from apps.files.models import File, Folder
from apps.files.services.storage import save_file

from . import catalogue, sheets
from .management.commands.granth_worker import export, scan
from .models import Asset, Batch, Edition, Entry, Holding, Movement, Work


def url(name, *args):
    return reverse("granth:" + name, args=args)


def photo(name="cover.jpg"):
    data = BytesIO()
    Image.new("RGB", (180, 240), "white").save(data, "JPEG")
    return SimpleUploadedFile(name, data.getvalue())


def sheet(text):
    return SimpleUploadedFile("counts.csv", text.encode("utf-8-sig"))


class InventoryTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(
            override_settings(FILEBOX_STORAGE_ROOT=root, GRANTH_WORK_ROOT=root, GRANTH_LOCAL_AI=False)
        )
        ensure_roles()

        def user(name, role=None):
            obj = get_user_model().objects.create_user(username=name)
            if role:
                obj.groups.add(Group.objects.get(name=role))
            return obj

        self.manager = user("cataloguemanager", "Inventory Manager")
        self.reviewer = user("cataloguereview", "Catalogue Reviewer")
        self.volunteer = user("scanner", "Inventory Volunteer")
        self.viewer = user("reader", "Inventory Viewer")
        self.regular = user("other")
        self.client.force_login(self.manager)

    def enter(self, owner=None, **values):
        data = {
            "title": "आराधनासार",
            "author": "आचार्य देवसेन",
            "mode": "count",
            "quantity": 5,
            "location": "Shelf A",
            "damaged": 1,
            **values,
        }
        form = catalogue.CatalogueForm(data)
        self.assertTrue(form.is_valid(), form.errors)
        return Entry.objects.create(
            owner=owner or self.manager,
            state="pending",
            data=form.cleaned_data,
            baseline=catalogue.snapshot(form.cleaned_data),
            mode=data["mode"],
        )

    def approve(self, e):
        return self.client.post(url("entry", e.uuid), {"action": "approve", "revision": e.revision})

    def batch(self, text):
        payload = sheets.preview(sheet(text))
        return Batch.objects.create(
            owner=self.manager, kind="import", state="preview", name="test", payload=payload
        )

    def test_permission_layers(self):
        self.client.logout()
        self.assertEqual(self.client.get(url("index")).status_code, 302)
        self.client.force_login(self.regular)
        self.assertEqual(self.client.get(url("index")).status_code, 403)
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.get(url("index")).status_code, 200)
        for name in ["capture", "bulk", "queue", "reports", "upload"]:
            self.assertEqual(self.client.get(url(name)).status_code, 403)
        self.client.force_login(self.volunteer)
        self.assertEqual(
            self.client.post(
                url("capture"), {"token": uuid4(), "source": "bulk", "books": photo()}
            ).status_code,
            403,
        )
        self.assertEqual(self.client.get(url("bulk")).status_code, 403)
        self.assertFalse(self.volunteer.has_perm("reels.use_reel_studio"))

    def test_approval_and_idempotent_count(self):
        e = self.enter(self.volunteer)
        self.client.force_login(self.volunteer)
        self.assertEqual(self.approve(e).status_code, 403)
        self.client.force_login(self.reviewer)
        self.assertEqual(self.approve(e).status_code, 403)
        self.assertFalse(Work.objects.exists())
        self.client.force_login(self.manager)
        self.approve(e)
        self.approve(e)
        self.assertEqual(Movement.objects.count(), 1)
        self.assertEqual(Holding.objects.get().available, 4)
        self.assertEqual(sheets.catalogue({"q": "aradhanasar"}).count(), 1)
        self.assertEqual(sheets.catalogue({"q": "आराधना"}).count(), 1)
        self.approve(self.enter(quantity=2))
        self.assertEqual(Holding.objects.get().quantity, 2)
        self.assertEqual(Edition.objects.count(), 1)

    def test_catalogue_only_and_multiple_editions(self):
        self.client.force_login(self.reviewer)
        self.approve(self.enter(mode="catalogue"))
        self.approve(self.enter(mode="catalogue", year="2025"))
        self.assertEqual(Edition.objects.count(), 2)
        self.assertEqual(Work.objects.count(), 1)
        self.assertFalse(Holding.objects.exists())

    def test_concurrent_transfer_and_insufficient_stock(self):
        self.approve(self.enter())
        stale = self.enter(quantity=10)
        self.approve(self.enter(mode="transfer", quantity=3, to_location="Shelf B"))
        self.assertEqual(Holding.objects.get(location="Shelf B").available, 3)
        self.approve(stale)
        self.assertEqual(Holding.objects.get(location="Shelf A").available, 1)
        self.approve(self.enter(mode="issue", quantity=2))
        self.assertEqual(Movement.objects.count(), 3)
        self.approve(self.enter(mode="receive", quantity=2, damaged=0))
        self.assertEqual(Holding.objects.get(location="Shelf A").available, 3)

    def test_invalid_quantities(self):
        for data in [
            {"quantity": -1},
            {"quantity": 1, "damaged": 2},
            {"quantity": 0, "mode": "issue"},
            {"to_location": " shelf a ", "mode": "transfer"},
        ]:
            self.assertFalse(
                catalogue.CatalogueForm(
                    {"mode": "count", "location": "Shelf A", "quantity": 1, "title": "Test", **data}
                ).is_valid()
            )

    def test_manual_flow_and_return(self):
        self.client.force_login(self.volunteer)
        key = uuid4()
        for _ in range(2):
            self.client.post(url("capture"), {"token": key, "source": "manual"})
        e = Entry.objects.get()
        self.client.post(
            url("entry", key), {"revision": 0, "action": "submit", "mode": "catalogue", "title": "Book"}
        )
        e.refresh_from_db()
        self.assertEqual(e.state, "pending")
        self.assertFalse(Edition.objects.exists())
        self.client.force_login(self.reviewer)
        self.client.post(url("entry", key), {"revision": 1, "action": "return", "reason": "Check year"})
        e.refresh_from_db()
        self.assertEqual(e.state, "returned")
        self.assertEqual(e.history.count(), 2)

    def test_photo_storage_acl_and_queue(self):
        self.client.force_login(self.volunteer)
        key = uuid4()
        for _ in range(2):
            self.client.post(
                url("capture"), {"token": key, "source": "book", "cover": photo(), "title": photo()}
            )
        self.assertEqual(Entry.objects.count(), 1)
        self.assertEqual(Asset.objects.count(), 2)
        self.volunteer.profile.refresh_from_db()
        self.assertEqual(self.volunteer.profile.storage_used, sum(a.size for a in Asset.objects.all()))
        with (
            patch(
                "apps.granth.recognition.orient",
                side_effect=lambda im, lang: (im, 0, "Title: Sample", 78),
            ),
            patch("apps.granth.recognition.run", return_value=b"Author: Tester"),
        ):
            self.assertTrue(scan())
        e = Entry.objects.get()
        self.assertEqual(e.data["title"], "Sample")
        self.assertEqual(e.data["author"], "Tester")
        self.assertEqual(e.state, "ready")
        self.assertFalse(Holding.objects.exists())
        asset_url = url("source", e.assets.first().pk)
        self.assertEqual(self.client.get(asset_url).status_code, 200)
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.get(asset_url).status_code, 403)

    def test_zip_and_invalid_files(self):
        z = BytesIO()
        with ZipFile(z, "w") as out:
            out.writestr("Folder/image.jpg", photo().read())
            out.writestr("other.jpg", photo().read())
        self.client.post(
            url("bulk"),
            {"source": "bulk", "token": uuid4(), "books": SimpleUploadedFile("a.zip", z.getvalue())},
        )
        b = Batch.objects.get()
        self.assertEqual(b.entries.count(), 2)
        self.client.post(url("batch", b.uuid), {"action": "pause"})
        self.assertFalse(scan())
        self.client.post(url("batch", b.uuid), {"action": "cancel"})
        self.assertEqual(b.entries.filter(state="skipped").count(), 2)
        self.client.post(
            url("capture"),
            {"token": uuid4(), "source": "book", "cover": SimpleUploadedFile("bad.jpg", b"not a photo")},
        )
        self.assertEqual(Asset.objects.count(), 2)

    def test_drive_folder_acl_and_pdf_duplicate(self):
        folder = Folder.objects.create(owner=self.manager, name="Books")
        sub = Folder.objects.create(owner=self.manager, name="Shelf", parent=folder)
        data = SimpleUploadedFile("doc.pdf", b"%PDF-1.7")
        token, path, digest = save_file(data, self.manager)
        f = File.objects.create(
            owner=self.manager,
            folder=sub,
            display_name="Book.pdf",
            size=data.size,
            storage_path=path,
            checksum=digest,
            stored_name=token,
            extension="pdf",
        )
        for _ in range(2):
            self.client.post(url("bulk"), {"token": uuid4(), "source": "drive", "folder": folder.uuid})
        self.assertEqual(Asset.objects.count(), 1)
        self.assertEqual(Entry.objects.filter(state="skipped").count(), 1)
        a = Asset.objects.get()
        self.assertEqual(a.storage_path, "")
        self.client.force_login(self.reviewer)
        self.assertEqual(self.client.get(url("source", a.pk)).status_code, 403)
        self.client.post(url("bulk"), {"token": uuid4(), "source": "drive", "pdf": f.uuid})
        self.assertEqual(Batch.objects.count(), 2)
        f.checksum = "changed"
        f.save()
        self.client.force_login(self.manager)
        self.assertEqual(self.client.get(url("source", a.pk)).status_code, 404)

    def test_spreadsheet_round_trip(self):
        batch = self.batch("Title,Location,Quantity,Damaged\nआगम,A,8,2\nआगम,B,3,0\n")
        sheets.apply_batch(batch, self.manager)
        with self.assertRaises(ValidationError):
            sheets.apply_batch(batch, self.manager)
        self.assertEqual(Holding.objects.count(), 2)
        self.assertEqual(Edition.objects.count(), 1)
        self.assertEqual(next(iter(sheets.records("author", {})))["available"], 9)
        for fmt in ("csv", "xlsx"):
            stream = BytesIO()
            sheets.write_report(stream, fmt, sheets.columns("physical"), sheets.records("physical", {}))
            preview = sheets.preview(SimpleUploadedFile("count." + fmt, stream.getvalue()))
            self.assertEqual(preview["errors"], 0)
            self.assertEqual(preview["count"], 2)
            self.assertEqual(preview["rows"][1]["data"]["title"], "आगम")

    def test_errors_and_stale_import(self):
        b = self.batch("Title,Location,Quantity\nTest,X,-1\nTest,A,1\nTest,a,2\n")
        self.assertEqual(b.payload["errors"], 2)
        self.assertContains(self.client.get(url("batch", b.uuid)), "Duplicate")
        with self.assertRaises(ValidationError):
            sheets.apply_batch(b, self.manager)
        self.assertFalse(Holding.objects.exists())
        self.approve(self.enter())
        b = self.batch("Edition ID,Location,Quantity\nE-000001,Shelf A,50\n")
        self.approve(self.enter(quantity=9))
        with self.assertRaises(ValidationError):
            sheets.apply_batch(b, self.manager)
        self.assertEqual(Holding.objects.get().quantity, 9)
        b.refresh_from_db()
        self.assertEqual(b.state, "preview")

    def test_export_permissions_and_safe_cells(self):
        self.approve(self.enter(title="=SUM(1,1)"))
        job = Batch.objects.create(
            owner=self.manager,
            kind="export",
            name="Catalogue",
            payload={
                "fmt": "xlsx",
                "keys": ["title", "url"],
                "report": "catalogue",
                "filters": {},
                "thumbs": False,
            },
        )
        self.assertTrue(export())
        book = load_workbook(sheets.report_file(job))
        self.assertEqual(book.active["A2"].data_type, "s")
        self.assertTrue(book.active["A2"].value.startswith("'="))
        self.assertTrue(book.active["B2"].hyperlink.target.endswith("/granth/edition/1/"))
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.get(url("download", job.uuid)).status_code, 404)
        self.assertEqual(self.client.get(url("detail", 1)).status_code, 200)
        self.assertEqual(self.client.get(url("qr", 1))["Content-Type"], "image/png")

    def test_bad_sheets(self):
        for text in ["Title,Location,Quantity\nA,B,1.5", "Title,Location\nA,B", "Title\n=1+1"]:
            self.assertEqual(sheets.preview(sheet(text))["errors"], 1)
        book = Workbook()
        book.active.append(["Title"])
        book.active.append(["=1+1"])
        stream = BytesIO()
        book.save(stream)
        with self.assertRaises(ValidationError):
            sheets.preview(SimpleUploadedFile("sheet.xlsx", stream.getvalue()))

    def test_draft_resumes_without_posting_and_scan_next(self):
        e = Entry.objects.create(owner=self.manager)
        self.client.post(
            url("entry", e.uuid), {"action": "draft", "revision": 0, "mode": "count", "title": "Draft 1"}
        )
        e.refresh_from_db()
        self.assertEqual(e.data["title"], "Draft 1")
        self.assertFalse(Edition.objects.exists())
        self.client.post(
            url("entry", e.uuid),
            {
                "action": "submit",
                "revision": 1,
                "mode": "count",
                "title": "Draft 1",
                "quantity": 3,
                "location": "A",
            },
        )
        response = self.client.post(url("entry", e.uuid), {"action": "next", "revision": 2})
        self.assertRedirects(response, url("capture"))
        self.assertEqual(Holding.objects.get().quantity, 3)

    def test_all_reports_and_filters(self):
        self.approve(self.enter())
        self.enter()
        for name in sheets.REPORTS:
            self.assertEqual(self.client.get(url("reports"), {"report": name}).status_code, 200)
            stream = BytesIO()
            rows = sheets.records(name, {}, user=self.manager)
            sheets.write_report(stream, "xlsx", sheets.columns(name), rows)
            self.assertEqual(
                load_workbook(stream).active.max_row,
                1 if name in ("digital", *sheets.SCAN_REPORTS) else 2,
            )
        self.assertEqual(list(sheets.records("catalogue", {"location": "unknown"})), [])
        self.assertEqual(sheets.catalogue({"ids": "1", "format": "physical"}).count(), 1)

    def request_report(self, report, fmt="xlsx", thumbs=True, **options):
        key = uuid4()
        data = {
            "token": key,
            "report": report,
            "fmt": fmt,
            "column": sheets.columns(report),
            **options,
        }
        if thumbs:
            data["thumbs"] = "on"
        response = self.client.post(url("reports"), data)
        self.assertRedirects(response, url("batch", key), fetch_redirect_response=False)
        return Batch.objects.get(uuid=key)

    def test_personal_export_keeps_photos_on_same_row_and_ignores_owner_override(self):
        key = uuid4()
        self.client.post(
            url("capture"),
            {"token": key, "source": "book", "title": photo("inside.jpg"), "cover": photo()},
        )
        Entry.objects.filter(uuid=key).update(state="ready", data={"title": "आराधनासार"})
        other = self.enter(owner=self.volunteer)
        other.assets.create(kind="cover", size=12)
        self.enter()  # No images or PDF
        page = self.client.get(url("reports"), {"report": "my_scans", "q": "irrelevant"})
        self.assertContains(page, "1 scan · 2 photos")
        self.assertContains(page, 'name="thumbs" type="checkbox" checked')
        job = self.request_report("my_scans", owner=self.volunteer.pk, ids=str(other.pk))
        self.assertEqual(job.payload["filters"], {})
        self.assertTrue(export())
        response = self.client.get(url("download", job.uuid))
        self.assertEqual(response.status_code, 200)
        ws = load_workbook(BytesIO(b"".join(response.streaming_content))).active
        self.assertEqual(ws.max_row, 2)
        self.assertEqual([ws["C1"].value, ws["D1"].value], ["Photo 1", "Photo 2"])
        self.assertEqual(
            [(i.anchor._from.row, i.anchor._from.col) for i in ws._images], [(1, 2), (1, 3)]
        )
        data = {cell.value: ws.cell(2, cell.column) for cell in ws[1]}
        self.assertEqual(data["Granth title"].value, "आराधनासार")
        self.assertEqual(data["Status"].value, "Ready (draft)")
        self.assertEqual(data["Recorded by"].value, self.manager.username)
        self.assertEqual(data["Photos"].value, 2)
        self.assertTrue(data["Record link"].hyperlink.target.endswith(url("entry", key)))
        self.assertFalse(Holding.objects.exists())
        self.assertEqual(Entry.objects.get(uuid=key).state, "ready")

    def test_all_scans_csv_includes_approved_and_pending_and_excludes_skipped(self):
        first = self.enter()
        first.assets.create(kind="cover", size=12)
        self.approve(first)
        second = self.enter(owner=self.volunteer, title="=test")
        second.assets.create(kind="PDF", size=30)
        for state in ("skipped", "grouped"):
            Entry.objects.create(owner=self.manager, state=state).assets.create(
                kind="cover", size=1
            )
        page = self.client.get(url("reports"), {"report": "all_scans"})
        self.assertContains(page, "2 scans · 1 photo")
        job = self.request_report("all_scans", fmt="csv")
        self.assertFalse(job.payload["thumbs"])
        self.assertTrue(export())
        rows = list(
            csv.DictReader(StringIO(sheets.report_file(job).read_text(encoding="utf-8-sig")))
        )
        self.assertEqual([row["Status"] for row in rows], ["Approved", "Pending review"])
        self.assertEqual(
            [row["Recorded by"] for row in rows], [self.manager.username, self.volunteer.username]
        )
        self.assertEqual(rows[0]["Granth title"], "आराधनासार")
        self.assertEqual(rows[1]["Granth title"], "'=test")
        self.assertEqual(rows[1]["PDF count"], "1")
        self.assertNotIn("Photo 1", rows[0])
        self.assertEqual(Holding.objects.get().quantity, 5)

    def test_scan_permissions_checked_on_request_generation_and_download(self):
        self.volunteer.groups.add(Group.objects.get(name="Inventory Exporter"))
        self.client.force_login(self.volunteer)
        self.assertEqual(self.client.get(url("reports"), {"report": "my_scans"}).status_code, 200)
        self.assertEqual(self.client.get(url("reports"), {"report": "all_scans"}).status_code, 404)
        self.assertEqual(self.client.post(url("reports"), {"report": "all_scans"}).status_code, 404)
        reviewer = Group.objects.get(name="Catalogue Reviewer")
        self.volunteer.groups.add(reviewer)
        job = self.request_report("all_scans")
        self.assertTrue(export())
        self.assertEqual(self.client.get(url("download", job.uuid)).status_code, 200)
        self.volunteer.groups.remove(reviewer)
        self.assertEqual(self.client.get(url("download", job.uuid)).status_code, 403)
        with self.assertRaises(PermissionDenied):
            sheets.generate(Batch.objects.get(pk=job.pk), sheets.report_file(job))
        self.viewer.groups.add(Group.objects.get(name="Inventory Exporter"))
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.get(url("reports"), {"report": "my_scans"}).status_code, 404)
        self.assertEqual(self.client.get(url("download", job.uuid)).status_code, 404)

    def test_scan_photo_limit_optional_columns_and_unavailable_photo(self):
        self.enter().assets.create(kind="cover", size=12)
        self.enter().assets.create(kind="cover", size=12)
        with patch.object(sheets, "PHOTO_LIMIT", 1):
            page = self.client.post(
                url("reports"),
                {
                    "report": "my_scans",
                    "column": "title",
                    "thumbs": "on",
                    "fmt": "xlsx",
                },
            )
            self.assertContains(page, "turn off photos")
            self.assertFalse(Batch.objects.exists())
            job = self.request_report("my_scans", thumbs=False, column=["title"])
            self.assertTrue(export())
            ws = load_workbook(sheets.report_file(job)).active
            self.assertEqual((ws.max_column, ws.max_row, len(ws._images)), (1, 3, 0))
        job = self.request_report("my_scans", column=["title"])
        self.assertTrue(export())
        ws = load_workbook(sheets.report_file(job)).active
        self.assertEqual(ws["B2"].value, "Photo unavailable")

    def test_quota_rollback(self):
        self.manager.profile.storage_quota = photo().size + 1
        self.manager.profile.save()
        self.client.post(
            url("capture"), {"token": uuid4(), "source": "book", "cover": photo(), "title": photo()}
        )
        self.manager.profile.refresh_from_db()
        self.assertEqual(self.manager.profile.storage_used, 0)
        self.assertEqual(Asset.objects.count(), 0)
        from django.conf import settings

        self.assertFalse(any(p.is_file() for p in settings.FILEBOX_STORAGE_ROOT.rglob("*")))

    def test_export_revoked(self):
        job = Batch.objects.create(
            owner=self.manager,
            kind="export",
            name="Catalogue",
            payload={
                "fmt": "csv",
                "keys": ["title"],
                "report": "catalogue",
                "filters": {},
                "thumbs": False,
            },
        )
        export()
        self.manager.groups.clear()
        self.manager.groups.add(Group.objects.get(name="Inventory Viewer"))
        self.assertEqual(self.client.get(url("download", job.uuid)).status_code, 403)
