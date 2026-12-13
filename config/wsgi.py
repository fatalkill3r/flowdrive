import os
from urllib.parse import quote

from django.conf import settings
from django.core.wsgi import get_wsgi_application
from django.utils.encoding import iri_to_uri

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.base")
django_application = get_wsgi_application()


def application(environ, start_response):
    prefix = settings.FORCE_SCRIPT_NAME
    path = environ["PATH_INFO"]
    if prefix == "/dhruvdrive" and (path == "/flowdrive" or path.startswith("/flowdrive/")):
        raw = environ.get("RAW_URI")
        if not raw or not raw.startswith("/flowdrive"):
            raw = quote(path.encode("latin-1"), safe="/")
            if environ.get("QUERY_STRING"):
                raw += "?" + environ["QUERY_STRING"]
        suffix = raw[len("/flowdrive"):]
        location = prefix + (suffix if suffix.startswith("/") else "/" + suffix)
        start_response("308 Permanent Redirect", [("Location", iri_to_uri(location)), ("Content-Length", "0")])
        return [b""]
    if prefix and (path == prefix or path.startswith(prefix + "/")):
        environ["SCRIPT_NAME"] = prefix
        environ["PATH_INFO"] = path[len(prefix):] or "/"
    return django_application(environ, start_response)
