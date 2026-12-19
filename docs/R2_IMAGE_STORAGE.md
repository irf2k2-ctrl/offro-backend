# Cloudflare R2 image storage (staging implementation)

Status: implemented on staging code only. Off until the five `R2_*` variables are set. No legacy image is migrated, rewritten or deleted.

## 1. How images move today (audited from the repository)
Every upload path sends the picture as a base64 string inside JSON to the backend, and the backend calls one of two copies of
`_cloudinary_upload(b64, folder)` (`routers/admin.py`, `routers/merchant_app.py`; 33 call sites incl. `admin_products`, `merchant_products`, `admin_deals`).
If Cloudinary is unconfigured or fails, the base64 string itself is saved in MongoDB (this is what happens now that Cloudinary is suspended).
Existing http(s) URLs pass straight through. Videos use `_cloudinary_upload_video` (Cloudinary) and are NOT changed.

| Area | Collection.field | Cloudinary folder |
|---|---|---|
| Customer profile | accounts/users.profile_image (base64 sent as-is by app) | none |
| Merchant profile | accounts/merchants.profile_image | none |
| Stores (logo, 2 images) | stores.image, image_url, image_thumb, images[], store_image(2) | offro/stores |
| Products | merchant_products.image_url, image_thumb | offro/products |
| Deals | deals.image_url | offro/deals |
| Merchant/admin banners, sliders | merchant_banners, admin_banners, promo_sliders .image_url | offro/banners, offro/sliders |
| Influencers | influencers.photo_url | offro/influencers |
| Categories, cities | categories.image_url, cities.image_url | offro/categories |
| Notifications, popups | notifications.image_url, popup_campaigns.image_url | offro/notifications |
| Default images/settings | settings.* | offro/settings, offro/defaults/* |
Flutter pickers (`profile_tab.dart`, `merchant_screens.dart`, `my_influencer_profile.dart`) already resize (400-1200 px) and JPEG-compress (70-80%) before base64.
Flutter and the dashboard display any https URL (dashboard CSP allows `img-src https:`), so R2 URLs render with no client change.

## 2. Architecture implemented
1. `services/r2_storage.py` - config validation, unique keys `images/<purpose>/<yyyy>/<mm>/<uuid4>.webp`, validation (magic bytes, 8 MB cap, 40 MP guard),
   resize (never upscales) + WebP encode with per-purpose budget (512 px ~100 KB, 800 px ~150 KB, 1080 px ~400 KB), 300 px thumbnail `<key>_t300.webp`,
   `Cache-Control: public, max-age=31536000, immutable`. **No delete function exists.**
2. Server-side path (works with the current apps, no app release): both `_cloudinary_upload` helpers try R2 first for NEW base64 input;
   http(s) URLs (legacy Cloudinary) pass through untouched; if R2 is off/fails the old behaviour is used and the record is only ever given a URL after a successful upload.
   `_make_thumb_url` returns the R2 thumbnail for R2 URLs and the unchanged Cloudinary transform otherwise. Category image upload gate also accepts R2.
3. Presigned path (`routers/media_upload.py`): `POST /media/upload/authorize` -> signed PUT bound to key + content-type + exact length (10 min) ->
   client PUTs to R2 -> `POST /media/upload/confirm` (HEAD, full read, magic bytes, decode check, thumbnail). The endpoint never writes an entity field;
   the app saves the confirmed URL through the existing save endpoint, so a failed upload cannot change a record. Pending uploads are in `media_uploads` (7-day TTL).

Why both: the presigned flow saves Railway bandwidth but needs edits in ~10 Flutter screens that cannot be compiled or run in this sandbox. The server-side path gives
WebP + size limits + R2 for every existing app build immediately; the Flutter switch to presigned can be done screen by screen afterwards.

## 2b. Method B (Flutter -> R2 directly) - what the backend does
`/media/upload/authorize` now also requires `thumb_size` and returns a second presigned URL (`thumb_upload_url`, key `<key>_t300.webp`). The app compresses to WebP,
makes a ~300 px thumbnail, PUTs both straight to R2, then calls `/media/upload/confirm`.
`confirm` no longer downloads the image. It does: HEAD on both objects (exact size + content type, both signed into the presigned URL so R2 itself refuses any other
length/type), plus two tiny range reads per object (first 16 and last 12 bytes, 56 bytes total) to check the magic bytes and the container integrity
(WebP RIFF length == object size - 8, JPEG ends FFD9, PNG ends IEND). It writes nothing to R2.
Why not a full decode: the bytes are served from an images-only domain with an image content type; a file that passes magic + length + trailer checks cannot execute
or render as anything but an image. A pixel-level check would require pulling every image back through Railway, which defeats the direct upload.
`PUT /merchant/stores/{id}` (the only save endpoint that deliberately ignored URLs) now accepts an R2 URL ONLY if that exact key was confirmed for the calling account
(`media_uploads`), so a client cannot attach somebody else's file or an arbitrary URL. All other save endpoints already pass http(s) URLs through unchanged.

## 3. Cloudflare dashboard (manual)
1. R2 -> Create bucket (Standard). Recommended: separate staging bucket `offro-media-staging`; production `offro-media` later.
2. Bucket -> Settings -> Custom Domains -> connect `images-staging.theoffro.com` (production: `images.theoffro.com`). The zone `theoffro.com` must be on Cloudflare DNS.
   Do NOT enable the public `r2.dev` URL.
3. R2 -> Manage API tokens -> Create: permission **Object Read & Write**, scope = that one bucket. Copy Access Key ID + Secret (shown once). Account ID is on the R2 overview.
4. Caching: Rules -> Cache Rules -> hostname equals the image domain -> Eligible for cache, respect origin headers (objects send a 1-year immutable header).
5. Bucket lifecycle: add "abort incomplete multipart uploads after 7 days". Do not add object expiry.
6. CORS: not needed for the app or the dashboard (all uploads go through the backend or native PUT). Only add if you later upload from a browser.

## 4. Railway STAGING variables (staging service only)
R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_BUCKET_NAME=offro-media-staging, R2_PUBLIC_BASE_URL=https://images-staging.theoffro.com
`boto3` is added to requirements.txt, so the staging service must be redeployed once. Rollback: delete the five variables (behaviour returns to today's).

## 5. Dependencies that must remain
Cloudinary credentials/env vars, `_cloudinary_upload_video` and all Cloudinary video flows, `_video_poster_url`, Cloudinary URL thumbnails, the base64 fallback, and every
stored Cloudinary URL. Cloudinary is still needed to display old images once it is reactivated.

## 6. Risks
- Cloudinary is suspended, so old images may not load until it is back; R2 does not change that. No bulk migration was done (needs verified backups first).
- Existing records that hold base64 in MongoDB are untouched; they are the first candidates for a later, approved migration.
- A client can still submit any https URL as an image value (pre-existing behaviour). Not changed here.
- Presigned PUT cannot enforce a size range, so size/type are signed and re-checked at confirm; unconfirmed objects stay in the bucket (clean via a later reviewed job; none deletes automatically).
- R2 outage: the helpers fall back to the old behaviour (base64 in MongoDB), logged without secrets.
- Production restore/backup of MongoDB and Cloudinary files is still unverified (see the earlier audit). Do not migrate or delete before that.

## 7. Tests
`test_r2_storage.py` (36 tests, R2 fully mocked): config, keys, validation, resize/WebP, upload, failure without leaking secrets, legacy URL/thumbnail compatibility,
replacement failure, authorize/confirm auth, purposes, types, sizes, expiry, ownership, no-delete guarantees.
