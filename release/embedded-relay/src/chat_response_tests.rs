//! Real HTTP producer -> relay -> client checks. No vendor login or network.
use crate::*;
use axum::body::Body;
use base64::Engine;
use serde_json::{json, Value};
use std::sync::atomic::{AtomicUsize, Ordering};

fn state(root: &std::path::Path, accounts: AccountRouter) -> AppState {
    AppState {
        api_key: None,
        config: Arc::new(Config {
            codex_home: root.to_path_buf(),
            chatgpt_base_url: String::new(),
            model: "gpt-5.6-sol".into(),
            user_instructions: None,
            reasoning_effort: None,
            instructions_mode: Some("minimal".into()),
            parallel_tool_calls: true,
        }),
        accounts,
        limits: LimitsCache::default(),
        catalog: ModelCatalog::static_only(),
        client: reqwest::Client::new(),
    }
}

fn account(root: &std::path::Path) {
    let home = root.join("accounts/primary");
    std::fs::create_dir_all(&home).unwrap();
    let claims = json!({"email":"synthetic@example.test","https://api.openai.com/auth":{"chatgpt_plan_type":"pro"}});
    let encoded = base64::engine::general_purpose::URL_SAFE_NO_PAD
        .encode(serde_json::to_vec(&claims).unwrap());
    std::fs::write(
        home.join("auth.json"),
        json!({"OPENAI_API_KEY":null,
        "tokens":{"id_token":format!("e30.{encoded}.c2ln"),"access_token":"synthetic-primary",
        "refresh_token":"synthetic-refresh","account_id":"synthetic-account"},
        "last_refresh":chrono::Utc::now().to_rfc3339()})
        .to_string(),
    )
    .unwrap();
}

async fn serve(app: Router) -> (String, tokio::task::JoinHandle<()>) {
    let socket = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = socket.local_addr().unwrap();
    let task = tokio::spawn(async move {
        axum::serve(socket, app).await.unwrap();
    });
    (format!("http://{address}"), task)
}

fn sse(events: Vec<Value>) -> String {
    events
        .into_iter()
        .map(|event| format!("data: {event}\n\n"))
        .collect()
}

fn message(text: &str) -> Value {
    json!({"type":"response.output_item.done","item":{"type":"message","role":"assistant",
        "content":[{"type":"output_text","text":text}]}})
}
fn completed(usage: bool) -> Value {
    let mut value =
        json!({"type":"response.completed","response":{"model":"gpt-5.6-sol","output":[]}});
    if usage {
        value["response"]["usage"] = json!({"input_tokens":17,"output_tokens":3,"total_tokens":20,
        "input_tokens_details":{"cached_tokens":11}});
    }
    value
}

#[tokio::test]
#[allow(clippy::await_holding_lock)]
async fn http_chat_stream_flag_selects_json_or_sse_without_replaying() {
    let _guard = chat_completions::test_lever_guard();
    let hits = Arc::new(AtomicUsize::new(0));
    let counter = hits.clone();
    let upstream = Router::new().fallback(post(move |Json(payload): Json<Value>| {
        let counter = counter.clone();
        async move {
            counter.fetch_add(1, Ordering::SeqCst);
            assert_eq!(payload["stream"], true, "upstream remains streaming");
            (
                [("content-type", "text/event-stream")],
                sse(vec![message("Hello"), completed(true)]),
            )
        }
    }));
    let (upstream_url, upstream_task) = serve(upstream).await;
    chat_completions::set_test_upstream_url(Some(format!("{upstream_url}/responses")));
    let root = tempfile::tempdir().unwrap();
    account(root.path());
    let accounts = AccountRouter::load(root.path()).await.unwrap();
    let (url, relay_task) = serve(app_router(state(root.path(), accounts))).await;
    let client = reqwest::Client::new();
    for path in ["/chat/completions", "/v1/chat/completions"] {
        for stream in [None, Some(false), Some(true)] {
            let mut body =
                json!({"model":"gpt-5.6-sol","messages":[{"role":"user","content":"Hi"}]});
            if let Some(value) = stream {
                body["stream"] = json!(value);
            }
            let response = client
                .post(format!("{url}{path}"))
                .json(&body)
                .send()
                .await
                .unwrap();
            assert_eq!(response.status(), reqwest::StatusCode::OK);
            let content_type = response.headers()["content-type"]
                .to_str()
                .unwrap()
                .to_string();
            let wire = response.text().await.unwrap();
            if stream == Some(true) {
                assert!(content_type.starts_with("text/event-stream"));
                assert!(wire.starts_with("data:"));
            } else {
                assert_eq!(content_type, "application/json");
                let output: Value = serde_json::from_str(&wire).unwrap();
                assert_eq!(output["object"], "chat.completion");
                assert_eq!(output["model"], "gpt-5.6-sol");
                assert_eq!(output["choices"][0]["message"]["content"], "Hello");
                assert_eq!(output["choices"][0]["finish_reason"], "stop");
                assert_eq!(
                    output["usage"]["prompt_tokens_details"]["cached_tokens"],
                    11
                );
            }
        }
    }
    assert_eq!(hits.load(Ordering::SeqCst), 6);
    relay_task.abort();
    upstream_task.abort();
    chat_completions::set_test_upstream_url(None);
}

