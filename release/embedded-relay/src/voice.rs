//! Opt-in voice routes. The caller declares the intended text model, not the
//! dictation or RTC model. This is not evidence of who generated the text.
//! No background task owns a paid request: dropping its handler/body drops the upstream.
use crate::core::{
    account_router::AccountRouter,
    chat_completions::{codex_user_agent, CODEX_ORIGINATOR},
    models::{InputAudioContent, MAX_CHAT_REQUEST_BYTES},
};
use axum::{
    body::Body,
    extract::{rejection::BytesRejection, DefaultBodyLimit, Request, State},
    http::{header, StatusCode},
    middleware::{self, Next},
    response::{IntoResponse, Response},
    routing::post,
    Json, Router,
};
use base64::{engine::general_purpose::STANDARD, Engine};
use bytes::Bytes;
use ring::hmac;
use serde::{de::DeserializeOwned, Deserialize, Serialize};
use serde_json::json;
use std::{convert::Infallible, sync::Arc, time::Duration};

#[cfg(test)]
mod tests;

const JSON_LIMIT: usize = 64 * 1024;
const FRAME_LIMIT: usize = 256 * 1024;
const NDJSON: &str = "application/x-ndjson";
#[cfg(not(test))]
const TRANSCRIBE: &str = "https://chatgpt.com/backend-api/transcribe";

struct Voice {
    accounts: AccountRouter,
    key: String,
    bridge_port: u16,
    local: reqwest::Client,
    dictation: reqwest::Client,
    #[cfg(test)]
    fixture_url: Option<String>,
}

impl Voice {
    fn new(accounts: &AccountRouter, key: String, bridge_port: u16) -> Option<Self> {
        if !(32..=256).contains(&key.len())
            || !key.bytes().all(|b| b.is_ascii_graphic())
            || bridge_port == 0
        {
            return None;
        }
        // Never send the voice key or speech text through an environment/operator proxy.
        let local = reqwest::Client::builder()
            .no_proxy()
            .redirect(reqwest::redirect::Policy::none())
            .connect_timeout(Duration::from_secs(5))
            .build()
            .ok()?;
        // Dictation follows the operator's proxy policy like other provider calls,
        // but must not redirect either the account headers or a recording.
        let dictation = reqwest::Client::builder().redirect(reqwest::redirect::Policy::none());
        #[cfg(test)]
        let dictation = dictation.no_proxy();
        let dictation = dictation.build().ok()?;
        Some(Self {
            accounts: accounts.clone(),
            key,
            bridge_port,
            local,
            dictation,
            #[cfg(test)]
            fixture_url: None,
        })
    }

    fn configured(accounts: &AccountRouter, api_key: &str, relay_port: u16) -> Option<Self> {
        let key = std::env::var("PRAXIS_VOICE_KEY").ok()?;
        let port = match std::env::var("PRAXIS_VOICE_BRIDGE_PORT") {
            Ok(raw) => raw.parse().ok()?,
            Err(std::env::VarError::NotPresent) => 5027,
            Err(_) => return None,
        };
        Self::checked(accounts, key, port, api_key, relay_port)
    }

    fn checked(
        accounts: &AccountRouter,
        key: String,
        bridge_port: u16,
        api_key: &str,
        relay_port: u16,
    ) -> Option<Self> {
        // Use the effective installation key (including a generated key on disk)
        // and actual bound port, not merely RELAY_API_KEY and RELAY_PORT.
        if bridge_port == relay_port || key == api_key {
            return None;
        }
        Self::new(accounts, key, bridge_port)
    }

    fn authenticated(&self, req: &Request) -> bool {
        let mut values = req.headers().get_all(header::AUTHORIZATION).iter();
        let Some(token) = values
            .next()
            .and_then(|v| v.as_bytes().strip_prefix(b"Bearer "))
        else {
            return false;
        };
        // Constant-time verification without a secret-bearing debug header in state.
        let key = hmac::Key::new(hmac::HMAC_SHA256, self.key.as_bytes());
        let expected = hmac::sign(&key, self.key.as_bytes());
        values.next().is_none() && hmac::verify(&key, token, expected.as_ref()).is_ok()
    }
}

pub(super) fn router(accounts: &AccountRouter, api_key: Option<&str>, relay_port: u16) -> Router {
    routes(api_key.and_then(|key| Voice::configured(accounts, key, relay_port)))
}

