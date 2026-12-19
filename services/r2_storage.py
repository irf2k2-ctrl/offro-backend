"""services/r2_storage.py - Cloudflare R2 image storage (S3-compatible).

Design rules
  * New uploads go to R2; EXISTING Cloudinary / base64 values are never touched, migrated or deleted here.
  * Nothing in this module can delete anything. There is deliberately no delete function.
  * Off unless ALL five variables are set (R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY,
    R2_BUCKET_NAME, R2_PUBLIC_BASE_URL).  When off, callers keep their existing behaviour.
  * Secrets are never logged or returned; log lines carry only object keys and sizes.
  * Public URL = R2_PUBLIC_BASE_URL + "/" + key  (stable; no temporary URLs).

Used by
  1. the existing server-side upload helpers (`_cloudinary_upload` in routers/admin.py and routers/merchant_app.py):
     base64 in -> validated, resized WebP (+ small thumbnail) out -> public URL;
  2. routers/media_upload.py: presigned direct-upload authorize / confirm.
"""
from __future__ import annotations

import base64
import binascii
import io
import logging
import os
import re
import uuid
from datetime import datetime, timezone
from typing import Optional, Tuple

log = logging.getLogger("offro.r2")

REQUIRED_VARS = ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET_NAME", "R2_PUBLIC_BASE_URL")

# long-edge cap (px) and soft byte budget per purpose. The app's existing pickers already use 400-1200 px, so these never upscale.
PURPOSES = {
    "profile":    {"max_px": 512,  "budget": 100 * 1024},
    "logo":       {"max_px": 512,  "budget": 100 * 1024},
    "influencer": {"max_px": 512,  "budget": 100 * 1024},
    "category":   {"max_px": 512,  "budget": 100 * 1024},
    "product":    {"max_px": 800,  "budget": 150 * 1024},
    "deal":       {"max_px": 800,  "budget": 150 * 1024},
    "store":      {"max_px": 1080, "budget": 400 * 1024},
    "banner":     {"max_px": 1080, "budget": 400 * 1024},
    "slider":     {"max_px": 1080, "budget": 400 * 1024},
    "notification": {"max_px": 1080, "budget": 400 * 1024},
    "default":    {"max_px": 1080, "budget": 400 * 1024},
}
THUMB_PX = 300
MAX_THUMB_BYTES = 150 * 1024
MAX_INPUT_BYTES = 8 * 1024 * 1024          # raw upload hard limit (server-side and presigned)
MAX_PIXELS = 40_000_000                    # decompression-bomb guard
ALLOWED_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
CACHE_CONTROL = "public, max-age=31536000, immutable"   # keys are unique per upload, so content never changes

# Cloudinary folder (as used by the existing code) -> purpose
_FOLDER_PURPOSE = (
    ("offro/stores", "store"), ("offro/products", "product"), ("offro/deals", "deal"), ("offro/banners", "banner"),
    ("offro/sliders", "slider"), ("offro/influencers", "influencer"), ("offro/categories", "category"),
    ("offro/notifications", "notification"), ("offro/settings", "default"), ("offro/defaults", "default"),
)


class R2Error(Exception):
    """Raised for any R2/validation problem. Message is safe to show (never contains secrets)."""


class R2NotConfigured(R2Error):
    pass


# --------------------------------------------------------------------------------------------- configuration
def missing_config() -> list:
    return [v for v in REQUIRED_VARS if not (os.getenv(v) or "").strip()]


def is_configured() -> bool:
    return not missing_config()


def public_base_url() -> str:
    return (os.getenv("R2_PUBLIC_BASE_URL") or "").strip().rstrip("/")


def validate_config() -> None:
    miss = missing_config()
    if miss:
        raise R2NotConfigured("R2 is not configured; missing: " + ", ".join(miss))
    base = public_base_url()
    if not base.startswith("https://"):
        raise R2NotConfigured("R2_PUBLIC_BASE_URL must start with https://")


_client = None


def _get_client():
    """boto3 S3 client for R2 (created lazily; tests replace it with set_client)."""
    global _client
    if _client is None:
        validate_config()
        import boto3
        from botocore.config import Config
        _client = boto3.client(
            "s3",
            endpoint_url="https://%s.r2.cloudflarestorage.com" % os.environ["R2_ACCOUNT_ID"].strip(),
            aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"].strip(),
            aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"].strip(),
            region_name="auto",
            config=Config(signature_version="s3v4", retries={"max_attempts": 3}, connect_timeout=5, read_timeout=20),
        )
    return _client


def set_client(c) -> None:          # test hook
    global _client
    _client = c


def bucket() -> str:
    return os.environ["R2_BUCKET_NAME"].strip()


