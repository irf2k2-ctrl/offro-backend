# Temporary Translation Transfer panel (Staging -> Production, Arabic) - Option B

TEMPORARY. Moves the already-published Arabic **app** text from Staging to Production through the Admin Dashboard (the command-line tool
`tools/transfer_translations.py` cannot be run on Railway) and makes Arabic **active in Production, offered in Jordan and Saudi Arabia only**.
It is a thin adapter over that tool, which is unchanged: package format, validation, SHA-256 checks, the no-overwrite comparison, the write
order and the `transfer_import` audit entry are the tool's. The panel adds only what Option B needs: fail-closed database identity checks and
the ordered "country mapping first, activation second" step.

## What it does
| Where | Control | Effect |
|---|---|---|
| Staging | Translations > **Translation Transfer (Temporary)** > *Export Published Translation Package* | Reads Staging's published Arabic app text (language `ar`, track `app`, **app-group keys only**) and downloads `transfer.json`. Read-only. Shows summary + SHA-256. |
| Production | same tab > *Import Translation Package* > *Run dry run* | Validates the upload, compares with Production, shows the report, the ordered steps and the country-mapping plan. **Writes nothing** (only the audit entry). |
| Production | same tab > *Apply transfer* | Needs: clean dry run of the same file (<= 60 min old), "reviewed" tick, the exact phrase `TRANSFER ARABIC TO PRODUCTION`. Runs the ordered operation below. |

Not transferred: legal documents and legal-group keys, drafts, the kill switch, the audit trail. (The tool exports its whole key registry for the
tracks it is asked about; the panel keeps `group == "app"` keys only, and refuses a package that still contains others.)

## Apply, in this exact order (Production)
1. **Tool insert** (insert-only), only when something is missing: the Arabic language as a **draft** (an existing Production draft is adopted in
   place - not deleted, not replaced), the keys, the values and the published version. A draft language is not served, so nothing is visible yet.
2. **Country mapping** of `ar` must be exactly `{JO, SA}`: already exactly that -> kept untouched (not rewritten); missing or empty -> set (audited
   `transfer_set_countries`); anything else -> the dry run reports a **conflict** and apply is unavailable (nothing is overwritten).
3. Read back: the stored mapping must be exactly `["JO","SA"]`, otherwise stop - Arabic stays a draft.
4. **Freeze** the mapping row: one atomic conditional write (`transfer_freeze` {token, until = now + 5 min} on the `ar` row of
   `translation_language_countries`) that only matches while `countries` is exactly JO + SA and no other unexpired freeze exists. While frozen, the dashboard's
   own mapping update (`T.set_language_countries`, now a single conditional write) is refused with `language_mapping_locked`. Other languages' rows are never touched.
5. **Re-confirm** the freeze atomically (same token, not expired, mapping still exactly JO + SA) - once before and once right after the strict audit "started"
   entry, immediately before the switch.
6. **Activation**: one compare-and-set `status: draft -> active` on the one `ar` record (audited `transfer_activate`), the mapping still frozen.
7. Read the public manifest back as a safety net (it should never trigger); if it does not show JO + SA the activation is rolled back to draft.
8. The freeze is **released in every case** (success or failure); an unreleased one expires by itself after 5 minutes.
If anything stops after step 1, Arabic is still a draft; run the dry run again and apply again to resume (everything already inserted is "identical, skipped").

### Required index (checked before export, dry run and apply)
The freeze relies on the unique index `translation_language_countries_lang` on `translation_language_countries` (key `lang` ascending, unique, not partial).
It is verified read-only with `index_information()`; if it is missing, differently named, on another field, not unique, partial or cannot be verified, the operation is refused
with `mapping_index_unavailable`. The tool never creates, drops, renames or changes an index (the app creates it at startup; apply_plan's own index calls are the tool's, unchanged).

### Already ACTIVE Arabic in Production
Never touched and never deactivated automatically. If everything in the package is already there and identical (and the mapping is exactly JO + SA), the dry run says
"Nothing to apply" and Apply is a pure no-op: the tool is not called and nothing is written. If any key, value or version would have to be inserted, it is a **conflict**
(customers could see partially transferred text): Apply is unavailable, and at Apply time the plan is rebuilt and refused too. Resolve by hand.

