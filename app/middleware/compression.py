import gzip

from flask import request


def gzip_large_json(response, min_bytes=4096):
    """Compress big JSON bodies (reports run to megabytes) for clients that accept gzip."""
    response.headers["Vary"] = "Origin, Accept-Encoding"
    if (
        response.status_code != 200
        or response.direct_passthrough
        or response.is_streamed
        or "Content-Encoding" in response.headers
        or response.mimetype != "application/json"
        or "gzip" not in request.headers.get("Accept-Encoding", "").lower()
    ):
        return response
    body = response.get_data()
    if len(body) < min_bytes:
        return response
    response.set_data(gzip.compress(body, compresslevel=5))
    response.headers["Content-Encoding"] = "gzip"
    return response
