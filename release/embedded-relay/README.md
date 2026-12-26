# Hélène headless relay

This edition builds [Praxis Relay 1.4.2](https://github.com/josephsteuerjr/praxis-relay/releases/tag/v1.4.2) from commit
`863b7bfd1ee8f408ff2d88d02c3b7f636af33c40` with the edition's SOCKS support, network diagnostics,
generation telemetry and local media checks. Hélène owns installation and updates.

A user message may carry one mono PCM16 WAV at 16 kHz, up to 600 seconds, alongside
images. The built-in video-read client can request frame windows from local media.
It uses FFmpeg and FFprobe. The operator selects a model and the relay connection.

Run `cargo test --lib --locked` and `cargo build --release --locked` in this directory.
The command `praxis-relay-headless check-media` checks one Chat Completions JSON
request from stdin without sending its content anywhere. The packaged
BUILD-PASSPORT.json binds the source archive to the executable.
See LICENSE, LICENSE-APACHE and NOTICE for distribution terms.
