# Channel turns in the common Hélène runner

Telegram is optional. Enabling [Matrix](MATRIX_PILOT.md), [mail import or scheduled delivery](MAIL_PILOT.md) is a separate decision. No Matrix, mail or Telegram account is required for the local window.

## Telegram delivery and restart

An admitted Telegram message from a group, topic or known correspondent can now carry its answer through a restart. The runner seals the originating message, account, sender, profile and room-policy revision in the immutable run snapshot. It rechecks the current account, both the live and saved sender policy, the room freeze revision, the delivery plan and run controls before transport. The owner's private chat keeps its own binding. A window note addressed to a Telegram group is not a Telegram update. Neither it nor a legacy group turn without that snapshot grants a new background send.

The boundary saves the answer as individual parts before sending. A confirmed prefix is skipped on recovery. An unknown acceptance is not permission to repeat it. In this case a system notice in the default owner window gives the confirmed count, the first Telegram message ID and the next unconfirmed part; it does not reproduce the text or recipient. Check the actual conversation before deciding to send anything again. A file in the same plan waits for all text parts. A permanent refusal is not an acceptance. Freezing and then unfreezing the room does **not** authorize old unfinished group replies. No change here attempts to retract something already sent or to replay a model tool call.

Direct Telegram replies use at most 4096 UTF-16 units per request on both transports. Splitting preserves paragraph separators; only the first part quotes the selected message, and every part targets the selected topic. Persisted boundary plans keep their original parts. If a previous direct-send receipt uses different boundaries for the same key, the transport refuses reuse instead of silently sending the same text again.

## Scheduling

The common runner handles one new window note, then a bounded Telegram slice (owner DM, priority head, oldest room, without duplicates), then the optional Matrix decision and background work. Arrivals while a turn is executing cannot keep extending the same slice. This is a bound on turns, **not seconds**: the currently running operation, input preparation and recovery of earlier window notes may take time. `telegram queue_ms` in the engine log measures the wait to the start of handling a queued room. `turn input_age_ms` separately measures the age of the selected input.

After a window note or Telegram slice the runner checks the queues again without the idle poll delay. Telegram maintenance and per-room selection walk independent bounded pages up to an observed tail, then revisit the head. They advance by the last inspected record even if the byte limit shortened a page. Recovery of interrupted window notes also advances past pending pages. These positions are in memory; a restart scans the outstanding records again. Scanning alone never acknowledges an input.

Set `PRAXIS_NIGHT_HANDOVER` in the runner environment (or under `env` in `helene.json`) and restart to allow one chat opportunity between completed maintenance stages. In the two memory audits, each saved compact or contradiction verdict is a boundary too. A message arriving during the first audit call can therefore be handled before the second, without waiting for the rest of the dossiers.

* `off` (default): do not lend the night cycle to chat.
* `owner`: take one window note, or the owner's private Telegram conversation.
* `dm`: also allow other admitted Telegram DMs.
* `addressed`: also allow addressed Telegram conversations.
* `ask`: for the same audience as `addressed`, let the configured voice choose `TAKE` or `STAY`. This is the **only** mode that requests additional model decisions. For predictable priority without those extra costs use `owner`, `dm` or `addressed`.

If both queues stay busy, the window goes first and alternates with Telegram. At night Telegram takes the oldest eligible room by arrival, regardless of priority promotions. A stale or failed reservation may use up a stage without a reply; the normal daytime slice resumes after maintenance. This does not bypass sender, pause or admission controls. No second conversation worker starts. The same night stack continues after the chat, with its own context and language. Usage reported across the interval includes conversations and any choices. A stop, pause or requested restart interrupts at a boundary; it does not promise that a running operation can be interrupted safely or that its state will survive a process exit. The independent hourly reflection switch is unchanged.

`ask` sends only the stage name, source category and waiting time, without message contents, names or tools. No nomination means no decision request. Limit: one request per opportunity, up to 12 per scheduled night, each requesting `max_tokens=128`, no application retry or fallback. The ordinary chat, if admitted, costs extra as usual. The runner stops waiting for a decision after about 12 seconds; an outstanding request may still finish and incur charges but its answer cannot start a chat. An exception ends further decision requests for this cycle. An invalid vote or `STAY` leaves the input in the ordinary queue. The same note or Telegram queue entry is not put to another vote in this cycle. A still-waiting deferred window note holds newer notes to the same room. `TAKE` is for the nominated original only; a different message cannot replace it. Ordinary late input and checkpoint rules still apply once the turn starts.

The engine log separates `night_stage work_ms` (work since the last return to maintenance) from `offer_ms` (inspection, possible vote and borrowed turn). `reserved` is not a receipt for delivery. `night_choice` gives the decision or error class and elapsed time without the model's raw output. `desk/tests/t_night_wave5.py` checks the boundary under a synthetic mid-audit arrival and a subsequent interruption, including the two saved verdicts and the cancelled step receipt.

## Speech and video

Restart can resume an admitted built-in local XTTS job after its privacy check, for a completed turn in the same existing owner window. Saved audio is checked before reuse. Paid synthesis, a custom reference file, Telegram destinations or uncertain delivery do not automatically retry. `h.video_read` now returns the coverage of the actual samples and the audio status alongside the model answer. An overview is not continuous observation of every frame.