fn routes(config: Option<Voice>) -> Router {
    let Some(voice) = config else {
        return Router::new()
            .route("/v1/voice/voices", post(disabled))
            .route("/v1/voice/transcribe", post(disabled))
            .route("/v1/voice/speech", post(disabled));
    };
    let voice = Arc::new(voice);
    Router::new()
        .route(
            "/v1/voice/voices",
            post(voices).layer(DefaultBodyLimit::max(1024)),
        )
        .route(
            "/v1/voice/transcribe",
            post(transcribe).layer(DefaultBodyLimit::max(MAX_CHAT_REQUEST_BYTES)),
        )
        .route(
            "/v1/voice/speech",
            post(speech).layer(DefaultBodyLimit::max(32 * 1024)),
        )
        .route_layer(middleware::from_fn_with_state(voice.clone(), auth))
        .with_state(voice)
}

async fn disabled() -> Fault {
    Fault(StatusCode::SERVICE_UNAVAILABLE, "voice_disabled")
}

async fn auth(State(voice): State<Arc<Voice>>, req: Request, next: Next) -> Response {
    // Reject before buffering even a single byte of the clip.
    if !voice.authenticated(&req) {
        return Fault(StatusCode::UNAUTHORIZED, "unauthorized").into_response();
    }
    if req.uri().query().is_some()
        || req.headers().contains_key(header::ORIGIN)
        || req.headers().contains_key(header::CONTENT_ENCODING)
        || !req
            .headers()
            .get(header::CONTENT_TYPE)
            .and_then(|v| v.to_str().ok())
            .is_some_and(|v| mime_is(v, "application/json"))
    {
        return INVALID.into_response();
    }
    let mut res = next.run(req).await;
    res.headers_mut()
        .insert(header::CACHE_CONTROL, "no-store".parse().unwrap());
    res
}

