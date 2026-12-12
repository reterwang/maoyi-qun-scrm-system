"""Store MCP image bytes locally while keeping them out of model and Trace JSON."""
from __future__ import annotations

import base64
import binascii
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
from html import unescape
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path
import re
import struct
import tempfile
import os
import ipaddress
import socket
from time import monotonic
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx
from PIL import Image

from .config import Settings


_SAFE_TRACE = re.compile(r"[A-Za-z0-9_-]{1,100}\Z")
_SAFE_ASSET = re.compile(r"[a-f0-9]{64}\.(?:png|jpg|gif|webp)\Z")
_capture: ContextVar[ImageCapture | None] = ContextVar("retrieval_images", default=None)


class _ImageReferenceParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.sources: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() == "img":
            source = dict(attrs).get("src")
            if isinstance(source, str):
                self.sources.append(source)


def relative_image_references(content: str) -> list[dict[str, str]]:
    parser = _ImageReferenceParser()
    parser.feed(content)
    sources = parser.sources
    markdown = re.compile(r'''!\[(?:\\.|[^\]\\])*\]\(\s*(<[^<>\r\n]+>|(?:\\.|[^\\\s()]|\([^()\r\n]*\))+)(?:[ \t]+(?:"[^"\r\n]*"|'[^'\r\n]*'))?[ \t]*\)''')
    for match in markdown.finditer(content):
        source = match.group(1)
        if source.startswith("<"):
            source = source[1:-1]
        sources.append(re.sub(r"\\([\\`*{}\[\]()#+.!_<>-])", r"\1", source))
    result, seen = [], set()
    for source in sources:
        source = unescape(source).strip()
        try:
            parts = urlsplit(source)
        except ValueError:
            continue
        if not source or len(source) > 1000 or parts.scheme or parts.netloc or source.startswith(("/", "\\")) or "\\" in parts.path:
            continue
        filename = unquote(parts.path.rsplit("/", 1)[-1])
        if not re.search(r"\.(?:png|jpe?g|gif|webp)\Z", filename, re.I) or "/" in filename or "\\" in filename:
            continue
        if any(ord(char) < 32 or ord(char) == 127 for char in source + filename) or source in seen:
            continue
        seen.add(source)
        result.append({"source_path": source, "filename": filename})
        if len(result) == 6:
            break
    return result


def image_info(data: bytes, mime: str) -> tuple[str, int | None, int | None]:
    if mime == "image/png" and len(data) >= 33 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        width, height = struct.unpack(">II", data[16:24])
        if not data.endswith(b"\x00\x00\x00\x00IEND\xaeB`\x82"):
            raise ValueError("Incomplete PNG")
        extension = "png"
    elif mime == "image/jpeg" and data.startswith(b"\xff\xd8\xff"):
        # Workbench JPEGs may contain metadata after EOI. Decode the image
        # instead of requiring EOI to be the final two bytes of the file.
        try:
            with Image.open(BytesIO(data), formats=["JPEG"]) as image:
                width, height = image.size
                if not width or not height or width * height > 40_000_000:
                    raise ValueError("Image dimensions exceed limits")
                image.load()
        except (OSError, SyntaxError, Image.DecompressionBombError):
            raise ValueError("Invalid or incomplete JPEG") from None
        extension = "jpg"
    elif mime == "image/gif" and len(data) >= 13 and data[:6] in (b"GIF87a", b"GIF89a") and data[-1:] == b";":
        width, height = struct.unpack("<HH", data[6:10])
        extension = "gif"
    elif mime == "image/webp" and len(data) >= 20 and data[:4] == b"RIFF" and data[8:12] == b"WEBP" and struct.unpack("<I", data[4:8])[0] + 8 == len(data):
        extension, width, height = "webp", None, None
    else:
        raise ValueError("Image type or signature is invalid")
    if width is not None and (not width or not height or width * height > 40_000_000):
        raise ValueError("Image dimensions exceed limits")
    return extension, width, height


