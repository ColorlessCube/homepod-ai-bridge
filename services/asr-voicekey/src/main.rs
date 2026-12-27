//! 把 voicekey 的微信离线、豆包云端识别引擎包成兼容 OpenAI 的转写接口，供语音大脑调用。
//!
//! POST /v1/audio/transcriptions，表单字段 file（16 kHz 单声道 WAV）和 model
//! （wechat-offline、doubao），返回 {"text": "..."}。
//!
//! GET /v1/audio/stream?model=…，WebSocket，边说边识别：声音是 16 kHz 单声道 16 位小端采样，放在二进制消息里；
//! 说完发一条任意文字消息，返回 {"text": "..."} 或 {"error": {"message": "..."}}。中途断开就作废。

use std::path::{Path, PathBuf};
use std::sync::Arc;

use anyhow::{anyhow, bail, ensure, Context, Result};
use axum::extract::ws::{Message, WebSocket, WebSocketUpgrade};
use axum::extract::{DefaultBodyLimit, Multipart, Query, State};
use axum::http::StatusCode;
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use md5::{Digest, Md5};
use serde::Deserialize;
use serde_json::{json, Value};
use tokio::sync::mpsc;
use voicekey_core::{DoubaoEngine, Engine};
use voicekey_wtlocal::{pack, LocalEngine};

const DATA: &str = "/data";
const FRAME: usize = 320; // 16 kHz 下 20 毫秒

struct Engines {
    wechat_offline: LocalEngine,
    doubao: DoubaoEngine,
}

impl Engines {
    fn get(&self, model: &str) -> Result<&dyn Engine> {
        match model {
            "wechat-offline" => Ok(&self.wechat_offline),
            "doubao" => Ok(&self.doubao),
            _ => Err(anyhow!("没有这个识别引擎：{model}")),
        }
    }
}

#[derive(Deserialize)]
struct Choice {
    model: String,
}

type Reply = (StatusCode, Json<Value>);

#[tokio::main]
async fn main() -> Result<()> {
    let data_dir = std::env::var("VOICEKEY_DATA_DIR").unwrap_or_else(|_| DATA.to_string());
    let bind_addr = std::env::var("VOICEKEY_BIND").unwrap_or_else(|_| "0.0.0.0:8000".to_string());
    std::fs::create_dir_all(&data_dir).ok();
    voicekey_core::util::set_data_dir(PathBuf::from(&data_dir));
    let model_dir = Path::new(&data_dir).join("wechat-offline");
    tokio::spawn(prepare_offline(model_dir.clone()));
    let engines = Arc::new(Engines {
        wechat_offline: LocalEngine { dir: model_dir },
        doubao: DoubaoEngine,
    });
    let app = Router::new()
        .route("/healthz", get(|| async { "ok" }))
        .route("/v1/audio/transcriptions", post(transcribe))
        .route("/v1/audio/stream", get(stream))
        .layer(DefaultBodyLimit::max(10 * 1024 * 1024))
        .with_state(engines);
    let listener = tokio::net::TcpListener::bind(&bind_addr).await?;
    Ok(axum::serve(listener, app).await?)
}

async fn transcribe(State(engines): State<Arc<Engines>>, form: Multipart) -> Reply {
    let (samples, model) = match read_form(form).await {
        Ok(parts) => parts,
        Err(error) => return fail(StatusCode::BAD_REQUEST, error),
    };
    let engine = match engines.get(&model) {
        Ok(engine) => engine,
        Err(error) => return fail(StatusCode::BAD_REQUEST, error),
    };
    let (sender, audio) = mpsc::unbounded_channel();
    for chunk in samples.chunks(FRAME) {
        let mut frame = chunk.to_vec();
        frame.resize(FRAME, 0);
        let _ = sender.send(frame);
    }
    drop(sender);
    match engine.run(audio, Box::new(|_| {})).await {
        Ok(text) => (StatusCode::OK, Json(json!({ "text": text }))),
        Err(error) => fail(StatusCode::BAD_GATEWAY, error),
    }
}

