"""R2 image storage: service, server-side hook, presigned authorize/confirm. R2 is fully mocked (no network, no real bucket)."""
import base64
import io
import re

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from database import db
from services import r2_storage as r2

BASE = "https://images.example-test.com"
SECRET = "SUPERSECRETVALUE123"


class FakeS3:
    def __init__(self):
        self.objects, self.calls, self.fail_put = {}, [], False
        import boto3
        from botocore.config import Config
        self._real = boto3.client("s3", endpoint_url="https://acct.r2.cloudflarestorage.com", aws_access_key_id="AKIATEST",
                                  aws_secret_access_key=SECRET, region_name="auto", config=Config(signature_version="s3v4"))

    def put_object(self, Bucket, Key, Body, ContentType, CacheControl):
        self.calls.append("put")
        if self.fail_put:
            raise RuntimeError("boom https://acct.r2.cloudflarestorage.com " + SECRET)
        self.objects[Key] = {"Body": Body, "ContentType": ContentType, "CacheControl": CacheControl}

    def head_object(self, Bucket, Key):
        self.calls.append("head")
        if Key not in self.objects:
            raise RuntimeError("404")
        o = self.objects[Key]
        return {"ContentLength": len(o["Body"]), "ContentType": o["ContentType"]}

    def get_object(self, Bucket, Key, Range=None):
        self.calls.append("get")
        assert Range, "full-object download attempted (image bytes must never pass through the backend)"
        b = self.objects[Key]["Body"]
        m = re.match(r"bytes=(\d+)-(\d+)", Range)
        out = b[int(m.group(1)):int(m.group(2)) + 1]
        self.served = getattr(self, "served", 0) + len(out)
        return {"Body": io.BytesIO(out)}

    def generate_presigned_url(self, *a, **k):
        return self._real.generate_presigned_url(*a, **k)

    def __getattr__(self, name):           # any delete_* call must fail the test
        if name.startswith("delete"):
            raise AssertionError("R2 module attempted a delete: " + name)
        raise AttributeError(name)


def img_bytes(w=2000, h=1500, fmt="JPEG", mode="RGB"):
    buf = io.BytesIO()
    Image.new(mode, (w, h), (200, 30, 30) if mode == "RGB" else (200, 30, 30, 128)).save(buf, fmt)
    return buf.getvalue()


def data_url(raw, mime="image/jpeg"):
    return "data:%s;base64,%s" % (mime, base64.b64encode(raw).decode())


@pytest.fixture
def s3(monkeypatch):
    for k, v in {"R2_ACCOUNT_ID": "acct", "R2_ACCESS_KEY_ID": "AKIATEST", "R2_SECRET_ACCESS_KEY": SECRET,
                 "R2_BUCKET_NAME": "offro-media-test", "R2_PUBLIC_BASE_URL": BASE}.items():
        monkeypatch.setenv(k, v)
    f = FakeS3()
    r2.set_client(f)
    yield f
    r2.set_client(None)


@pytest.fixture
def client():
    from routers import media_upload
    app = FastAPI()
    app.include_router(media_upload.router)
    return TestClient(app)


def make_account(token="tok-1", status="active"):
    return db.accounts.insert_one({"token": token, "status": status, "phone": "+9100000" + token[-1]}).inserted_id


H = lambda t="tok-1": {"Authorization": "Bearer " + t}


# ---------------------------------------------------------------- installation preflight (reports WHICH edit is missing)
def _src(modname):
    import importlib
    import inspect
    return open(inspect.getsourcefile(importlib.import_module(modname)), encoding="utf-8").read()


ROUTER_EDITS = {
    "routers.admin": {"R2 upload hook in _cloudinary_upload": "try_upload_base64(b64_or_url, folder)",
                      "R2 thumbnail branch in _make_thumb_url": "_r2.thumb_url_for(cdn_url)",
                      "category upload gate accepts R2": "_r2.is_configured()"},
    "routers.merchant_app": {"R2 upload hook in _cloudinary_upload": "try_upload_base64(b64_or_url, folder)",
                             "R2 thumbnail branch in _make_thumb_url": "_r2.thumb_url_for(cdn_url)",
                             "store update accepts confirmed R2 URLs": "_r2_confirmed(new_image, m)"},
}


