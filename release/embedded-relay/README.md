# Hélène headless relay

This is the bundled Hélène variant of Praxis Relay 1.2.0 from 0b6addc959490e5c68c4d07fe0be1691faaf90b1.
It accepts one PCM16 mono WAV at 16 kHz, up to 30 seconds, within a user message.
It rejects incomplete or failed completion envelopes. Authentication, model discovery
and upstream version negotiation use the original relay. The standalone release is separate.

Run `cargo test --lib --locked` and `cargo build --release --locked` in this directory.
The command `praxis-relay-headless check-media` accepts a single Chat Completions
request on stdin and prints the translated media types without sending the request.
The packaged BUILD-PASSPORT.json binds this source archive to the executable.
See LICENSE, LICENSE-APACHE and NOTICE for distribution terms.