#[tokio::test]
#[allow(clippy::await_holding_lock)]
async fn http_json_preserves_parallel_tools_unknown_usage_and_failure() {
    let _guard = chat_completions::test_lever_guard();
    let wire = Arc::new(std::sync::Mutex::new(String::new()));
    let current = wire.clone();
    let upstream = Router::new().fallback(post(move || {
        let current = current.clone();
        async move {
            (
                [("content-type", "text/event-stream")],
                current.lock().unwrap().clone(),
            )
        }
    }));
    let (upstream_url, upstream_task) = serve(upstream).await;
    chat_completions::set_test_upstream_url(Some(format!("{upstream_url}/responses")));
    let root = tempfile::tempdir().unwrap();
    account(root.path());
    let accounts = AccountRouter::load(root.path()).await.unwrap();
    let (url, relay_task) = serve(app_router(state(root.path(), accounts))).await;
    let client = reqwest::Client::new();
    let body =
        json!({"model":"gpt-5.6-sol","messages":[{"role":"user","content":"Hi"}],"stream":false});
    let tool = |id, name, args| {
        json!({"type":"response.output_item.done","item":{
        "type":"function_call","call_id":id,"name":name,"arguments":args}})
    };
    *wire.lock().unwrap() = sse(vec![
        tool("call_a", "alpha", "{\"a\":1}"),
        tool("call_b", "beta", "{}"),
        completed(false),
    ]);
    let output: Value = client
        .post(format!("{url}/v1/chat/completions"))
        .json(&body)
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
    assert!(output.get("usage").is_none());
    assert_eq!(
        output["model"], "gpt-5.6-sol",
        "not placeholder model from tool chunk"
    );
    assert_eq!(output["choices"][0]["finish_reason"], "tool_calls");
    let calls = output["choices"][0]["message"]["tool_calls"]
        .as_array()
        .unwrap();
    assert_eq!(calls.len(), 2);
    assert_eq!(calls[0]["id"], "call_a");
    assert_eq!(calls[0]["function"]["arguments"], "{\"a\":1}");
    assert_eq!(calls[1]["function"]["name"], "beta");
    assert!(calls[0].get("index").is_none());
    for events in [
        vec![message("partial")],
        vec![
            tool("call_a", "alpha", "{}"),
            json!({"type":"response.failed","response":{"error":{"message":"synthetic failure"}}}),
        ],
    ] {
        *wire.lock().unwrap() = sse(events);
        let output: Value = client
            .post(format!("{url}/chat/completions"))
            .json(&body)
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        assert!(output.get("error").is_some());
        assert_eq!(output["choices"][0]["finish_reason"], "error");
        assert!(output["choices"][0]["message"]["content"].is_null());
        assert!(output["choices"][0]["message"].get("tool_calls").is_none());
    }
    *wire.lock().unwrap() = sse(vec![completed(false)]);
    let output: Value = client
        .post(format!("{url}/chat/completions"))
        .json(&body)
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
    assert_eq!(output["choices"][0]["finish_reason"], "stop");
    assert!(output.get("usage").is_none());
    // A provider cap is terminal even with previously streamed tool items.
    // Neither a partial request nor its author may be committed as success.
    for stream in [false, true] {
        *wire.lock().unwrap() = sse(vec![
            tool("call_a", "alpha", "{}"),
            json!({"type":"response.incomplete","response":{"model":"gpt-6.2-sol",
                "status":"incomplete","incomplete_details":{"reason":"max_output_tokens"},
                "usage":{"input_tokens":11,"output_tokens":4},"service_tier":"priority"}}),
        ]);
        let mut capped = body.clone();
        capped["stream"] = json!(stream);
        let raw = client.post(format!("{url}/v1/chat/completions")).json(&capped)
            .send().await.unwrap().text().await.unwrap();
        assert_eq!(raw.matches("data: [DONE]").count(), usize::from(stream));
        let end: Value = if stream {
            decoded_chat_events(&raw).pop().unwrap()
        } else {
            serde_json::from_str(&raw).unwrap()
        };
        assert_eq!(end["choices"][0]["finish_reason"], "length");
        assert_eq!(end["usage"]["completion_tokens"], 4);
        assert_eq!(end["service_tier"], "priority");
        assert!(end["choices"][0]["message"]["tool_calls"].is_null());
        assert!(end.get("relay_served_model").is_none());
    }
    relay_task.abort();
    upstream_task.abort();
    chat_completions::set_test_upstream_url(None);
}