@pytest.mark.parametrize("modname", sorted(ROUTER_EDITS))
def test_router_edits_are_installed(modname):
    """If this fails the four R2 files are in place but apply_r2.py did not (fully) edit the router: re-run
    `python apply_r2.py <backend folder>` and look for 'VERIFIED'. This is an installation problem, not a code defect."""
    src = _src(modname)
    missing = [what for what, marker in ROUTER_EDITS[modname].items() if marker not in src]
    assert not missing, "%s is missing: %s -> run apply_r2.py again" % (modname, "; ".join(missing))


def test_server_registers_the_media_upload_router():
    import os
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "server.py"), encoding="utf-8").read()
    assert "_media_upload.router" in src, "server.py does not include routers/media_upload.py -> run apply_r2.py again"


# ---------------------------------------------------------------- configuration
def test_config_missing_is_reported_without_values(monkeypatch):
    for k in r2.REQUIRED_VARS:
        monkeypatch.delenv(k, raising=False)
    assert not r2.is_configured()
    with pytest.raises(r2.R2NotConfigured) as e:
        r2.validate_config()
    assert "R2_BUCKET_NAME" in str(e.value)
    monkeypatch.setenv("R2_ACCOUNT_ID", "x")
    assert r2.missing_config() and "R2_ACCOUNT_ID" not in r2.missing_config()


def test_public_base_must_be_https(s3, monkeypatch):
    monkeypatch.setenv("R2_PUBLIC_BASE_URL", "http://insecure.example")
    with pytest.raises(r2.R2NotConfigured):
        r2.validate_config()


# ---------------------------------------------------------------- keys
def test_object_keys_are_unique_valid_and_not_user_controlled():
    keys = {r2.new_key("product") for _ in range(500)}
    assert len(keys) == 500 and all(r2.valid_key(k) for k in keys)
    assert all(re.match(r"^images/product/\d{4}/\d{2}/[0-9a-f]{32}\.webp$", k) for k in keys)
    with pytest.raises(r2.R2Error):
        r2.new_key("../../etc")
    assert not r2.valid_key("images/product/2026/12/../../x.webp") and not r2.valid_key("legacy/x.jpg")


# ---------------------------------------------------------------- processing / validation
def test_process_resizes_to_webp_never_upscales():
    main, thumb = r2.process_image(img_bytes(3000, 2000), "product")
    im = Image.open(io.BytesIO(main))
    assert im.format == "WEBP" and max(im.size) == 800
    assert max(Image.open(io.BytesIO(thumb)).size) == 300
    small, _ = r2.process_image(img_bytes(200, 100), "banner")
    assert Image.open(io.BytesIO(small)).size == (200, 100)


def test_png_with_alpha_keeps_transparency():
    main, _ = r2.process_image(img_bytes(300, 300, "PNG", "RGBA"), "logo")
    assert Image.open(io.BytesIO(main)).mode == "RGBA"


@pytest.mark.parametrize("bad", [b"", b"GIF89a....", b"<svg xmlns='x'/>", b"%PDF-1.4 ....", b"\xff\xd8\xff garbage-not-a-jpeg", b"MZ\x90\x00 exe"])
def test_non_images_rejected(bad):
    with pytest.raises(r2.R2Error):
        r2.process_image(bad, "product")


def test_oversize_rejected(monkeypatch):
    monkeypatch.setattr(r2, "MAX_INPUT_BYTES", 1000)
    with pytest.raises(r2.R2Error):
        r2.process_image(img_bytes(800, 800), "product")
    with pytest.raises(r2.R2Error):
        r2.decode_base64_image(data_url(img_bytes(800, 800)))


def test_data_video_and_garbage_base64_rejected():
    with pytest.raises(r2.R2Error):
        r2.decode_base64_image("data:video/mp4;base64,AAAA")
    with pytest.raises(r2.R2Error):
        r2.process_image(base64.b64decode("AAAA"), "product")


def test_budget_met_for_typical_photo():
    import os
    noisy = Image.frombytes("RGB", (1600, 1200), os.urandom(1600 * 1200 * 3))
    buf = io.BytesIO(); noisy.save(buf, "JPEG", quality=90)
    main, _ = r2.process_image(buf.getvalue(), "logo")
    assert len(main) < 200 * 1024            # worst case (pure noise) still bounded at 512 px