class RetrievalMediaStore:
    def __init__(self, root: Path):
        self.root = Path(root)

    def path(self, trace_id: str, asset_id: str) -> Path:
        if not _SAFE_TRACE.fullmatch(trace_id) or not _SAFE_ASSET.fullmatch(asset_id):
            raise ValueError("Invalid media identity")
        root = self.root.resolve()
        path = (root / trace_id / asset_id).resolve()
        if not path.is_relative_to(root):
            raise ValueError("Invalid media path")
        return path

    def save(self, trace_id: str, data: bytes, extension: str) -> str:
        asset_id = hashlib.sha256(data).hexdigest() + "." + extension
        path = self.path(trace_id, asset_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".image-", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(data)
            try:
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
        return asset_id


class ImageCapture:
    MAX_DOCUMENTS = 10
    MAX_IMAGES = 10
    MAX_IMAGE_BYTES = 2 * 1024 * 1024
    MAX_TOTAL_BYTES = MAX_IMAGES * MAX_IMAGE_BYTES

    def __init__(self, settings: Settings, trace_id: str):
        self.store = RetrievalMediaStore(settings.retrieval_media_dir)
        self.settings = settings
        self.trace_id = trace_id
        self.images: list[dict[str, Any]] = []
        self.diagnostics: list[dict[str, Any]] = []
        self.references: list[dict[str, Any]] = []
        self.total_bytes = 0
        self.asset_sources: dict[tuple[str, str, str], str] = {}
        self.asset_conflicts: set[tuple[str, str]] = set()
        self.asset_attempts: set[tuple[str, str]] = set()
        self.document_reads: set[str] = set()

    def register_document_assets(self, document_id: str, sources: list[dict[str, Any]], metadata: dict[str, Any]) -> None:
        for diagnostic in metadata.get("asset_diagnostics") or []:
            self.diagnostics.append({"document_id": document_id, "status": "skipped", **diagnostic})
        for kind, field in (("image", "image"), ("attachment", "attachments")):
            for resource in metadata.get(field) or []:
                if resource.get("status") == "conflict" or resource.get("resource_status") == "conflict":
                    self.asset_conflicts.add((document_id, resource["resource_id"]))
        for source in sources:
            identity = (document_id, source["resource_id"])
            key = (*identity, source["kind"])
            previous = self.asset_sources.get(key)
            cross_kind = any(existing[:2] == identity and existing[2] != source["kind"] for existing in self.asset_sources)
            if cross_kind or previous is not None and previous != source["url"]:
                self.asset_conflicts.add(identity)
            elif len(self.asset_sources) < 240:
                self.asset_sources[key] = source["url"]
        self.images[:] = [image for image in self.images
                          if (image.get("document_id"), image.get("resource_id")) not in self.asset_conflicts]

    def _image_target(self, source: str) -> tuple[str, str, str]:
        parsed, endpoint = urlsplit(source), urlsplit(self.settings.rag_mcp_url)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password
                or parsed.fragment or any(ord(char) < 33 or ord(char) == 127 for char in source)):
            raise ValueError("invalid_image_url")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        endpoint_port = endpoint.port or (443 if endpoint.scheme == "https" else 80)
        same_origin = (parsed.scheme, parsed.hostname, port) == (endpoint.scheme, endpoint.hostname, endpoint_port)
        addresses = socket.getaddrinfo(parsed.hostname, port, type=socket.SOCK_STREAM)
        ips = list(dict.fromkeys(address[4][0] for address in addresses))
        if not ips or (not same_origin and any(not ipaddress.ip_address(ip).is_global for ip in ips)):
            raise ValueError("untrusted_image_origin")
        ip = ipaddress.ip_address(ips[0])
        host = f"[{ip}]" if ip.version == 6 else str(ip)
        target = parsed._replace(netloc=f"{host}:{port}").geturl()
        return target, parsed.netloc, parsed.hostname

    def fetch_document_assets(self, documents: list[dict[str, Any]], deadline: float) -> None:
        selected = {}
        for document in documents:
            if document.get("schema_version") == "document-assets.v1":
                selected.setdefault(document["document_id"], []).append(document)
        for document_id, chunks in selected.items():
            for document in chunks:
                resources = document.get("image") or []
                for resource in resources:
                    identity = (document_id, resource["resource_id"])
                    diagnostic = {"document_id": document_id, "resource_id": resource["resource_id"]}
                    if identity in self.asset_conflicts:
                        resource["status"] = "conflict"
                        resource["fetch_status"] = "conflict"
                    if identity in self.asset_attempts:
                        continue
                    self.asset_attempts.add(identity)
                    key = (*identity, "image")
                    document_images = [image for image in self.images if image.get("document_id") == document_id]
                    if identity in self.asset_conflicts or resource.get("status") != "available":
                        reason = "resource_conflict" if identity in self.asset_conflicts else "resource_unavailable"
                        resource["fetch_status"] = reason
                        self.diagnostics.append({**diagnostic, "status": "skipped", "reason": reason})
                        continue
                    if (len(self.asset_attempts) > self.MAX_IMAGES or len(self.images) >= self.MAX_IMAGES or len(document_images) >= 3
                            or document_id not in self.document_reads and len(self.document_reads) >= self.MAX_DOCUMENTS
                            or monotonic() >= deadline):
                        resource["fetch_status"] = "budget_exceeded"
                        self.diagnostics.append({**diagnostic, "status": "skipped", "reason": "image_budget_exceeded"})
                        continue
                    source = self.asset_sources.get(key)
                    if not source:
                        resource["fetch_status"] = "missing_url"
                        self.diagnostics.append({**diagnostic, "status": "skipped", "reason": "image_url_unavailable"})
                        continue
                    self.document_reads.add(document_id)
                    try:
                        resource_deadline = min(deadline, monotonic() + 10)
                        target, host, hostname = self._image_target(source)
                        remaining = resource_deadline - monotonic()
                        if remaining <= 0:
                            raise ValueError("image_timeout")
                        with httpx.Client(trust_env=False, follow_redirects=False) as client:
                            with client.stream("GET", target, headers={"Host": host, "Accept": "image/png,image/jpeg,image/gif,image/webp"},
                                               extensions={"sni_hostname": hostname},
                                               timeout=httpx.Timeout(remaining, connect=min(remaining, 5))) as response:
                                response.raise_for_status()
                                mime = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                                length = response.headers.get("content-length", "")
                                if length.isdigit() and int(length) > self.MAX_IMAGE_BYTES:
                                    raise ValueError("image_size_limit")
                                data = bytearray()
                                for piece in response.iter_bytes():
                                    if len(data) + len(piece) > self.MAX_IMAGE_BYTES or self.total_bytes + len(data) + len(piece) > self.MAX_TOTAL_BYTES:
                                        raise ValueError("image_size_limit")
                                    if monotonic() >= resource_deadline:
                                        raise ValueError("image_timeout")
                                    data.extend(piece)
                        extension, width, height = image_info(bytes(data), mime)
                        asset_id = self.store.save(self.trace_id, bytes(data), extension)
                        image = {"asset_id": asset_id, "mime_type": mime, "byte_size": len(data), "scope": "document",
                                 "document_id": document_id, "resource_id": resource["resource_id"],
                                 "title": document.get("title") or "", "caption": resource.get("caption") or ""}
                        if width is not None:
                            image.update(width=width, height=height)
                        self.images.append(image)
                        self.total_bytes += len(data)
                        resource["fetch_status"] = "completed"
                        self.diagnostics.append({**diagnostic, "status": "completed", "image_count": 1})
                    except (httpx.HTTPError, ValueError, TypeError, OSError):
                        resource["fetch_status"] = "failed"
                        self.diagnostics.append({**diagnostic, "status": "skipped", "reason": "image_fetch_failed"})
        for chunks in selected.values():
            for document in chunks:
                for resource in document.get("image") or []:
                    matching = [image for image in self.images if image.get("document_id") == document["document_id"]
                                and image.get("resource_id") == resource.get("resource_id")]
                    if matching:
                        resource["fetch_status"] = "completed"

    def collect(self, result: dict[str, Any], document_id: str = "", title: str = "", limit: int = 10) -> None:
        structured = result.get("structuredContent") or {}
        assets = (structured.get("image_assets") or {}) if isinstance(structured, dict) else {}
        metadata = (assets.get("images") or []) if isinstance(assets, dict) else []
        by_id = {row["image_id"]: row for row in metadata
                 if isinstance(row, dict) and isinstance(row.get("image_id"), str)}
        pending = None
        included = 0
        for block in result.get("content") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                text = block.get("text") or ""
                pending = re.match(r"Image (\S+) from document (\S+):", text) if isinstance(text, str) else None
                continue
            if block.get("type") != "image":
                pending = None
                continue
            if len(self.images) >= self.MAX_IMAGES or included >= limit:
                self.diagnostics.append({"status": "skipped", "reason": "image_count_limit"})
                break
            row = by_id.get(pending.group(1), {}) if pending else {}
            if pending and row.get("knowledge_id") != pending.group(2):
                row = {}
            pending = None
            source_id = row.get("knowledge_id") or document_id
            try:
                encoded, mime = block.get("data"), block.get("mimeType")
                if not isinstance(encoded, str) or len(encoded) > ((self.MAX_IMAGE_BYTES + 2) // 3) * 4:
                    raise ValueError("Invalid image data")
                data = base64.b64decode(encoded, validate=True)
                if not data or len(data) > self.MAX_IMAGE_BYTES or self.total_bytes + len(data) > self.MAX_TOTAL_BYTES:
                    raise ValueError("Image budget exceeded")
                extension, width, height = image_info(data, mime)
                digest = hashlib.sha256(data).hexdigest() + "." + extension
                if any(image["asset_id"] == digest and image.get("document_id", "") == source_id for image in self.images):
                    continue
                asset_id = self.store.save(self.trace_id, data, extension)
                image = {"asset_id": asset_id, "mime_type": mime, "byte_size": len(data),
                         "scope": "document" if source_id else "search", "title": title[:300]}
                if source_id:
                    image["document_id"] = source_id
                if row.get("chunk_id"):
                    image["chunk_id"] = str(row["chunk_id"])[:200]
                caption = row.get("caption")
                if isinstance(caption, str):
                    image["caption"] = caption[:1000]
                if width is not None:
                    image.update(width=width, height=height)
                self.images.append(image)
                included += 1
                self.total_bytes += len(data)
            except (ValueError, TypeError, binascii.Error, OSError):
                self.diagnostics.append({"document_id": source_id, "status": "skipped", "reason": "invalid_or_oversized_image"})


@contextmanager
def capture_retrieval_images(settings: Settings, trace_id: str):
    capture = ImageCapture(settings, trace_id) if (
        settings.rag_mcp_images_enabled and settings.rag_backend == "mcp"
        and not settings.rag_mock_mode and _SAFE_TRACE.fullmatch(trace_id)
    ) else None
    token = _capture.set(capture)
    try:
        yield capture
    finally:
        _capture.reset(token)


def trace_images(payload: dict[str, Any]) -> list[dict[str, Any]]:
    images = []
    for node in payload.get("nodes") or []:
        output = node.get("output_json") or {}
        if node.get("node_name") == "retrieval" and "evidence_images" in output:
            images = output["evidence_images"]
    return [image for image in images if isinstance(image, dict) and _SAFE_ASSET.fullmatch(str(image.get("asset_id") or ""))]


def trace_image_references(payload: dict[str, Any]) -> list[dict[str, Any]]:
    references = []
    for node in payload.get("nodes") or []:
        output = node.get("output_json") or {}
        if node.get("node_name") == "retrieval" and "evidence_image_references" in output:
            references = output["evidence_image_references"]
    return [reference for reference in references if isinstance(reference, dict)]


def collect_mcp_images(result: dict[str, Any], document_id: str = "", title: str = "", limit: int = 10) -> None:
    capture = _capture.get()
    if capture is not None:
        try:
            capture.collect(result, document_id, title, limit)
        except (ValueError, TypeError, AttributeError, KeyError):
            capture.diagnostics.append({"status": "skipped", "reason": "invalid_image_metadata"})


def current_image_capture() -> ImageCapture | None:
    return _capture.get()