struct Fault(StatusCode, &'static str);
impl IntoResponse for Fault {
    fn into_response(self) -> Response {
        (self.0, Json(json!({"error": self.1}))).into_response()
    }
}
const INVALID: Fault = Fault(StatusCode::BAD_REQUEST, "invalid_request");
const BAD_RESPONSE: Fault = Fault(StatusCode::BAD_GATEWAY, "invalid_voice_response");
const TRANSPORT: Fault = Fault(StatusCode::BAD_GATEWAY, "voice_transport_error");

fn mime_is(value: &str, expected: &str) -> bool {
    value
        .split(';')
        .next()
        .unwrap_or_default()
        .trim()
        .eq_ignore_ascii_case(expected)
}

type Payload = Result<Bytes, BytesRejection>;
fn payload<T: DeserializeOwned>(input: Payload) -> Result<T, Fault> {
    let bytes = input.map_err(|error| Fault(error.status(), "invalid_request"))?;
    // serde structs otherwise accept positional JSON arrays too.
    if !bytes.trim_ascii_start().starts_with(b"{") {
        return Err(INVALID);
    }
    serde_json::from_slice(&bytes).map_err(|_| INVALID)
}

fn allow_model(model: &str) -> Result<(), Fault> {
    match model {
        "gpt-6.2-sol" | "gpt-6.2-astra" | "gpt-6.3-astra" => Ok(()),
        _ => Err(Fault(StatusCode::BAD_REQUEST, "model_not_allowed")),
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Dictation {
    model: String,
    wav: String,
}

#[derive(Deserialize, Serialize)]
struct Transcript {
    text: String,
    #[serde(default, skip_serializing)]
    error: Option<serde::de::IgnoredAny>,
}

async fn bounded_json<T: DeserializeOwned>(mut res: reqwest::Response) -> Result<T, Fault> {
    let mut bytes = Vec::new();
    while let Some(chunk) = res.chunk().await.map_err(|_| TRANSPORT)? {
        if chunk.len() > JSON_LIMIT - bytes.len() {
            return Err(BAD_RESPONSE);
        }
        bytes.extend_from_slice(&chunk);
    }
    if !bytes.trim_ascii_start().starts_with(b"{") {
        return Err(BAD_RESPONSE);
    }
    serde_json::from_slice(&bytes).map_err(|_| BAD_RESPONSE)
}

// A streaming body cannot be replayed automatically on a transport retry.
fn once(req: reqwest::RequestBuilder, bytes: Vec<u8>) -> reqwest::RequestBuilder {
    req.header("content-length", bytes.len())
        .body(reqwest::Body::wrap_stream(futures::stream::once(
            async move { Ok::<_, Infallible>(Bytes::from(bytes)) },
        )))
}

async fn transcribe(
    State(voice): State<Arc<Voice>>,
    body: Payload,
) -> Result<Json<Transcript>, Fault> {
    let request: Dictation = payload(body)?;
    allow_model(&request.model)?;
    let wav = InputAudioContent {
        data: request.wav,
        format: "wav".into(),
    }
    .decode_wav()
    .map_err(|_| Fault(StatusCode::BAD_REQUEST, "invalid_wav"))?;
    // One active lease. Neither a rejected dictation nor a transport failure can
    // switch the active text account or trigger a second submission.
    let lease = voice
        .accounts
        .lease_active()
        .await
        .map_err(|_| Fault(StatusCode::SERVICE_UNAVAILABLE, "subscription_needs_login"))?;
    #[cfg(not(test))]
    let url = TRANSCRIBE;
    #[cfg(test)]
    let url = voice
        .fixture_url
        .as_deref()
        .expect("only a loopback dictation fixture may run during tests");
    // openai/codex cfbdbdcc, backend-client/src/client.rs::transcribe_audio.
    // The dictation endpoint is one level above Relay's /backend-api/codex base.
    let boundary = uuid::Uuid::new_v4();
    let mut data = format!("--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"audio.wav\"\r\nContent-Type: audio/wav\r\n\r\n").into_bytes();
    data.reserve(wav.len() + 64);
    data.extend_from_slice(&wav);
    drop(wav);
    data.extend_from_slice(format!("\r\n--{boundary}--\r\n").as_bytes());
    let req = voice
        .dictation
        .post(url)
        .bearer_auth(&lease.access_token)
        .header("chatgpt-account-id", &lease.account_id)
        .header("originator", CODEX_ORIGINATOR)
        .header("user-agent", codex_user_agent())
        .header(
            "content-type",
            format!("multipart/form-data; boundary={boundary}"),
        )
        .timeout(Duration::from_secs(180));
    let res = once(req, data).send().await.map_err(|_| TRANSPORT)?;
    if res.status().as_u16() != 200 {
        return Err(match res.status().as_u16() {
            429 => Fault(StatusCode::TOO_MANY_REQUESTS, "transcription_rate_limited"),
            401 | 403 => Fault(
                StatusCode::SERVICE_UNAVAILABLE,
                "transcription_unauthorized",
            ),
            _ => Fault(StatusCode::BAD_GATEWAY, "transcription_failed"),
        });
    }
    let transcript: Transcript = bounded_json(res).await?;
    if transcript.error.is_some() || transcript.text.trim().is_empty() {
        return Err(Fault(StatusCode::BAD_GATEWAY, "transcription_failed"));
    }
    Ok(Json(transcript))
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct List {
    model: String,
}
#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Speech {
    model: String,
    voice: String,
    text: String,
}
#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Catalog {
    voices: Vec<String>,
    #[serde(deserialize_with = "Option::deserialize")]
    selected: Option<String>,
}

fn valid_voice(name: &str) -> bool {
    name.len() <= 64
        && name.as_bytes().first().is_some_and(u8::is_ascii_lowercase)
        && name
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || matches!(b, b'_' | b'-'))
}

fn bridge_code(code: &str) -> &'static str {
    const SAFE: &[&str] = &[
        "unauthorized",
        "invalid_request",
        "model_not_allowed",
        "voice_not_selected",
        "voice_unavailable",
        "bridge_busy",
        "bridge_timeout",
        "codex_unavailable",
        "chatgpt_required",
        "realtime_error",
        "transcript_mismatch",
        "audio_missing",
    ];
    SAFE.iter()
        .copied()
        .find(|&allowed| code == allowed)
        .unwrap_or("bridge_error")
}

