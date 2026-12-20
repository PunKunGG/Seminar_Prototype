# ClassMood AI Architecture

## Existing Boundaries

Explicit `CLASSMOOD_AUTH_MODE=local` uses a single local account with a stable owner ID and password hash. Runtime data is confined to `backend/local_data/`; this profile ignores root `.env` and Supabase keys. No report migration or changes to old data occur. Password reset revokes sessions. Existing installations retain their default configuration.

`GET /api/config` exposes `auth.enabled` and `auth.mode` (`local`, `supabase`, or `disabled`). Consumers also accept older responses containing only `enabled`, interpreting true as Supabase and false as disabled.

- `backend/server.py` is a Flask application serving the dashboard and authenticated APIs. OpenCV reads local files or server-connected webcams. YOLO pose/object inference and session tracking run on the server.
- `dashboard/` uses HTML, CSS, and JavaScript without a frontend framework. Native dialogs present small evidence tools; reports are separate views. Browser-side exporters produce PDF, CSV, and Excel.
- SQLite stores rounds, tracks, behavior events, observed-segment JSON, time buckets, and image metadata. A local evidence store owns JPEG files. Runtime data and uploaded videos are ignored by Git.
- Pose-derived portraits exclude masked `(0, 0)` and out-of-frame keypoints, even when confidence is above threshold. Insufficient head/shoulder geometry retains the original person image; this does not add facial detection or alter behavior classification.
- Supabase verifies login only in the legacy Supabase profile. `CLASSMOOD_ARCHIVE_ENABLED` defaults to false and only takes effect in that profile with valid Auth and server-key settings. The local authentication profile does not contact Supabase. Existing cloud copies are not deleted; the dashboard still uses external CDNs. Server credentials never reach the browser.

## Login Session Lifetime

Each browser has an independent login session. SQLite tracks the last foreground entry or real input; automatic token refresh and polling do not extend the seven-day idle window. Legacy Supabase exchanges can renew their 55-minute cookie without renewing inactivity. Local login uses a separate HttpOnly cookie, refreshed only when the server records qualifying activity; Flask enforces the deadline independently of the cookie's lifetime. Same-origin `POST /api/auth/activity` records qualifying activity. Expiry does not stop server analysis workers.

In local mode, the CLI and Flask serialize password reset with upload and round mutations using a lock file under the new runtime directory. Requests waiting for the lock check their session again before writing. The password update and revocation of existing sessions commit together in SQLite.

Auth metadata is separate from report retention. No Supabase Free plan, cloud archive or report configuration change is required.

## Local Privacy and Source Authorization

The two optional usability forms are plain external footer links. The browser does not load or embed Google Forms until the user opens a link, and no account, round ID, report or media is passed to it. Submitted answers, including the organizer-issued code for matching responses, are stored separately by Google Forms, not by the analysis server. The app does not generate codes or retrieve answers.

The workflow uses the installed computer as its server. It adds no hosted infrastructure, dependency, retention worker or automatic deletion. The public `privacy.html` draft reads `/api/config.storage` and auth mode without exposing server paths or secrets. Deployers must identify the controller and publish a working contact, and confirm legal basis, retention and request handling before actual use; local storage alone does not establish compliance.

An additive SQLite `video_uploads` table stores a random upload ID, owner, canonical case-normalized path key, original file identity and creation time. Upload creation uses exclusive file creation and records ownership before returning success. Failed registration removes only the newly created upload. Source admission checks ownership and the original file identity before opening capture. Browser upload starts include the additive `upload_id`; older clients using `source` alone remain supported only when that canonical path belongs to the same account. Unregistered files cannot be claimed by an authenticated caller, including when unrestricted paths are configured. Existing per-round source bindings remain usable by their owners without rewriting historical records.

Round IDs are validated without trimming or truncation. SQLite serializes owner validation and upsert using `BEGIN IMMEDIATE`, and an existing owner cannot be changed. Source starts and explicit stops use the same lock, separately from runtime state locks. DELETE rechecks the persisted owner inside that lock, including after waiting for a concurrent first start; unknown or foreign rounds return 404. This prevents another owner's work from being stopped by an earlier unowned request. No-auth mode permits private APIs only from loopback even if remote source-control configuration is enabled. Image responses require known local ownership and use no-store headers; an orphan JPEG cannot be served to an authenticated caller merely because it exists on disk.

## Manual Round Deletion

`DELETE /api/sessions/<session_id>` checks ownership again inside the source start/stop lock. It refuses live sources, inference locks, background threads and detached workers still surviving a stop timeout (409), and unknown/foreign IDs (404). An SQLite active flag alone does not block removal. Cloud archive mode blocks this local-only operation, rather than implying deletion of remote copies.

