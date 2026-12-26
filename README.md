# DhruvDrive — Phase 4

DhruvDrive is an operationally mature collaborative Django file manager with version history, notifications, audit logging, custom administration, storage analytics, and secure anonymous file requests.

## Requirements

- Python 3.10+
- SQLite (included with Python)

## Installation

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver 0.0.0.0:8000
```

Open `http://127.0.0.1:8000` locally or `http://10.81.2.81:8000` from the network. The admin is available for operational use at `/admin/`, but is not the product interface.

## Optional demo data

```bash
python manage.py create_demo_data
```

This creates `demo` with password `FlowDriveDemo123!` and a sample folder hierarchy. Supply `--password` to choose another password.

## Configuration

All deployment-sensitive values are environment-driven; see `.env.example`. Uploaded bytes are stored beneath `FILEBOX_STORAGE_ROOT`, outside Django's publicly served static tree. The development quota is 10 GB and upload limit is 500 MB by default.

Duplicate active folder names are rejected case-insensitively within the same parent. The same name is allowed in different folders and after an item has been moved to Trash.

## Verification

```bash
python manage.py check
python manage.py test
```

## Architecture

- `apps/accounts`: authentication and per-user profile/quota counters
- `apps/files`: folder/file models, browser workflow, validation, storage service
- `apps/dashboard`: dashboard and central branding context
- `apps/activity`: extensible activity records
- `templates/components`: reusable navigation, modals, toasts and pagination
- `storage`: private UUID-based file bytes (never served as public media)

The storage service is the only layer responsible for physical file operations, keeping a future S3/MinIO/Azure adapter isolated from views and models.

Phase 3 adds centralized object permissions, direct file/folder grants, inherited folder access, Shared With Me/By Me, and public links with expiration, password, download, revocation, and regeneration controls.

Phase 4 adds retained file versions, restore/download controls, in-app notifications and preferences, an immutable audit trail, staff-only operational dashboards, quota management, upload requests, and cleanup commands.

Storage quota includes active current files, files in Trash, and all retained historical versions. Bytes are released only after permanent deletion or version pruning.

Operational commands:

```bash
python manage.py recalculate_storage
python manage.py cleanup_versions
python manage.py cleanup_trash
python manage.py cleanup_expired_links
```

## Permission and ownership policy

- Owners have full access and are the only users who can share, revoke access, create links, or permanently delete content.
- Viewers can browse and safely preview, but cannot download or modify.
- Downloaders add download access but cannot modify.
- Editors can upload, create folders, rename, and move items within the same shared tree. They cannot move content into private storage, reshare it, or delete owner content.
- The nearest explicit folder grant overrides inherited parent grants.
- Content created by an Editor inside a shared folder belongs to the folder owner and consumes the folder owner's quota. This intentionally keeps shared trees single-owner and destructive rules conservative.

## Reel Studio

The studio opens with YouTube URL selected. Opening **Create reels** on a file selects that file instead. Automatic YouTube output folders follow **Reels / channel / recording title**. Choosing a destination saves directly there.

Open **Reel Studio** in the sidebar, or choose **Create reels** on a video in My Files. A batch accepts a DhruvDrive video or a single YouTube recording. Choose a destination, request up to ten passages, and review the suggestions before exporting. Choose a built-in or personal template before opening the editor. Plain vertical fills the frame, and the two JainLectures templates include their series layout and background music. The selected cover is embedded in the MP4. Finished reels are regular DhruvDrive files.

Under **Passages in your reel**, choose **Trim** to adjust a passage’s start and end. Tap the timeline to move the white bar, then choose **Play from here** to review the recording from that point. **Preview passage** plays between the marked start and end. Choose **Apply trim** to keep the new timing. To include more footage, choose **Mark a range** and **Add marked range to reel**. To cut the middle, choose **Cut footage** and check the duration on the cut button. **Suggest cuts by topic** finds excerpts within a marked range or the whole recording. Choose matches and use **Add selected to reel** to keep your existing passages. Overlapping footage is included once. To start over with the checked matches, open **More options** and choose **Replace all passages with selected**. **Save draft** preserves all clip settings, including reels excluded from export. Drafts can exceed two minutes while editing. Each exported reel can contain up to two minutes of kept footage.