async fn bridge(
    voice: &Voice,
    operation: &str,
    body: &impl Serialize,
) -> Result<reqwest::Response, Fault> {
    let url = format!(
        "http://127.0.0.1:{}/v1/voice/{operation}",
        voice.bridge_port
    );
    let req = voice
        .local
        .post(url)
        .bearer_auth(&voice.key)
        .header("content-type", "application/json")
        .timeout(Duration::from_secs(if operation == "speech" {
            330
        } else {
            60
        }));
    let res = once(req, serde_json::to_vec(body).map_err(|_| INVALID)?)
        .send()
        .await
        .map_err(|_| Fault(StatusCode::BAD_GATEWAY, "bridge_unavailable"))?;
    if res.status().as_u16() != 200 {
        #[derive(Deserialize)]
        struct Error {
            error: String,
        }
        let status = match res.status().as_u16() {
            400 => StatusCode::BAD_REQUEST,
            409 => StatusCode::CONFLICT,
            422 => StatusCode::UNPROCESSABLE_ENTITY,
            429 => StatusCode::TOO_MANY_REQUESTS,
            503 => StatusCode::SERVICE_UNAVAILABLE,
            504 => StatusCode::GATEWAY_TIMEOUT,
            _ => StatusCode::BAD_GATEWAY,
        };
        let code = bounded_json::<Error>(res)
            .await
            .map(|e| bridge_code(&e.error))
            .unwrap_or("bridge_error");
        return Err(Fault(status, code));
    }
    let expected = if operation == "speech" {
        NDJSON
    } else {
        "application/json"
    };
    if !res
        .headers()
        .get("content-type")
        .and_then(|ct| ct.to_str().ok())
        .is_some_and(|ct| mime_is(ct, expected))
    {
        return Err(BAD_RESPONSE);
    }
    Ok(res)
}

async fn voices(State(voice): State<Arc<Voice>>, body: Payload) -> Result<Json<Catalog>, Fault> {
    let request: List = payload(body)?;
    allow_model(&request.model)?;
    let res = bridge(&voice, "voices", &request).await?;
    let catalog: Catalog = bounded_json(res).await?;
    let mut seen = std::collections::HashSet::new();
    if !catalog
        .voices
        .iter()
        .all(|id| valid_voice(id) && seen.insert(id))
        || catalog
            .selected
            .as_ref()
            .is_some_and(|id| !catalog.voices.contains(id))
    {
        return Err(BAD_RESPONSE);
    }
    Ok(Json(catalog))
}

#[derive(Deserialize, Serialize)]
#[serde(tag = "type", rename_all = "lowercase", deny_unknown_fields)]
enum Frame {
    Audio { pcm: String },
    Error { error: String },
    Done {},
}

fn parse_frame(line: &[u8]) -> Option<Frame> {
    let mut frame: Frame = serde_json::from_slice(line).ok()?;
    match &mut frame {
        Frame::Audio { pcm } => {
            let raw = STANDARD.decode(pcm.as_bytes()).ok()?;
            if raw.is_empty() || !raw.len().is_multiple_of(2) {
                return None;
            }
        }
        Frame::Error { error } => *error = bridge_code(error).to_owned(),
        Frame::Done {} => (),
    }
    Some(frame)
}

async fn speech(State(voice): State<Arc<Voice>>, body: Payload) -> Result<Response, Fault> {
    let request: Speech = payload(body)?;
    allow_model(&request.model)?;
    if !valid_voice(&request.voice)
        || request.text.trim().is_empty()
        || request.text.len() > 3000
        || request.text.contains('\0')
    {
        return Err(INVALID);
    }
    let mut res = bridge(&voice, "speech", &request).await?;
    // Parse incrementally across arbitrary HTTP chunks. Re-encode only known fields;
    // a broken transport, invalid frame or EOF without a terminal is never success.
    let stream = async_stream::stream! {
        let mut line = Vec::new();
        let mut done = false;
        let mut heard = false;
        'chunks: loop {
            let chunk = match res.chunk().await {
                Ok(None) if done && heard => {
                    yield Ok::<_, Infallible>(Bytes::from_static(b"{\"type\":\"done\"}\n"));
                    return;
                }
                Ok(Some(chunk)) if !done => chunk,
                _ => break,
            };
            for part in chunk.split_inclusive(|&byte| byte == b'\n') {
                if done || part.len() > FRAME_LIMIT - line.len() { break 'chunks; }
                line.extend_from_slice(part);
                if !line.ends_with(b"\n") { continue; }
                let Some(frame) = parse_frame(&line) else { break 'chunks };
                line.clear();
                if matches!(frame, Frame::Done {}) { done = true; continue; }
                let terminal = matches!(frame, Frame::Error { .. });
                heard |= !terminal;
                let Ok(mut safe) = serde_json::to_vec(&frame) else { break 'chunks };
                safe.push(b'\n');
                yield Ok::<_, Infallible>(Bytes::from(safe));
                if terminal { return; }
            }
        }
        yield Ok(Bytes::from_static(b"{\"type\":\"error\",\"error\":\"bridge_stream_failed\"}\n"));
    };
    Ok(([(header::CONTENT_TYPE, NDJSON)], Body::from_stream(stream)).into_response())
}
