"""Read only public YouTube metadata. All request URLs are built from validated identifiers."""

import json
import re
import subprocess
import unicodedata
import xml.etree.ElementTree as ET
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit
from urllib.request import Request, urlopen

from django.conf import settings
from django.utils.dateparse import parse_datetime

CHANNEL = re.compile(r"UC[A-Za-z0-9_-]{22}")
VIDEO = re.compile(r"[A-Za-z0-9_-]{11}")
YT = "https://www.youtube.com"
ATOM = "{http://www.w3.org/2005/Atom}"
YT_XML = "{http://www.youtube.com/xml/schemas/2015}"


class ChannelError(ValueError):
    pass


def read(url):
    try:
        with urlopen(
            Request(
                url, headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "en"}
            ),
            timeout=12,
        ) as response:
            return response.read(6_000_000)
    except (HTTPError, URLError, TimeoutError, OSError) as exc:
        raise ChannelError(
            "YouTube could not be reached or declined the request. Try again later."
        ) from exc


def api(resource, **params):
    raw = read(
        "https://www.googleapis.com/youtube/v3/"
        + resource
        + "?"
        + urlencode({**params, "key": settings.YOUTUBE_DATA_API_KEY})
    )
    return json.loads(raw)


def resolve(value):
    value = value.strip()
    legacy = ""
    if not (value.startswith("@") or CHANNEL.fullmatch(value)):
        url = urlsplit(value if "://" in value else "https://" + value)
        parts = unquote(url.path).strip("/").split("/")
        if url.scheme not in ("http", "https") or url.netloc.lower() not in (
            "youtube.com",
            "www.youtube.com",
            "m.youtube.com",
        ):
            raise ChannelError("Enter a YouTube channel URL or @handle.")
        if parts[-1] in ("videos", "streams", "shorts", "featured"):
            parts.pop()
        if len(parts) == 2 and parts[0] in ("channel", "c", "user"):
            legacy = parts[0] if parts[0] != "channel" else ""
            value = parts[1]
        elif len(parts) == 1:
            value = parts[0]
        else:
            raise ChannelError("Use the channel’s @handle or channel URL.")
    channel = ""
    name = value.removeprefix("@")
    if CHANNEL.fullmatch(value) and not legacy:
        channel = value
    elif (
        (legacy or value.startswith("@"))
        and 0 < len(name) <= 100
        and all(
            c.isalnum() or c in ".·-_" or unicodedata.category(c).startswith("M")
            for c in name
        )
    ):
        if settings.YOUTUBE_DATA_API_KEY and not legacy:
            rows = api("channels", part="id", forHandle=value).get("items", [])
            channel = rows[0]["id"] if rows else ""
        else:
            path = (legacy + "/" if legacy else "") + quote(value, safe="@")
            html = read(YT + "/" + path).decode(errors="replace")
            match = re.search(
                r"application/rss\+xml[^>]+channel_id=(UC[\w-]{22})", html
            )
            channel = match[1] if match else ""
    if not CHANNEL.fullmatch(channel):
        raise ChannelError("Channel not found. Try its /channel/ URL.")
    name, rows = channel_head(channel)
    return channel, name, rows


def playlist_page(channel, token=""):
    data = api(
        "playlistItems",
        part="snippet,contentDetails",
        playlistId="UU" + channel[2:],
        maxResults=50,
        pageToken=token,
    )
    return [
        (
            row["contentDetails"]["videoId"],
            row["snippet"]["title"],
            row["contentDetails"].get("videoPublishedAt"),
        )
        for row in data["items"]
    ], data.get("nextPageToken")


def channel_head(channel):
    if settings.YOUTUBE_DATA_API_KEY:
        channels = api("channels", part="snippet", id=channel)["items"]
        if not channels:
            raise ChannelError("Channel not found.")
        return channels[0]["snippet"]["title"], playlist_page(channel)[0]
    feed = ET.fromstring(
        read(YT + "/feeds/videos.xml?" + urlencode({"channel_id": channel}))
    )
    if (
        feed.findtext(ATOM + "author/" + ATOM + "uri", "").rstrip("/").split("/")[-1]
        != channel
    ):
        raise ChannelError("YouTube returned a different channel.")
    rows = [
        (
            e.findtext(YT_XML + "videoId", ""),
            e.findtext(ATOM + "title", ""),
            e.findtext(ATOM + "published"),
        )
        for e in feed.findall(ATOM + "entry")
    ]
    return feed.findtext(ATOM + "title", channel), rows