For a short topic match, check the passage and choose **Extend to 1 minute**. Review the proposed context and its transcript excerpts, uncheck any additions, and use **Preview proposed reel** to play the finished edit with transitions. A marked-range search offers **Search the whole recording** if the range is too short. **Apply extension** keeps existing cuts and the selected match. If the worker finds too little relevant speech, it shows the shorter result.

The Django application owns batches, access checks and file imports. The separate `flowdrive-reels` worker runs the media engine in the existing Reel Studio virtual environment. On this PC it reuses the models, passage utilities, branded renderer and music dependencies installed under `/opt/siddhachakra`. Both media workers take the same lock when using these resources. The worker manages temporary sources, previews, transcripts and renders under `/var/lib/flowdrive/reels`. Completed batches release their scratch files. After seven days of inactivity, unsaved review batches expire and explicitly saved drafts release their temporary previews. Reopen a saved draft and choose **Restore preview** to rebuild it from the same available recording. Approved exports that fail can be retried.

For deployment on a host with the same Reel Studio installation:

1. Apply Django migrations and collect static files. Set `REEL_STUDIO_ROOT` and `REEL_WORK_ROOT` in DhruvDrive's environment if those directories differ. Grant the DhruvDrive service account write access to the work directory.
2. Install `deployment/flowdrive-reels.conf` under `/etc/tmpfiles.d/` and run `systemd-tmpfiles --create /etc/tmpfiles.d/flowdrive-reels.conf`.
3. Apply `deployment/standalone-worker.patch` once to the original Reel Studio worker and restart its service. The patch expects the DhruvDrive checkout at `/opt/flowdrive`.
4. Install `deployment/flowdrive-reels.service` under `/etc/systemd/system/`, reload systemd and enable the service. Restart the DhruvDrive web service to load the new routes. For failures, inspect `logs/application.log` and the batch's private `engine.log` in the work directory.

A shared recording requires editor access and a writable destination in the same shared tree. The destination owner's quota is charged. A failed export can resume after space is freed without duplicating previously saved reels.

### Manual long videos

In **Choose passages manually**, select **Long video** for a YouTube recording or a DhruvDrive file. The project format applies to all drafts. The editor also offers a switch when a short reel would exceed two minutes. Save the draft to keep the format, title, selected passages and effects. Select **Use full recording** to start with everything, or add up to 64 passages in source order using the transcript or timeline. Times accept seconds, minutes and seconds, or hours, minutes and seconds.

Original aspect ratio fits the source into a full-HD frame without enlarging smaller sources. Landscape uses 1920 × 1080. Vertical uses 1080 × 1920 and supports portrait templates. Quick preview skips excluded footage immediately. Finished preview renders the effects, audio and transitions at reduced resolution. The time estimate includes joins and the closing fade. File size is approximate.

The background worker saves each MP4 under **Long Videos** in the destination. Standard access, quota, sharing and download rules apply. The source duration bounds selection. The existing YouTube input, file size and processing limits still apply. Manual projects have a separate processing queue. Automatic selection, topic discovery and channel automation retain their existing limits.

### Local speech and editing models

Original captions or Whisper provide the timed transcript. Both transcript views and **Search spoken words** accept Hindi, Hinglish, English and mixed phrases of up to 24 words. For example, try `gyan ka daan`, `ज्ञान ka daan` or `ज्ञान का दान`. **Exact only** disables alternate spellings and phonetic matches. A possible spelling match appears only when the regular search found nothing. The editor navigates each occurrence individually. Playback and selection use the original word times where available and the enclosing caption times otherwise.