An additive `manual_session_deletions` SQLite journal stores hashed round/owner keys, pending/complete state and creation time. It is separate from an older retention draft's incompatible `session_deletions` table. Initialization copies records only from the prior manual-delete schema (identified by its `owner_key` field), without removing old tables or running retention cleanup. Existing manual pending/complete records survive repeated initialization without overwriting newer state. Record intent before file cleanup; deny report/media/source access and ID reuse once intent exists. Clear only the canonical evidence directory for that round, never an alias, source clip or exported file. Remove its runtime projections and persist statistics atomically; only then cascade-delete SQLite results and mark complete. Pending cleanup stays in owner history for explicit retry; no automatic deletion worker is added. `stats.json` loading/saving excludes journaled IDs after a crash. History still uses batched queries, with deletion state joined into metadata.

The browser invalidates older history requests and suppresses stale source snapshots for deleted IDs. A successful deletion removes matching browser jobs and selection without interrupting another round. Account lock clears deletion UI state. A source video may remain referenced by another round and is deliberately never removed by this endpoint.

Request-driven inference reserves its per-source lock under the same start/delete gate before computation. Deletion cannot miss a newly admitted inference lock; a stop preserves any still-held lock. Cache writes also check the deletion journal, so an older request cannot repopulate a deleted round.

## Report Policies

Persist the policy with each round. Legacy rounds remain unchanged. Policy v2 qualifies all behaviors at 30 observed seconds. Policy v3 adds a sleeping override of 120 seconds while retaining 30 seconds for other behaviors. Both policies retain persistent position tracking and observed-segment recording.

Qualification precedes five-minute allocation; attentive and hand-raised qualified time form the attention numerator. History listing uses a single owner-scoped SQL aggregate, not per-round full reports. Python qualification and the SQLite aggregate must use the same per-behavior thresholds.

## Analysis Job Lifecycle

`dashboard/analysis-jobs.js` owns the browser's job registry independently of the displayed route. It discovers owner-scoped live sources through existing `/api/sources` and joins the existing session metadata; SQLite `active` status alone never restores a worker. One non-overlapping one-second poll continues across views. Background views detach streams and stop chart/live-feed polling without DELETE. Reconnection attaches to the running source without POST or tracker reset. A missing live source is interrupted, not silently restarted; a failed status request preserves the job and blocks new creation.

Sources reporting an error remain cleanup-required, including inactive errors discovered after reconnecting. Keep their explicit stop action and block new source starts until DELETE and terminal saved metadata are verified. Do not acknowledge such jobs from a report snapshot. Starting a new round may prune acknowledged terminal jobs only; unread terminal notices remain available.

An explicit stop attempt moves the browser job to `stop_pending` before sending DELETE. Keep that state across failed or active/missing session verification and subsequent source polls, even if the source disappears, errors, or reports ended. Only a fresh successful `/api/sessions` verification of `completed` or `cancelled` releases the stop lock. Cancelling the retry dialog does not clear it; the retry action repeats the existing stop-and-verify flow. Ordinary source disappearance without an explicit stop attempt still becomes interrupted.

Uploads and source starts retain a snapshot of their original round and an authentication-generation token. Route changes cannot retarget a late response. Account lock or a changed application user clears jobs, view data, timers and notices before revealing the new account, without stopping server video work. Completion navigation is limited to the corresponding foreground analysis. Explicit stop uses the existing DELETE API and verifies terminal saved metadata before allowing navigation. Webcam navigation is guarded by a native confirmation dialog, including hash/Back navigation. This adds no server worker service, persistence schema, endpoint, cloud queue, or durable restart recovery.

Apply the initial route only when the application transitions from locked to ready. Same-account auth refreshes may refresh history and job data without reapplying the route, dismissing dialogs, resetting focus, or reloading the current report. Ignore initialization responses from an older authentication generation.

Restoration renders the source mode separately from the guarded user command for changing sources. Job metadata supplies the recording start and source label, with the live source as a filename fallback; display only the basename, not a server filesystem path. A bound video's source details replace the upload form, and source inputs are disabled during uploads/starts or once bound. Never repopulate a file input or re-upload footage to reconnect.

Successful final-report rendering acknowledges terminal job notices in the browser registry without deleting the job or report. A live report snapshot cannot consume a later completion notice. Alert polling uses the existing owner-scoped `/api/alerts?since_id=...` API: establish a latest-ID baseline on each foreground watch, then display only newer alerts matching that round's `lab_id`. Serialize requests and reject responses from an old view, source or authentication generation. Stop polling and remove round-scoped popups on leaving analysis; do not replay the offscreen backlog on return. This adds no alert endpoint or persistence schema.

## Local Video Evidence

