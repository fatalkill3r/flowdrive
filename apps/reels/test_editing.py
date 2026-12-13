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
