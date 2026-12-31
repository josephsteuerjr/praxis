//! Downstream wire choice over one upstream producer. The lazy JSON body owns
//! the receiver just like SSE does: a disconnected client cancels upstream.
use crate::core::models::ResponseEvent;
use axum::{
    body::Body,
    http::header,
    response::{IntoResponse, Response},
};
use futures::{Stream, StreamExt};
use serde_json::{json, Value};
use std::collections::BTreeMap;

pub fn json_response<S>(events: S) -> Response
where
    S: Stream<Item = anyhow::Result<ResponseEvent>> + Unpin + Send + 'static,
{
    let body = async_stream::stream! {
        let document = collect(events).await;
        yield Ok::<_, std::convert::Infallible>(serde_json::to_vec(&document)
            .expect("a JSON Value always serializes"));
    };
    (
        [(header::CONTENT_TYPE, "application/json")],
        Body::from_stream(body),
    )
        .into_response()
}

// Match Praxis's SSE collector: a final empty output array does not erase
// hosted actions already observed in this response. Only relay-owned fields
// arrive here, from hosted_provider_observation.
fn merge_observation(stored: &mut Option<Value>, mut packet: Value) {
    let Some(mut previous) = stored.take() else {
        *stored = Some(packet);
        return;
    };
    if packet["response_id"].is_null() {
        packet["response_id"] = previous["response_id"].take();
    }
    for key in ["truncated", "invalid_events"] {
        if previous[key] == true {
            packet[key] = json!(true);
        }
    }
    let mut items = previous["events"].take();
    if let (Some(items), Value::Array(events)) = (items.as_array_mut(), packet["events"].take()) {
        for mut item in events {
            if let Some(old) = items.iter_mut().find(|old| old["item_id"] == item["item_id"]) {
                if matches!(old["status"].as_str(), Some("completed" | "failed"))
                    && !matches!(item["status"].as_str(), Some("completed" | "failed"))
                {
                    continue;
                }
                if item.get("action_type").is_none() && old["action_type"].is_string() {
                    item["action_type"] = old["action_type"].take();
                }
                *old = item;
            } else if items.len() < 256 {
                items.push(item);
            } else {
                packet["truncated"] = json!(true);
            }
        }
    }
    if packet["truncated"] == true || packet["invalid_events"] == true {
        packet["coverage"] = json!("partial");
    }
    packet["events"] = items;
    *stored = Some(packet);
}

