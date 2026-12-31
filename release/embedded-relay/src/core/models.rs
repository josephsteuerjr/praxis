use std::fmt;

use base64::Engine;
use serde::{Deserialize, Serialize};
use url::Url;

/// The static safety net: what the relay serves when the backend's own model
/// catalog cannot be read (see `core::catalog`).
///
/// This is no longer the source of truth. `/v1/models` and the request
/// validator both read the live catalog (`GET backend-api/codex/models`), which
/// is why a model released tomorrow needs no edit here. The list still matters
/// for the first request after a cold start with the backend unreachable, so
/// keep it honest: real slugs the backend serves today, nothing speculative.
// Codex backend exposes 5.6 as three explicit variants. Keep the generic
// `gpt-5.6` alias out: the isolated canary rejects it even when these three
// identifiers succeed -- and the bare `gpt-6` alias stays out by the same
// reasoning. `gpt-6-astra` (2026-09-03) is served with a client version >=
// 0.153.0 and is the identifier OpenAI published.
pub const FALLBACK_MODELS: &[&str] = &[
    "gpt-6-astra",
    "gpt-6.3-astra",
    "gpt-5.6-sol",
    "gpt-5.6-terra",
    "gpt-5.6-luna",
    "gpt-5.5",
    "gpt-5.4",
    "gpt-5.4-mini",
    // GPT-5.3-Codex-Spark: Cerebras-served, >1000 tok/s, 128k, text-only.
    // Its quota is a SEPARATE bucket in additional_rate_limits, so it survives
    // the main allowance running out.  Sibling gpt-5.3-codex listed alongside;
    // an unavailable slug fails loudly upstream rather than silently here.
    "gpt-5.3-codex-spark",
];

/// The largest JSON body accepted by the Chat Completions endpoint.
///
/// A 20 MiB image expands to roughly 26.7 MiB when base64 encoded, so 32 MiB
/// leaves room for the surrounding JSON while still bounding relay memory use.
pub const MAX_CHAT_REQUEST_BYTES: usize = 32 * 1024 * 1024;

/// One canonical WAV, with or without video frames. All parts, including the
/// Base64 expansion of the WAV, still share the same JSON body limit.
pub const MAX_AUDIO_SECONDS: usize = 600;
const MAX_WAV_BYTES: usize = 44 + MAX_AUDIO_SECONDS * 16_000 * 2;

/// Relay-level limits are intentionally tighter than the upstream API limits.
/// Telegram albums contain at most ten items, so twenty images still leaves
/// headroom for multi-message context without allowing unbounded requests.
pub const MAX_IMAGE_PARTS_PER_REQUEST: usize = 20;
pub const MAX_REMOTE_IMAGE_URL_BYTES: usize = 16 * 1024;
pub const MAX_DATA_IMAGE_BYTES: usize = 20 * 1024 * 1024;
pub const MAX_WEB_SEARCH_USES: u32 = 10;

