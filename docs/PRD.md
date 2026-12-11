# ClassMood AI Product Requirements

This document records the existing prototype and the report/evidence changes approved on 2026-10-14 and 2026-10-19. It does not authorize additional product scope.

## Users and Purpose

Teachers create analysis rounds for a course and room, analyze an uploaded video or a server-connected webcam, and review position-ID behavior estimates, reports, and evidence. These records are not guaranteed anonymous. Reviewers can compare estimated behavior with source footage. These estimates do not establish learning, comprehension, identity, or actual sleep.

## Current Scope

- The approved workflow (2026-12-02) runs the project on the computer used as the server; no hosted deployment is required. Login still uses Supabase Auth. Analysis results, source videos and images stay on that server with cloud archive disabled by default, independently of whether an old server key remains configured. This is not a fully offline application.
- An optional legacy archive requires explicit configuration and a server key. Local mode does not read, write, or fall back to cloud analysis archives. Disabling it does not delete older cloud copies. No automatic expiry or 30-day deletion is included.
- A public Thai Privacy Notice identifies the project administrator as the privacy contact, with name and email placeholders until details are supplied. It does not designate a data controller. The draft discloses local media and exports, authentication/CDN services, and decisions the project must confirm for actual use; it is not a certification of PDPA compliance or consent from the people filmed.
- The footer links to an optional Google Forms usability survey. The form does not request names, emails or uploads. Survey responses are stored separately in Google Forms, and ClassMood does not pass round or account data to the form.
- New authenticated video rounds must use an upload registered to the current account. Knowing a path, upload ID, or permitted directory does not authorize another account's file. Unregistered historical files must be uploaded again for a new round; existing owner-bound historical playback is preserved.
- Owners can manually delete a local round from history after confirming. Delete its report, tracking results, local evidence images and runtime statistics; retain source videos (which may be shared), exported/downloaded files and previous cloud copies. Running or cleanup-required workers must be stopped first. An interrupted SQLite active row without an actual worker is removable. This is not automatic retention.
- Deletion is local-profile only; disable it when legacy cloud archiving is enabled. Failed cleanup stays marked for retry, with report/media access denied until cleanup completes. Deleted IDs cannot restart or reappear from stale statistics.
- Detection uses person pose and phone/screen object context. No face recognition, eyelid analysis, or audio analysis is used.
- IDs apply inside one round and are anchored to positions. They do not establish the same person's identity after a seat swap. A fixed camera is required.
- Users choose a 15-300 second summary interval; the default is 30 seconds. This is separate from per-behavior state confirmation and report qualification.
- Report periods are five minutes. Evidence and raw observations remain available independently of report qualification.
- Video analysis continues on the existing server when navigating to history or another report. A job banner on the rounds/history screen supports returning to running work and reconnecting after browser refresh. Analysis and report views hide this duplicate banner without stopping job tracking; this does not recover workers after a server restart or add a queue.
- New-round creation is blocked in the UI while work is running, uploading/starting, awaiting cleanup after a source error, or its status cannot be verified. Errored sources retain a stop-and-save action until cleanup and terminal saving are verified. Webcam navigation asks the user to stay or stop and save. Explicit video stop retains partial results labelled as stopped before completion.
- If stopping succeeds but saving cannot be verified, keep the round locked with a retry action until its saved status is confirmed completed or cancelled. A missing source alone does not confirm saving, and dismissing the stop dialog does not acknowledge completion.
- Returning to a running round restores its existing source mode, clip name and recording start without a source-change warning or restarting analysis. Bound video details are read-only; an empty browser file input does not mean the uploaded server clip was lost.
- Completion opens the report automatically only in that round's analysis view. Other pages receive a notification without being redirected; the persistent completion notice and report action appear on the rounds/history screen.
- Loading a final report successfully acknowledges its completion notice, so the notice no longer appears when returning to history. The saved report remains in the history table; failed loads and live partial snapshots do not acknowledge completion.
- Live behavior notifications apply only to new alerts for the running round being viewed, not old alerts from that or other rounds. Show at most three popups at a time and suppress identical visible duplicates.

## Approved Report Changes

- Label ID summaries as per-person summaries, retaining the position-based identity limitation.
- New report policy: sleeping requires 120 seconds of observed behavior; other behaviors require 30 seconds. Exclude shorter runs before calculating counts, durations, rates, or splitting periods. Do not reinterpret excluded time as attentive.
- Preserve legacy policies and historical results. The live sleeping posture still has an eight-second state-confirmation threshold and is described as a suspected sleeping posture.
- Hide all-zero behavior columns in web/PDF ID summaries; use a dash for individual zero cells. Preserve complete numeric data in JSON, CSV, and Excel.
- Evidence tables default to server-qualified events, with an opt-in for excluded raw events, ID/behavior filters, and 25-row pagination without a 300-event cutoff. Legacy reports retain their saved results.
- Local video rounds can play original full-frame evidence with an ID reference image. Playback defaults to one observed segment. An optional context mode adds up to three seconds before/after that segment, explicitly labels the context, and never changes report calculations or claims continuous detection across gaps.
- Missing, changed, unbound, cloud-only, webcam, or unsupported video sources have explicit unavailable states. Do not guess old source bindings.
- Do not archive source videos, transcode footage, add models, or record webcams in this increment.

## Demo Preparation

Provide a recording guide and ground-truth table template. Real clips will be supplied later by the project owner. Synthetic tests do not substitute for real validation footage. Never commit runtime clips or infer ground truth from the AI's own predictions.
