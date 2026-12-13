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

The Django application owns batches, access checks and file imports. The separate `flowdrive-reels` worker runs the media engine in the existing Reel Studio virtual environment. On this PC it reuses the models, passage utilities, branded renderer and music dependencies installed under `/opt/siddhachakra`, plus the local passage-selection service on port 8081. Both media workers take the same lock when using these resources. The worker manages temporary sources, previews, transcripts and renders under `/var/lib/flowdrive/reels`. Completed batches release their scratch files. After seven days of inactivity, unsaved review batches expire and explicitly saved drafts release their temporary previews. Reopen a saved draft and choose **Restore preview** to rebuild it from the same available recording. Approved exports that fail can be retried.

For deployment on a host with the same Reel Studio installation:

1. Apply Django migrations and collect static files. Set `REEL_STUDIO_ROOT` and `REEL_WORK_ROOT` in DhruvDrive's environment if those directories differ. Grant the DhruvDrive service account write access to the work directory.
2. Install `deployment/flowdrive-reels.conf` under `/etc/tmpfiles.d/` and run `systemd-tmpfiles --create /etc/tmpfiles.d/flowdrive-reels.conf`.
3. Apply `deployment/standalone-worker.patch` once to the original Reel Studio worker and restart its service. The patch expects the DhruvDrive checkout at `/opt/flowdrive`.
4. Install `deployment/flowdrive-reels.service` under `/etc/systemd/system/`, reload systemd and enable the service. Restart the DhruvDrive web service to load the new routes. For failures, inspect `logs/application.log` and the batch's private `engine.log` in the work directory.

A shared recording requires editor access and a writable destination in the same shared tree. The destination owner's quota is charged. A failed export can resume after space is freed without duplicating previously saved reels.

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