Persist the source reference and file identity in SQLite only when a new video round starts. Keep these fields out of public metadata, normalized Supabase records, and report JSON. Validate real paths against configured video roots unless `CLASSMOOD_ALLOW_ANY_VIDEO_PATH` explicitly permits unrestricted local paths. Always check the persisted source binding, file identity, and ownership each time footage is requested, regardless of that setting.

Source admission resolves both the input path and configured roots before checking containment, then passes that canonical path to capture and binding. A symlink escaping an allowed root is rejected before analysis starts unless unrestricted paths are explicitly enabled. In-root aliases and symlinked roots use the same real-path validation as evidence playback.

`GET /api/sessions/<session_id>/video` serves the owner's original file with HTTP Range support and private/no-store headers. Auth-disabled operation retains local access restrictions. It must never accept a client-provided filesystem path.

Report responses include additive `video_evidence` availability information and a session-scoped URL when available. Recompute this information for local and archived reports at request time. Cloud-only reports remain readable but cannot obtain unbound local footage.

When the local round row is absent, use the archived source context for the unavailable reason: `webcam` for webcam footage that was not recorded, otherwise `cloud_only` for an archived report whose original footage is not present locally. Reserve `unbound` for local rounds without a persisted source binding; do not infer past binding history from an absent local row.

The evidence table and player retain raw events independently of qualified report totals. Default table membership comes from `qualified_analysis.events`, keyed by track ID and event index; excluded raw events remain opt-in. Filters and client-side pagination preserve raw event indexes so media actions cannot select the wrong event. They never alter report JSON or exports.

The browser uses numeric offsets from `observed_segments`. It plays one selected observed segment, or an explicit context window extending up to three seconds on each side, clamped to finite media duration. The selected observed bounds remain unchanged and context is labelled separately, including before/during/after playback status. It stops at the selected playback end, never automatically crosses to another observed segment, and does not rerun inference. Segments starting outside the media cannot play. No video is embedded in exports or uploaded to Supabase. Unsupported codecs are surfaced without automatic transcoding.

Playback boundary enforcement waits for pending seeks to settle and tolerates media-clock rounding (at most 50ms, reduced for short segments). This prevents repeated seeks at fractional segment starts without rounding or changing stored report offsets. Metadata/duration updates refresh bounds without rewinding an already positioned player; explicit mode/segment changes still pause and seek to the selected start.

## Compatibility

Use additive SQLite migration only, no Supabase schema change or new dependency. Store v3 report thresholds in the existing policy/report JSON. Existing endpoints remain compatible. Authorization and owner isolation apply independently to each media request.
## Docker Local Profile

The approved Compose contract uses `name: classmood-local` and a single `app` service on Docker Desktop Linux amd64, Engine >=28. A single loopback Flask endpoint and TCP relay preserve Host and Origin for the owner guard. Publish only to `127.0.0.1`; `CLASSMOOD_DOCKER_PORT` defaults to 8088 and can be set in `docker/compose.env` or the shell. Compose commands explicitly use `--env-file docker/compose.env`, not the root `.env`.

Both official versioned model files, `backend/yolov8s-pose.pt` and `backend/yolov8n.pt`, are required as read-only mounts. Runtime must not download models or fall back to other weights. The project-scoped named volume `local-data` persists local accounts and reports across stop/down without `-v`. No native account or report migration, native Docker camera access, or Supabase integration is included. Native operation remains unchanged; CDN and Forms traffic remains external.

### Browser capture contract

`GET /api/config` exposes `sources.webcam_enabled` for native devices and `sources.browser_camera_enabled` for browser capture. With local authentication, POST `/api/sources/<session>/<cam>` with `capture_transport: "browser"` and existing round metadata; no `source` is required. Success includes `ok`, `source_type: "webcam"`, `capture_transport: "browser"`, an opaque `capture_id`, and `frame_max_fps: 5`. Status and source lists include source type and transport, not the capture ID.

POST binary JPEG frames to `/api/sources/<session>/<cam>/frames` with `Content-Type: image/jpeg`, `X-ClassMood-Capture` set to the capture ID and `X-ClassMood-Frame-Sequence` set to a positive integer. Use the same authentication as other APIs. Preserve aspect ratio; each dimension is at most 1280 and total pixels at most 921600, with a 2 MiB body limit. Responses: 202 accepted, 400 malformed, 401 expired or missing login, 404 missing or unowned round, 413 oversize, 429 too fast or busy, 403 origin or producer mismatch, 409 ended, stale generation or duplicate. Existing DELETE stops capture. A server-wide ingress lock bounds concurrent JPEG readers across capture generations; stopping the camera releases a pending socket read.

The server uses monotonic receive timing without gap credit. Capture times out 10 seconds after the last accepted frame, with 10 seconds of initial grace. Refresh or disconnect does not resume capture. Reports use webcam type without full webcam video evidence.