After applying `reels.0014_spoken_sounds`, run `python manage.py rebuild_spoken_search` as the application user before reloading the web and reel workers. Repeat after changing the search keys in `apps/reels/hinglish.py`. This command indexes existing passages one recording at a time without changing transcript text, timestamps or saved edits. New transcripts populate both SQLite FTS5 indexes as they are published.

Ordinary transcript searches run locally without a model call. Topic search uses the same index for initial matches. The local language model suggests passages, expands topic terms, reviews endings and discovers topics. Switching the model separates AI search and topic caches while preserving the original transcript, saved edits and rendered files.

Set `REEL_LLM_MODEL` and `REEL_LLM_PORT` in the DhruvDrive environment to the alias and port of a loopback llama-server with structured JSON support. The defaults are `Qwen3-30B-A3B-Q4_K_M` and `8081`. On this NUC the Qwen4 deployment uses `Qwen4-35B-A3B-UD-Q4_K_M` and `8082`. The application never needs the model weights in the repository.

For this NUC, allow running jobs to finish before switching. Only run one of the two large models at a time.

1. Keep the Vulkan llama.cpp runtime in `/opt/flowdrive-ai/llama-b13171` and both Qwen4 GGUF shards in `/opt/flowdrive-ai/models`. Install `deployment/flowdrive-qwen4.service` under `/etc/systemd/system`.
2. Install `deployment/veer-qwen4-standby.conf` as `90-flowdrive-qwen4.conf` under the `.service.d` directories for `veer-llm`, `veer-model-gateway` and `veer-monitor-agent`. This keeps their existing boot preferences and holds them back while Qwen4 is enabled. Install `deployment/standalone-qwen4.conf` under `reel-studio-worker.service.d` with the same filename.
3. Reload systemd, stop the three Veer AI services, then run `systemctl enable --now flowdrive-qwen4`. Startup waits for the health endpoint. Verify the alias at `http://127.0.0.1:8082/props`, set the two DhruvDrive environment values and restart the web and reel workers, including the standalone worker.
4. To roll back, run `systemctl disable --now flowdrive-qwen4`, remove the standalone worker override, restore the Qwen3 environment values and reload systemd. Start `veer-llm` and verify `http://127.0.0.1:8081/health` before restarting the web and reel workers. Start the Veer gateway and monitor when needed.

### Batch status and additional clips

Your batches updates while Reel Studio is open. Use **Actions** to cancel work, return a queued export to its draft before rendering starts, retry a failed batch, or restore an offline preview. Deleting a draft removes its working files. Archive a batch with saved outputs to keep its MP4s, covers and styling history. Open **Archived batches** to bring it back.

**Find more clips** starts a separate batch from the same recording. Choose 1–10 clips and optionally change the topic. The selector skips earlier suggestions and saved passages from your batches and reports how many distinct clips it found. Older YouTube batches without a saved recording fingerprint ask for confirmation before using the current video. Review the new cuts and select **Render to DhruvDrive** to export them.

### Reusable reel templates

Open **Reel Studio → Reel templates** to create or edit a personal look. Each band has independent text, ink and rectangle colors, opacity, height, alignment and type size. Insert `{title}` for a per-reel title. **Video look** controls the picture layout, typeface and color filter. **Sound** sets the background track, music level and speech ducking. Duplicate any built-in template to personalize it.

In the reel editor, switch templates and preview the artwork with the actual cut. Cuts, horizontal framing, exposure, cover and title belong to that reel. Clear **Use template sound** to choose a different track, level or ducking setting for one reel. A draft pins the chosen design, and a render uses that saved version.

For a saved reel, **Style reel** can open an editable copy with the original recording and its saved cuts. Rendering creates a separate MP4 and mixes the new soundtrack from the source audio. When only the finished MP4 is available, use its existing picture and mixed audio as the starting point.

The template preview and media encoder share the same artwork renderer, using libass for the framed series lettering and Pillow for full-height designs with Noto Sans and Noto Serif Devanagari Bold from Ubuntu's `fonts-noto-core` package. Both the Django and Reel Studio Python environments need Pillow with RAQM text shaping.