#[tokio::test]
#[allow(clippy::await_holding_lock)]
async fn dropping_json_client_before_first_byte_cancels_upstream() {
    let _guard = chat_completions::test_lever_guard();
    struct Dropped(Arc<tokio::sync::Semaphore>);
    impl Drop for Dropped {
        fn drop(&mut self) {
            self.0.add_permits(1);
        }
    }
    let started = Arc::new(tokio::sync::Semaphore::new(0));
    let dropped = Arc::new(tokio::sync::Semaphore::new(0));
    let seen = started.clone();
    let ended = dropped.clone();
    let upstream = Router::new().fallback(post(move || {
        let seen = seen.clone();
        let ended = ended.clone();
        async move {
            let stream = async_stream::stream! {
                let _drop = Dropped(ended); seen.add_permits(1);
                yield Ok::<_,std::io::Error>(bytes::Bytes::from(sse(vec![message("partial")])));
                std::future::pending::<()>().await;
            };
            Response::builder()
                .header("content-type", "text/event-stream")
                .body(Body::from_stream(stream))
                .unwrap()
        }
    }));
    let (upstream_url, upstream_task) = serve(upstream).await;
    chat_completions::set_test_upstream_url(Some(format!("{upstream_url}/responses")));
    let root = tempfile::tempdir().unwrap();
    account(root.path());
    let accounts = AccountRouter::load(root.path()).await.unwrap();
    let (url, relay_task) = serve(app_router(state(root.path(), accounts))).await;
    let client_task = tokio::spawn(async move {
        reqwest::Client::new()
            .post(format!("{url}/chat/completions"))
            .json(&json!({"model":"gpt-5.6-sol","messages":[{"role":"user","content":"Hi"}]}))
            .send()
            .await
            .unwrap()
            .bytes()
            .await
            .unwrap()
    });
    tokio::time::timeout(std::time::Duration::from_secs(3), started.acquire())
        .await
        .unwrap()
        .unwrap()
        .forget();
    client_task.abort();
    let _ = client_task.await;
    tokio::time::timeout(std::time::Duration::from_secs(3), dropped.acquire())
        .await
        .expect("JSON body drop must cancel upstream before any result byte")
        .unwrap()
        .forget();
    relay_task.abort();
    upstream_task.abort();
    chat_completions::set_test_upstream_url(None);
}

#[tokio::test]
async fn json_error_keeps_legacy_diagnosis_and_typed_attempts_out_of_assistant_text() {
    use crate::core::models::ResponseEvent;
    for terminal in [
        None,
        Some(
            json!({"code":"mixed_account_failure", "message":"quota then auth",
        "attempts":[{"slot":"primary","code":"quota_exhausted","status":429,"resets_at":12345},
                    {"slot":"secondary","code":"auth_failed","status":401}]}),
        ),
    ] {
        let mut raw = json!({"id":"failure","object":"chat.completion.chunk","created":1,
            "model":"gpt-5.6-sol","choices":[{"index":0,"delta":{"role":"assistant",
                "content":"401: subscription credentials require login"},"finish_reason":"error"}],
            "usage":{"prompt_tokens":7,"completion_tokens":1,"total_tokens":8}});
        if let Some(value) = terminal.clone() {
            raw["relay_terminal"] = value;
        }
        let event: ResponseEvent = serde_json::from_value(raw).unwrap();
        let response = crate::chat_response::json_response(
            futures::stream::iter(vec![Ok(event)]),
        );
        let bytes = axum::body::to_bytes(response.into_body(), 100000)
            .await
            .unwrap();
        let output: Value = serde_json::from_slice(&bytes).unwrap();
        assert!(output["choices"][0]["message"]["content"].is_null());
        assert_eq!(output["choices"][0]["finish_reason"], "error");
        assert_eq!(output["usage"]["total_tokens"], 8);
        if terminal.is_some() {
            assert_eq!(output["relay_terminal"]["attempts"][0]["status"], 429);
            assert_eq!(output["relay_terminal"]["attempts"][1]["status"], 401);
            assert_eq!(output["error"]["message"], "quota then auth");
        } else {
            assert_eq!(
                output["error"]["message"],
                "401: subscription credentials require login"
            );
        }
    }
}