/// True if `model` is exactly one of the static fallback models.
///
/// Exact match, not a prefix: the old `starts_with("gpt-5")` check both let
/// bogus slugs like `"gpt-5-nope"` through (failing later with a confusing
/// error) and would have rejected every future model not prefixed `gpt-5`.
/// Live validation goes through `core::catalog`; this is what it degrades to.
#[cfg_attr(not(test), allow(dead_code))]
pub fn is_fallback_model(model: &str) -> bool {
    FALLBACK_MODELS.contains(&model)
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ChatRequest {
    #[serde(default)]
    pub model: String,
    pub messages: Vec<Message>,
    #[serde(default)]
    pub stream: bool,
    #[serde(default)]
    pub temperature: Option<f64>,
    #[serde(default)]
    pub max_tokens: Option<u32>,
    #[serde(default)]
    pub tools: Vec<Tool>,
    // Optional per-request knobs: reasoning depth and upstream cache affinity.
    // Absent fields fall back to relay-side defaults (RELAY_REASONING_EFFORT env,
    // derived conversation affinity), so old clients keep byte-identical payloads.
    #[serde(default)]
    pub reasoning_effort: Option<String>,
    #[serde(default)]
    pub prompt_cache_key: Option<String>,
    // Keep invalid JSON types until semantic validation so clients receive a
    // field-specific HTTP400, rather than an extractor's generic shape error.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub service_tier: Option<serde_json::Value>,
}

impl ChatRequest {
    pub fn upstream_service_tier(&self) -> Result<Option<&str>, RequestValidationError> {
        match self.service_tier.as_ref() {
            None => Ok(None),
            Some(serde_json::Value::String(value)) => match value.as_str() {
                "fast" => Ok(Some("priority")),
                "auto" | "default" | "flex" | "priority" => Ok(Some(value)),
                _ => Err(RequestValidationError::new(
                    "service_tier",
                    "service_tier must be auto, default, flex, priority, or fast",
                )),
            },
            Some(_) => Err(RequestValidationError::new(
                "service_tier",
                "service_tier must be a string or null",
            )),
        }
    }

    /// Validate the semantic constraints that serde alone cannot express.
    ///
    /// JSON shape errors are rejected by Axum's `Json` extractor. This pass
    /// handles role restrictions, URL schemes, data-URL media/base64 checks,
    /// per-image size, and the request-wide image count.
    pub fn validate_content(&self) -> Result<(), RequestValidationError> {
        let mut web_search_index = None;
        for (tool_index, tool) in self.tools.iter().enumerate() {
            match tool {
                Tool::Function { function } => {
                    let name = function.name.as_str();
                    if name.is_empty()
                        || name.len() > 64
                        || !name
                            .bytes()
                            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'-'))
                    {
                        return Err(RequestValidationError::new(
                            format!("tools[{tool_index}].function.name"),
                            "function name must be 1-64 ASCII letters, digits, underscores, or hyphens",
                        ));
                    }
                }
                Tool::WebSearch { max_uses, .. } => {
                    if let Some(previous_index) = web_search_index.replace(tool_index) {
                        return Err(RequestValidationError::new(
                            format!("tools[{tool_index}]"),
                            format!(
                                "only one web_search tool is allowed; first declared at tools[{previous_index}]"
                            ),
                        ));
                    }

                    if let Some(max_uses) = max_uses {
                        if *max_uses == 0 || *max_uses > MAX_WEB_SEARCH_USES {
                            return Err(RequestValidationError::new(
                                format!("tools[{tool_index}].max_uses"),
                                format!("max_uses must be between 1 and {MAX_WEB_SEARCH_USES}"),
                            ));
                        }
                    }
                }
            }
        }

        let mut image_count = 0usize;
        let mut audio_seen = false;

        for (message_index, message) in self.messages.iter().enumerate() {
            let Some(MessageContent::Parts(parts)) = &message.content else {
                continue;
            };

            if parts.is_empty() {
                return Err(RequestValidationError::new(
                    format!("messages[{message_index}].content"),
                    "content parts must not be empty",
                ));
            }

            for (part_index, part) in parts.iter().enumerate() {
                if let MessageContentPart::InputAudio { input_audio } = part {
                    let param =
                        format!("messages[{message_index}].content[{part_index}].input_audio");
                    if message.role != "user" || audio_seen {
                        return Err(RequestValidationError::new(
                            param,
                            "only one input_audio part is supported, in a user message",
                        ));
                    }
                    audio_seen = true;
                    input_audio
                        .validate()
                        .map_err(|why| RequestValidationError::new(param, why))?;
                    continue;
                }
                let MessageContentPart::ImageUrl { image_url } = part else {
                    continue;
                };

                let param =
                    format!("messages[{message_index}].content[{part_index}].image_url.url");

                if message.role != "user" {
                    return Err(RequestValidationError::new(
                        param,
                        "image_url content parts are only supported for user messages",
                    ));
                }

                image_count += 1;
                if image_count > MAX_IMAGE_PARTS_PER_REQUEST {
                    return Err(RequestValidationError::new(
                        format!("messages[{message_index}].content"),
                        format!(
                            "at most {MAX_IMAGE_PARTS_PER_REQUEST} image_url parts are allowed per request"
                        ),
                    ));
                }

                if self.model == "gpt-5.4-mini" && image_url.detail == Some(ImageDetail::Original) {
                    return Err(RequestValidationError::new(
                        format!("messages[{message_index}].content[{part_index}].image_url.detail"),
                        "detail=original is not supported by gpt-5.4-mini",
                    ));
                }

                validate_image_url(&image_url.url)
                    .map_err(|reason| RequestValidationError::new(param, reason))?;
            }
        }

        Ok(())
    }

    pub fn image_part_count(&self) -> usize {
        self.messages
            .iter()
            .filter_map(|message| match &message.content {
                Some(MessageContent::Parts(parts)) => Some(parts),
                _ => None,
            })
            .flatten()
            .filter(|part| matches!(part, MessageContentPart::ImageUrl { .. }))
            .count()
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Message {
    pub role: String,
    // Optional: an assistant turn that only makes tool calls sends content=null; a non-optional
    // String rejected the whole request with HTTP 422 and broke every tool-loop follow-up turn.
    #[serde(default)]
    pub content: Option<MessageContent>,
    // OpenAI tool-calling fields, needed to replay a tool loop into the Responses API.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tool_calls: Option<serde_json::Value>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tool_call_id: Option<String>,
}

impl Message {
    /// Preserve the legacy string/null behavior for roles whose upstream
    /// representation is textual. Text parts are concatenated in order;
    /// validation guarantees that images cannot appear for these roles.
    pub fn text_content(&self) -> String {
        match &self.content {
            None => String::new(),
            Some(MessageContent::Text(text)) => text.clone(),
            Some(MessageContent::Parts(parts)) => parts
                .iter()
                .filter_map(|part| match part {
                    MessageContentPart::Text { text } => Some(text.as_str()),
                    MessageContentPart::ImageUrl { .. } | MessageContentPart::InputAudio { .. } => {
                        None
                    }
                })
                .collect(),
        }
    }
}

/// Chat Completions accepts either the historical string form or a typed
/// content array. `Option<MessageContent>` on [`Message`] supplies the `null`
/// variant without changing serialization of existing clients.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(untagged)]
pub enum MessageContent {
    Text(String),
    Parts(Vec<MessageContentPart>),
}

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
#[serde(tag = "type", deny_unknown_fields)]
pub enum MessageContentPart {
    #[serde(rename = "text")]
    Text { text: String },
    #[serde(rename = "image_url")]
    ImageUrl { image_url: ImageUrlContent },
    #[serde(rename = "input_audio")]
    InputAudio { input_audio: InputAudioContent },
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct InputAudioContent {
    pub data: String,
    pub format: String,
}

impl InputAudioContent {
    /// Canonical PCM only. No external URL, playlist, metadata or extra chunks.
    fn validate(&self) -> Result<(), String> {
        self.decode_wav().map(drop)
    }

    pub(crate) fn decode_wav(&self) -> Result<Vec<u8>, String> {
        if self.format != "wav" {
            return Err("input_audio format must be wav".into());
        }
        let too_long =
            || format!("expected at most {MAX_AUDIO_SECONDS} seconds of mono PCM16 16 kHz wav");
        if self.data.len() > MAX_WAV_BYTES.div_ceil(3) * 4 {
            return Err(too_long());
        }
        let bytes = base64::engine::general_purpose::STANDARD
            .decode(&self.data)
            .map_err(|_| "invalid input_audio base64")?;
        let n = bytes.len();
        // The last Base64 quartet can represent different decoded lengths.
        if n > MAX_WAV_BYTES {
            return Err(too_long());
        }
        if n < 46
            || !n.is_multiple_of(2)
            || &bytes[..4] != b"RIFF"
            || bytes[4..8] != ((n - 8) as u32).to_le_bytes()
            || &bytes[8..16] != b"WAVEfmt "
            || bytes[16..20] != 16u32.to_le_bytes()
            || bytes[20..24] != [1, 0, 1, 0]
            || bytes[24..28] != 16000u32.to_le_bytes()
            || bytes[28..32] != 32000u32.to_le_bytes()
            || bytes[32..36] != [2, 0, 16, 0]
            || &bytes[36..40] != b"data"
            || bytes[40..44] != ((n - 44) as u32).to_le_bytes()
        {
            return Err("expected canonical mono PCM16 16 kHz wav".into());
        }
        Ok(bytes)
    }
}

// Compatible clients may attach Anthropic-style cache metadata to content
// blocks. Codex has no equivalent for those hints: consume this known field
// without retaining or forwarding it. Keep all other fields strict and avoid
// normalizing the whole request through Value (which would lose duplicate-field
// errors in the surrounding typed request). The public/serialized model stays
// unchanged, so existing renderers and callers have exactly the same contract.
impl<'de> Deserialize<'de> for MessageContentPart {
    fn deserialize<D: serde::Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        #[derive(Deserialize)]
        #[serde(tag = "type", deny_unknown_fields)]
        enum Wire {
            #[serde(rename = "text")]
            Text {
                text: String,
                #[serde(rename = "cache_control")]
                _cache_control: Option<serde::de::IgnoredAny>,
            },
            #[serde(rename = "input_audio")]
            InputAudio { input_audio: InputAudioContent },
            #[serde(rename = "image_url")]
            ImageUrl {
                image_url: ImageUrlContent,
                #[serde(rename = "cache_control")]
                _cache_control: Option<serde::de::IgnoredAny>,
            },
        }
        Ok(match Wire::deserialize(deserializer)? {
            Wire::Text { text, .. } => Self::Text { text },
            Wire::InputAudio { input_audio } => Self::InputAudio { input_audio },
            Wire::ImageUrl { image_url, .. } => Self::ImageUrl { image_url },
        })
    }
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct ImageUrlContent {
    pub url: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub detail: Option<ImageDetail>,
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
pub enum ImageDetail {
    Auto,
    Low,
    High,
    Original,
}

impl ImageDetail {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Auto => "auto",
            Self::Low => "low",
            Self::High => "high",
            Self::Original => "original",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RequestValidationError {
    pub param: String,
    pub message: String,
}

impl RequestValidationError {
    fn new(param: impl Into<String>, message: impl Into<String>) -> Self {
        Self {
            param: param.into(),
            message: message.into(),
        }
    }
}

impl fmt::Display for RequestValidationError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}: {}", self.param, self.message)
    }
}

impl std::error::Error for RequestValidationError {}

pub(super) fn validate_image_url(image_url: &str) -> Result<(), String> {
    if image_url.starts_with("data:") {
        return validate_data_image_url(image_url, MAX_DATA_IMAGE_BYTES);
    }

    if image_url.len() > MAX_REMOTE_IMAGE_URL_BYTES {
        return Err(format!(
            "remote image URL exceeds the {MAX_REMOTE_IMAGE_URL_BYTES}-byte limit"
        ));
    }

    let parsed = Url::parse(image_url)
        .map_err(|_| "image URL must be an absolute HTTPS URL or a supported data URL")?;

    if parsed.scheme() != "https" {
        return Err("remote image URL must use https".to_string());
    }
    if parsed.host_str().is_none() {
        return Err("remote image URL must include a host".to_string());
    }
    if !parsed.username().is_empty() || parsed.password().is_some() {
        return Err("remote image URL must not contain credentials".to_string());
    }

    Ok(())
}

fn validate_data_image_url(image_url: &str, max_decoded_bytes: usize) -> Result<(), String> {
    let (header, encoded) = image_url
        .strip_prefix("data:")
        .and_then(|rest| rest.split_once(','))
        .ok_or_else(|| {
            "data URL must use data:image/<png|jpeg|webp|gif>;base64,<payload>".to_string()
        })?;

    let mime = match header {
        "image/png;base64" => "image/png",
        "image/jpeg;base64" => "image/jpeg",
        "image/webp;base64" => "image/webp",
        "image/gif;base64" => "image/gif",
        _ => return Err(
            "data URL MIME must be image/png, image/jpeg, image/webp, or image/gif and use base64"
                .to_string(),
        ),
    };

    if encoded.is_empty() {
        return Err("data URL payload must not be empty".to_string());
    }

    // Reject oversized inputs before allocating a decoded buffer. The second
    // check below handles padding and keeps the cap exact.
    let max_encoded_bytes = 4 * max_decoded_bytes.div_ceil(3);
    if encoded.len() > max_encoded_bytes {
        return Err(format!(
            "decoded data URL image exceeds the {max_decoded_bytes}-byte limit"
        ));
    }

    let decoded = base64::engine::general_purpose::STANDARD
        .decode(encoded)
        .map_err(|_| "data URL contains invalid base64".to_string())?;

    if decoded.len() > max_decoded_bytes {
        return Err(format!(
            "decoded data URL image exceeds the {max_decoded_bytes}-byte limit"
        ));
    }

    let signature_matches = match mime {
        "image/png" => decoded.starts_with(b"\x89PNG\r\n\x1a\n"),
        "image/jpeg" => decoded.starts_with(&[0xff, 0xd8, 0xff]),
        "image/gif" => decoded.starts_with(b"GIF87a") || decoded.starts_with(b"GIF89a"),
        "image/webp" => {
            decoded.len() >= 12 && decoded.starts_with(b"RIFF") && &decoded[8..12] == b"WEBP"
        }
        _ => false,
    };

    if !signature_matches {
        return Err(format!("data URL bytes do not match declared MIME {mime}"));
    }

    Ok(())
}

/// Strict relay input union. Hosted search remains a Responses tool and must
/// never be surfaced to clients as a function call they are expected to run.
#[derive(Debug, Clone, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
pub enum Tool {
    Function {
        function: Function,
    },
    WebSearch {
        /// Relay-only compatibility field. The ChatGPT Codex backend rejects
        /// top-level `max_tool_calls`, so this is validated locally and never
        /// serialized upstream.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        max_uses: Option<u32>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        external_web_access: Option<bool>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        search_context_size: Option<WebSearchContextSize>,
    },
}

// Accept the same optional metadata on tool declarations without walking into
// function schemas or arguments, where cache_control can be a real property.
impl<'de> Deserialize<'de> for Tool {
    fn deserialize<D: serde::Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        #[derive(Deserialize)]
        #[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
        enum Wire {
            Function {
                function: Function,
                #[serde(rename = "cache_control")]
                _cache_control: Option<serde::de::IgnoredAny>,
            },
            WebSearch {
                max_uses: Option<u32>,
                external_web_access: Option<bool>,
                search_context_size: Option<WebSearchContextSize>,
                #[serde(rename = "cache_control")]
                _cache_control: Option<serde::de::IgnoredAny>,
            },
        }
        Ok(match Wire::deserialize(deserializer)? {
            Wire::Function { function, .. } => Self::Function { function },
            Wire::WebSearch {
                max_uses,
                external_web_access,
                search_context_size,
                ..
            } => Self::WebSearch {
                max_uses,
                external_web_access,
                search_context_size,
            },
        })
    }
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct Function {
    pub name: String,
    pub description: Option<String>,
    pub parameters: serde_json::Value,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub strict: Option<bool>,
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
pub enum WebSearchContextSize {
    Low,
    Medium,
    High,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[allow(dead_code)]
pub struct ChatResponse {
    pub id: String,
    pub object: String,
    pub created: i64,
    pub model: String,
    pub choices: Vec<Choice>,
    pub usage: Usage,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[allow(dead_code)]
pub struct Choice {
    pub index: u32,
    pub message: Message,
    pub finish_reason: String,
}

/// Cached prefix accounting, OpenAI-compatible shape.
///
/// 02.08.2026. Кэш на этом пути АВТОМАТИЧЕСКИЙ: провайдер сам кэширует совпадающий
/// префикс, его нельзя «включить» — его зарабатывают стабильностью байтов. Отчитывается
/// он единственным способом, вот этим полем. Реле схлопывало usage до
/// `{prompt_tokens, completion_tokens, total_tokens}` и деталь теряло — поэтому у Praxis
/// в учёте стояли нули по всем ходам через gpt, и это читалось как «кэш не работает».
/// На самом деле это означало «не сообщено»: отличить одно от другого было нечем.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PromptTokensDetails {
    pub cached_tokens: u32,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Usage {
    pub prompt_tokens: u32,
    pub completion_tokens: u32,
    pub total_tokens: u32,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub prompt_tokens_details: Option<PromptTokensDetails>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ServiceTier {
    pub id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub name: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub description: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Model {
    pub id: String,
    pub object: String,
    pub created: i64,
    pub owned_by: String,
    // Everything below comes from the backend's catalog and is omitted when
    // unknown, so the four OpenAI fields above are all a bare entry carries.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub display_name: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub context_window: Option<u64>,
    /// Largest positive window advertised by Codex, not necessarily its default.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub context_length: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_context_window: Option<u64>,
    /// `{"n_ctx_train": ...}` mirrors `context_length` for llama-cpp-python clients.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub meta: Option<serde_json::Value>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub input_modalities: Vec<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub reasoning_efforts: Vec<String>,
    /// None is unknown; Some(empty) explicitly advertises no additional tier.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub service_tiers: Option<Vec<ServiceTier>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub additional_speed_tiers: Option<Vec<String>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub default_reasoning_effort: Option<String>,
    /// The slug the backend suggests instead, when it marks this one superseded.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub upgrade: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ModelList {
    pub object: String,
    pub data: Vec<Model>,
    /// Relay-only provenance beside the two OpenAI fields, in the spirit of
    /// `relay_account` on `/v1/limits`: which source the list is served from
    /// and which account slot's credentials fetched it.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub relay_catalog: Option<CatalogProvenance>,
}

/// Where a served model list came from (see `core::catalog`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct CatalogProvenance {
    /// `live`, `stale`, `fallback` or `static`.
    pub source: String,
    /// The account slot whose lease fetched the backend answer being served --
    /// after a failover that is the standby, not the slot active when the fetch
    /// began. `null` for the built-in list, which no subscription produced.
    pub slot: Option<String>,
}

/// Машинное имя того, ЧЕМ кончился ход, — рядом с чанком, а не вместо него.
///
/// 11.08.2026. Замер за восемь суток: 81 упавший прогон, 51 из них — один и тот же
/// `EmptyResponseError`. Внутри этого имени сидели ТРИ разные болезни, и клиент не мог
/// их различить физически: исчерпанная подписка (лечится часом сброса или другим
/// слотом), протухшие учётные данные (лечится логином — 10.08 стоило часов немоты) и
/// порванный апстрим (лечится повтором). Все три уезжали одинаковым чанком
/// `finish_reason:"error"` с английской прозой в `content`, и на каждый из них клиент
/// тратил два полных повтора по ~25к токенов и шесть секунд сна — в том числе в
/// заведомо закрытое шестичасовое окно, где повторять нечего.
///
/// Поля необязательные по одной причине: час открытия окна пишется ТОЛЬКО если его
/// назвал вендор. Выдуманное число хуже отсутствующего — на нём строится план хода.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RelayTerminal {
    pub code: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub message: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub slot: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub resets_at: Option<i64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub resets_in_seconds: Option<i64>,
    /// Per-account facts when failover was attempted. This prevents a mixed
    /// quota/auth failure from being flattened into the misleading claim that
    /// both subscriptions failed for the same reason.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub attempts: Option<Vec<RelayTerminalAttempt>>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RelayTerminalAttempt {
    pub slot: String,
    pub code: String,
    pub status: u16,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub resets_at: Option<i64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub resets_in_seconds: Option<i64>,
}

// Response events for streaming
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ResponseEvent {
    pub id: String,
    pub object: String,
    pub created: i64,
    pub model: String,
    pub choices: Vec<ResponseChoice>,
    // Token accounting from response.completed, forwarded so the client's cost
    // meter is not blind (reasoning tokens are included in completion_tokens).
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub usage: Option<Usage>,
    /// The observed upstream processing tier, never the requested tier.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub service_tier: Option<serde_json::Value>,
    // Терминал — последним полем и со `skip_serializing_if`: пока его нет, байты чанка
    // совпадают с сегодняшними ровно, и выключенный рычаг ничего не меняет на проводе.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub relay_terminal: Option<RelayTerminal>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub relay_generation: Option<serde_json::Value>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub relay_provider_observation: Option<serde_json::Value>,
    /// Upstream model evidence, never the requested route or a provisional event.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub relay_served_model: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ResponseChoice {
    pub index: u32,
    pub delta: ResponseDelta,
    pub finish_reason: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ResponseDelta {
    pub role: Option<String>,
    pub content: Option<String>,
    #[serde(rename = "tool_calls")]
    pub tool_calls: Option<serde_json::Value>,
}

#[cfg(test)]
pub(crate) fn test_wav(n: usize) -> Vec<u8> {
    let mut b =
        b"RIFF....WAVEfmt \x10\0\0\0\x01\0\x01\0\x80\x3e\0\0\x00\x7d\0\0\x02\0\x10\0data...."
            .to_vec();
    assert_eq!(b.len(), 44);
    b[4..8].copy_from_slice(&((n + 36) as u32).to_le_bytes());
    b[40..44].copy_from_slice(&(n as u32).to_le_bytes());
    b.resize(n + 44, 0);
    b
}

#[cfg(test)]
mod tests {
    use super::test_wav as wav;
    use super::*;
    use serde_json::json;

    fn request_with(model: &str, role: &str, content: serde_json::Value) -> ChatRequest {
        serde_json::from_value(json!({
            "model": model,
            "messages": [{
                "role": role,
                "content": content
            }]
        }))
        .expect("request fixture should deserialize")
    }

    fn audio_part(bytes: &[u8]) -> serde_json::Value {
        json!({"type":"input_audio","input_audio":{
            "format":"wav","data":base64::engine::general_purpose::STANDARD.encode(bytes)
        }})
    }

    #[test]
    fn one_user_wav_and_no_payload_in_text() {
        let a = audio_part(&wav(3200));
        let req = request_with(
            "gpt-6.3-astra",
            "user",
            json!([a, {"type":"text","text":"listen"}]),
        );
        req.validate_content().unwrap();
        assert_eq!(req.messages[0].text_content(), "listen");
        for role in ["tool", "assistant", "system", "developer"] {
            assert!(request_with("x", role, json!([a]))
                .validate_content()
                .is_err());
        }
        let mut dup = req.clone();
        dup.messages.push(req.messages[0].clone());
        assert!(dup.validate_content().is_err());
    }

    #[test]
    fn ten_minutes_of_audio_is_inclusive_to_the_sample() {
        let validate = |size| {
            InputAudioContent {
                format: "wav".into(),
                data: base64::engine::general_purpose::STANDARD.encode(wav(size)),
            }
            .validate()
        };
        assert_eq!(MAX_WAV_BYTES, 19_200_044);
        assert!(validate(19_200_000).is_ok());
        // One stray byte still fits the encoded length bound, but not the WAV.
        assert!(validate(19_200_001).is_err());
        assert!(validate(19_200_002).unwrap_err().contains("600 seconds"));
    }

    #[test]
    fn wav_bounds_and_consistency() {
        let valid = |b: &[u8]| {
            request_with("x", "user", json!([audio_part(b)]))
                .validate_content()
                .is_ok()
        };
        assert!(valid(&wav(960_000)));
        assert!(valid(&wav(960_002)));
        for size in [0, 1, 3] {
            assert!(!valid(&wav(size)));
        }
        for i in 0..44 {
            let mut b = wav(8);
            b[i] ^= 1;
            assert!(!valid(&b));
        }
        for data in ["", "***", "https://example.com", "AA=="] {
            let mut a = audio_part(&wav(8));
            a["input_audio"]["data"] = json!(data);
            assert!(request_with("x", "user", json!([a]))
                .validate_content()
                .is_err());
        }
        let mut a = audio_part(&wav(8));
        a["input_audio"]["format"] = json!("mp3");
        assert!(request_with("x", "user", json!([a]))
            .validate_content()
            .is_err());
        a["input_audio"]["url"] = json!("file:///local");
        assert!(serde_json::from_value::<MessageContentPart>(a).is_err());
    }

    fn data_url(mime: &str, bytes: &[u8]) -> String {
        format!(
            "data:{mime};base64,{}",
            base64::engine::general_purpose::STANDARD.encode(bytes)
        )
    }

    #[test]
    fn fallback_models_are_accepted_by_the_fallback_check() {
        for m in FALLBACK_MODELS {
            assert!(is_fallback_model(m), "{m} should be supported");
        }
        // The identifier OpenAI published; a rename upstream must fail here first.
        assert!(is_fallback_model("gpt-6-astra"));
        // The bare aliases stay rejected: the backend rejects them, and letting
        // them in only moves the failure somewhere more confusing.
        assert!(!is_fallback_model("gpt-5.6"));
        assert!(!is_fallback_model("gpt-6"));
    }

    #[test]
    fn invalid_models_are_rejected() {
        // Bogus slugs, and — crucially — a bare "gpt-5" prefix that the old
        // starts_with() check would have wrongly let through.
        for m in [
            "gpt-4",
            "gpt-5-nonexistent",
            "gpt-5",
            "gpt-5.4-turbo",
            "",
            "GPT-5.4",
        ] {
            assert!(!is_fallback_model(m), "{m:?} should NOT be supported");
        }
    }

    #[test]
    fn a_bare_model_entry_serializes_to_the_four_openai_fields() {
        let bare = Model {
            id: "gpt-6-astra".to_string(),
            object: "model".to_string(),
            created: 1,
            owned_by: "chatgpt".to_string(),
            display_name: None,
            context_window: None,
            context_length: None,
            max_context_window: None,
            meta: None,
            input_modalities: Vec::new(),
            reasoning_efforts: Vec::new(),
            service_tiers: None,
            additional_speed_tiers: None,
            default_reasoning_effort: None,
            upgrade: None,
        };
        let value = serde_json::to_value(&bare).unwrap();
        // serde_json sorts object keys, so compare the set, not the order.
        let mut keys: Vec<&str> = value
            .as_object()
            .unwrap()
            .keys()
            .map(String::as_str)
            .collect();
        keys.sort_unstable();
        assert_eq!(keys, ["created", "id", "object", "owned_by"]);
        // And the old four-field document still deserializes.
        let list: ModelList = serde_json::from_value(json!({
            "object": "list",
            "data": [{"id": "gpt-5.5", "object": "model", "created": 1, "owned_by": "chatgpt"}]
        }))
        .unwrap();
        assert_eq!(list.data[0].id, "gpt-5.5");
        assert!(list.data[0].input_modalities.is_empty());
        assert!(list.relay_catalog.is_none());
        let value = serde_json::to_value(&list).unwrap();
        assert!(
            value.get("relay_catalog").is_none(),
            "a list without provenance keeps the plain two-field shape"
        );
    }

    #[test]
    fn message_content_keeps_string_null_and_typed_parts_contract() {
        let request: ChatRequest = serde_json::from_value(json!({
            "model": "gpt-5.5",
            "messages": [
                {"role": "user", "content": "legacy"},
                {"role": "assistant", "content": null},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "look"},
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": "https://example.com/image.png",
                                "detail": "original"
                            }
                        }
                    ]
                }
            ]
        }))
        .unwrap();

        assert_eq!(
            request.messages[0].content,
            Some(MessageContent::Text("legacy".to_string()))
        );
        assert_eq!(request.messages[1].content, None);
        assert!(matches!(
            request.messages[2].content,
            Some(MessageContent::Parts(_))
        ));
        request.validate_content().unwrap();

        let round_trip = serde_json::to_value(&request).unwrap();
        assert_eq!(round_trip["messages"][0]["content"], json!("legacy"));
        assert!(round_trip["messages"][1]["content"].is_null());
        assert!(round_trip["messages"][2]["content"].is_array());
    }

    #[test]
    fn strict_part_schema_rejects_unknown_types_fields_and_details() {
        for content in [
            json!([{"type": "audio_url", "audio_url": {"url": "https://example.com/a"}}]),
            json!([{"type": "text", "text": "ok", "extra": true}]),
            json!([{
                "type": "image_url",
                "image_url": {"url": "https://example.com/a.png", "detail": "ultra"}
            }]),
        ] {
            let value = json!({
                "model": "gpt-5.5",
                "messages": [{"role": "user", "content": content}]
            });
            assert!(serde_json::from_value::<ChatRequest>(value).is_err());
        }
    }

    #[test]
    fn strict_tool_union_accepts_functions_and_hosted_search_only() {
        let request: ChatRequest = serde_json::from_value(json!({
            "model": "gpt-5.5",
            "messages": [{"role": "user", "content": "find it"}],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "web_read",
                        "description": "Read a page",
                        "parameters": {"type": "object"},
                        "strict": true
                    }
                },
                {
                    "type": "web_search",
                    "external_web_access": true,
                    "search_context_size": "medium",
                    "max_uses": 3
                }
            ]
        }))
        .unwrap();

        request.validate_content().unwrap();
        assert!(matches!(request.tools[0], Tool::Function { .. }));
        assert!(matches!(request.tools[1], Tool::WebSearch { .. }));
    }

    #[test]
    fn strict_tool_union_rejects_unknown_types_and_fields() {
        for tool in [
            json!({"type": "computer_use"}),
            json!({"type": "web_search", "external_web_access": true, "extra": true}),
            json!({"type": "web_search", "filters": {"allowed_domains": ["example.com"]}}),
            json!({
                "type": "function",
                "function": {
                    "name": "lookup",
                    "parameters": {"type": "object"},
                    "extra": true
                }
            }),
        ] {
            let value = json!({
                "model": "gpt-5.5",
                "messages": [{"role": "user", "content": "test"}],
                "tools": [tool]
            });
            assert!(serde_json::from_value::<ChatRequest>(value).is_err());
        }
    }

    #[test]
    fn hosted_search_limits_are_validated_locally() {
        for invalid in [0, MAX_WEB_SEARCH_USES + 1] {
            let request: ChatRequest = serde_json::from_value(json!({
                "model": "gpt-5.5",
                "messages": [{"role": "user", "content": "test"}],
                "tools": [{"type": "web_search", "max_uses": invalid}]
            }))
            .unwrap();
            assert!(request.validate_content().is_err());
        }

        let duplicate: ChatRequest = serde_json::from_value(json!({
            "model": "gpt-5.5",
            "messages": [{"role": "user", "content": "test"}],
            "tools": [{"type": "web_search"}, {"type": "web_search"}]
        }))
        .unwrap();
        assert!(duplicate.validate_content().is_err());
    }

    #[test]
    fn accepts_https_and_supported_base64_image_types() {
        let urls = [
            "https://example.com/no-extension".to_string(),
            data_url("image/png", b"\x89PNG\r\n\x1a\n"),
            data_url("image/jpeg", &[0xff, 0xd8, 0xff, 0x00]),
            data_url("image/gif", b"GIF89a"),
            data_url("image/webp", b"RIFF\0\0\0\0WEBP"),
        ];

        let parts: Vec<_> = urls
            .into_iter()
            .map(|url| {
                json!({
                    "type": "image_url",
                    "image_url": {"url": url, "detail": "auto"}
                })
            })
            .collect();
        let request = request_with("gpt-5.5", "user", json!(parts));

        request.validate_content().unwrap();
        assert_eq!(request.image_part_count(), 5);
    }

    #[test]
    fn rejects_unsafe_or_non_absolute_remote_urls() {
        for (url, expected) in [
            ("http://example.com/a.png", "must use https"),
            ("/relative/a.png", "absolute HTTPS URL"),
            (
                "https://user:password@example.com/a.png",
                "must not contain credentials",
            ),
        ] {
            let request = request_with(
                "gpt-5.5",
                "user",
                json!([{"type": "image_url", "image_url": {"url": url}}]),
            );
            let error = request.validate_content().unwrap_err();
            assert!(error.message.contains(expected), "{error}");
        }
    }

    #[test]
    fn rejects_invalid_data_url_mime_base64_and_signature() {
        for (url, expected) in [
            ("data:image/svg+xml;base64,PHN2Zz4=", "MIME"),
            ("data:image/png;base64,***", "invalid base64"),
            (
                "data:image/png;base64,R0lGODlh",
                "do not match declared MIME",
            ),
        ] {
            let request = request_with(
                "gpt-5.5",
                "user",
                json!([{"type": "image_url", "image_url": {"url": url}}]),
            );
            let error = request.validate_content().unwrap_err();
            assert!(error.message.contains(expected), "{error}");
        }
    }

    #[test]
    fn data_url_decoded_size_cap_is_enforced_before_upstream() {
        let url = data_url("image/png", b"\x89PNG\r\n\x1a\n");
        let error = validate_data_image_url(&url, 7).unwrap_err();
        assert!(error.contains("7-byte limit"));
    }

    #[test]
    fn request_image_count_cap_is_enforced() {
        let parts: Vec<_> = (0..=MAX_IMAGE_PARTS_PER_REQUEST)
            .map(|index| {
                json!({
                    "type": "image_url",
                    "image_url": {"url": format!("https://example.com/{index}.png")}
                })
            })
            .collect();
        let request = request_with("gpt-5.5", "user", json!(parts));

        let error = request.validate_content().unwrap_err();
        assert!(error
            .message
            .contains(&MAX_IMAGE_PARTS_PER_REQUEST.to_string()));
    }

    #[test]
    fn images_are_user_only_and_original_is_model_aware() {
        let image = json!([{
            "type": "image_url",
            "image_url": {
                "url": "https://example.com/a.png",
                "detail": "original"
            }
        }]);

        let assistant = request_with("gpt-5.5", "assistant", image.clone());
        assert!(assistant
            .validate_content()
            .unwrap_err()
            .message
            .contains("only supported for user"));

        let mini = request_with("gpt-5.4-mini", "user", image);
        assert!(mini
            .validate_content()
            .unwrap_err()
            .message
            .contains("not supported by gpt-5.4-mini"));
    }

    #[test]
    fn empty_content_parts_are_rejected() {
        let request = request_with("gpt-5.5", "user", json!([]));
        assert!(request
            .validate_content()
            .unwrap_err()
            .message
            .contains("must not be empty"));
    }
}
