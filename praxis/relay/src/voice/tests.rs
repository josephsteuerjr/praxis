use super::*;
use axum::{
    body::to_bytes,
    http::{HeaderMap, Uri},
};
use futures::StreamExt;
use serde_json::Value;
use std::sync::atomic::{AtomicUsize, Ordering};
use tempfile::TempDir;
use tokio::{io::AsyncReadExt, net::TcpListener};
use tower::ServiceExt;

const KEY: &str = "fixture-not-for-real-use-123456789";
const MODEL: &str = "gpt-6.2-sol";

async fn account() -> (TempDir, AccountRouter) {
    assert!(std::env::var_os("RELAY_ACCOUNT_STATE_FILE").is_none());
    let root = tempfile::tempdir().unwrap();
    crate::tests::write_test_account(root.path(), "primary", "acct-primary");
    crate::tests::write_test_account(root.path(), "secondary", "acct-secondary");
    let accounts = AccountRouter::load(root.path()).await.unwrap();
    (root, accounts)
}

fn fixture(mut voice: Voice, port: u16) -> Router {
    assert_ne!(port, 0);
    voice.fixture_url = Some(format!("http://127.0.0.1:{port}/backend-api/transcribe"));
    routes(Some(voice))
}

/// Opt-in local integration harness. Only the three voice routes exist, only
/// synthetic accounts are leased, and no operator or system proxy is used.
#[tokio::test]
#[ignore = "requires two loopback fakes, disposable key, explicit ports and a stdin pipe"]
async fn fixture_router() {
    let (_root, accounts) = account().await;
    let port = |name| std::env::var(name).unwrap().parse::<u16>().unwrap();
    let relay = port("PRAXIS_FIXTURE_RELAY_PORT");
    let stt = port("PRAXIS_FIXTURE_STT_PORT");
    let bridge = port("PRAXIS_VOICE_BRIDGE_PORT");
    assert!(relay > 0 && bridge > 0 && relay != bridge && relay != stt);
    let voice = Voice::configured(&accounts).expect("set a disposable PRAXIS_VOICE_KEY");
    let app = fixture(voice, stt);
    let listener = TcpListener::bind((std::net::Ipv4Addr::LOCALHOST, relay))
        .await
        .unwrap();
    println!("VOICE_FIXTURE_READY {relay}");
    axum::serve(listener, app)
        .with_graceful_shutdown(async {
            assert_eq!(tokio::io::stdin().read(&mut [0]).await.unwrap(), 0);
        })
        .await
        .unwrap();
}

async fn serve(app: Router) -> (u16, tokio::task::JoinHandle<()>) {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = listener.local_addr().unwrap().port();
    let handle = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
    (port, handle)
}

fn request(op: &str, body: Value) -> Request {
    axum::http::Request::post(format!("/v1/voice/{op}"))
        .header(header::CONTENT_TYPE, "application/json")
        .header(header::AUTHORIZATION, format!("Bearer {KEY}"))
        .body(Body::from(body.to_string()))
        .unwrap()
}

async fn send(app: &Router, op: &str, body: Value) -> Response {
    app.clone().oneshot(request(op, body)).await.unwrap()
}

async fn body(res: Response) -> String {
    String::from_utf8(
        to_bytes(res.into_body(), 1024 * 1024)
            .await
            .unwrap()
            .to_vec(),
    )
    .unwrap()
}

fn wav() -> Vec<u8> {
    b"RIFF\x26\0\0\0WAVEfmt \x10\0\0\0\x01\0\x01\0\x80\x3e\0\0\0\x7d\0\0\x02\0\x10\0data\x02\0\0\0\x00\x80".to_vec()
}