fn decoded_chat_events(wire: &str) -> Vec<Value> {
    wire.lines()
        .filter_map(|line| line.strip_prefix("data:"))
        .map(str::trim)
        .filter(|line| !line.is_empty() && *line != "[DONE]")
        .map(|line| serde_json::from_str(line).unwrap())
        .collect()
}

#[tokio::test]
#[allow(clippy::await_holding_lock)]
async fn fast_mode_forwards_requested_tier_and_reports_actual_json_and_sse() {
    let _guard = chat_completions::test_lever_guard();
    let seen = Arc::new(std::sync::Mutex::new(Vec::<Value>::new()));
    let received = seen.clone();
    let upstream = Router::new().fallback(post(move |Json(payload): Json<Value>| {
        let received = received.clone();
        async move {
            received.lock().unwrap().push(payload.clone());
            let scenario = payload["input"][0]["content"].as_str().unwrap();
            let (first, last) = match scenario {
                "downgrade" => (Some("priority"), Some("default")),
                "early_only" => (Some("priority"), None),
                "terminal_only" => (None, Some("fast")),
                "future_tier" => (Some("scale"), None),
                "terminal_null" => (Some("priority"), None),
                _ => (None, None),
            };
            let mut created = json!({"type":"response.created","response":{"model":"gpt-5.6-sol"}});
            let mut terminal = completed(true);
            if let Some(tier) = first {
                created["response"]["service_tier"] = json!(tier);
            }
            if let Some(tier) = last {
                terminal["response"]["service_tier"] = json!(tier);
            }
            if scenario == "terminal_null" {
                terminal["response"]["service_tier"] = Value::Null;
            }
            (
                [("content-type", "text/event-stream")],
                sse(vec![created, message("Hello"), terminal]),
            )
        }
    }));
    let (upstream_url, upstream_task) = serve(upstream).await;
    chat_completions::set_test_upstream_url(Some(format!("{upstream_url}/responses")));
    let root = tempfile::tempdir().unwrap();
    account(root.path());
    let accounts = AccountRouter::load(root.path()).await.unwrap();
    let (url, relay_task) = serve(app_router(state(root.path(), accounts))).await;
    let client = reqwest::Client::new();
    let requested = [
        None,
        Some(Value::Null),
        Some(json!("fast")),
        Some(json!("priority")),
        Some(json!("default")),
        Some(json!("auto")),
        Some(json!("flex")),
    ];
    for path in ["/chat/completions", "/v1/chat/completions"] {
        for streaming in [false, true] {
            for tier in &requested {
                for (scenario, first, last) in [
                    ("downgrade", Some("priority"), Some("default")),
                    ("early_only", Some("priority"), Some("priority")),
                    ("terminal_only", None, Some("fast")),
                    ("future_tier", Some("scale"), Some("scale")),
                    ("terminal_null", Some("priority"), None),
                    ("unknown", None, None),
                ] {
                    let effort = if tier.as_ref().and_then(Value::as_str) == Some("fast") {
                        "ultra"
                    } else {
                        "high"
                    };
                    let mut body = json!({"model":"gpt-5.6-sol","stream":streaming,
                        "reasoning_effort":effort,"prompt_cache_key":"tier-fixture",
                        "messages":[{"role":"user","content":scenario}]});
                    if let Some(tier) = tier {
                        body["service_tier"] = tier.clone();
                    }
                    let response = client
                        .post(format!("{url}{path}"))
                        .json(&body)
                        .send()
                        .await
                        .unwrap();
                    assert_eq!(response.status(), reqwest::StatusCode::OK);
                    let wire = response.text().await.unwrap();
                    let captured = seen.lock().unwrap().last().cloned().unwrap();
                    let expected = tier.as_ref().and_then(Value::as_str).map(|tier| {
                        if tier == "fast" {
                            "priority"
                        } else {
                            tier
                        }
                    });
                    assert_eq!(
                        captured.get("service_tier").and_then(Value::as_str),
                        expected
                    );
                    assert_eq!(captured["reasoning"]["effort"], effort);
                    assert_eq!(captured["prompt_cache_key"], "tier-fixture");
                    assert_eq!(captured["input"][0]["content"], scenario);
                    if streaming {
                        let events = decoded_chat_events(&wire);
                        assert_eq!(
                            events
                                .first()
                                .unwrap()
                                .get("service_tier")
                                .and_then(Value::as_str),
                            first
                        );
                        assert_eq!(
                            events
                                .last()
                                .unwrap()
                                .get("service_tier")
                                .and_then(Value::as_str),
                            last
                        );
                        assert_eq!(
                            events.last().unwrap()["choices"][0]["finish_reason"],
                            "stop"
                        );
                        if scenario == "terminal_null" {
                            assert_eq!(
                                events.last().unwrap().get("service_tier"),
                                Some(&Value::Null)
                            );
                        }
                    } else {
                        let output: Value = serde_json::from_str(&wire).unwrap();
                        assert_eq!(output.get("service_tier").and_then(Value::as_str), last);
                        assert_eq!(output["choices"][0]["message"]["content"], "Hello");
                        if scenario == "terminal_null" {
                            assert_eq!(output.get("service_tier"), Some(&Value::Null));
                        }
                    }
                }
            }
        }
    }
    relay_task.abort();
    upstream_task.abort();
    chat_completions::set_test_upstream_url(None);
}

