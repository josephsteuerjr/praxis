# Hélène headless relay

This edition builds on [Praxis Relay 1.6.0](https://github.com/josephsteuerjr/praxis-relay/releases/tag/v1.6.0),
commit `d50169b610e0243ce8b61961038603fed6f4bdf0`, with Hélène's SOCKS support,
network diagnostics, generation telemetry and local media checks. Hélène owns
installation and updates, not the standalone Relay updater.

`/v1/models` keeps the original Codex windows. `context_length` and
`meta.n_ctx_train` give their largest positive value, not just the default.
Voice is optional: set a separate `PRAXIS_VOICE_KEY` and, for synthesis, run
the local bridge at `PRAXIS_VOICE_BRIDGE_PORT`. These server-to-server routes
accept a declared model; that declaration does not prove authorship.

The edition adapts Praxis's provider receipts and per-attempt model tracking.
Only a validated final `stop` or `tool_calls` with consistent upstream evidence
carries `relay_served_model`. A provisional event, a requested model or a failed
attempt is not that evidence. Hosted searches yield bounded metadata, never
local tool calls. A provider output limit finishes as `length`, not a replay.
The public Chat defaults and service tier API still apply.
As in upstream Relay, the Chat `max_tokens` setting does not enforce an
upstream generation budget: this edition does **not** send `max_output_tokens`
on every Codex request. Acceptance of that parameter has not been verified
for this route. Explicit output-limit responses are still honored.

A user message may carry one mono PCM16 WAV at 16 kHz, up to 600 seconds, alongside
images. The built-in video-read client can request frame windows from local media.
It uses FFmpeg and FFprobe. The operator selects a model and the relay connection.

Run `cargo test --lib --locked` and `cargo build --release --locked` in this directory.
The command `praxis-relay-headless check-media` checks one Chat Completions JSON
request from stdin without sending its content anywhere. The packaged
BUILD-PASSPORT.json binds the source archive to the executable.
See LICENSE, LICENSE-APACHE and NOTICE for distribution terms.
