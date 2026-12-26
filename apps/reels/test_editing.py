import json
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from .test_support import studio_user
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.files.models import File, Folder
from .editing import editor_row
from .jobs import directory, expire_drafts, prepare, process_analysis
from .models import ReelJob
from .pipeline import verified_candidates


class ReelEditingTests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.enterContext(override_settings(REEL_WORK_ROOT=root / "work", FILEBOX_STORAGE_ROOT=root))
        self.user = studio_user("timeline-owner")
        self.client.force_login(self.user)
        folder = Folder.objects.create(owner=self.user, name="Source")
        (root / "talk").write_bytes(b"qa")
        self.source = File.objects.create(
            owner=self.user,
            folder=folder,
            storage_path="talk",
            display_name="Talk.mp4",
            checksum="v1",
            size=2,
            extension="mp4",
        )
        self.job = ReelJob.objects.create(
            creator=self.user,
            source=self.source,
            source_checksum="v1",
            destination=folder,
            state="review",
            duration=300,
            title="Talk",
        )
        self.clip = self.job.clips.create(number=1, title="First", start=10, end=50)
        self.other = self.job.clips.create(number=2, title="Second", start=120, end=130)
        self.ranges = [[10000, 50000], [120000, 165000], [260000, 295000]]
        self.rows = [editor_row(self.clip), editor_row(self.other)]
        self.rows[0].update(ranges=self.ranges, cover=45000, exposure=1)
        self.rows[1].update(included=False, exposure=-0.5, marks=[110000, 170000])

    def post(self, route, **data):
        return self.client.post(
            reverse("reels:" + route, args=[self.job.uuid]), data, content_type="application/json"
        )

    def test_picture_plan_is_scoped_reusable_and_bounded(self):
        data = {"ranges":[[11000,12000]]}
        first = self.post("picture_analysis", **data).json()
        self.assertEqual(first["state"], "queued")
        self.assertEqual(self.post("picture_analysis", **data).json()["id"], first["id"])
        framed = self.post("picture_analysis", **data, height=1360, zoom=100).json()
        self.assertNotEqual(framed["id"], first["id"])
        self.assertNotEqual(self.post("picture_analysis", **data, height=1360, zoom=150).json()["id"], framed["id"])
        self.assertEqual(self.post("picture_analysis", **data, height=999).status_code, 400)
        self.assertEqual(self.post("picture_analysis", ranges=[[0,130000]]).status_code,400)
        self.client.force_login(studio_user("outside-review"))
        url = reverse("reels:picture_analysis", args=[self.job.uuid])
        self.assertEqual(self.client.get(url, {"id":first["id"]}).status_code,404)

    def test_excerpts_follow_each_kept_range_and_source_access(self):
        from .transcripts import document, publish

        ranges = [[0, 1000], [1500, 2000], [2500, 3000], [4000, 6000]]
        self.assertFalse(self.post("passage_excerpts", ranges=ranges).json()["indexed"])
        rows = [[1, 3, "First caption"], [3, 4, "Between passages"], [5, 6, "Last caption"]]
        publish(document(self.source), dict(duration=300, segments=rows, phrases=rows, provenance="fixture"))
        result = self.post("passage_excerpts", ranges=ranges).json()
        self.assertEqual(result, {"indexed": True, "excerpts": ["", "First caption", "First caption", "Last caption"]})
        self.assertEqual(self.post("passage_excerpts", ranges=[[4000, 900]]).status_code, 400)
        self.client.force_login(studio_user("other-timeline-user"))
        self.assertEqual(self.post("passage_excerpts", ranges=ranges).status_code, 404)
        self.client.force_login(self.user)
        self.source.checksum = "replacement"
        self.source.save(update_fields=["checksum"])
        self.assertEqual(self.post("passage_excerpts", ranges=ranges).status_code, 403)

    def test_transcript_pages_and_word_boundaries(self):
        from .transcripts import document, publish

        url = reverse("reels:transcript_page", args=[self.job.uuid])
        self.assertEqual(self.client.get(url).json()["state"], "queued")
        phrases = [[i, i+1, "ज्ञान है।" if i in (0, 35) else "अन्य वाक्य।"] for i in range(42)]
        captions = {"events": [{"tStartMs": 0, "segs": [{"utf8": "ज्ञान"}, {"utf8": "है।", "tOffsetMs": 400}]}]}
        publish(document(self.source), dict(duration=300, phrases=phrases, segments=[], captions=captions,
                                            provenance="youtube-captions"))
        page = self.client.get(url).json()
        self.assertEqual(page["rows"][0]["words"], [[0, 400, "ज्ञान"], [400, 1000, "है।"]])
        self.assertEqual(page["rows"][1]["words"], [])
        self.assertEqual(self.client.get(url, {"first":page["next"]}).json()["rows"][0]["position"], 32)
        full = self.client.get(url, {"layout": "paragraphs"}).json()
        self.assertEqual([row["text"] for row in full["rows"]], [phrase[2] for phrase in phrases])
        self.assertEqual(full["rows"][0]["words"], page["rows"][0]["words"])
        self.assertEqual([row["position"] for row in full["rows"] if row.get("paragraph_start")], [0, 28])
        self.assertIsNone(full["next"])
        self.assertIsNone(full["previous"])
        for cursor, direction, expected in [(0, "next", 35), (35, "next", 0), (0, "previous", 35)]:
            self.assertEqual(self.client.get(url, {"q":"ज्ञान", "cursor":cursor, "direction":direction}).json()["hit"], expected)
        self.assertIsNone(self.client.get(url, {"q":"missing"}).json()["hit"])
        self.client.force_login(studio_user("outside-transcript-editor"))
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.get(url, {"layout": "paragraphs"}).status_code, 404)

    def test_paragraph_breaks_at_pauses_and_in_unpunctuated_speech(self):
        from .transcript_editor import mark_paragraphs

        rows = [dict(start=0, end=1000, text="एक वाक्य"),
                dict(start=5000, end=6000, text="एक " * 60),
                dict(start=6100, end=7000, text="दो " * 50),
                dict(start=7100, end=8000, text="समाप्त")]
        mark_paragraphs(rows)
        self.assertEqual([i for i, row in enumerate(rows) if row.get("paragraph_start")], [0, 1, 3])

    def test_transcript_layout_is_a_personal_preference(self):
        from django.contrib.auth import get_user_model

        url = reverse("reels:transcript_layout")
        detail = reverse("reels:detail", args=[self.job.uuid])
        self.assertEqual(self.user.profile.transcript_layout, "timed")
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.post(url, {"layout": "paragraphs"}).json(), {"layout": "paragraphs"})
        self.assertContains(self.client.get(detail), 'value="paragraphs" selected')
        self.assertEqual(self.client.post(url, {"layout": "unknown"}).status_code, 400)
        self.user.profile.refresh_from_db()
        self.assertEqual(self.user.profile.transcript_layout, "paragraphs")
        self.job.refresh_from_db()
        self.assertEqual(self.job.revision, 0)
        other = studio_user("other-layout")
        self.assertEqual(other.profile.transcript_layout, "timed")
        self.client.force_login(self.user)
        self.assertEqual(self.client.post(url, {"layout": "timed"}).status_code, 200)
        self.client.force_login(get_user_model().objects.create_user("no-studio-layout"))
        self.assertEqual(self.client.post(url, {"layout": "paragraphs"}).status_code, 403)

    def test_voice_settings_are_per_reel_and_preview_is_readonly(self):
        self.rows[0]["effects"].update(autoVoice=True, voiceGain=6)
        result = self.post("finished_preview", number=1, revision=0, proposal=self.rows[0])
        preview = self.job.analyses.get(pk=result.json()["id"]).parameters["proposal"]
        self.assertTrue(preview["effects"]["autoVoice"])
        self.clip.refresh_from_db()
        self.assertNotIn("autoVoice", self.clip.effects)
        self.post("edits", action="draft", revision=0, clips=self.rows)
        self.clip.refresh_from_db()
        self.other.refresh_from_db()
        self.assertEqual(self.clip.effects["voiceGain"], 6)
        self.assertFalse(self.other.effects["autoVoice"])
        self.rows[0]["effects"]["voiceGain"] = 13
        self.assertEqual(self.post("edits", action="draft", revision=1, clips=self.rows).status_code, 400)

    def test_manual_long_switch_preserves_draft_and_validates_before_render(self):
        from .batches import used_ranges
        from .jobs import process_next

        self.job.workflow = "manual"
        self.job.save()
        self.rows[0]["ranges"] = [[0, 130000], [150000, 300000]]
        common = dict(revision=0, clips=self.rows)
        self.assertEqual(self.post("edits", action="render", **common).status_code, 400)
        for invalid in ("xxx", True, 1, None):
            self.assertEqual(self.post("edits", action="draft", manualFormat=invalid, **common).status_code, 400)
        self.assertEqual(self.post("edits", action="draft", manualFormat="original", **common).status_code, 200)
        self.assertEqual(self.post("edits", action="draft", manualFormat="landscape", **common).status_code, 409)
        self.job.refresh_from_db()
        self.assertEqual(self.job.manual_format, "original")
        self.assertEqual(used_ranges(self.user, self.job), [])
        common["revision"] = 1
        self.assertEqual(self.post("edits", action="render", manualFormat="", **common).status_code, 400)
        self.assertEqual(self.post("edits", action="render", **common).status_code, 200)
        self.assertFalse(process_next(manual_only=False))

        def render(job, action, options):
            self.assertEqual(action, "export")
            self.assertEqual(options["clips"][0]["video_format"], "original")
            self.assertEqual(options["clips"][0]["ranges"], self.rows[0]["ranges"])
            out = directory(job) / "reels"
            out.mkdir(parents=True)
            (out / "reel-01.final.mp4").write_bytes(b"long video output")

        with patch("apps.reels.jobs.engine", side_effect=render):
            self.assertTrue(process_next(manual_only=True))
        self.job.refresh_from_db()
        self.clip.refresh_from_db()
        self.assertEqual(self.job.state, "saved", self.job.detail)
        self.assertEqual(self.job.destination.name, "Long Videos")
        self.assertEqual(self.clip.output.folder, self.job.destination)
        self.assertEqual(self.clip.output.size, 17)
        self.assertEqual(self.clip.output.owner.profile.storage_used, 17)
        self.assertFalse(self.job.analyses.filter(kind="cutcheck").exists())

    def test_long_format_manual_only_and_source_boundaries(self):
        setup = reverse("reels:studio")
        data = dict(mode="youtube", url="https://youtu.be/abcdefghijk", output="long")
        self.assertEqual(self.client.post(setup, data).status_code, 400)
        self.assertEqual(self.client.post(setup, {**data, "creation":"manual", "format":"invalid"}).status_code, 400)
        self.assertEqual(self.client.post(setup, {**data, "creation":"manual"}).status_code, 302)
        self.assertEqual(ReelJob.objects.get(youtube_id="abcdefghijk").manual_format, "original")
        self.rows[0]["ranges"] = [[0, 250000]]
        payload = dict(action="render", manualFormat="vertical", revision=0, clips=self.rows)
        self.assertEqual(self.post("edits", **payload).status_code, 400)
        self.assertEqual(self.post("finished_preview", manualFormat="vertical", revision=0, number=1, proposal=self.rows[0]).status_code, 400)
        self.job.workflow = "manual"
        self.job.save()
        for invalid in ([[0, 300001]], [[0, 210000], [200000, 250000]], [[0, 900]], []):
            self.rows[0].update(ranges=invalid, cover=0)
            self.assertEqual(self.post("edits", **payload).status_code, 400)
        self.job.refresh_from_db()
        self.assertEqual((self.job.manual_format, self.job.revision), ("", 0))

    def test_unsaved_long_preview_keeps_draft_unchanged(self):
        self.job.workflow = "manual"
        self.job.save()
        self.rows[0].update(ranges=[[1000, 222000]])
        data = dict(number=1, revision=0, proposal=self.rows[0])
        self.assertEqual(self.post("finished_preview", **data).status_code, 400)
        for fmt in ("landscape", "original", "vertical"):
            r = self.post("finished_preview", manualFormat=fmt, **data)
            self.assertEqual(r.status_code, 200)
            task = self.job.analyses.get(pk=r.json()["id"])
            self.assertEqual(task.parameters["proposal"]["video_format"], fmt)
            self.assertEqual(self.post("picture_analysis", manualFormat=fmt, ranges=self.rows[0]["ranges"]).status_code, 200)
        self.assertEqual(self.job.analyses.filter(kind="preview").count(), 3)
        self.job.refresh_from_db()
        self.assertEqual((self.job.manual_format, self.job.revision), ("", 0))

    def test_long_clock_keeps_only_real_joins_and_even_geometry(self):
        from .effects import output_size, render_sections, finished_frames

        self.assertEqual(output_size("original", 3840, 2160), (1920, 1080))
        self.assertEqual(output_size("original", 720, 1280), (720, 1280))
        self.assertEqual(output_size("original", 1080, 1080), (1080, 1080))
        self.assertEqual(output_size("landscape", 1080, 1920, True), (640, 360))
        self.assertEqual(output_size("vertical", 1920, 1080, True), (360, 640))
        rows = [[1, 123450], [145000, 3645227]]
        sections = render_sections(rows)
        self.assertTrue(all(b-a <= 120000 for a, b in sections))
        fx = dict(join=300, joins={"123450-145000": 500}, speechTail=True, fadeOut=600)
        self.assertEqual(finished_frames(rows, fx), finished_frames(sections, fx))

    def test_draft_render_and_conflict(self):
        self.rows[0]["ranges"] = [[0, 300000]]
        self.assertEqual(self.post("edits", action="draft", revision=0, clips=self.rows).status_code, 200)
        self.assertEqual(self.post("edits", action="render", revision=1, clips=self.rows).status_code, 400)
        self.other.refresh_from_db()
        self.assertEqual((self.other.exposure, self.other.included, self.other.start), (-0.5, False, 110))
        self.assertEqual(self.post("edits", action="draft", revision=0, clips=self.rows).status_code, 409)
        self.rows[0]["ranges"] = self.ranges
        self.assertEqual(self.post("edits", action="render", revision=1, clips=self.rows).status_code, 200)
        self.assertEqual(self.post("edits", action="draft", revision=2, clips=self.rows).status_code, 409)
        self.job.refresh_from_db()
        self.clip.refresh_from_db()
        self.assertEqual((self.job.state, self.clip.runtime, self.clip.cover), ("approved", 120, 45))

    def test_reject_invalid_ranges_and_rollback(self):
        for value in ([[1, 100], [95, 140]], [[100, 99]], [[0, 300001]], [[0, 10]], [[False, 2000]]):
            self.rows[1]["ranges"] = value
            self.assertEqual(
                self.post("edits", action="draft", revision=0, clips=self.rows).status_code, 400
            )
        self.job.refresh_from_db()
        self.clip.refresh_from_db()
        self.assertEqual((self.job.revision, self.clip.ranges), (0, None))

    def test_saved_draft_can_rehydrate_and_keep_edits(self):
        self.post("edits", action="draft", revision=0, clips=self.rows)
        ReelJob.objects.filter(pk=self.job.pk).update(updated=timezone.now() - timedelta(days=8))
        work = directory(self.job)
        work.mkdir(parents=True)
        (work / "old-preview").touch()
        expire_drafts()
        self.job.refresh_from_db()
        self.assertEqual(self.job.state, "offline")
        self.assertFalse(work.exists())
        self.assertEqual(self.client.post(reverse("reels:restore", args=[self.job.uuid])).status_code, 302)
        self.job.refresh_from_db()
        work.mkdir()
        (work / "meta.json").write_text(json.dumps(dict(title="Talk", duration=300)))
        with patch("apps.reels.jobs.engine"):
            prepare(self.job)
        self.clip.refresh_from_db()
        self.job.refresh_from_db()
        self.assertEqual(
            (self.job.state, self.job.revision, self.clip.kept, self.clip.exposure),
            ("review", 1, self.ranges, 1),
        )
        self.assertEqual(self.job.analyses.filter(kind="initial").count(), 0)

    def test_failed_analysis_keeps_manual_edits(self):
        response = self.post("topic", scope=[0, 300000], target=120000, topic="Rain", revision=0, number=1)
        self.assertEqual(response.status_code, 202)
        repeated = self.post("topic",scope=[0,300000],target=120000,topic="Rain",revision=0,number=1)
        self.assertEqual(repeated.json()["id"],response.json()["id"])
        self.assertEqual(self.post("topic",scope=[0,300000],target=120000,topic="Sun",revision=0,number=1).status_code,409)
        with patch("apps.reels.jobs.engine", side_effect=ValueError("No speech detected.")):
            self.assertTrue(process_analysis())
        self.assertEqual(self.job.analyses.get().status, "failed")
        self.assertEqual(self.post("edits", action="draft", revision=0, clips=self.rows).status_code, 200)

    def test_extension_scope_cache_worker_and_permissions(self):
        search = self.job.analyses.create(kind="topic", status="done", parameters={
            "number": 1, "topic": "Rain", "scope": [10000, 50000]
        }, result={"passages": [{"start": 10000, "end": 30000, "text": "Rain"}]})
        body = dict(search=search.pk, revision=0, seeds=[[10000, 30000]], baseline=[[12000, 16000]],
                    effects={"join": 300}, whole=False)
        first = self.post("extend_topic", **body)
        self.assertEqual(first.status_code, 202)
        task = first.json()["task"]
        self.assertEqual(task["parameters"]["scope"], [10000, 50000])
        self.assertEqual(self.post("extend_topic", **body).json()["task"]["id"], task["id"])
        result = dict(passages=[], finished_ms=20000, message="")
        def engine(job, action, options, *, work, progress):
            self.assertEqual(action, "topic")
            self.assertEqual(options["other_matches"], [[10000, 30000]])
            (work / "analysis-result.json").write_text(json.dumps(result))
        with patch("apps.reels.jobs.engine", side_effect=engine):
            self.assertTrue(process_analysis(topics_only=True))
        self.assertEqual(self.post("extend_topic", **body).status_code, 200)
        self.assertEqual(self.post("extend_topic", **(body | {"whole": True})).json()["task"]["parameters"]["scope"], [0, 300000])
        self.assertEqual(self.post("extend_topic", **(body | {"seeds": [[0, 30000]]})).status_code, 400)
        self.assertEqual(self.post("extend_topic", **(body | {"baseline": [[0, 61000]]})).status_code, 400)
        self.assertEqual(self.post("extend_topic", **(body | {"revision": 1})).status_code, 409)
        self.clip.refresh_from_db()
        self.assertIsNone(self.clip.ranges)
        self.client.force_login(studio_user("different-reel-owner"))
        self.assertEqual(self.post("extend_topic", **body).status_code, 404)

    def test_proposal_preview_uses_unsaved_cuts_without_writing_draft(self):
        proposal = editor_row(self.clip)
        proposal.update(ranges=[[10000, 30000], [100000, 142000]], exposure=1)
        response = self.post("finished_preview", number=1, revision=0, proposal=proposal)
        self.assertEqual(response.status_code, 200)
        task = self.job.analyses.get(pk=response.json()["id"])
        with patch("apps.reels.jobs.engine") as engine:
            self.assertTrue(process_analysis())
            self.assertEqual(engine.call_args.args[2]["clips"][0]["ranges"], proposal["ranges"])
            self.assertEqual(engine.call_args.args[2]["clips"][0]["exposure"], 1)
        self.assertEqual(self.post("finished_preview", number=1, revision=0, proposal=proposal).json()["id"], task.pk)
        self.assertNotEqual(self.post("finished_preview", number=1, revision=0).json()["id"], task.pk)
        self.clip.refresh_from_db()
        self.job.refresh_from_db()
        self.assertIsNone(self.clip.ranges)
        self.assertIsNone(self.job.draft_at)
        self.assertEqual(self.post("finished_preview", number=1, revision=0, proposal=[]).status_code, 400)

    def test_permissions_and_legacy_duration(self):
        self.assertEqual((self.clip.kept, self.clip.runtime), ([[10000, 50000]], 40))
        self.assertEqual(
            self.post(
                "topic", scope=[0, 300001], target=3000, topic="Rain", revision=0, number=1
            ).status_code,
            400,
        )
        self.source.checksum = "changed"
        self.source.save()
        self.assertEqual(self.post("edits", action="draft", revision=0, clips=self.rows).status_code, 403)
        self.assertEqual(
            self.client.get(reverse("reels:editor_status", args=[self.job.uuid])).status_code, 403
        )


    def test_topic_uses_index_and_reuses_verified_result_with_current_baseline(self):
        from .transcripts import document,publish
        doc=document(self.source)
        publish(doc,dict(duration=300,segments=[],provenance="test",phrases=[
            [5,10,"जल"],[10,14,"संरक्षण"],[70,76,"Other speech"],[260,268,"जल संरक्षण।"]]))
        params=dict(scope=[0,300000],target=15000,topic="जल संरक्षण",revision=0,number=1)
        response=self.post("topic",**params)
        task=response.json()["task"]
        self.assertEqual(response.status_code,202)
        self.assertEqual(task["result"]["passages"],[{"start":5000,"end":14000,"text":"जल संरक्षण"}])
        result={"passages":[{"start":260000,"end":268000,"text":"जल संरक्षण।"}],"message":""}
        self.job.analyses.filter(pk=task["id"]).update(status="done",result=result)
        cached=self.post("topic",**{**params,"number":2,"baseline":[[5000,14000]]})
        self.assertEqual(cached.status_code,200)
        self.assertEqual(cached.json()["task"]["result"],result)
        self.assertEqual(cached.json()["task"]["parameters"]["number"],2)
        other=self.post("topic",**{**params,"scope":[30000,150000]})
        self.assertEqual(other.status_code,202)
        self.assertEqual(other.json()["task"]["result"]["passages"],[])
        self.source.checksum="replaced"
        self.source.save()
        self.assertEqual(self.post("topic",**params).status_code,403)

    def test_search_does_not_reuse_another_models_verdict(self):
        params = dict(scope=[0, 300000], target=15000, topic="ज्ञान", revision=0, number=1)
        with patch.dict("os.environ", REEL_LLM_MODEL="q3"):
            task = self.post("topic", **params).json()["task"]
            self.job.analyses.filter(pk=task["id"]).update(status="done", result={"passages": []})
            self.assertEqual(self.post("topic", **params).status_code, 200)
        with patch.dict("os.environ", REEL_LLM_MODEL="q4"):
            fresh = self.post("topic", **params)
            self.assertEqual(fresh.status_code, 202)
            self.assertNotEqual(fresh.json()["task"]["id"], task["id"])

    def test_topic_shortlist_covers_the_requested_recording(self):
        from .topics import shortlist
        phrases=[(i,i+.5,str(i)) for i in range(1000)]
        scores={i:1 for i in range(50,1000,10)}
        ids=shortlist(scores,phrases,[50000,1000000])
        self.assertLessEqual(len(ids),50)
        self.assertGreater(max(ids),850)
        self.assertGreaterEqual(min(ids),50)

    def test_topic_verification_requires_direct_verbatim_evidence(self):
        rows = [[1, 4, "Rain barrels collect water for the garden."], [7, 11, "Knead dough until smooth."]]
        candidates = [(-5, 0, 0), (-3, 1, 1)]
        verdicts = {
            "p0": {"label": "direct", "quote": "Rain barrels collect water"},
            "p1": {"label": "unrelated", "quote": "Knead dough"},
        }
        with patch("apps.reels.pipeline.ask", return_value=verdicts):
            self.assertEqual(verified_candidates("Water conservation", candidates, rows), candidates[:1])
            verdicts["p0"]["quote"] = "Plate tectonics explains continental drift"
            self.assertEqual(verified_candidates("Plate tectonics", candidates, rows), [])