#[tokio::test]
async fn invalid_service_tier_is_http400_before_catalog_or_account_work() {
    use tower::ServiceExt;
    let root = tempfile::tempdir().unwrap();
    let accounts = AccountRouter::open(root.path()).await.unwrap();
    let app = app_router(state(root.path(), accounts));
    for path in ["/chat/completions", "/v1/chat/completions"] {
        for tier in [
            json!(""),
            json!("FAST"),
            json!("premium"),
            json!(" priority "),
            json!(true),
            json!(1),
            json!([]),
            json!({"tier":"fast"}),
        ] {
            let request = axum::http::Request::builder()
                .method("POST")
                .uri(path)
                .header("content-type", "application/json")
                .body(Body::from(
                    json!({"model":"unknown-tier-model","messages":[],"service_tier":tier})
                        .to_string(),
                ))
                .unwrap();
            let response = app.clone().oneshot(request).await.unwrap();
            assert_eq!(response.status(), StatusCode::BAD_REQUEST);
            let bytes = axum::body::to_bytes(response.into_body(), usize::MAX)
                .await
                .unwrap();
            let value: Value = serde_json::from_slice(&bytes).unwrap();
            assert_eq!(value["error"]["param"], "service_tier");
            assert_eq!(value["error"]["code"], "invalid_service_tier");
        }
    }
}

#[tokio::test]
#[allow(clippy::await_holding_lock)]
async fn rejected_service_tier_is_not_retried_without_requested_knobs() {
    let _guard = chat_completions::test_lever_guard();
    let seen = Arc::new(std::sync::Mutex::new(Vec::<Value>::new()));
    let received = seen.clone();
    let upstream = Router::new().fallback(post(move |Json(payload): Json<Value>| {
        let parameter = payload["input"][0]["content"].as_str().unwrap().to_owned();
        received.lock().unwrap().push(payload);
        async move {
            (
                StatusCode::BAD_REQUEST,
                Json(json!({"error":{"type":"invalid_request_error",
            "message":"Controlled parameter rejection", "param":parameter}})),
            )
        }
    }));
    let (upstream_url, upstream_task) = serve(upstream).await;
    chat_completions::set_test_upstream_url(Some(format!("{upstream_url}/responses")));
    let root = tempfile::tempdir().unwrap();
    account(root.path());
    let accounts = AccountRouter::load(root.path()).await.unwrap();
    let (url, relay_task) = serve(app_router(state(root.path(), accounts))).await;
    for parameter in ["service_tier", "prompt_cache_key"] {
        let response = reqwest::Client::new()
            .post(format!("{url}/v1/chat/completions"))
            .json(
                &json!({"model":"gpt-5.6-sol","service_tier":"fast","reasoning_effort":"high",
                "messages":[{"role":"user","content":parameter}]}),
            )
            .send()
            .await
            .unwrap();
        let output: Value = response.json().await.unwrap();
        assert!(output.get("error").is_some());
        assert!(output.get("service_tier").is_none());
    }
    let captured = seen.lock().unwrap();
    assert_eq!(captured.len(), 2);
    for payload in captured.iter() {
        assert_eq!(payload["service_tier"], "priority");
        assert_eq!(payload["reasoning"]["effort"], "high");
    }
    relay_task.abort();
    upstream_task.abort();
    chat_completions::set_test_upstream_url(None);
}