async fn collect<S>(mut events: S) -> Value
where
    S: Stream<Item = anyhow::Result<ResponseEvent>> + Unpin,
{
    let mut content = String::new();
    let mut tools: BTreeMap<u64, Value> = BTreeMap::new();
    let mut finish = None;
    let mut usage = None;
    let mut service_tier = None;
    let mut observation = None;
    let mut terminal = None;
    let mut failure = None;
    let mut generation = None;
    let mut id = None;
    let mut created = None;
    let mut served_model = String::new();
    while let Some(result) = events.next().await {
        let event = match result {
            Ok(event) => event,
            Err(error) => {
                failure = Some(
                    json!({"code":"stream_error", "message":error.to_string(), "type":"stream_error"}),
                );
                break;
            }
        };
        id = Some(event.id.clone());
        created = Some(event.created);
        if event.service_tier.is_some() {
            service_tier = event.service_tier.clone();
        }
        if event.usage.is_some() {
            usage = event.usage.clone();
        }
        if let Some(packet) = event.relay_provider_observation {
            merge_observation(&mut observation, packet);
        }
        if let Some(model) = event.relay_served_model {
            served_model = model;
        }
        if event.relay_generation.is_some() {
            generation = event.relay_generation;
        }
        if let Some(value) = event.relay_terminal {
            failure = Some(json!({"code":value.code, "message":value.message,
                                  "type":"relay_error"}));
            terminal = Some(value);
            break;
        }
        for choice in event.choices {
            if let Some(reason) = choice.finish_reason.as_deref() {
                if !matches!(reason, "stop" | "tool_calls" | "length" | "content_filter") {
                    failure = Some(json!({"code":reason,
                            "message":choice.delta.content.as_deref().unwrap_or("Upstream completion failed"),
                            "type":"relay_error"}));
                    break;
                }
                finish = Some(reason.to_string());
            }
            if let Some(text) = choice.delta.content {
                content.push_str(&text);
            }
            if let Some(Value::Array(calls)) = choice.delta.tool_calls {
                for call in calls {
                    let index = call["index"].as_u64().unwrap_or(0);
                    let target = tools.entry(index).or_insert_with(|| {
                        json!({
                            "type":"function", "function":{"name":"", "arguments":""}
                        })
                    });
                    for key in ["id", "type"] {
                        if let Some(value) = call.get(key) {
                            target[key] = value.clone();
                        }
                    }
                    for key in ["name", "arguments"] {
                        if let Some(fragment) = call["function"][key].as_str() {
                            let mut text =
                                target["function"][key].as_str().unwrap_or("").to_string();
                            text.push_str(fragment);
                            target["function"][key] = Value::String(text);
                        }
                    }
                }
            }
        }
        if failure.is_some() {
            break;
        }
    }
    if finish.is_none() && failure.is_none() {
        failure = Some(
            json!({"code":"upstream_torn", "message":"Upstream ended without a completion terminal", "type":"relay_error"}),
        );
    }
    let mut message = json!({"role":"assistant", "content":if content.is_empty() { Value::Null } else { Value::String(content) }});
    if !tools.is_empty() && finish.as_deref() == Some("tool_calls") {
        message["tool_calls"] = Value::Array(tools.into_values().collect());
    }
    let mut document = json!({
        "id":id.unwrap_or_else(|| format!("chatcmpl-{}", uuid::Uuid::new_v4())),
        "object":"chat.completion", "created":created.unwrap_or_else(|| chrono::Utc::now().timestamp()),
        "model":served_model,
        "choices":[{"index":0,"message":message,"finish_reason":finish}]
    });
    if !served_model.is_empty() && failure.is_none() {
        document["relay_served_model"] = json!(served_model);
    }
    if let Some(value) = usage {
        document["usage"] = serde_json::to_value(value).expect("usage serializes");
    }
    if let Some(value) = service_tier {
        document["service_tier"] = json!(value);
    }
    if let Some(value) = observation {
        document["relay_provider_observation"] = value;
    }
    if let Some(value) = generation {
        document["relay_generation"] = value;
    }
    if let Some(value) = terminal {
        document["relay_terminal"] = serde_json::to_value(value).expect("terminal serializes");
    }
    if let Some(error) = failure {
        // Partial output and transport prose must not become an executable model
        // answer. Keep the failure (and measured usage) in the same response.
        document["error"] = error;
        document["model"] = json!("");
        document["choices"][0]["message"] = json!({"role":"assistant", "content":null});
        document["choices"][0]["finish_reason"] = json!("error");
    }
    document
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn review_json_keeps_observed_search_when_the_final_output_is_empty() {
        let chunk = |id: &str, coverage: &str, items: Value, finish: Value| {
            serde_json::from_value::<ResponseEvent>(json!({
                "id":id, "created":1, "object":"chat.completion.chunk","model":"served",
                "choices":[{"index":0,"delta":{},"finish_reason":finish}],
                "relay_provider_observation":{"schema":"relay.provider-observation.v1",
                    "response_id":"r1","coverage":coverage,"events":items,
                    "invalid_events":false,"truncated":false}
            })).unwrap()
        };
        let first = chunk("a", "partial", json!([{
            "item_id":"ws_1","status":"searching","tool_type":"web_search","action_type":"search"
        }]), Value::Null);
        let second = chunk("b", "partial", json!([{
            "item_id":"ws_1","status":"completed","tool_type":"web_search"
        }]), Value::Null);
        let mut end = chunk("c", "complete", json!([]), json!("stop"));
        end.relay_served_model = Some("served".into());
        let document = collect(futures::stream::iter([Ok(first), Ok(second), Ok(end)])).await;
        let obs = &document["relay_provider_observation"];
        assert_eq!(obs["coverage"], "complete");
        assert_eq!(obs["events"].as_array().unwrap().len(), 1);
        assert_eq!(obs["events"][0]["status"], "completed");
        assert_eq!(obs["events"][0]["action_type"], "search");
        assert_eq!(document["model"], "served");
    }
}
