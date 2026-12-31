# Cloud source verification, 31 December 2026 UTC

Compared 25 backend files against both mounts after newline normalization.
Compared the staged phone and Window assets from the 30 December deployment
with the live files. The manifest excludes the operator config and older cached
assets. Front ends were not rebuilt in this sync. Regenerated the separate
Atlanta overlay from Git LF bytes and matched all five runtime files.

# Praxis phone steps, 10–11 November 2026

This isolated checkout is the reproducible MiniApp/PWA source; backend/ starts at the exact live `/opt/praxisdesk` snapshot (ef536ea), then carries Claude's outcome projection (0a0ce8f) and the phone completion changes. It is not a Hélène release checkout.

Build: `npm ci` and `npm run build` separately in `desk/miniapp` and `desk/mobile`. Reapply the exact installed Fish extension with the project's `praxis/fish_miniapp_patch.py` to each output, preserving PWA manifest identity. Task scripts and receipts are one directory up.

Linux backend validation: separate processes `python -B -m unittest -q test_steps_outcome`, `test_steps_phone_receipts`, `test_praxis_phone`, `test_praxis_controls` from backend/. These total 22 cases. Separate processes preserve fixture environment isolation. The original phone test incorrectly expected the pre-4-Nov no-payload-ref contract; its first failure is retained. The corrected test checks hash references, no inline private payload, authenticated device payload reads, and existing owner-only boundaries.

Browser regressions: `test-entry.ts` bundled as test.js/test.css via the task's build_test.mjs. `browser_steps.test.mjs` runs in the isolated Playwright container with `/work/test-dist` and `/work/browser`: outcomes, last observed exit, running-manifest fallback, tabs and keyboard, refresh preservation, raw JSON result loading, HTML escaping, manual current-turn collapse, transition to history, Forge event grouping/per-action payloads, fullscreen and safe areas.

Actual-data browser QA: task real_browser.mjs, native HttpOnly device cookie, both full built apps, 320/390/820 px, current/previous turns, five trace tabs, real Forge participant actions, Fish and XTTS controls, denied owner config, reopen. Pre-deployment stage mounts agent data read-only and uses an isolated device store. Live postcheck uses a temporary paired device then revokes it.

Limits: recorded handler names are shown when an OS command was not recorded; missing outcomes remain unknown. Worker function schemas and model requests absent from its journal are explicitly marked absent. Actual Telegram fullscreen and physical installed PWA acceptance require the owner's device. No model call or message is sent by validation.

Revision 2: coalesced, bounded HTTP-only Forge snapshots from the locally qualified fdf5b069 change. Active views expire after 1s; inactive/unresolved views after10s. Observed timestamps and all unresolved workers remain intact; payload/events reads stay direct. Five additional tests cover concurrency, bounded storage, scope/cursor isolation, defensive copies, errors, expiry and invalidation. Phone projection retains its authorized SHA refs, without embedding raw payloads. Initial loading survives the separate reviewer response.

Revision 3 (owner correction): turn history precedes a closed Subagents disclosure. Forge reads begin only after opening it and stop on closure; a late response cannot reopen/populate it. History and individual participants toggle independently; manual closure survives refresh and stop/start. The duplicate header Actions dialog/controller was removed; Now is the sole actions view. Eight browser regression groups include delayed reads, keyboard, polling, ordering and disclosure independence. Real MiniApp/PWA checks additionally require no duplicate header button/controller and no roster reads before the explicit open. Backend unchanged; front-only deployment requires no service restart.

Revision 4: the existing runs endpoint supports an exclusive before=run_id cursor. The phone now requests41 to display40 with an honest + marker, then offers More turns until the last page. Older loaded rows survive head polling, IDs deduplicate, retries keep the cursor, and scope/epoch fence delayed replies. Forge completed disclosure is hidden while empty/loading and counts real finished participants instead of an unconditional Recent completed label. Ten browser groups include multi-page exhaustion, new-head insertion, retry, manual-open preservation, scope cancellation and empty/populated Forge archive transitions. Actual-data QA loads a second page beyond40 in both apps. No backend change or service restart.
