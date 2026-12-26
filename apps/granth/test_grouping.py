from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.accounts.services.rbac import ensure_roles

from . import grouping as g
from . import recognition as rec
from .management.commands.granth_worker import scan
from .models import Asset, Batch, Edition, Entry, Holding, Movement, PhotoMember
from .tests import photo


@override_settings(GRANTH_LOCAL_AI=False)
class GroupingTests(TestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(FILEBOX_STORAGE_ROOT=folder))
        ensure_roles()
        self.user = get_user_model().objects.create_user(username="reviewer")
        self.user.groups.add(Group.objects.get(name="Catalogue Reviewer"))
        self.client.force_login(self.user)
        self.job = Batch.objects.create(kind="scan", name="Photos", owner=self.user, state="done")
        self.url = reverse("granth:photos", args=[self.job.uuid])
        self.a = self.make(publisher="श्री कुन्दकुन्द-कहान पारमाधिक ट्रस्ट, मुम्बई")
        self.b = self.make(
            kind="title",
            publisher="श्री कुन्दकुन्द-कहान पारस्मार्थिक टूस्ट",
            commentator="रत्नकीर्ति देव",
        )
        self.choices = [e.choice for e in g.available(self.job)]
        self.post = {
            "pick": self.choices,
            "verified": "yes",
            "action": "combine",
            "title": "आराधनासार",
            "author": "आचार्य देवसेन",
            f"kind-{self.a.pk}": "cover",
            f"kind-{self.b.pk}": "title",
        }

    def make(self, kind="cover", **data):
        d = {"title": "आराधनासार", "author": "आचार्य देवसेन", "language": "Hindi", **data}
        e = Entry.objects.create(
            owner=self.user, batch=self.job, mode="catalogue", data=d, ocr={"fields": d}
        )
        Asset.objects.create(
            entry=e,
            kind=kind,
            checksum=str(e.pk),
            size=5,
            name=f"{e.pk}.jpg",
            storage_path=str(e.pk),
        )
        return e

    def groups(self):
        self.job.refresh_from_db()
        return g.suggestions(self.job, g.available(self.job))

    def test_related_photos_without_approved_records_and_unrelated_book(self):
        self.make(title="आराधनासार प्रवचन")
        (group,) = self.groups()
        self.assertTrue(group["strong"])
        self.assertEqual(set(group["members"]), {self.a, self.b})
        self.assertFalse(Edition.objects.exists())
        response = self.client.get(self.url, {"pick": self.choices})
        self.assertEqual(response.context["form"].initial["commentator"], "रत्नकीर्ति देव")
        self.assertContains(response, "Check differences")
        self.assertContains(
            self.client.get(reverse("granth:entry", args=[self.a.uuid])), "Review group"
        )

    def test_manual_mismatch_and_duplicate_guard(self):
        self.assertEqual(self.client.get(self.url).status_code, 200)
        self.client.post(self.url, {**self.post, "verified": ""})
        for picks in [
            [],
            [self.choices[0]] * 2,
            ["100000:1", self.choices[1]],
            self.choices * 3,
        ]:
            self.client.post(self.url, {**self.post, "pick": picks})
        self.assertFalse(PhotoMember.objects.exists())
        self.assertEqual(self.a.assets.count(), 1)

    def test_different_editions_blocked_even_with_manual_selection(self):
        before = self.a.data.copy()
        for key, left, right in [
            ("edition", "प्रथम", "द्वितीय"),
            ("volume", "भाग १", "भाग २"),
            ("language", "हिंदी", "संस्कृत"),
            ("year", "२००१", "2020"),
            ("isbn", "978-1234", "978-1235"),
            ("title", "आराधनासार भाग १", "आराधनासार भाग २"),
        ]:
            with self.subTest(key=key):
                Entry.objects.filter(pk=self.a.pk).update(data={**before, key: left})
                Entry.objects.filter(pk=self.b.pk).update(data={**before, key: right})
                self.assertEqual(self.groups(), [])
                self.client.post(self.url, self.post)
                self.assertFalse(PhotoMember.objects.exists())
        self.assertEqual(
            g.identity({"volume": "भाग २", "language": "हिन्दी"}),
            g.identity({"volume": "II", "language": "Hindi"}),
        )

    def test_missing_edition_cannot_bridge_volumes(self):
        self.make(volume="1")
        self.make(volume="2")
        for group in self.groups():
            self.assertFalse(g.conflicts(group["members"]))
        self.assertEqual(len(self.groups()[0]["members"]), 3)

    def test_undo_restores_metadata_and_labels_until_approval(self):
        original = self.a.data.copy()
        self.client.post(
            self.url,
            {**self.post, "author": "Corrected", f"kind-{self.b.pk}": "imprint"},
        )
        self.a.refresh_from_db()
        self.b.refresh_from_db()
        self.assertEqual(self.a.assets.count(), 2)
        self.assertEqual(self.a.mode, "catalogue")
        self.assertEqual(self.b.state, "grouped")
        self.assertRedirects(
            self.client.get(reverse("granth:entry", args=[self.b.uuid])),
            reverse("granth:entry", args=[self.a.uuid]),
        )
        self.client.post(self.url, self.post)
        self.assertEqual(PhotoMember.objects.count(), 2)
        self.client.post(self.url, {"action": "split", "draft": f"{self.a.pk}:0"})
        self.assertEqual(PhotoMember.objects.count(), 2)
        self.client.post(self.url, {"action": "split", "draft": f"{self.a.pk}:{self.a.revision}"})
        self.a.refresh_from_db()
        self.b.refresh_from_db()
        self.assertEqual(self.a.data, original)
        self.assertEqual(self.b.state, "ready")
        self.assertEqual(self.b.assets.get().kind, "title")
        self.assertFalse(PhotoMember.objects.exists())
        self.assertFalse(self.groups())
        self.assertEqual(self.a.history.count(), 2)
        self.assertFalse(Holding.objects.exists())

    def test_keep_separate_allows_manual_group_and_one_approval(self):
        self.client.post(self.url, {"action": "apart", "pick": self.choices})
        self.assertEqual(self.groups(), [])
        self.post["pick"] = [e.choice for e in g.available(self.job)]
        self.client.post(self.url, self.post)
        self.a.refresh_from_db()
        url = reverse("granth:entry", args=[self.a.uuid])
        self.client.post(
            url,
            {
                **self.a.data,
                "mode": "catalogue",
                "action": "submit",
                "revision": self.a.revision,
            },
        )
        self.a.refresh_from_db()
        with self.assertRaises(ValidationError):
            g.split(self.job, self.a.pk, self.a.revision, self.user)
        self.client.post(url, {"action": "approve", "revision": self.a.revision})
        self.a.refresh_from_db()
        self.assertEqual(self.a.state, "approved")
        self.assertEqual(Edition.objects.count(), 1)
        self.assertEqual(Asset.objects.filter(entry__edition=self.a.edition).count(), 2)
        with self.assertRaises(ValidationError):
            g.split(self.job, self.a.pk, self.a.revision, self.user)
        self.assertFalse(Movement.objects.exists())
        self.assertFalse(Holding.objects.exists())

    def test_unrelated_batches_and_noneditable_entries_blocked(self):
        for change in [
            {"state": "pending"},
            {"state": "skipped"},
            {"state": "approved"},
            {"mode": "count"},
            {"batch": None},
            {"data": {"match": "E-000001"}},
            {"data": {"quantity": 2}},
        ]:
            with self.subTest(change=change):
                Entry.objects.filter(pk=self.b.pk).update(**change)
                self.client.post(self.url, self.post)
                self.assertFalse(PhotoMember.objects.exists())
                self.b.save()
        self.b.assets.update(kind="PDF")
        self.assertEqual(self.groups(), [])
        self.client.post(self.url, self.post)
        self.assertFalse(PhotoMember.objects.exists())

    def test_permissions_and_stale_save(self):
        self.user.groups.set([Group.objects.get(name="Inventory Volunteer")])
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.url, self.post).status_code, 403)
        self.user.groups.set([Group.objects.get(name="Catalogue Reviewer")])
        self.b.revision += 1
        self.b.save()
        self.client.post(self.url, self.post)
        self.assertFalse(PhotoMember.objects.exists())
        self.assertEqual(self.a.assets.count(), 1)

    def test_page_recognition_fallback_and_no_changes_to_draft(self):
        a = self.a.assets.get()
        a.text = "मूल्य १५० मुद्रक xyz"
        self.assertEqual(rec.page_info(a, None)["kind"], "imprint")
        a.text = "विषय-सूची"
        self.assertEqual(rec.page_info(a, None)["kind"], "contents")
        original = self.a.data.copy()
        self.assertTrue(g.apply_page(self.job, self.choices[0], a.checksum, {"kind": "title"}))
        self.a.refresh_from_db()
        self.assertEqual(original, self.a.data)
        self.assertEqual(self.a.assets.get().kind, "title")
        with self.assertRaises(ValidationError):
            g.apply_page(self.job, self.choices[0], a.checksum, {"kind": "cover"})

    def test_bulk_worker_uses_separate_photos_and_offers_groups(self):
        from uuid import uuid4

        self.client.post(
            reverse("granth:bulk"),
            {
                "source": "bulk",
                "token": str(uuid4()),
                "language": "hin",
                "books": [photo("one.jpg"), photo("two.jpg")],
            },
        )
        batch = Batch.objects.exclude(pk=self.job.pk).get()
        with (
            patch.object(rec, "orient", side_effect=lambda im, lang: (im, 0, "Title: Sample", 78)),
            patch.object(rec, "run", return_value=b"Author: Test"),
            patch.object(rec, "page_info", side_effect=[{"kind": "cover"}, {"kind": "title"}]),
        ):
            self.assertTrue(scan())
            self.assertTrue(scan())
        batch.refresh_from_db()
        self.assertEqual(batch.state, "done")
        self.assertEqual(
            sorted(batch.entries.values_list("assets__kind", flat=True)),
            ["cover", "title"],
        )
        self.assertContains(
            self.client.get(reverse("granth:batch", args=[batch.uuid])), "Review group"
        )

    def test_do_not_assume_duplicate_credits_are_correct(self):
        self.b.data["editor"] = "रत्नकीर्ति देव"
        self.b.ocr = {"fields": self.b.data}
        self.b.save()
        response = self.client.get(self.url, {"pick": self.choices})
        self.assertContains(response, "Check the printed credit")
        self.assertEqual(response.context["form"].initial["editor"], "")
        self.assertEqual(response.context["form"].initial["commentator"], "रत्नकीर्ति देव")

    def test_one_missing_or_invalid_vision_response_preserves_ocr(self):
        a = self.a.assets.get()
        a.text = "संस्कृत टीकाकार"
        with (
            override_settings(GRANTH_LOCAL_AI=True),
            patch.object(rec, "vision", side_effect=ValueError),
        ):
            self.assertEqual(rec.page_info(a, b"photo")["kind"], "title")
        a.text = "संस्कृत टीकाकार हिंदी भाषा टीकाकार सम्पादक"
        page = rec.page_info(
            a,
            None,
            {
                "kind": "title",
                "sanskrit_commentator": "देव",
                "hindi_commentator": "जैन",
                "editor": "सम्पादक",
            },
        )
        self.assertEqual(page["credits"], {"commentator": "संस्कृत — देव · हिंदी — जैन"})
