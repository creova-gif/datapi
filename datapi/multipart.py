"""
Minimal ``multipart/form-data`` parser for the datapi control plane.

The stdlib ``cgi`` module was removed in Python 3.13, so ``datapi serve``
carries this small parser instead. It handles the subset needed for
``POST /v1/generate`` uploads: ``Content-Disposition: form-data`` parts
with ``name`` and optional ``filename``, arbitrary part content types,
and RFC 5987 ``filename*`` continuations.

Deliberate scope limits:

- The entire body must already be buffered by the caller (bounded by
  ``--max-upload-mb``); this is a scaffold, not a streaming parser.
- Boundary bytes are trusted to be chosen by the client per RFC 2046 —
  a boundary that appears inside a file's content will truncate that
  part, same as any naive multipart splitter.
"""

import re
from typing import Any, Dict, List
from urllib.parse import unquote


class MultipartError(ValueError):
    """Raised when a multipart body cannot be parsed."""


_DISPOSITION_RE = re.compile(r'^form-data\s*;', re.IGNORECASE)
_PARAM_RE = re.compile(r'(?:^|;)\s*([A-Za-z0-9!#$%&\'*+\-.^_`|~]+)\s*=\s*("([^"]*)"|[^;\s]+)')


def _parse_disposition(header: str) -> Dict[str, str]:
    """Extract name/filename params from a Content-Disposition header."""
    params: Dict[str, str] = {}
    for match in _PARAM_RE.finditer(header):
        key = match.group(1).lower()
        value = match.group(3) if match.group(3) is not None else match.group(2)
        params[key] = value
    return params


def _decode_filename_star(value: str) -> str:
    """Decode RFC 5987 ``charset'lang'value`` percent-encoding."""
    try:
        charset, _, encoded = value.split("'", 2)
        return unquote(encoded, encoding=charset or "utf-8", errors="replace")
    except ValueError:
        return unquote(value, errors="replace")


def _part_headers(raw: bytes) -> Dict[str, str]:
    headers: Dict[str, str] = {}
    for line in raw.decode("utf-8", errors="replace").split("\r\n"):
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        headers[key.strip().lower()] = value.strip()
    return headers


def parse_multipart(content_type: str, body: bytes, max_bytes: int) -> List[Dict[str, Any]]:
    """Parse a buffered multipart/form-data body into a list of parts.

    Each part is ``{"name": str, "filename": Optional[str],
    "content_type": Optional[str], "data": bytes}``. Parts without a
    ``name`` parameter are skipped. Raises ``MultipartError`` on malformed
    input or when ``len(body)`` exceeds ``max_bytes``.
    """
    if len(body) > max_bytes:
        raise MultipartError(f"request body exceeds {max_bytes} bytes")
    boundary_match = re.search(r'boundary="?([^";]+)"?', content_type, re.IGNORECASE)
    if not boundary_match:
        raise MultipartError("multipart Content-Type is missing a boundary")
    boundary = boundary_match.group(1).strip().encode("ascii", errors="replace")
    if not boundary:
        raise MultipartError("multipart boundary is empty")

    delimiter = b"--" + boundary
    segments = body.split(delimiter)
    parts: List[Dict[str, Any]] = []
    for segment in segments[1:]:
        if segment.startswith(b"--"):
            break  # closing delimiter
        if segment.startswith(b"\r\n"):
            segment = segment[2:]
        elif segment == b"":
            continue
        head, sep, content = segment.partition(b"\r\n\r\n")
        if not sep:
            raise MultipartError("multipart part is missing a header/body separator")
        if content.endswith(b"\r\n"):
            content = content[:-2]

        headers = _part_headers(head)
        disposition = headers.get("content-disposition", "")
        if not _DISPOSITION_RE.match(disposition):
            continue
        params = _parse_disposition(disposition)
        name = params.get("name")
        if not name:
            continue
        filename = params.get("filename")
        filename_star = params.get("filename*")
        if filename_star:
            filename = _decode_filename_star(filename_star)
        parts.append(
            {
                "name": name,
                "filename": filename or None,
                "content_type": headers.get("content-type"),
                "data": content,
            }
        )
    return parts