# ------------------------------------------------------------------------------------------------- URLs / keys
def purpose_for_folder(folder: str) -> str:
    f = (folder or "").strip("/")
    for prefix, purpose in _FOLDER_PURPOSE:
        if f == prefix or f.startswith(prefix + "/"):
            return purpose
    return "default"


def new_key(purpose: str, ext: str = "webp", now: Optional[datetime] = None) -> str:
    """Unique, unguessable, non-user-controlled object key: images/<purpose>/<yyyy>/<mm>/<uuid4hex>.<ext>"""
    if purpose not in PURPOSES:
        raise R2Error("Unknown upload purpose")
    if ext not in ("webp", "jpg", "png"):
        raise R2Error("Unsupported extension")
    now = now or datetime.now(timezone.utc)
    return "images/%s/%04d/%02d/%s.%s" % (purpose, now.year, now.month, uuid.uuid4().hex, ext)


_KEY_RE = re.compile(r"^images/[a-z]+/\d{4}/\d{2}/[0-9a-f]{32}(?:_t\d+)?\.(?:webp|jpg|png)$")


def valid_key(key: str) -> bool:
    return bool(_KEY_RE.match(key or ""))


def public_url(key: str) -> str:
    return public_base_url() + "/" + key.lstrip("/")


def thumb_key(key: str, px: int = THUMB_PX) -> str:
    base, dot, ext = key.rpartition(".")
    return "%s_t%d.%s" % (base, px, ext)


def is_r2_url(url) -> bool:
    """True only for URLs under OUR configured public domain."""
    base = public_base_url()
    return bool(base) and isinstance(url, str) and url.startswith(base + "/")


def thumb_url_for(url, px: int = THUMB_PX) -> str:
    """Thumbnail URL for an R2 image URL ('' for anything else, so callers keep their Cloudinary logic)."""
    if not is_r2_url(url):
        return ""
    key = url[len(public_base_url()) + 1:].split("?")[0]
    if not valid_key(key) or "_t" in key.rsplit("/", 1)[-1]:
        return ""
    return public_url(thumb_key(key, px))


# ---------------------------------------------------------------------------------------------- image processing
def sniff_type(data: bytes) -> str:
    """Content type from magic bytes ONLY (never from a client-provided name/MIME)."""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


def decode_base64_image(b64_or_data_url: str) -> bytes:
    s = (b64_or_data_url or "").strip()
    if s.startswith("data:"):
        head, _, s = s.partition(",")
        if "image/" not in head:
            raise R2Error("Not an image")
    try:
        raw = base64.b64decode(s, validate=False)
    except (binascii.Error, ValueError):
        raise R2Error("Invalid image data")
    if not raw:
        raise R2Error("Empty image")
    if len(raw) > MAX_INPUT_BYTES:
        raise R2Error("Image is too large")
    return raw


def process_image(raw: bytes, purpose: str) -> Tuple[bytes, bytes]:
    """Validate + resize + encode to WebP. Returns (main_webp, thumb_webp). Raises R2Error on bad input."""
    if purpose not in PURPOSES:
        raise R2Error("Unknown upload purpose")
    if len(raw) > MAX_INPUT_BYTES:
        raise R2Error("Image is too large")
    if sniff_type(raw) not in ALLOWED_TYPES:
        raise R2Error("Unsupported image type (JPEG, PNG or WebP only)")
    from PIL import Image, ImageOps
    try:
        Image.MAX_IMAGE_PIXELS = MAX_PIXELS
        im = Image.open(io.BytesIO(raw))
        im.load()
    except Exception:
        raise R2Error("Image could not be read")
    if im.width * im.height > MAX_PIXELS:
        raise R2Error("Image dimensions are too large")
    im = ImageOps.exif_transpose(im)
    im = im.convert("RGBA" if ("A" in im.getbands() or im.mode == "P") else "RGB")
    cfg = PURPOSES[purpose]

    def encode(img, max_px, budget):
        img = img.copy()
        if max(img.size) > max_px:
            img.thumbnail((max_px, max_px), Image.LANCZOS)          # never upscales
        out = b""
        for q in (82, 74, 66, 58, 50):
            buf = io.BytesIO()
            img.save(buf, "WEBP", quality=q, method=4)
            out = buf.getvalue()
            if len(out) <= budget:
                break
        return out

    return encode(im, cfg["max_px"], cfg["budget"]), encode(im, THUMB_PX, 30 * 1024)


# ------------------------------------------------------------------------------------------------------ upload
def _put(key: str, body: bytes, content_type: str) -> None:
    _get_client().put_object(Bucket=bucket(), Key=key, Body=body, ContentType=content_type, CacheControl=CACHE_CONTROL)