# ---------------------------------------------------------------- server-side upload
def test_upload_stores_main_and_thumb_with_cache_headers(s3):
    res = r2.upload_image_bytes(img_bytes(), "deal")
    assert res["url"].startswith(BASE + "/images/deal/") and res["url"].endswith(".webp")
    assert set(s3.objects) == {res["key"], r2.thumb_key(res["key"])}
    assert all("immutable" in o["CacheControl"] and o["ContentType"] == "image/webp" for o in s3.objects.values())
    assert r2.thumb_url_for(res["url"]) == res["thumb_url"]


def test_failure_raises_without_leaking_secret_and_stores_nothing(s3, caplog):
    s3.fail_put = True
    with pytest.raises(r2.R2Error) as e:
        r2.upload_image_bytes(img_bytes(), "deal")
    assert SECRET not in str(e.value) and "cloudflarestorage" not in str(e.value)
    assert SECRET not in caplog.text and not s3.objects


def test_try_upload_base64_off_or_failed_returns_empty(monkeypatch, s3):
    assert r2.try_upload_base64(data_url(img_bytes()), "offro/stores").startswith(BASE)
    s3.fail_put = True
    assert r2.try_upload_base64(data_url(img_bytes()), "offro/stores") == ""
    assert r2.try_upload_base64("not-an-image", "offro/stores") == ""
    for k in r2.REQUIRED_VARS:
        monkeypatch.delenv(k)
    assert r2.try_upload_base64(data_url(img_bytes()), "offro/stores") == ""


def test_folder_to_purpose_mapping():
    assert r2.purpose_for_folder("offro/products") == "product" and r2.purpose_for_folder("offro/defaults/store") == "default"
    assert r2.purpose_for_folder("offro/influencers") == "influencer" and r2.purpose_for_folder("unknown") == "default"


def real_fn(m, name):
    """The module's ORIGINAL function, even if another test in the same run monkeypatched the attribute without restoring it."""
    import ast
    import inspect
    src = open(inspect.getsourcefile(m)).read()
    node = next(n for n in ast.parse(src).body if isinstance(n, ast.FunctionDef) and n.name == name)
    ns = dict(m.__dict__)
    exec(compile(ast.Module([node], []), m.__file__, "exec"), ns)
    return ns[name]


# ---------------------------------------------------------------- existing helpers: backward compatibility
@pytest.mark.parametrize("mod", ["routers.admin", "routers.merchant_app"])
def test_existing_helpers_use_r2_for_new_base64_and_keep_legacy_urls(mod, s3, monkeypatch):
    import importlib
    m = importlib.import_module(mod)
    up, thumb = real_fn(m, "_cloudinary_upload"), real_fn(m, "_make_thumb_url")
    legacy = "https://res.cloudinary.com/demo/image/upload/v1/offro/stores/a.jpg"
    assert up(legacy, folder="offro/stores") == legacy             # legacy URL untouched
    assert up("", folder="offro/stores") == ""
    new = up(data_url(img_bytes()), folder="offro/stores")
    assert new.startswith(BASE + "/images/store/")
    assert thumb(new) == r2.thumb_url_for(new) and thumb(new).startswith(BASE)
    assert "w_300" in thumb(legacy)                                       # Cloudinary thumbnails unchanged


@pytest.mark.parametrize("mod", ["routers.admin", "routers.merchant_app"])
def test_replacement_failure_never_returns_an_r2_url(mod, s3, monkeypatch):
    import importlib
    m = importlib.import_module(mod)
    up = real_fn(m, "_cloudinary_upload")
    for k in ("CLOUDINARY_CLOUD_NAME", "CLOUDINARY_API_KEY", "CLOUDINARY_API_SECRET"):
        monkeypatch.delenv(k, raising=False)
    s3.fail_put = True
    raw = data_url(img_bytes())
    out = up(raw, folder="offro/stores")
    assert out == raw and not s3.objects                  # old behaviour (value unchanged); nothing half-written


def test_r2_off_keeps_exact_previous_behaviour(monkeypatch):
    import routers.admin as a
    up = real_fn(a, "_cloudinary_upload")
    for k in list(r2.REQUIRED_VARS) + ["CLOUDINARY_CLOUD_NAME", "CLOUDINARY_API_KEY", "CLOUDINARY_API_SECRET"]:
        monkeypatch.delenv(k, raising=False)
    raw = data_url(img_bytes(50, 50))
    assert up(raw, folder="offro/stores") == raw