def playlist_history(channel, anchors):
    """Catch up beyond the short public feed using the channel's uploads playlist."""
    if settings.YOUTUBE_DATA_API_KEY:
        token = ""
        while True:
            rows, token = playlist_page(channel, token)
            for row in rows:
                if row[0] in anchors:
                    return
                yield row
            if not token:
                return
    else:
        binary = settings.REEL_STUDIO_ROOT / ".venv/bin/yt-dlp"
        page_size = 50
        start = 1
        while True:
            cmd = [
                str(binary),
                "--ignore-config",
                "--flat-playlist",
                "--dump-json",
                "--skip-download",
                "--playlist-start",
                str(start),
                "--playlist-end",
                str(start + page_size - 1),
                YT + "/playlist?list=UU" + channel[2:],
            ]
            try:
                response = subprocess.run(
                    cmd, capture_output=True, check=True, timeout=75
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise ChannelError(
                    "Could not read older uploads. The last successful checkpoint was kept."
                ) from exc
            rows = [
                json.loads(line)
                for line in response.stdout.splitlines()
                if line.strip()
            ]
            for row in rows:
                if row["id"] in anchors:
                    return
                yield row["id"], row.get("title") or row["id"], None
            if len(rows) < page_size:
                return
            start += page_size


def changes(monitor):
    name, rows = channel_head(monitor.channel_id)
    anchors = set(monitor.anchors)
    head = [r[0] for r in rows if VIDEO.fullmatch(r[0])]
    found = {r[0]: r for r in rows if r[0] in head and r[0] not in anchors}
    last_date = parse_datetime(rows[-1][2]) if rows and rows[-1][2] else None
    if (
        head
        and (anchors or len(rows) >= (50 if settings.YOUTUBE_DATA_API_KEY else 15))
        and not anchors.intersection(head)
        and (not last_date or last_date >= monitor.created)
    ):
        for row in playlist_history(monitor.channel_id, anchors):
            if VIDEO.fullmatch(row[0]):
                found.setdefault(row[0], row)
    fresh = [
        row
        for row in found.values()
        if not row[2] or parse_datetime(row[2]) >= monitor.created
    ]
    return name, head, list(reversed(fresh))


def watch_player(video):
    html = read(YT + "/watch?" + urlencode({"v": video})).decode(errors="replace")
    marker = re.search(r"ytInitialPlayerResponse\s*=\s*", html)
    if marker:
        try:
            player, _ = json.JSONDecoder().raw_decode(html, marker.end())
            if isinstance(player, dict):
                return player
        except json.JSONDecodeError:
            pass
    raise ChannelError("YouTube did not return the recording status. Checking again later.")


def recording_type(player, video):
    # YouTube publishes a /shorts/ canonical URL even when opened through /watch.
    meta = player.get("microformat", {}).get("playerMicroformatRenderer", {})
    url = urlsplit(meta.get("canonicalUrl") or "")
    if url.hostname in ("www.youtube.com", "youtube.com", "m.youtube.com"):
        path = url.path.rstrip("/")
        if path == "/shorts/" + video:
            return "short"
        if path == "/live/" + video or (path == "/watch" and parse_qs(url.query).get("v") == [video]):
            return "ready"
    raise ChannelError("Waiting for YouTube to identify the upload as a video or Short.")


def video_status(channel, video):
    """Return ready, short, waiting or unavailable, plus the public date for catch-up."""
    if settings.YOUTUBE_DATA_API_KEY:
        rows = api("videos", part="snippet,status,liveStreamingDetails", id=video)[
            "items"
        ]
        if (
            not rows
            or rows[0]["snippet"]["channelId"] != channel
            or rows[0]["status"]["privacyStatus"] != "public"
        ):
            return "unavailable", None
        row = rows[0]
        waiting = (
            row["snippet"]["liveBroadcastContent"] in ("live", "upcoming")
            or row["status"]["uploadStatus"] == "uploaded"
        )
        status = "waiting" if waiting else recording_type(watch_player(video), video)
        return status, row["snippet"]["publishedAt"]
    player = watch_player(video)
    info = player.get("videoDetails", {})
    meta = player.get("microformat", {}).get("playerMicroformatRenderer", {})
    live = meta.get("liveBroadcastDetails", {})
    availability = player.get("playabilityStatus", {}).get("status")
    if (
        availability == "LIVE_STREAM_OFFLINE"
        or (live and not live.get("endTimestamp"))
        or info.get("isLive")
    ):
        return "waiting", None
    if info.get("videoId") != video or info.get("channelId") != channel:
        if availability == "ERROR":
            return "unavailable", None
        raise ChannelError(
            "YouTube has not provided playable recording metadata. Retry the upload."
        )
    if info.get("isPrivate") or meta.get("isUnlisted"):
        return "unavailable", None
    if availability != "OK":
        raise ChannelError("YouTube has not made the recording available for playback.")
    return recording_type(player, video), meta.get("publishDate")