def upload_image_bytes(raw: bytes, purpose: str) -> dict:
    """Process + upload (main then thumbnail). Returns {"key","url","thumb_url","bytes"}; raises R2Error.
    The caller stores the URL ONLY after this returns - a failure raises and nothing is stored."""
    validate_config()
    main, thumb = process_image(raw, purpose)
    key = new_key(purpose, "webp")
    try:
        _put(key, main, "image/webp")
        _put(thumb_key(key), thumb, "image/webp")
    except R2Error:
        raise
    except Exception as e:                       # boto/network errors: never include the exception text (can echo the endpoint)
        log.warning("[R2] upload failed key=%s type=%s", key, type(e).__name__)
        raise R2Error("Image storage is temporarily unavailable")
    log.info("[R2] stored key=%s bytes=%d", key, len(main))
    return {"key": key, "url": public_url(key), "thumb_url": public_url(thumb_key(key)), "bytes": len(main)}


def try_upload_base64(b64_or_data_url: str, folder: str) -> str:
    """Helper for the existing `_cloudinary_upload` functions.
    Returns the public R2 URL, or "" when R2 is not configured / the upload failed (caller then keeps its old behaviour)."""
    if not is_configured():
        return ""
    try:
        return upload_image_bytes(decode_base64_image(b64_or_data_url), purpose_for_folder(folder))["url"]
    except R2Error as e:
        log.warning("[R2] server-side upload skipped: %s", e)
        return ""
    except Exception as e:
        log.warning("[R2] server-side upload error: %s", type(e).__name__)
        return ""


# ------------------------------------------------------------------------------------------------ presigned flow
def presign_put(key: str, content_type: str, size: int, expires: int = 600) -> dict:
    """Presigned PUT bound to exact key, content type and length (all three are part of the signature)."""
    validate_config()
    if not valid_key(key):
        raise R2Error("Invalid key")
    if content_type not in ALLOWED_TYPES:
        raise R2Error("Unsupported image type")
    if not (0 < int(size) <= MAX_INPUT_BYTES):
        raise R2Error("Invalid file size")
    url = _get_client().generate_presigned_url(
        "put_object",
        Params={"Bucket": bucket(), "Key": key, "ContentType": content_type, "ContentLength": int(size),
                "CacheControl": CACHE_CONTROL},
        ExpiresIn=expires, HttpMethod="PUT")
    return {"upload_url": url,
            "headers": {"Content-Type": content_type, "Content-Length": str(int(size)), "Cache-Control": CACHE_CONTROL}}


def _range(c, key: str, rng: str) -> bytes:
    return c.get_object(Bucket=bucket(), Key=key, Range=rng)["Body"].read()


def _verify_object(c, key: str, declared_type: str, declared_size: int) -> None:
    """Metadata + tiny range reads only (<= 28 bytes through the backend). The image itself never passes through Railway.
    Checks: exists, exact size, content type, magic bytes, and container integrity from header/trailer
    (WebP RIFF length == object size - 8; JPEG ends with FFD9; PNG ends with IEND)."""
    if not (0 < int(declared_size) <= MAX_INPUT_BYTES):
        raise R2Error("Invalid file size")
    try:
        head = c.head_object(Bucket=bucket(), Key=key)
    except Exception:
        raise R2Error("Upload not found")
    size = int(head.get("ContentLength", 0))
    if size != int(declared_size):
        raise R2Error("Uploaded file size does not match")
    if (head.get("ContentType") or "") != declared_type:
        raise R2Error("Uploaded file type does not match")
    if size < 16:
        raise R2Error("Uploaded file is not a valid image")
    try:
        first = _range(c, key, "bytes=0-15")
        last = _range(c, key, "bytes=%d-%d" % (max(0, size - 12), size - 1))
    except Exception:
        raise R2Error("Upload could not be verified")
    if sniff_type(first) != declared_type:
        raise R2Error("Uploaded file is not a valid image")
    ok = True
    if declared_type == "image/webp":
        ok = int.from_bytes(first[4:8], "little") == size - 8
    elif declared_type == "image/jpeg":
        ok = last[-2:] == b"\xff\xd9"
    elif declared_type == "image/png":
        ok = last[-8:-4] == b"IEND"
    if not ok:
        raise R2Error("Uploaded file is incomplete or not a valid image")


def verify_uploaded(key: str, declared_type: str, declared_size: int, thumb_size: int = 0) -> dict:
    """Confirm step for the presigned (direct-from-app) flow. The app uploads BOTH the image and its thumbnail
    (`thumb_key(key)`, same content type); both are verified. No image bytes are downloaded."""
    validate_config()
    if not valid_key(key):
        raise R2Error("Invalid key")
    c = _get_client()
    _verify_object(c, key, declared_type, declared_size)
    if int(thumb_size) > 0:
        if int(thumb_size) > MAX_THUMB_BYTES:
            raise R2Error("Thumbnail is too large")
        _verify_object(c, thumb_key(key), declared_type, thumb_size)
    return {"key": key, "url": public_url(key), "thumb_url": public_url(thumb_key(key)), "bytes": int(declared_size)}