def test_thumb_helper_ignores_foreign_and_thumb_urls(s3):
    assert r2.thumb_url_for("https://other.example/images/product/2026/12/" + "a" * 32 + ".webp") == ""
    res = r2.upload_image_bytes(img_bytes(), "product")
    assert r2.thumb_url_for(res["thumb_url"]) == ""


# ---------------------------------------------------------------- presigned authorize / confirm
def authorize(client, **kw):
    body = {"purpose": "product", "content_type": "image/webp", "size": 1234, "thumb_size": 400}
    body.update(kw)
    return client.post("/media/upload/authorize", json=body, headers=H())


def test_authorize_requires_authentication(client, s3):
    assert client.post("/media/upload/authorize", json={}).status_code == 401
    assert client.post("/media/upload/authorize", json={}, headers=H("nope")).status_code == 401
    make_account("tok-2", status="deleted")
    assert client.post("/media/upload/authorize", json={}, headers=H("tok-2")).status_code == 401


def test_authorize_validation(client, s3):
    make_account()
    assert authorize(client, purpose="category").status_code == 403         # admin-only purpose
    assert authorize(client, purpose="../x").status_code == 403
    assert authorize(client, content_type="image/gif").status_code == 400
    assert authorize(client, content_type="image/svg+xml").status_code == 400
    assert authorize(client, size=0).status_code == 400
    assert authorize(client, size=r2.MAX_INPUT_BYTES + 1).status_code == 400
    assert authorize(client, size="abc").status_code == 400
    assert authorize(client, thumb_size=0).status_code == 400
    assert authorize(client, thumb_size=r2.MAX_THUMB_BYTES + 1).status_code == 400
    assert client.post("/media/upload/authorize", json={"purpose": "product", "content_type": "image/webp", "size": 10},
                       headers=H()).status_code == 400                       # thumbnail is mandatory
    assert db.media_uploads.count_documents({}) == 0


def test_authorize_503_when_not_configured(client, monkeypatch):
    make_account()
    for k in r2.REQUIRED_VARS:
        monkeypatch.delenv(k, raising=False)
    assert authorize(client).status_code == 503


def test_authorize_issues_unique_keys_and_signed_urls_without_secret(client, s3):
    make_account()
    a, b = authorize(client).json(), authorize(client).json()
    assert a["key"] != b["key"] and r2.valid_key(a["key"])
    assert a["public_url"] == BASE + "/" + a["key"] and a["thumb_public_url"] == BASE + "/" + r2.thumb_key(a["key"])
    assert a["key"] in a["upload_url"] and "X-Amz-Signature" in a["upload_url"]
    assert r2.thumb_key(a["key"]) in a["thumb_upload_url"] and "X-Amz-Signature" in a["thumb_upload_url"]
    assert SECRET not in str(a)
    assert a["headers"]["Content-Type"] == "image/webp" and a["headers"]["Content-Length"] == "1234"
    assert a["thumb_headers"]["Content-Length"] == "400"
    assert "content-type" in a["upload_url"].lower() and "content-length" in a["upload_url"].lower()   # signed headers
    assert db.media_uploads.count_documents({"status": "pending"}) == 2


def test_dashboard_admin_may_upload_admin_purposes(client, s3):
    db.dashboard_users.insert_one({"token": "adm", "status": "active"})
    r = client.post("/media/upload/authorize", json={"purpose": "category", "content_type": "image/png", "size": 10, "thumb_size": 5},
                    headers=H("adm"))
    assert r.status_code == 200 and r.json()["key"].endswith(".png")


def test_pending_cap(client, s3):
    make_account()
    for _ in range(30):
        assert authorize(client).status_code == 200
    assert authorize(client).status_code == 429


def webp(n=2000):
    """Structurally valid WebP container of exactly n bytes (RIFF length = n - 8)."""
    body = b"WEBP" + b"VP8 " + b"\0" * (n - 16)
    return b"RIFF" + (len(body)).to_bytes(4, "little") + body


def put_pair(s3, auth, main, thumb, ctype="image/webp"):
    s3.objects[auth["key"]] = {"Body": main, "ContentType": ctype, "CacheControl": r2.CACHE_CONTROL}
    s3.objects[r2.thumb_key(auth["key"])] = {"Body": thumb, "ContentType": ctype, "CacheControl": r2.CACHE_CONTROL}