#[tokio::test]
#[allow(clippy::await_holding_lock)]
async fn failed_stream_keeps_actual_tier_without_replaying_receipted_attempt() {
    let _guard = chat_completions::test_lever_guard();
    let hits = Arc::new(AtomicUsize::new(0));
    let counted = hits.clone();
    let upstream=Router::new().fallback(post(move || {
        counted.fetch_add(1,Ordering::SeqCst);
        async { ([ ("content-type","text/event-stream") ],sse(vec![
            json!({"type":"response.created","response":{"model":"gpt-5.6-sol","service_tier":"priority"}}),
            json!({"type":"response.failed","response":{"service_tier":"default","error":{"message":"Controlled failure"}}}),
        ])) }
    }));
    let (upstream_url, upstream_task) = serve(upstream).await;
    chat_completions::set_test_upstream_url(Some(format!("{upstream_url}/responses")));
    let root = tempfile::tempdir().unwrap();
    account(root.path());
    let accounts = AccountRouter::load(root.path()).await.unwrap();
    let (url, relay_task) = serve(app_router(state(root.path(), accounts))).await;
    for streaming in [false, true] {
        let response = reqwest::Client::new()
            .post(format!("{url}/v1/chat/completions"))
            .json(
                &json!({"model":"gpt-5.6-sol","stream":streaming,"service_tier":"fast",
                "messages":[{"role":"user","content":"Hi"}]}),
            )
            .send()
            .await
            .unwrap();
        let wire = response.text().await.unwrap();
        if streaming {
            let events = decoded_chat_events(&wire);
            assert_eq!(events.first().unwrap()["service_tier"], "priority");
            assert_eq!(events.last().unwrap()["service_tier"], "default");
            assert!(events.last().unwrap().get("relay_terminal").is_some());
        } else {
            let output: Value = serde_json::from_str(&wire).unwrap();
            assert_eq!(output["service_tier"], "default");
            assert!(output.get("error").is_some());
        }
    }
    assert_eq!(hits.load(Ordering::SeqCst), 2);
    relay_task.abort();
    upstream_task.abort();
    chat_completions::set_test_upstream_url(None);
}

