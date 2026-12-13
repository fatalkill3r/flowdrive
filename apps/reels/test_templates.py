import json
import uuid
from copy import deepcopy
from io import BytesIO

from .test_support import studio_user
from django.test import TestCase
from django.urls import reverse
from PIL import Image

from apps.files.models import File, Folder

from .design import STARTERS, artwork, matrix, validate_design
from .models import ReelClip, ReelJob, ReelTemplate
from .styles import sources


class TemplateTests(TestCase):
    def setUp(self):
        self.owner = studio_user("designer")
        self.other = studio_user("visitor")
        self.design = deepcopy(STARTERS["Marigold"])
        self.client.force_login(self.owner)
        self.folder = Folder.objects.create(owner=self.owner, name="My reels")
        self.output = File.objects.create(
            owner=self.owner,
            folder=self.folder,
            display_name="Original.mp4",
            stored_name=str(uuid.uuid4()),
            storage_path="aa/test",
            checksum="original",
            size=100,
            extension="mp4",
            mime_type="video/mp4",
        )
        original = ReelJob.objects.create(
            creator=self.owner, destination=self.folder, state="saved", title="Original", preset="weekly"
        )
        ReelClip.objects.create(
            job=original,
            number=1,
            title="Original",
            start=4,
            end=9,
            cover=1,
            output=self.output,
            output_key=self.output.stored_name,
        )
        self.data = dict(design=json.dumps(self.design), name="Festival", action="save")

    def test_library_save_edit_and_privacy(self):
        self.assertEqual(self.client.get(reverse("reels:template_new")).status_code, 200)
        self.assertEqual(self.client.post(reverse("reels:template_new"), self.data).status_code, 302)
        t = ReelTemplate.objects.get()
        self.assertEqual(t.design, self.design)
        self.assertContains(self.client.get(reverse("reels:templates")), "Festival")
        self.assertEqual(
            self.client.post(reverse("reels:template_new"), {**self.data, "name": "FESTIVAL"}).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                reverse("reels:template_edit", args=[t.uuid]), {**self.data, "name": "Amber"}
            ).status_code,
            302,
        )
        self.client.force_login(self.other)
        for route in ("reels:template_edit", "reels:template_thumb"):
            self.assertEqual(self.client.get(reverse(route, args=[t.uuid])).status_code, 404)
        self.assertEqual(self.client.post(reverse("reels:template_remove", args=[t.uuid])).status_code, 404)
        self.assertNotContains(self.client.get(reverse("reels:templates")), "Amber")

    def test_render_snapshot_and_repeated_submit(self):
        token = str(uuid.uuid4())
        url = reverse("reels:style_reel", args=[self.output.uuid])
        self.client.post(reverse("reels:template_new"), self.data)
        data = {**self.data, "action": "render", "submission": token}
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        job = ReelJob.objects.get(uuid=token)
        self.assertEqual(job.state, "approved")
        self.assertEqual(job.style_snapshot["layout"], "classic")
        self.assertEqual(job.source, self.output)
        self.assertEqual(job.duration, 5.6)
        self.assertEqual(job.clips.get().cover, 1)
        t = ReelTemplate.objects.get()
        self.client.post(reverse("reels:template_remove", args=[t.uuid]))
        job.refresh_from_db()
        self.assertEqual(job.style_snapshot["design"], self.design)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(
            self.client.get(reverse("reels:style_media", args=[self.output.uuid])).status_code, 404
        )

    def test_restyle_uses_accessible_clean_base(self):
        skey = str(uuid.uuid4())
        self.client.post(
            reverse("reels:style_reel", args=[self.output.uuid]),
            dict(self.data, action="render", submission=skey),
        )
        clip = ReelJob.objects.get(uuid=skey).clips.get()
        styled = File.objects.create(
            owner=self.owner,
            folder=self.folder,
            display_name="Styled.mp4",
            stored_name=str(clip.output_key),
            storage_path="ab/test",
            checksum="styled",
            size=100,
            extension="mp4",
        )
        clip.output = styled
        clip.save()
        self.assertEqual(sources(self.owner, styled.uuid)[2], self.output)
        self.output.checksum = "new-version"
        self.output.save()
        self.assertEqual(sources(self.owner, styled.uuid)[2], styled)

    def test_preview_validation_and_pixels(self):
        self.design["top"].update(text="", opacity=25, fill="#ff0000")
        self.design["bottom"].update(text="", opacity=0)
        img = artwork(validate_design(self.design), "Title")
        self.assertEqual(img.getpixel((10, 10)), (255, 0, 0, 64))
        self.assertEqual(img.getpixel((10, 950))[3], 0)
        self.assertEqual(img.getpixel((10, 1910))[3], 0)
        self.design["strength"] = 0
        self.assertEqual(matrix(self.design), [1, 0, 0, 0, 1, 0, 0, 0, 1])
        url = reverse("reels:template_preview")
        response = self.client.post(url, {"design": json.dumps(self.design), "title": "Test"})
        self.assertEqual(Image.open(BytesIO(response.content)).size, (378, 672))
        self.design["top"]["opacity"] = 150
        self.assertEqual(self.client.post(url, {"design": json.dumps(self.design)}).status_code, 400)

    def test_pick_private_template_before_render_and_pin_it(self):
        from .design import builtin, validate_design

        design = builtin("weekly")
        design["sound"] = {"track": "chimes", "level": 36, "duck": True}
        self.assertEqual(validate_design(design), design)
        template = ReelTemplate.objects.create(owner=self.owner, name="My series", design=design)
        route = reverse("reels:studio")
        self.assertContains(self.client.get(route), "My series")
        body = dict(
            mode="file", source=self.output.uuid, destination=self.folder.uuid, template=template.uuid
        )
        self.assertEqual(self.client.post(route, body).status_code, 302)
        job = ReelJob.objects.get(source=self.output)
        template.delete()
        self.assertEqual(job.template_snapshot["design"], design)
        self.assertEqual(job.preset, "weekly")
        private = ReelTemplate.objects.create(owner=self.other, name="Personal", design=design)
        self.assertEqual(self.client.post(route, {**body, "template": private.uuid}).status_code, 400)

    def test_reel_template_switch_preserves_edit_and_validates_audio(self):
        from .design import builtin_entry
        from .editing import editor_row

        job = ReelJob.objects.create(
            creator=self.owner,
            source=self.output,
            source_checksum=self.output.checksum,
            destination=self.folder,
            state="review",
            duration=20,
            title="Draft",
            preset="weekly",
        )
        clip = job.clips.create(
            number=1,
            start=2,
            end=15,
            ranges=[[2000, 5000], [9000, 15000]],
            exposure=0.75,
            center=72,
            cover=2,
            title="Section",
        )
        url = reverse("reels:edits", args=[job.uuid])
        data = editor_row(clip)
        data.update(templateKey="siddha", soundOverride={"track": "bells", "level": 40, "duck": False})
        self.assertEqual(
            self.client.post(
                url, dict(action="draft", revision=0, clips=[data]), content_type="application/json"
            ).status_code,
            200,
        )
        clip.refresh_from_db()
        self.assertEqual(
            (clip.kept, clip.exposure, clip.center, clip.cover),
            ([[2000, 5000], [9000, 15000]], 0.75, 72, 2),
        )
        self.assertEqual(clip.template_snapshot, builtin_entry("siddha"))
        self.assertEqual(clip.sound_override, data["soundOverride"])
        for value in [
            {"track": "unknown", "level": 25, "duck": True},
            {"track": "bells", "level": 101, "duck": True},
        ]:
            data["soundOverride"] = value
            self.assertEqual(
                self.client.post(
                    url, dict(action="render", revision=1, clips=[data]), content_type="application/json"
                ).status_code,
                400,
            )
        job.refresh_from_db()
        self.assertEqual(job.state, "review")

    def test_template_reopen_uses_original_and_copies_reel_edits(self):
        from .design import builtin_entry

        original = File.objects.create(
            owner=self.owner,
            folder=self.folder,
            display_name="Talk.mp4",
            stored_name="talk",
            storage_path="aa/talk",
            checksum="talk-version",
            extension="mp4",
            size=100,
        )
        clip = self.output.reel_clip
        clip.job.source, clip.job.source_checksum, clip.job.duration = original, original.checksum, 30
        clip.job.save()
        clip.ranges = [[4000, 6000], [8000, 9000]]
        clip.center = 68
        clip.exposure = 1.25
        clip.effects = {"zoom":180,"vertical":72,"join":300,"fadeOut":500}
        clip.save()
        route = reverse("reels:style_reel", args=[self.output.uuid])
        self.assertContains(self.client.get(route), "Open reel editor")
        token = str(uuid.uuid4())
        data = dict(action="reopen", template="plain", submission=token)
        for _ in range(2):
            self.assertEqual(self.client.post(route, data).status_code, 302)
        job = ReelJob.objects.get(uuid=token)
        self.assertEqual(job.source, original)
        self.assertEqual(job.template_snapshot, builtin_entry("plain"))
        reel = job.clips.get()
        self.assertEqual(reel.effects, clip.effects)
        self.assertEqual((reel.kept, reel.center, reel.exposure, reel.cover), (clip.ranges, 68, 1.25, 1))
        clip.number = 3
        clip.sound_override = {"track": "rotate", "level": 41, "duck": False}
        clip.save()
        again = str(uuid.uuid4())
        self.client.post(route, dict(action="reopen", template="current", submission=again))
        self.assertEqual(
            ReelJob.objects.get(uuid=again).clips.get().sound_override,
            {"track": "bells", "level": 41, "duck": False},
        )
        original.checksum = "replacement"
        original.save()
        self.assertNotContains(self.client.get(route), "Open reel editor")