### YouTube channel automations

In **Reel Studio → Channel automations → Add channel**, look up a public channel by URL or handle. Confirm its latest upload, choose a reel template, destination and recipients, then enable monitoring. By default DhruvDrive checks every ten minutes, processes future uploads, and sends one email per recipient per recording with seven-day viewing links. Choose **Review before sending** to inspect the saved reels before creating links. The history page shows the batch, skipped recordings, and delivery status. Pause suspends checks and delivery. Resuming catches up on uploads, and settings edits apply to newly detected videos.

The channel worker uses YouTube's public channel feed and the existing yt-dlp installation for older playlist entries. Setting `YOUTUBE_DATA_API_KEY` switches discovery to the YouTube Data API. Configure `FLOWDRIVE_PUBLIC_URL` with the HTTPS application URL including its path prefix, and set `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_USE_TLS` and `DEFAULT_FROM_EMAIL` for the mail relay. After migrating the database, install and enable `deployment/flowdrive-channels.service` alongside the reel worker. The mail status records relay acceptance. If the connection is lost during submission, check receipt before retrying that recipient.

#### Recovering a recording

DhruvDrive compares both tracks to YouTube's reported length. The usual tolerance is 1% of that length, bounded between 2 and 8 seconds. While YouTube processes a completed livestream the upper limit on extra footage increases to 30 seconds. When the broadcast clock disagrees with the replay, DhruvDrive checks the first and final fragments of both DASH streams. Both sequences must be complete and their reported end times must agree with the downloaded audio and video within two seconds. The difference from the broadcast clock must stay within 2% of a broadcast up to four hours long. For differences over 90 seconds, both streams must also start at zero within two seconds and have consecutively numbered fragments with no gaps or duplicates. An unavailable or inconclusive check leaves the original limits in force.

If a replay fragment returns HTTP 403 after the downloader exhausts its retries, DhruvDrive requests a fresh manifest once. Each attempt uses a clean temporary directory.

Temporary download failures on a channel batch schedule six retries. Successive waits are 15 minutes, 30 minutes, 1 hour, 2 hours, 6 hours and 12 hours. The channel history shows the next attempt and a **Retry now** action. This schedule survives restarts. Pausing the channel suspends retries. The worker reuses the same batch and keeps its review and recipient settings. Rendering and email errors require operator attention, including any uncertain relay submission.

Channel batches can use a verified transcript, original captions or local speech recognition. During Hindi selection, uncertain sections are excluded from cuts. The separate transcript worker retains the source and retries the full search index in the background. Only a complete transcript can enter search. If no reliable speech is available yet, the batch waits 15 minutes before another attempt. A completed index can wake the same batch sooner. No links or emails are generated until the reel worker saves the approved clips.

#### Critical alerts

Set `REEL_ALERT_EMAIL` to one operator address. Install `deployment/flowdrive-reel-health.service` and `deployment/flowdrive-reel-health.timer` in `/etc/systemd/system/`, run `systemctl daemon-reload` and then `systemctl enable --now flowdrive-reel-health.timer`. Run `python manage.py check_reel_health --dry-run` as the application user to inspect the current issues without sending email.

The timer runs every two minutes, independently of the channel worker. It checks the web, channel, reel, transcript and Granth OCR services, the local AI endpoint, storage, overdue channel checks, stalled processing, review blocks and failed deliveries. A persistent fault generates one alert. When a fault clears, a recurrence can trigger another alert. If SMTP is unavailable, the next check retries unsent alerts from `.health.json` under `REEL_WORK_ROOT`. This local monitor requires the NUC to be running and a working mail route for immediate notification.

## Granth Inventory

See the [inventory guide](deployment/granth.md) for permissions, counting, imports, exports and the local OCR services.

On machines that store uploads on NFS, install and enable `deployment/flowdrive-storage-startup.service` alongside the Granth worker. It starts the web, reel, transcript and OCR services again after a delayed mount at boot. Pending scans resume without a second upload.