#[tokio::test]
#[allow(clippy::await_holding_lock)]
async fn astra_media_parallel_calls_and_terminal_contract_through_both_http_modes() {
    let _guard = chat_completions::test_lever_guard();
    let wire = Arc::new(std::sync::Mutex::new(String::new()));
    let current = wire.clone();
    let hits = Arc::new(AtomicUsize::new(0));
    let count = hits.clone();
    let upstream = Router::new().fallback(post(move |Json(p): Json<Value>| {
        let current = current.clone();
        let count = count.clone();
        async move {
            count.fetch_add(1, Ordering::SeqCst);
            assert_eq!(p["model"], "gpt-6.3-astra");
            let parts = p["input"].as_array().unwrap().last().unwrap()["content"]
                .as_array()
                .unwrap();
            assert_eq!(
                parts
                    .iter()
                    .map(|x| x["type"].as_str().unwrap())
                    .collect::<Vec<_>>(),
                [
                    "input_text",
                    "input_image",
                    "input_text",
                    "input_image",
                    "input_audio"
                ]
            );
            assert!(parts[4]["audio_url"]
                .as_str()
                .unwrap()
                .starts_with("data:audio/wav;base64,UklG"));
            let schema = &p["tools"][0]["parameters"]["properties"]["domains"];
            assert!(schema.get("uniqueItems").is_none());
            assert!(schema["description"].as_str().unwrap().contains("unique"));
            (
                [("content-type", "text/event-stream")],
                current.lock().unwrap().clone(),
            )
        }
    }));
    let (upstream_url, upstream_task) = serve(upstream).await;
    chat_completions::set_test_upstream_url(Some(format!("{upstream_url}/responses")));
    let root = tempfile::tempdir().unwrap();
    account(root.path());
    let accounts = AccountRouter::load(root.path()).await.unwrap();
    let mut relay = state(root.path(), accounts);
    relay.api_key = Some(Arc::from("fixture-key"));
    let (url, relay_task) = serve(app_router(relay)).await;
    let client = reqwest::Client::new();
    let endpoint = format!("{url}/v1/chat/completions");
    let wav=b"RIFF\x26\0\0\0WAVEfmt \x10\0\0\0\x01\0\x01\0\x80\x3e\0\0\x00\x7d\0\0\x02\0\x10\0data\x02\0\0\0\0\0";
    let audio = json!({"type":"input_audio","input_audio":{"data":base64::engine::general_purpose::STANDARD.encode(wav),"format":"wav"}});
    let mut body = json!({"model":"gpt-6.3-astra","messages":[{"role":"user","content":[
        {"type":"text","text":"0 s"},{"type":"image_url","image_url":{"url":"https://example.test/a.jpg"}},
        {"type":"text","text":"1 s"},{"type":"image_url","image_url":{"url":"https://example.test/b.jpg"}},audio]}],
        "tools":[{"type":"function","function":{"name":"describe","strict":true,
        "parameters":{"type":"object","properties":{"domains":{"type":"array","uniqueItems":true}}}}}]});
    assert_eq!(
        client
            .post(&endpoint)
            .json(&body)
            .send()
            .await
            .unwrap()
            .status(),
        401
    );
    let mut invalid = body.clone();
    invalid["messages"][0]["content"]
        .as_array_mut()
        .unwrap()
        .push(audio);
    assert_eq!(
        client
            .post(&endpoint)
            .bearer_auth("fixture-key")
            .json(&invalid)
            .send()
            .await
            .unwrap()
            .status(),
        400
    );
    assert_eq!(hits.load(Ordering::SeqCst), 0);
    let calls = [
        json!({"type":"function_call","call_id":"call-a","name":"echo","arguments":"{\"x\":1}"}),
        json!({"type":"function_call","call_id":"call-b","name":"echo","arguments":"{\"x\":2}"}),
    ];
    let mut count = 0;
    for stream in [true, false] {
        body["stream"] = json!(stream);
        for case in [
            "plain",
            "tools",
            "final-only",
            "failed",
            "nested",
            "eof",
            "incomplete",
        ] {
            let item = |i: usize| json!({"type":"response.output_item.done","item":calls[i]});
            let mut end = completed(true);
            end["response"]["model"] = json!("gpt-6.3-astra");
            let tools = matches!(case, "tools" | "final-only");
            let success = case == "plain" || tools;
            let events = match case {
                "plain" => vec![message("pong"), end],
                "tools" | "final-only" => {
                    end["response"]["output"] = json!(calls);
                    if case == "tools" {
                        vec![item(0), item(1), end]
                    } else {
                        vec![end]
                    }
                }
                "failed" => vec![item(0), json!({"type":"response.failed"})],
                "nested" => {
                    end["response"]["error"] = json!({"code":"bad"});
                    vec![item(0), end]
                }
                "incomplete" => vec![message("partial"), json!({"type":"response.incomplete"})],
                _ => vec![item(0)],
            };
            *wire.lock().unwrap() = sse(events);
            let response = client
                .post(&endpoint)
                .bearer_auth("fixture-key")
                .json(&body)
                .send()
                .await
                .unwrap();
            assert_eq!(response.status(), 200);
            let raw = response.text().await.unwrap();
            count += 1;
            assert_eq!(hits.load(Ordering::SeqCst), count);
            assert_eq!(
                raw.matches("data: [DONE]").count(),
                usize::from(success && stream)
            );
            let out: Vec<Value> = if stream {
                raw.lines()
                    .filter_map(|s| s.strip_prefix("data: "))
                    .filter(|s| *s != "[DONE]")
                    .map(|s| serde_json::from_str(s).unwrap())
                    .collect()
            } else {
                vec![serde_json::from_str(&raw).unwrap()]
            };
            assert!(out[..out.len() - 1].iter().all(|e| e["model"] == "" && e.get("relay_served_model").is_none()));
            let end = out.last().unwrap();
            if success {
                assert_eq!(end["model"], "gpt-6.3-astra");
                assert_eq!(end["relay_served_model"], end["model"]);
            } else {
                assert!(end.get("relay_served_model").is_none());
            }
            assert_eq!(
                out.iter().filter(|e| e["usage"].is_object()).count(),
                usize::from(success)
            );
            let reasons: Vec<_> = out
                .iter()
                .filter_map(|e| e["choices"][0]["finish_reason"].as_str())
                .collect();
            if success {
                assert_eq!(reasons, [if tools { "tool_calls" } else { "stop" }]);
                if tools {
                    let actual: Vec<_> = out
                        .iter()
                        .filter_map(|e| {
                            e["choices"][0][if stream { "delta" } else { "message" }]["tool_calls"]
                                .as_array()
                        })
                        .flatten()
                        .collect();
                    assert_eq!(actual.len(), 2);
                    for i in 0..2 {
                        assert_eq!(actual[i]["id"], calls[i]["call_id"]);
                        assert_eq!(actual[i]["function"]["arguments"], calls[i]["arguments"]);
                        if stream {
                            assert_eq!(actual[i]["index"], i);
                        }
                    }
                }
            } else {
                assert!(!reasons.iter().any(|r| matches!(*r, "stop" | "tool_calls")));
                assert!(raw.contains("upstream_torn"), "{raw}");
            }
        }
    }
    relay_task.abort();
    upstream_task.abort();
    chat_completions::set_test_upstream_url(None);
}