#[tokio::test]
async fn app_mounts_voice_without_general_api_key_or_cors() {
    let (root, accounts) = account().await;
    let app = crate::app_router(crate::AppState {
        config: Arc::new(crate::Config {
            codex_home: root.path().to_path_buf(),
            chatgpt_base_url: String::new(),
            model: String::new(),
            user_instructions: None,
            reasoning_effort: None,
            instructions_mode: None,
            parallel_tool_calls: false,
        }),
        accounts,
        catalog: crate::ModelCatalog::static_only(),
        limits: crate::LimitsCache::default(),
        client: reqwest::Client::new(),
    });
    for op in ["voices", "speech", "transcribe"] {
        let mut req = request(op, json!({"model":MODEL}));
        req.headers_mut().remove(header::AUTHORIZATION);
        req.headers_mut()
            .insert(header::ORIGIN, "https://example.test".parse().unwrap());
        let res = app.clone().oneshot(req).await.unwrap();
        assert!(matches!(res.status().as_u16(), 401 | 503));
        assert!(!res.headers().contains_key("access-control-allow-origin"));
    }
}

#[tokio::test]
async fn gates_and_validation_precede_provider_calls() {
    let (_root, accounts) = account().await;
    for key in [
        "x".repeat(31),
        "x".repeat(257),
        " ".repeat(34),
        "я".repeat(33),
    ] {
        assert!(Voice::new(&accounts, key, 5027).is_none());
    }
    let (port, server) =
        serve(Router::new().fallback(|| async { StatusCode::INTERNAL_SERVER_ERROR })).await;
    let app = fixture(Voice::new(&accounts, KEY.to_string(), port).unwrap(), port);
    let mut origin = request("voices", json!({"model":MODEL}));
    origin
        .headers_mut()
        .insert(header::ORIGIN, "https://example.test".parse().unwrap());
    assert_eq!(app.clone().oneshot(origin).await.unwrap().status(), 400);
    assert_eq!(
        send(&app, "voices", json!({"model":"x".repeat(1024)}))
            .await
            .status(),
        413
    );
    for op in ["voices", "speech", "transcribe"] {
        assert_eq!(send(&routes(None), op, json!({})).await.status(), 503);
        for auth in [
            None,
            Some("Bearer wrong"),
            Some("Basic invalid"),
            Some("duplicate"),
        ] {
            let mut req = request(op, json!({}));
            if auth != Some("duplicate") {
                req.headers_mut().remove(header::AUTHORIZATION);
            }
            if let Some(value) = auth {
                req.headers_mut()
                    .append(header::AUTHORIZATION, value.parse().unwrap());
            }
            let res = app.clone().oneshot(req).await.unwrap();
            assert_eq!(res.status(), 401);
            assert!(!res.headers().contains_key("access-control-allow-origin"));
            assert_eq!(body(res).await, r#"{"error":"unauthorized"}"#);
        }
        let res = send(&app, op, json!({"model":"gpt-6.2-sol-local", "text":"test", "voice":"ash", "wav":STANDARD.encode(wav())})).await;
        assert!(res.status().is_client_error());
    }
    for model in [
        "gpt-6-astra",
        "gpt-6.1-sol",
        "gpt-6.2-sol ",
        "GPT-6.2-SOL",
        "gpt-6.2-sol-extra",
        "gpt-6.4-astra",
    ] {
        assert!(send(&app, "voices", json!({"model":model}))
            .await
            .status()
            .is_client_error());
    }
    for bad in [json!([MODEL]), json!({"model":{"gpt-6.2-sol":null}})] {
        assert_eq!(send(&app, "voices", bad).await.status(), 400);
    }
    for value in [
        json!({"model":MODEL, "wav":"not-a-file"}),
        json!({"model":MODEL, "wav":STANDARD.encode(&wav()[..44])}),
        json!({"model":MODEL, "wav":STANDARD.encode(wav()), "url":"file:///x"}),
    ] {
        assert!(send(&app, "transcribe", value)
            .await
            .status()
            .is_client_error());
    }
    for (name, text) in [
        ("ash", " ".to_string()),
        ("ASH", "ok".into()),
        ("ash", "ж".repeat(1501)),
    ] {
        assert_eq!(
            send(
                &app,
                "speech",
                json!({"model":MODEL,"text":text,"voice":name})
            )
            .await
            .status(),
            400
        );
    }
    server.abort();
}

#[tokio::test]
async fn dictation_is_one_multipart_post_no_redirect_or_response_leak() {
    let (_root, accounts) = account().await;
    let hits = Arc::new(AtomicUsize::new(0));
    let count = hits.clone();
    let fake = Router::new().route("/backend-api/transcribe", post(move |headers: HeaderMap, data: Bytes| {
        let idx = count.fetch_add(1, Ordering::SeqCst);
        async move {
            assert_eq!(headers["chatgpt-account-id"], "acct-primary");
            assert_eq!(headers["authorization"], "Bearer synthetic-primary");
            let b = headers["content-type"].to_str().unwrap().strip_prefix("multipart/form-data; boundary=").unwrap();
            uuid::Uuid::parse_str(b).unwrap();
            let mut expected = format!("--{b}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"audio.wav\"\r\nContent-Type: audio/wav\r\n\r\n").into_bytes();
            expected.extend(wav());
            expected.extend(format!("\r\n--{b}--\r\n").bytes());
            assert_eq!(data, expected);
            match idx {
                0 => Json(json!({"text":"привет", "extra":"private"})).into_response(),
                1 => (StatusCode::TOO_MANY_REQUESTS, "private").into_response(),
                2 => axum::response::Redirect::temporary("/backend-api/transcribe").into_response(),
                3 => Json(json!({"text":"private".repeat(10000)})).into_response(),
                4 => Json(json!({"text":" \n "})).into_response(),
                5 => (StatusCode::PARTIAL_CONTENT, Json(json!({"text":"private"}))).into_response(),
                6 => Json(json!({"text":"private", "error":"failed"})).into_response(),
                _ => Json(json!({"text":null})).into_response(),
            }
        }
    }));
    let (port, task) = serve(fake).await;
    let app = fixture(Voice::new(&accounts, KEY.to_owned(), port).unwrap(), port);
    for (idx, status) in [200, 429, 502, 502, 502, 502, 502, 502].into_iter().enumerate() {
        let res = send(
            &app,
            "transcribe",
            json!({"model":"gpt-6.3-astra", "wav":STANDARD.encode(wav())}),
        )
        .await;
        assert_eq!(res.status(), status);
        assert_eq!(res.headers()["cache-control"], "no-store");
        let text = body(res).await;
        assert!(!text.contains("private"));
        if idx == 0 {
            assert_eq!(text, r#"{"text":"привет"}"#);
        } else if matches!(idx, 4..=6) {
            assert_eq!(text, r#"{"error":"transcription_failed"}"#);
        }
        assert_eq!(hits.load(Ordering::SeqCst), idx + 1);
        assert_eq!(accounts.active_slot().await, "primary");
    }
    task.abort();
}

#[tokio::test]
async fn bridge_is_private_and_speech_requires_valid_framing() {
    let (_root, accounts) = account().await;
    let fake = Router::new().fallback(post(
        |uri: Uri, headers: HeaderMap, Json(data): Json<Value>| async move {
            assert_eq!(headers["authorization"], format!("Bearer {KEY}"));
            assert!(!headers.contains_key("chatgpt-account-id"));
            if uri.path() == "/v1/voice/voices" {
                assert_eq!(data, json!({"model":"gpt-6.2-astra"}));
                return Json(json!({"voices":["ash"],"selected":"ash"})).into_response();
            }
            assert_eq!(uri.path(), "/v1/voice/speech");
            assert_eq!(data["model"], MODEL);
            assert_eq!(data["voice"], "ash");
            let text = data["text"].as_str().unwrap();
            let chunks = match text {
                "redirect" => {
                    return axum::response::Redirect::temporary("/v1/voice/other").into_response()
                }
                "reject" => {
                    return (
                        StatusCode::CONFLICT,
                        Json(json!({"error":"voice_not_selected"})),
                    )
                        .into_response()
                }
                "private" => {
                    return (StatusCode::BAD_REQUEST, Json(json!({"error":"private"})))
                        .into_response()
                }
                "eof" => vec!["{\"type\":\"audio\",\"pcm\":\"AAA=\"}\n"],
                "extra" => vec!["{\"type\":\"audio\",\"pcm\":\"AAA=\"}\n{\"type\":\"done\"}\n{\"type\":\"error\",\"error\":\"private\"}\n"],
                "empty" => vec!["{\"type\":\"done\"}\n"],
                "invalid" => vec!["{\"type\":\"audio\",\"pcm\":\"AA==\"}\n{\"type\":\"done\"}\n"],
                "error" => vec!["{\"type\":\"error\",\"error\":\"private\"}\n"],
                _ => {
                    assert_eq!(text.len(), 3000);
                    vec![
                        "{\"type\":\"aud",
                        "io\",\"pcm\":\"AAA=\"}\n{\"type\":\"done\"}\n",
                    ]
                }
            };
            let stream = futures::stream::iter(chunks.into_iter().map(Ok::<_, Infallible>));
            ([(header::CONTENT_TYPE, NDJSON)], Body::from_stream(stream)).into_response()
        },
    ));
    let (port, task) = serve(fake).await;
    let app = fixture(Voice::new(&accounts, KEY.to_owned(), port).unwrap(), port);
    let catalog = send(&app, "voices", json!({"model":"gpt-6.2-astra"})).await;
    assert_eq!(
        body(catalog).await,
        r#"{"voices":["ash"],"selected":"ash"}"#
    );
    for (text, status, code) in [
        ("redirect", 502, "bridge_error"),
        ("reject", 409, "voice_not_selected"),
        ("private", 400, "bridge_error"),
        ("eof", 200, "bridge_stream_failed"),
        ("empty", 200, "bridge_stream_failed"),
        ("extra", 200, "bridge_stream_failed"),
        ("error", 200, "bridge_error"),
        ("invalid", 200, "bridge_stream_failed"),
        (&*"ж".repeat(1500), 200, "done"),
    ] {
        let res = send(
            &app,
            "speech",
            json!({"model":MODEL,"voice":"ash","text":text}),
        )
        .await;
        assert_eq!(res.status(), status);
        if status == 200 {
            assert_eq!(res.headers()["content-type"], NDJSON);
        }
        let raw = body(res).await;
        assert!(raw.contains(code), "{raw}");
        assert!(!raw.contains("private"));
        if code == "done" {
            assert_eq!(
                raw,
                "{\"type\":\"audio\",\"pcm\":\"AAA=\"}\n{\"type\":\"done\"}\n"
            );
        } else {
            assert!(!raw.contains("done"));
        }
    }
    task.abort();
}

#[tokio::test]
async fn downstream_drop_cancels_pending_bridge_read() {
    struct Guard(Arc<tokio::sync::Notify>);
    impl Drop for Guard {
        fn drop(&mut self) {
            self.0.notify_one();
        }
    }
    let (_root, accounts) = account().await;
    let notify = Arc::new(tokio::sync::Notify::new());
    let dropped = notify.clone();
    let fake = Router::new().fallback(post(move || {
        let dropped = dropped.clone();
        async move {
            let stream = async_stream::stream! {
                let _guard = Guard(dropped);
                yield Ok::<_, Infallible>("{\"type\":\"audio\",\"pcm\":\"AAA=\"}\n");
                std::future::pending::<()>().await;
            };
            ([(header::CONTENT_TYPE, NDJSON)], Body::from_stream(stream))
        }
    }));
    let (port, task) = serve(fake).await;
    let app = fixture(Voice::new(&accounts, KEY.to_owned(), port).unwrap(), port);
    let res = send(
        &app,
        "speech",
        json!({"model":MODEL,"voice":"ash","text":"ok"}),
    )
    .await;
    let mut stream = res.into_body().into_data_stream();
    let chunk = tokio::time::timeout(Duration::from_secs(2), stream.next())
        .await
        .unwrap()
        .unwrap()
        .unwrap();
    assert!(std::str::from_utf8(&chunk).unwrap().contains("audio"));
    drop(stream);
    tokio::time::timeout(Duration::from_secs(2), notify.notified())
        .await
        .unwrap();
    task.abort();
}