def confirm(client, upload_id, token="tok-1"):
    return client.post("/media/upload/confirm", json={"upload_id": upload_id}, headers=H(token))


def test_confirm_success_never_downloads_the_image(client, s3):
    make_account()
    main, thumb = webp(120_000), webp(9_000)
    a = authorize(client, size=len(main), thumb_size=len(thumb)).json()
    put_pair(s3, a, main, thumb)
    r = confirm(client, a["upload_id"])
    assert r.status_code == 200 and r.json()["url"] == a["public_url"] and r.json()["thumb_url"] == a["thumb_public_url"]
    assert s3.served <= 2 * 28                          # only header/trailer ranges for the two objects
    assert "put" not in s3.calls                         # the backend wrote nothing: the app uploaded directly
    assert db.media_uploads.find_one({"key": a["key"]})["status"] == "confirmed"
    assert confirm(client, a["upload_id"]).status_code == 200


def test_confirm_jpeg_and_png_integrity(client, s3):
    make_account()
    jpg = b"\xff\xd8\xff" + b"\x00" * 200 + b"\xff\xd9"
    a = authorize(client, content_type="image/jpeg", size=len(jpg), thumb_size=len(jpg)).json()
    put_pair(s3, a, jpg, jpg, "image/jpeg")
    assert confirm(client, a["upload_id"]).status_code == 200
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100 + b"IEND\xaeB`\x82"
    b = authorize(client, content_type="image/png", size=len(png), thumb_size=len(png)).json()
    put_pair(s3, b, png, png, "image/png")
    assert confirm(client, b["upload_id"]).status_code == 200


@pytest.mark.parametrize("case", ["missing", "wrong_size", "wrong_type", "bad_magic", "truncated_webp", "missing_thumb", "thumb_mismatch"])
def test_confirm_rejections_leave_everything_unchanged(client, s3, case):
    make_account()
    store = db.stores.insert_one({"name": "S", "image_url": "https://res.cloudinary.com/demo/old.jpg"}).inserted_id
    main, thumb = webp(5000), webp(800)
    a = authorize(client, size=len(main), thumb_size=len(thumb)).json()
    if case != "missing":
        put_pair(s3, a, main, thumb)
    if case == "wrong_size":
        s3.objects[a["key"]]["Body"] = webp(5001)
    if case == "wrong_type":
        s3.objects[a["key"]]["ContentType"] = "text/html"
    if case == "bad_magic":
        s3.objects[a["key"]]["Body"] = b"MZ" + b"\0" * 4998
    if case == "truncated_webp":
        s3.objects[a["key"]]["Body"] = b"RIFF" + (9999).to_bytes(4, "little") + main[8:]
    if case == "missing_thumb":
        del s3.objects[r2.thumb_key(a["key"])]
    if case == "thumb_mismatch":
        s3.objects[r2.thumb_key(a["key"])]["Body"] = webp(801)
    assert confirm(client, a["upload_id"]).status_code == 422
    assert db.media_uploads.find_one({"key": a["key"]})["status"] == "rejected"
    assert db.stores.find_one({"_id": store})["image_url"].startswith("https://res.cloudinary.com/")
    assert "put" not in s3.calls


def test_confirm_other_owner_and_expired(client, s3):
    make_account("tok-1"); make_account("tok-3")
    main, thumb = webp(3000), webp(700)
    a = authorize(client, size=len(main), thumb_size=len(thumb)).json()
    put_pair(s3, a, main, thumb)
    assert confirm(client, a["upload_id"], "tok-3").status_code == 404
    from datetime import datetime, timedelta
    from bson import ObjectId
    db.media_uploads.update_one({"_id": ObjectId(a["upload_id"])}, {"$set": {"expires_at": datetime.utcnow() - timedelta(seconds=1)}})
    assert confirm(client, a["upload_id"]).status_code == 410
    assert confirm(client, "zzz").status_code == 400


# ---------------------------------------------------------------- legacy safety
def test_no_delete_capability_anywhere():
    import inspect
    import routers.media_upload as mu
    for mod in (r2, mu):
        src = inspect.getsource(mod)
        assert "delete_object" not in src and "delete_objects" not in src and "def delete" not in src


