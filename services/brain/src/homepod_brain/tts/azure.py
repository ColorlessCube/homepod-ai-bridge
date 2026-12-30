"""显式启用的 Azure Speech 晓晓备用通道。只接收待朗读文本。"""

from __future__ import annotations

import os
import re
from collections.abc import AsyncGenerator
from xml.sax.saxutils import escape

import aiohttp
import numpy as np

from ..config import secret

_VOICE = "zh-CN-XiaoxiaoNeural"
# 仅接受微软神经语音区域。配置不能指定 URL、路径、端口或自定义域。
_HOSTS = {
    r: f"{r}.tts.speech.microsoft.com"
    for r in (
        "australiaeast brazilsouth canadacentral canadaeast centralus eastasia eastus eastus2 francecentral "
        "germanywestcentral centralindia italynorth japaneast japanwest koreacentral northcentralus northeurope "
        "norwayeast qatarcentral southafricanorth southcentralus southeastasia swedencentral switzerlandnorth "
        "switzerlandwest uaenorth uksouth ukwest westcentralus westeurope westus westus2 westus3"
    ).split()
}
_HOSTS.update({r: f"{r}.tts.speech.azure.cn" for r in ("chinaeast2", "chinanorth2", "chinanorth3")})


def configured(http: aiohttp.ClientSession, voice: str, rate: str) -> AzureVoice | None:
    if os.getenv("BRAIN_AZURE_TTS_ENABLED") != "1" or voice != _VOICE:
        return None
    region = os.getenv("AZURE_SPEECH_REGION", "").lower()
    if region not in _HOSTS or not re.fullmatch(r"[+-][0-9]+%", rate):
        return None
    try:
        key = secret("AZURE_SPEECH_KEY")
    except ValueError:
        return None
    if not key or not re.fullmatch(r"[!-~]+", key):
        return None
    return AzureVoice(http, region, rate, key)


class AzureVoice:
    def __init__(self, http: aiohttp.ClientSession, region: str, rate: str, key: str):
        self._http = http
        self._url = f"https://{_HOSTS[region]}/cognitiveservices/v1"
        self._rate = rate
        self._key = key

    async def synthesize(self, text: str) -> AsyncGenerator[np.ndarray]:
        if not text.strip() or self._http.closed:
            raise ValueError("Azure 语音请求不可用")
        ssml = (
            '<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" xml:lang="zh-CN">'
            f'<voice name="{_VOICE}"><prosody rate="{self._rate}">{escape(text)}</prosody></voice></speak>'
        )
        headers = {
            "Content-Type": "application/ssml+xml",
            "X-Microsoft-OutputFormat": "raw-48khz-16bit-mono-pcm",
            "User-Agent": "HomePod-Brain",
            "Ocp-Apim-Subscription-Key": self._key,
        }
        # 仅共享连接池，不继承默认认证、Cookie、代理和重试中间件。
        try:
            async with (
                aiohttp.ClientSession(
                    connector=self._http.connector,
                    connector_owner=False,
                    cookie_jar=aiohttp.DummyCookieJar(),
                    timeout=aiohttp.ClientTimeout(total=None, sock_connect=3, sock_read=6),
                ) as session,
                session.post(self._url, data=ssml.encode(), headers=headers, allow_redirects=False) as response,
            ):
                if response.status != 200 or response.content_type not in (
                    "audio/pcm",
                    "audio/x-pcm",
                    "audio/raw",
                    "application/octet-stream",
                ):
                    raise ValueError("Azure 语音响应无效")
                # HTTP 分块可能会把一个 16 位样本分成两次传输。
                rest = b""
                sounded = False
                async for chunk in response.content.iter_chunked(4096):
                    data = rest + chunk
                    end = len(data) & ~1
                    rest = data[end:]
                    if end:
                        pcm = np.frombuffer(data[:end], dtype="<i2")
                        sounded = sounded or bool(pcm.any())
                        yield pcm
                if rest or not sounded:
                    raise ValueError("Azure 语音没有返回完整音频")
                return
        except (aiohttp.ClientError, OSError, ValueError):
            # 不向上层交付可能包含请求头、SSML 和服务器响应的原始异常。
            pass
        raise ValueError("Azure 语音合成失败")