async fn stream(
    State(engines): State<Arc<Engines>>,
    Query(choice): Query<Choice>,
    upgrade: WebSocketUpgrade,
) -> Response {
    if let Err(error) = engines.get(&choice.model) {
        return fail(StatusCode::BAD_REQUEST, error).into_response();
    }
    upgrade.on_upgrade(move |mut socket| async move {
        let Some(heard) = listen(engines.get(&choice.model), &mut socket).await else { return };
        let reply = match heard {
            Ok(text) => json!({ "text": text }),
            Err(error) => fail(StatusCode::BAD_GATEWAY, error).1 .0,
        };
        let _ = socket.send(Message::text(reply.to_string())).await;
        let _ = socket.send(Message::Close(None)).await;
    })
}

/// 声音到一点就送一点；没说完就断开时返回 None，识别随之停止。
async fn listen(engine: Result<&dyn Engine>, socket: &mut WebSocket) -> Option<Result<String>> {
    let (sender, audio) = mpsc::unbounded_channel();
    let mut sender = Some(sender);
    let mut pending: Vec<i16> = Vec::new();
    let mut hearing = match engine {
        Ok(engine) => engine.run(audio, Box::new(|_| {})),
        Err(error) => return Some(Err(error)),
    };
    loop {
        let message = tokio::select! {
            heard = &mut hearing => return Some(heard),
            message = socket.recv() => message,
        };
        match (message, &sender) {
            (Some(Ok(Message::Binary(bytes))), Some(open)) => {
                pending.extend(bytes.chunks_exact(2).map(|pair| i16::from_le_bytes([pair[0], pair[1]])));
                let whole = pending.len() / FRAME * FRAME;
                for frame in pending.drain(..whole).collect::<Vec<_>>().chunks(FRAME) {
                    let _ = open.send(frame.to_vec());
                }
            }
            (Some(Ok(Message::Text(_))), Some(open)) => {
                if !pending.is_empty() {
                    pending.resize(FRAME, 0);
                    let _ = open.send(std::mem::take(&mut pending));
                }
                sender = None;
            }
            (Some(Ok(Message::Close(_)) | Err(_)) | None, _) => return None,
            _ => {}
        }
    }
}

async fn read_form(mut form: Multipart) -> Result<(Vec<i16>, String)> {
    let (mut samples, mut model) = (None, String::new());
    while let Some(field) = form.next_field().await? {
        match field.name() {
            Some("file") => samples = Some(read_wav(&field.bytes().await?)?),
            Some("model") => model = field.text().await?,
            _ => {}
        }
    }
    Ok((samples.context("缺少 file")?, model))
}

fn read_wav(data: &[u8]) -> Result<Vec<i16>> {
    let reader = hound::WavReader::new(data)?;
    let spec = reader.spec();
    ensure!(
        (spec.sample_rate, spec.channels, spec.bits_per_sample) == (16000, 1, 16),
        "只接受 16 kHz 单声道 16 位的 WAV"
    );
    Ok(reader.into_samples::<i16>().collect::<Result<_, _>>()?)
}

fn fail(status: StatusCode, error: anyhow::Error) -> Reply {
    eprintln!("识别失败：{error:#}");
    (status, Json(json!({ "error": { "message": format!("{error:#}") } })))
}

/// 首次启动时从腾讯的下载地址取官方离线语音包（约 100 MB），解出模型并载入。
async fn prepare_offline(dir: PathBuf) {
    if !dir.exists() {
        println!("正在下载微信离线语音包");
        if let Err(error) = download_offline(&dir).await {
            eprintln!("微信离线语音包没有准备好，重启容器会再试：{error:#}");
            return;
        }
    }
    LocalEngine { dir }.prewarm().await;
    println!("微信离线识别已就绪");
}

async fn download_offline(dir: &Path) -> Result<()> {
    let body = reqwest::get(pack::URL).await?.error_for_status()?.bytes().await?;
    let digest: String = Md5::digest(&body).iter().map(|byte| format!("{byte:02x}")).collect();
    if digest != pack::MD5 {
        bail!("语音包校验值不对");
    }
    let file = dir.with_extension("apk");
    tokio::fs::write(&file, &body).await?;
    let (source, target) = (file.clone(), dir.to_path_buf());
    tokio::task::spawn_blocking(move || pack::unpack(&source, &target)).await??;
    Ok(tokio::fs::remove_file(&file).await?)
}
