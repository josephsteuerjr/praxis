# Matrix text pilot

By default Matrix is a read-only local history viewer. The optional runner can
answer text in **one already joined, invitation-only, unencrypted room**. It
never logs in, accepts invitations, joins, verifies devices or decrypts messages.
The sender list decides whose messages can start a turn. Everyone in the room
can see a reply. Use a dedicated non-admin account in a room whose membership
you trust. The client connects directly over HTTPS, without HTTP redirects,
application proxies or automatic discovery. It requests offline presence.

## Enable one profile

1. Configure the profile's voice model. Each eligible text can cause a billed
   model request. Its provider sees the sender ID, event ID, message and recent
   conversation from this room. Get the participants' consent first.
2. With the runner stopped, create `<data>/memory/.control/matrix-pilot.json`
   in that profile's **data tree**. Restrict the file to the runner's account
   before adding a token (POSIX: owner and `0600`; on Windows set an equivalent
   private ACL). Keep backups private: a backup of `memory` includes this file.
   Never paste the token in a conversation or add this file to source control.
3. Use the exact absolute path of that profile's `helene.json` in the runner's
   filesystem. Forward slashes also work on Windows, for example
   `C:/Users/example/Helene/helene.json`. On a server use the path **inside**
   the runtime. The settings and identity below are examples; replace each.

```json
{
  "enabled": true,
  "profile": "/home/example/Helene/helene.json",
  "homeserver": "https://matrix.example.org",
  "user_id": "@helene:example.org",
  "device_id": "AGENTDEVICE",
  "room_id": "!private:example.org",
  "allowed_senders": ["@alice:example.org"],
  "access_token": "REPLACE-WITH-A-PRIVATE-DEVICE-TOKEN"
}
```

4. Restart just that profile. Check Settings → Connections → Matrix in the
   desktop owner window. The initial sync imports history without prompting the
   model. Confirm the last sync time and send a **new** plain text message from
   an allowed account. The phone and manual composer remain read-only.

To disable, remove the file or set `enabled` to `false` and restart. Revoke
the token at the homeserver when retiring a device. Editing the file stops the
current pilot; restart to apply changes. Never run two copies of a profile or
restore an old backup with an active token. A clone with the same path and
credentials could read or send as the same account.

## Boundaries and recovery

The pilot uses the configured voice model with an isolated room conversation,
not the owner frame. It offers only `reply` and `stay_silent`. The sender
cannot control Hélène, read local files, launch tools or route a reply to a
different room. A plain final draft is never delivered implicitly. It has no
file transfers, typing indicators, read receipts or parallel conversations.
Threads need a known parent in local history. Edits, backfilled history, the
account's own echoes and non-text events do not start turns. If an event is
edited or redacted before its turn, the pending turn is withheld. There is no
promise to retract data already seen by a provider or sent to Matrix.

The runner checks the account and room on each sync and again before sending.
Freezing the room or pausing the agent invalidates previous queued work; the
next sync establishes a fresh history boundary. A claimed model turn is never
run a second time. What happens to its prepared reply depends on where the
interruption occurred:

* Before the final write marker (including a failed room check or TLS connect),
  the same reply can continue after restart. Permissions, source and destination
  must still match. No second model call is needed.
* A confirmed Matrix rate-limit rejection (HTTP 429, `M_LIMIT_EXCEEDED`) keeps
  the exact transaction and body. The delay survives restart: at least 30 seconds,
  or longer if specified by `retry_after_ms` or a numeric `Retry-After` header.
  A conflicting or unrecognized response is not sufficient to retry.
* A distinct event ID in a successful PUT response confirms delivery. The reply
  appears once in local history even before the echo. Its local confirmation time
  is replaced by the server timestamp on sync.
* A timeout or crash after the marker is **not** permission to resend, even if
  the connection may have failed before the server received any bytes. A later
  sync from the same device can confirm an uncertain send without writing again:
  the account, room, settings, source, transaction ID in `unsigned.transaction_id`,
  exact text and reply/thread relation must match the recorded attempt. Matching
  text alone never confirms delivery. The server might not provide that ID;
  uncertain sends predating the protected attempt record also remain unresolved.

Check the conversation before asking again. The unconfirmed count covers the
whole profile, including held work from earlier configurations. The protected
queue is in `memory/.control/matrix-pilot.sqlite3`;
`memory/.state/matrix-edition.sqlite3` holds the local projection and transaction
receipts. Do not edit these files or restore them independently.
If the room is encrypted, public, not joined, or its state cannot be verified,
the runner suspends polling and backs off. The owner settings snapshot shows
the last sync, not a guarantee of a live session. A malformed profile can
prevent startup before the first connection; consult the runner log for
`Matrix unavailable`. This pilot does not provide a remote login UI.
