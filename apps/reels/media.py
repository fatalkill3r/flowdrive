import os
import re
import subprocess

from django.http import FileResponse, Http404, HttpResponse, StreamingHttpResponse

from apps.files.services.storage import open_file


def stream_video(request, stream):
    size = os.fstat(stream.fileno()).st_size
    byte_range = request.headers.get("Range")
    if not byte_range:
        response = FileResponse(stream, content_type="video/mp4")
    else:
        match = re.fullmatch(r"bytes=(\d{0,18})-(\d{0,18})", byte_range)
        start, end = 0, size - 1
        if match and any(match.groups()):
            lo, hi = match.groups()
            if lo:
                start = int(lo)
                if hi:
                    end = min(end, int(hi))
            else:
                start = max(0, size - int(hi))
        else:
            start = size
        if start > end or start >= size:
            stream.close()
            return HttpResponse(status=416, headers={"Content-Range": f"bytes */{size}"})
        stream.seek(start)

        def chunks():
            remaining = end - start + 1
            try:
                while remaining:
                    chunk = stream.read(min(262144, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk
            finally:
                stream.close()

        response = StreamingHttpResponse(chunks(), status=206, content_type="video/mp4")
        response["Content-Length"] = end - start + 1
        response["Content-Range"] = f"bytes {start}-{end}/{size}"
    response["Accept-Ranges"] = "bytes"
    response["Cache-Control"] = "private, no-store"
    return response


def reel_poster(item):
    with open_file(item) as stream:
        result = subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-i",
                stream.name,
                "-map",
                "0:v:1",
                "-frames:v",
                "1",
                "-c",
                "copy",
                "-f",
                "image2pipe",
                "-",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=15,
        )
    if not result.stdout:
        raise Http404
    return HttpResponse(
        result.stdout, content_type="image/jpeg", headers={"Cache-Control": "private, no-cache"}
    )
