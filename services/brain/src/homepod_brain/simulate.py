"""演练入口：代替上游代理，把文字或音频连同模拟的 Siri 结果发给正在运行的服务。"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp

from .audio import FRAME_MS, OPUS_RATE, encode_ogg_opus, split_ogg_opus, to_pcm
from .models import AudioClip

_FIRST_BATCH = 40  # HomePod 开口后的第一批约 0.8 秒，后面每批几十到两百多毫秒（2026-12-23 书房录制）
_BATCH = 8


@dataclass
class Answer:
    plan: dict[str, Any]
    waited: float  # 说完到第一批声音，没有声音时到计划，秒
    gap: float = 0.0  # 收到就播的话，中间最长断多久，秒


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--url", default=os.environ.get("BRAIN_URL", "http://127.0.0.1:8790"), help="服务地址")
    parser.add_argument("--text", help="直接给出文字，跳过语音识别")
    parser.add_argument("--audio", type=Path, help="音频文件（wav、ogg、mp3 等），走语音识别")
    parser.add_argument("--live", action="store_true", help="像 HomePod 那样按说话的速度边说边送 --audio")
    parser.add_argument("--request", type=Path, help="重放从请求记录里取出的原文")
    parser.add_argument("--siri-text", help="模拟 Siri 听到的文字")
    parser.add_argument("--siri-reply", help="模拟 Siri 的回答")
    parser.add_argument("--siri-later", action="store_true", help="Siri 的结果等处理完再补报，和同时发送时一样")
    parser.add_argument("--mode", choices=["passthrough", "rewrite_text_own_tts"], help="直接指定回复模式")
    parser.add_argument("--save", type=Path, help="把回复语音存成 Ogg 文件")


def run(args: argparse.Namespace) -> int:
    body = json.loads(args.request.read_text(encoding="utf-8")) if args.request else {}
    if args.text:
        body["text"] = args.text
    if args.audio:
        data = base64.b64encode(args.audio.read_bytes()).decode()
        body["audio"] = {"encoding": args.audio.suffix.lstrip(".") or "container", "data_base64": data}
    siri = {"transcript": args.siri_text, "reply_text": args.siri_reply}
    body.setdefault("siri", {}).update({key: value for key, value in siri.items() if value})
    if args.mode:
        body["reply_mode"] = args.mode
    body["include_audio"] = args.live
    later = {"siri": body.pop("siri"), "include_audio": False} if args.siri_later else None
    try:
        if args.live:
            packets = _opus_packets(body.pop("audio"))
            answer = asyncio.run(speak(args.url, os.environ.get("BRAIN_API_TOKEN"), packets, body))
            plan = answer.plan
            told = "出声" if plan["audio"] else "收到回复计划"
            broken = f"，中间最长断 {answer.gap:.2f} 秒" if answer.gap else ""
            print(f"说完后 {answer.waited:.2f} 秒{told}{broken}", file=sys.stderr)
        else:
            plan = json.loads(_call(f"{args.url}/v1/process", body))
        if later:
            plan = json.loads(_call(f"{args.url}/v1/requests/{plan['request_id']}", later))
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        if args.save and plan["audio"]:
            args.save.write_bytes(_call(args.url + plan["audio"]["url"]))
            print(f"回复语音已存到 {args.save}", file=sys.stderr)
    except urllib.error.HTTPError as exc:
        print(exc.read().decode(), file=sys.stderr)
        return 1
    except (urllib.error.URLError, aiohttp.ClientError) as exc:
        print(f"连不上 {args.url}：{exc}", file=sys.stderr)
        return 1
    return 0


async def speak(url: str, token: str | None, packets: Sequence[bytes], start: dict[str, Any]) -> Answer:
    """按说话的速度送完一段录音，再收完回复。"""
    encoded = [base64.b64encode(packet).decode() for packet in packets]
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with aiohttp.ClientSession() as http, http.ws_connect(f"{url}/v1/stream", headers=headers) as socket:
        await socket.send_json({**start, "type": "start"})
        began = time.monotonic() - _FIRST_BATCH * FRAME_MS / 1000
        for at in [0, *range(_FIRST_BATCH, len(encoded), _BATCH)]:
            batch = encoded[at : at + (_BATCH if at else _FIRST_BATCH)]
            await asyncio.sleep(began + (at + len(batch)) * FRAME_MS / 1000 - time.monotonic())
            await socket.send_json({"type": "audio", "packets_base64": batch})
        await socket.send_json({"type": "end"})
        ended = time.monotonic()
        plan = await socket.receive_json()
        if plan["type"] == "error":
            raise SystemExit(plan["error"]["message"])
        answer = Answer(plan, time.monotonic() - ended)
        played = 0.0
        while (message := await socket.receive_json())["type"] == "audio":
            since = time.monotonic() - ended
            if not played:
                answer.waited = since
            answer.gap = max(answer.gap, since - answer.waited - played)
            played += len(message["packets_base64"]) * FRAME_MS / 1000
        return answer


def _opus_packets(audio: dict[str, Any]) -> Sequence[bytes]:
    clip = AudioClip(audio["encoding"], base64.b64decode(audio["data_base64"]))
    return split_ogg_opus(encode_ogg_opus(to_pcm(clip, OPUS_RATE), OPUS_RATE))[0]


def _call(url: str, body: Any = None) -> bytes:
    headers = {"Content-Type": "application/json"}
    if token := os.environ.get("BRAIN_API_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body).encode() if body is not None else None
    with urllib.request.urlopen(urllib.request.Request(url, data, headers), timeout=60) as response:
        return response.read()
