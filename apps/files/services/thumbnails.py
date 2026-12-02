import logging, os, subprocess, tempfile
from django.conf import settings
from .storage import open_file

logger=logging.getLogger("filebox")

def open_thumbnail(item):
    cache_dir=settings.FILEBOX_STORAGE_ROOT/".thumbnails";cache_dir.mkdir(parents=True,exist_ok=True);cached=cache_dir/f"{item.uuid}-{item.checksum[:12]}.jpg"
    if not cached.exists():
        temporary=None
        try:
            with open_file(item) as source,tempfile.NamedTemporaryFile(dir=cache_dir,suffix=".jpg",delete=False) as output:
                temporary=output.name
                result=subprocess.run(["/usr/bin/convert",source.name,"-auto-orient","-thumbnail","480x320^","-gravity","center","-extent","480x320","-strip","-quality","82",temporary],capture_output=True,timeout=20,check=False)
            if result.returncode:raise OSError("Thumbnail conversion failed")
            os.replace(temporary,cached);temporary=None
        except (OSError,subprocess.SubprocessError):
            if temporary:
                try:os.unlink(temporary)
                except OSError:pass
            logger.exception("Thumbnail generation failed for file %s",item.uuid)
            return open_file(item),item.mime_type
    return open(cached,"rb"),"image/jpeg"

def open_image_preview(item):
    """Return a cached, screen-sized WebP while keeping the original untouched."""
    cache_dir=settings.FILEBOX_STORAGE_ROOT/".previews";cache_dir.mkdir(parents=True,exist_ok=True);cached=cache_dir/f"{item.uuid}-{item.checksum[:12]}.webp"
    if not cached.exists():
        temporary=None
        try:
            with open_file(item) as source,tempfile.NamedTemporaryFile(dir=cache_dir,suffix=".webp",delete=False) as output:
                temporary=output.name
                result=subprocess.run(["/usr/bin/convert",source.name+"[0]","-auto-orient","-resize","1920x1920>","-strip","-quality","78","-define","webp:method=4",temporary],capture_output=True,timeout=45,check=False)
            if result.returncode:raise OSError("Preview conversion failed")
            os.replace(temporary,cached);temporary=None
        except (OSError,subprocess.SubprocessError):
            if temporary:
                try:os.unlink(temporary)
                except OSError:pass
            logger.exception("Image preview generation failed for file %s",item.uuid)
            return open_file(item),item.mime_type
    return open(cached,"rb"),"image/webp"