def test_flow_never_calls_delete_and_legacy_values_untouched(client, s3):
    make_account()
    db.stores.insert_one({"name": "L", "image_url": "https://res.cloudinary.com/demo/legacy.jpg", "image": "data:image/jpeg;base64,AAAA"})
    main, thumb = webp(3000), webp(700)
    a = authorize(client, size=len(main), thumb_size=len(thumb)).json()
    put_pair(s3, a, main, thumb)
    confirm(client, a["upload_id"])
    r2.upload_image_bytes(img_bytes(300, 300), "store")
    assert "delete" not in " ".join(s3.calls)
    d = db.stores.find_one({"name": "L"})
    assert d["image_url"] == "https://res.cloudinary.com/demo/legacy.jpg" and d["image"] == "data:image/jpeg;base64,AAAA"


def test_confirm_result_url_is_accepted_by_the_existing_save_helpers(s3):
    """The app sends the confirmed R2 URL in the normal save call: the existing helper must pass it through and derive the thumbnail."""
    import importlib
    key = r2.new_key("store")
    url = r2.public_url(key)
    for mod in ("routers.admin", "routers.merchant_app"):
        m = importlib.import_module(mod)
        assert real_fn(m, "_cloudinary_upload")(url, folder="offro/stores") == url
        assert real_fn(m, "_make_thumb_url")(url) == r2.public_url(r2.thumb_key(key))


# ---------------------------------------------------------------- store edit accepts only CONFIRMED direct-upload URLs
def _store_client_and_store(monkeypatch, token="tok-1"):
    import routers.merchant_app as ma
    # other test files replace these module attributes without restoring them; use the real functions here
    monkeypatch.setattr(ma, "_make_thumb_url", real_fn(ma, "_make_thumb_url"))
    monkeypatch.setattr(ma, "_cloudinary_upload", real_fn(ma, "_cloudinary_upload"))
    app = FastAPI()
    app.include_router(ma.router, prefix="/merchant")
    acct = make_account(token)
    sid = db.stores.insert_one({"merchant_id": str(acct), "store_name": "S", "image_url": "https://res.cloudinary.com/demo/old.jpg",
                                "image_thumb": "https://res.cloudinary.com/demo/old_t.jpg", "city": "Pune", "state": "MH"}).inserted_id
    return TestClient(app), sid


def test_store_update_accepts_confirmed_r2_url_only(client, s3, monkeypatch):
    main, thumb = webp(4000), webp(700)
    ok = None
    c, sid = _store_client_and_store(monkeypatch)
    a = authorize(client, purpose="store", size=len(main), thumb_size=len(thumb)).json()
    put_pair(s3, a, main, thumb)
    assert confirm(client, a["upload_id"]).status_code == 200
    # 1) a URL never confirmed (valid-looking key on our domain) is ignored
    fake = r2.public_url(r2.new_key("store"))
    c.put("/merchant/stores/%s" % sid, json={"image": fake}, headers=H())
    assert db.stores.find_one({"_id": sid})["image_url"].startswith("https://res.cloudinary.com/")
    # 2) a foreign / Cloudinary URL echoed by the app is ignored (existing behaviour)
    c.put("/merchant/stores/%s" % sid, json={"image": "https://evil.example/x.jpg"}, headers=H())
    assert db.stores.find_one({"_id": sid})["image_url"].startswith("https://res.cloudinary.com/")
    # 3) the confirmed URL is saved with its thumbnail, only now
    r = c.put("/merchant/stores/%s" % sid, json={"image": a["public_url"]}, headers=H())
    assert r.status_code == 200
    d = db.stores.find_one({"_id": sid})
    assert d["image_url"] == a["public_url"] and d["image_thumb"] == a["thumb_public_url"] and d["image"] is None


def test_store_update_rejects_another_accounts_confirmed_url(client, s3, monkeypatch):
    main, thumb = webp(4000), webp(700)
    c, sid = _store_client_and_store(monkeypatch, "tok-1")
    make_account("tok-3")
    a = client.post("/media/upload/authorize", json={"purpose": "store", "content_type": "image/webp", "size": len(main), "thumb_size": len(thumb)},
                    headers=H("tok-3")).json()
    put_pair(s3, a, main, thumb)
    assert confirm(client, a["upload_id"], "tok-3").status_code == 200
    c.put("/merchant/stores/%s" % sid, json={"image": a["public_url"]}, headers=H())
    assert db.stores.find_one({"_id": sid})["image_url"].startswith("https://res.cloudinary.com/")