### Concurrency limits
The freeze coordinates with every writer that goes through `T.set_language_countries` (the dashboard's mapping endpoint and add-language). `delete_language` first
disables the language, so it cannot create exposure. A tool that writes the collection directly, bypassing that function, is not stopped by the freeze but is caught by
the second atomic confirmation unless it lands in the microseconds between that confirmation and the status switch.

### Audit of failed sub-steps (V5)
`transfer_set_countries` and `transfer_activate` each write a strict `started` entry first. If anything fails after that entry, the same action now
gets a matching `failed` entry, in addition to the overall `transfer_apply` `failed` entry:
- `transfer_set_countries` / `failed`: details `{error, before}`.
- `transfer_activate` / `failed`: details `{error}`. The existing safety-net rollback (manifest did not show JO + SA) keeps its own entry
  `{rolled_back_to: "draft"}`; it is not written twice.
- `error` is only the error code (for example `mapping_changed`, `activation_refused`) or, for an unexpected exception, the exception class name. No
  exception message, package text or connection string is recorded.
- A failure before a sub-step has written `started` (for example a refused precondition) writes no entry for that sub-step.
- Writing the `failed` entry is best effort. If the audit write itself fails, that problem is swallowed so it cannot hide the real error; the original
  error is still raised to the caller and recorded by the outer `transfer_apply` entry. (The `started` entries stay strict: no strict audit, no write.)

### Mapping-lock error classification (V5)
`services.translations.set_language_countries` writes the mapping with one conditional upsert that does not match a row holding an unexpired
`transfer_freeze`. A frozen row therefore makes the upsert hit the unique index on `lang` and raise `DuplicateKeyError`. The error is now classified
instead of always being reported as a lock:
- The row is read back. Only an actual **unexpired** `transfer_freeze` gives `language_mapping_locked` (409).
- Otherwise the duplicate is a different situation, typically two first-time upserts of the same language racing: the write is **retried once**, and
  then updates the row the other writer just created (no error, one row).
- A duplicate that persists on the retry without a freeze is re-raised unchanged (not labelled a transfer lock). If a freeze appears during the
  retry, it is reported as locked.
- Without a freeze, and for every other language, behaviour is the same as before the transfer feature. An expired freeze never locks and is cleared by the next write.

## Why the mapping comes first (verified, not assumed)
The Flutter app (`origin/main`, 1.1.1+69, `lib/core/l10n/language_availability.dart`) offers a non-English language only where the mapping
explicitly lists the user's country, so an empty mapping offers Arabic nowhere in that build. The backend/dashboard text says an empty mapping
means "no restriction", and older installed app builds could not be inspected, so the transfer never relies on that: Arabic becomes active only
after the mapping is exactly JO + SA. The public strings file (`/translations/{lang}/{track}`) is not country-gated: once active, anyone calling the
API can download the Arabic text; "available" means offered in the app's language chooser for JO and SA.

## Safety
Super Admin (system role) on every endpoint; environment from the server itself; staging-only export, production-only import; the same-database
protection **fails closed** (see below); apply re-plans under a 30-minute database lock whose token is re-verified (and the lock extended) before
every write phase; one apply at a time; uploads are never stored; audit entries (started + outcome) for export, dry run, apply, mapping set and activation
contain hashes and counts only. No connection string is read into or returned by the panel; Staging and Production never connect to each other.

Database identity (V6). Two kinds of one-way identity (SHA-256), never containing credentials or host names in the package:
- **Database identity (primary):** the UUID MongoDB assigned to the existing `translation_languages` collection, read with a read-only `listCollections`
  call filtered to that name. It identifies the database itself, not how a server reaches it, so two separate Railway MongoDB services never share it
  even when their host:port or database name look the same (`database.py` hard-codes the database name `offro_db`; `DB_NAME` is not read by the code).
  Nothing is created or written to obtain it. It is stored in the package as `source_db_id` and is its first/primary `source_fingerprint`.
- **Host identities (fallback):** hash of the host:port list + database name, from the connected client and from the configured address.

Comparison rule: when BOTH the package and this server have a database identity, only that decides: equal = `same_database` (refused, even if the host
differs), different = different databases (allowed, even if host:port matches). When either side lacks it (older package, or the server cannot read the
UUID), the host identities are compared exactly as before (any overlap = `same_database`). If this server has no identity at all, or the package and
the server have no identity of the same kind to compare, the operation is refused (`fingerprint_unavailable`). The transfer tool's own equality check
(`plan_import`, unchanged) receives the same kind of identity on both sides. The dry-run report shows `identity_check`: `database_id` or `host_fallback`.
A package exported before V6 has no database identity: export it again on Staging.

## Endpoints (Super Admin only)
`GET /admin/translations/transfer/status` · `POST .../export` (staging) · `POST .../check` (production, multipart `file`) ·
`POST .../apply` (production, multipart `file`, `confirm`, `package_sha256`).

## Deploy (after approval)
1. Deploy the branch to **Staging** only; open Translations on Staging; the tab appears for the Super Admin. Export; note the SHA-256.
2. Deploy the same code to **Production** (separate approval). No env var, config or schema change. One small collection, `translation_transfer_lock`, exists only during Apply.

## Transfer procedure
1. Staging: Export; keep `transfer.json` private.
2. Production: upload, Run dry run. Check source = staging, target = production, language Arabic, counts, version, existing Production records,
   "Activation and country mapping" and the ordered steps.
3. Conflicts (different draft names/direction/status, a different non-empty mapping, a different existing value/version, an active Arabic with a wrong mapping):
   STOP. Nothing was changed. Fix by hand with explicit approval, then run the dry run again. The existing Production draft is not deleted by this tool.
4. No conflicts: tick the review box, type `TRANSFER ARABIC TO PRODUCTION`, Apply.
5. Verify: Production > Translations shows Arabic active with the published version and countries Jordan, Saudi Arabia; the manifest hash equals Staging's.
6. Delete `transfer.json` everywhere. Remove the feature (below).

## Removal
Delete: `routers/translation_transfer.py`, `services/translation_transfer_panel.py`, `static/js/translation_transfer.js`, `test_translations_transfer_panel.py`,
`test_translations_transfer_panel_ui.py`, this file.
Revert the small edits: `services/translations.py` (`set_language_countries`: restore the plain `update_one({"lang": lang}, ..., upsert=True)`), `server.py` (import + `include_router` line), `static/js/translations.js` (`tabs()`, pane list, `transfer` branch),
`templates/partials/translations.html` (the `trn_pane_transfer` div), `templates/admin_dashboard.html` (the script tag),
`test_translations_dashboard_ui.py` (restore the `return [['overview', ...]]` assertion), `test_translations_transfer.py` (remove the two-file exemption).
Optionally drop the empty `translation_transfer_lock` collection. `transfer_*` audit entries are kept (append-only).