#[tokio::test]
#[allow(clippy::await_holding_lock)]
async fn ten_minute_audio_and_video_share_the_chat_body_limit() {
    const SAMPLES: usize = 600 * 16_000;
    const BODY: usize = 32 * 1024 * 1024;
    let _guard = chat_completions::test_lever_guard();
    let hits = Arc::new(AtomicUsize::new(0));
    let count = hits.clone();
    let upstream = Router::new()
        .fallback(post(move |Json(p): Json<Value>| {
            let count = count.clone();
            async move {
                let index = count.fetch_add(1, Ordering::SeqCst);
                let parts = p["input"].as_array().unwrap().last().unwrap()["content"]
                    .as_array()
                    .unwrap();
                let types: Vec<_> = parts.iter().map(|x| x["type"].as_str().unwrap()).collect();
                match index {
                    0 => assert_eq!(types, ["input_text", "input_audio"]),
                    1 => assert_eq!(
                        types,
                        [
                            "input_text",
                            "input_image",
                            "input_text",
                            "input_image",
                            "input_audio"
                        ]
                    ),
                    _ => panic!("invalid input reached the provider"),
                }
                let data = parts.last().unwrap()["audio_url"]
                    .as_str()
                    .unwrap()
                    .strip_prefix("data:audio/wav;base64,")
                    .unwrap();
                let decoded = base64::engine::general_purpose::STANDARD
                    .decode(data)
                    .unwrap();
                assert_eq!(decoded.len(), 44 + 2 * SAMPLES);
                assert_eq!(&decoded[decoded.len() - 2..], &[0x34, 0x12]);
                (
                    [("content-type", "text/event-stream")],
                    sse(vec![message("ok"), completed(true)]),
                )
            }
        }))
        .layer(DefaultBodyLimit::max(BODY));
    let (upstream_url, upstream_task) = serve(upstream).await;
    chat_completions::set_test_upstream_url(Some(format!("{upstream_url}/responses")));
    let root = tempfile::tempdir().unwrap();
    account(root.path());
    let accounts = AccountRouter::load(root.path()).await.unwrap();
    let (url, relay_task) = serve(app_router(state(root.path(), accounts))).await;
    let client = reqwest::Client::new();
    let health: Value = client
        .get(format!("{url}/health"))
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
    assert_eq!(
        health["chat_limits"],
        json!({"max_request_bytes":BODY,"max_audio_seconds":600,"max_image_parts":20})
    );

    for (video, extra_sample, extra_byte, status) in [
        (false, false, false, 200),
        (true, false, false, 200),
        (false, true, false, 400),
        (true, true, false, 400),
        (true, false, true, 413),
    ] {
        let mut content = vec![json!({"type":"text","text":"0 s"})];
        if video {
            content.extend([
                json!({"type":"image_url","image_url":{"url":"https://example.test/first.jpg"}}),
                json!({"type":"text","text":"599 s"}),
                json!({"type":"image_url","image_url":{"url":"https://example.test/last.jpg"}}),
            ]);
        }
        let mut wav = core::models::test_wav(2 * (SAMPLES + usize::from(extra_sample)));
        wav[44 + 2 * SAMPLES - 2..44 + 2 * SAMPLES].copy_from_slice(&[0x34, 0x12]);
        let mut audio = json!({"type":"input_audio","input_audio":{"format":"wav"}});
        audio["input_audio"]["data"] =
            Value::String(base64::engine::general_purpose::STANDARD.encode(wav));
        content.push(audio);
        let mut request =
            json!({"model":"gpt-6.3-astra","stream":video,"messages":[{"role":"user"}]});
        request["messages"][0]["content"] = Value::Array(content);
        let mut bytes = serde_json::to_vec(&request).unwrap();
        drop(request);
        if video && !extra_sample {
            // Trailing JSON whitespace counts, too. The decoded WAV stays identical.
            assert!(bytes.len() < BODY);
            bytes.resize(BODY + usize::from(extra_byte), b' ');
        }
        let path = if video {
            "/v1/chat/completions"
        } else {
            "/chat/completions"
        };
        let response = client
            .post(format!("{url}{path}"))
            .header("content-type", "application/json")
            .body(bytes)
            .send()
            .await
            .unwrap();
        assert_eq!(response.status().as_u16(), status);
        let raw = response.text().await.unwrap();
        match status {
            200 if video => {
                assert_eq!(raw.matches("data: [DONE]").count(), 1);
                assert_eq!(raw.matches("\"finish_reason\":\"stop\"").count(), 1);
                assert!(raw.contains("\"total_tokens\":20"));
            }
            200 => {
                let answer: Value = serde_json::from_str(&raw).unwrap();
                assert_eq!(answer["choices"][0]["message"]["content"], "ok");
                assert_eq!(answer["usage"]["total_tokens"], 20);
            }
            400 => {
                assert!(raw.contains("invalid_message_content"));
                assert!(raw.contains("600 seconds"));
            }
            413 => assert!(raw.contains("request_too_large")),
            _ => unreachable!(),
        }
    }
    assert_eq!(hits.load(Ordering::SeqCst), 2);
    relay_task.abort();
    upstream_task.abort();
    chat_completions::set_test_upstream_url(None);
}
