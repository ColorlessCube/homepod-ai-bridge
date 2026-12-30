"""读取并校验配置：内置默认值 defaults.yaml，加上用户自己的 brain.yaml 和前端改动。

配置文件里只写密钥所在环境变量的名字，不写密钥本身；前端填写的密钥独立保存在 data/secrets.json（0600）。
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from . import secrets as secret_store
from .models import Category, ReplyMode
from .problems import problems
from .text import normalize, sayings

_ENV_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


class ConfigError(Exception):
    """配置写错了，服务不应启动。problems 是每处错误的位置和原因。"""

    def __init__(self, message: str, problems: list[tuple[tuple[int | str, ...], str]] | None = None) -> None:
        super().__init__(message)
        self.problems = problems or []


def secret(name: str | None) -> str | None:
    """按名字取密钥：先看网页前端保存的密钥，再看环境变量和 *_FILE 挂载文件。"""
    return secret_store.get(name)


def _env_name(value: str) -> str:
    if not re.fullmatch(r"[A-Z][A-Z0-9_]*", value):
        raise ValueError("这里填环境变量的名字（大写字母、数字、下划线），不能填密钥本身")
    return value


def _url(value: str) -> str:
    if value:
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("地址要以 http:// 或 https:// 开头")
        if parts.username or parts.password:
            raise ValueError("地址里不能带用户名和密码，请改用 token_env")
    return value.rstrip("/")


def _pattern(value: str) -> str:
    try:
        re.compile(value)
    except re.error as exc:
        raise ValueError(_bad_pattern(exc)) from exc
    return value


def _bad_pattern(error: re.error) -> str:
    where = f"，从第 {error.pos + 1} 个字开始看" if error.pos is not None else ""
    return f"正则表达式写错了{where}，例如括号没有成对"


def _saying(value: str) -> str:
    _pattern(value)
    try:
        pattern = sayings([value])
    except re.error as exc:
        raise ValueError("这种正则表达式不能和别的说法放在一起，请换一种写法") from exc
    if pattern.search("\ue000"):
        raise ValueError("说法不能是空的，也不能写成任何话都符合的样子")
    return value


def _answerer(value: Category) -> Category:
    if value is Category.LOCAL_HOME_CONTROL:
        raise ValueError("只能交给 Siri 或问答；控制设备要在 devices 里写明说法")
    return value


def _split(value: Any) -> Any:
    return [item.strip() for item in value.split(",") if item.strip()] if isinstance(value, str) else value


EnvName = Annotated[str, AfterValidator(_env_name)]
Url = Annotated[str, AfterValidator(_url)]
Pattern = Annotated[str, AfterValidator(_pattern)]
Saying = Annotated[str, AfterValidator(_saying)]
Answerer = Annotated[Category, AfterValidator(_answerer)]
Id = Annotated[str, Field(pattern=r"^[\w-]{1,64}$")]
Names = Annotated[list[str], BeforeValidator(_split)]


class Section(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class Server(Section):
    host: str = "0.0.0.0"
    port: int = 8790
    max_body_mb: int = 10
    api_token_env: EnvName = "BRAIN_API_TOKEN"
    admin_token_env: EnvName = "BRAIN_ADMIN_TOKEN"


class ProxyLink(Section):
    url: Url = ""
    token_env: EnvName = "PROXY_MGMT_TOKEN"


class Logging(Section):
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"


class Records(Section):
    keep: int = Field(ge=0)
    audio: bool


APPLE_SEND_UNAVAILABLE = {
    "after_decision": "要等上游代理支持，HomePod 能等多久也还没有测过",
    "never": "要等上游代理支持，HomePod 是否接受完全由我们给出的回复也还没有测过",
}


class Apple(Section):
    send: Literal["simultaneous", "after_decision", "never"]

    @field_validator("send")
    @classmethod
    def _is_available(cls, value: str) -> str:
        if reason := APPLE_SEND_UNAVAILABLE.get(value):
            raise ValueError(f"现在只能选 simultaneous：{reason}")
        return value


class Source(Section):
    name: str = ""


class HttpAsr(Source):
    type: Literal["http"]
    url: Url = ""
    token_env: EnvName | None = None
    timeout_s: float = 5
    model: str = ""
    live: bool = False


class ScriptedAsr(Source):
    type: Literal["test"]
    timeout_s: float = 2


AsrBackend = Annotated[HttpAsr | ScriptedAsr, Field(discriminator="type")]


class Asr(Section):
    order: Names
    backends: dict[str, AsrBackend]
    min_confidence: float
    silence_dbfs: float
    on_failure: Literal["passthrough", "use_siri_text"]


class Rule(Section):
    name: str
    category: Answerer
    confidence: float = Field(0.95, ge=0, le=1)
    patterns: list[Saying] = Field(min_length=1)
    examples: list[str] = []
    only_without_jev: bool = False
    listen_after: bool = False
    enabled: bool = True


class Classifier(Section):
    default_category: Category
    thresholds: dict[Category, float]
    command_confidence: float
    residual_penalty: float
    polite: list[Pattern]
    fillers: list[str]
    blockers: dict[str, list[Pattern]]
    verbs: dict[str, list[Pattern]]
    rules: dict[Id, Rule]


class JevOption(Section):
    name: str
    description: str
    then: Answerer
    listen_after: bool = False


class Jev(Section):
    url: Url = ""
    model: str = ""
    token_env: EnvName = "JEV_TOKEN"
    timeout_s: float = 2
    instructions: str
    min_probability: float = Field(ge=0, le=1)
    unsure: Answerer
    options: dict[Id, JevOption] = Field(min_length=2)


class HomeAssistant(Section):
    backend: Literal["rest", "mock"]
    url: Url = ""
    token_env: EnvName = "HA_TOKEN"
    timeout_s: float
    allowed_domains: Names


class DeviceAction(Section):
    service: str = ""
    data: dict[str, Any] = {}
    phrases: list[Saying] = []
    sentences: list[Saying] = []
    say: str | None = None


class Device(Section):
    name: str
    aliases: list[str] = Field(min_length=1)
    entity_id: str = Field(pattern=r"^[a-z_]+\.[a-z0-9_]+$")
    homekit_name: str | None = None
    actions: Annotated[
        dict[str, DeviceAction],
        BeforeValidator(lambda v: {k: a or {} for k, a in v.items()} if isinstance(v, dict) else v),
    ] = Field(min_length=1)
    enabled: bool = True

    @field_validator("homekit_name")
    @classmethod
    def _clean_homekit_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip() or None

    @property
    def domain(self) -> str:
        return self.entity_id.split(".")[0]


class WebSearch(Section):
    provider: Literal["generic", "tavily", "brave", "searxng"] = "generic"
    url: Url = ""
    token_env: EnvName = "WEB_SEARCH_TOKEN"
    body: dict[str, Any] = {"query": "{query}", "count": 5}


class WebFetch(Section):
    provider: Literal["direct", "generic"] = "direct"
    enabled: bool = False
    url: Url = ""
    token_env: EnvName = "WEB_FETCH_TOKEN"
    body: dict[str, Any] = {"url": "{url}"}
    timeout_s: float = Field(20, gt=0)


class Assistant(Section):
    """问答助手：通过 Pi 的远程调用模式连接任意兼容 OpenAI 的接口。"""

    name: str
    enabled: bool = True
    auth_mode: Literal["api_key", "chatgpt_oauth"] = "api_key"
    oauth_model: str = Field(default="gpt-6.2-sol", pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,95}$")
    base_url: Url = ""
    token_env: EnvName = "ASSISTANT_TOKEN"
    model: str = ""
    thinking: Literal["off", "low", "medium", "high", "max"] = "off"
    command: str = "pi"
    timeout_s: float = Field(gt=0)
    idle_reset_s: float = Field(gt=0)
    context_window: int = Field(gt=0)
    compact_at_tokens: int = Field(gt=0)
    keep_recent_tokens: int = Field(gt=0)
    notes_max_chars: int = Field(gt=0)
    search_limit: int = Field(ge=0)
    fetch_limit: int = Field(ge=0)
    page_chars: int = Field(gt=0)
    prompt: str = Field(min_length=1)
    stop_phrases: list[Saying] = Field(min_length=1)
    search: WebSearch
    fetch: WebFetch

    @property
    def use_oauth(self) -> bool:
        return self.auth_mode == "chatgpt_oauth"

    @property
    def api_key(self) -> str | None:
        # 搜索和抓取工具也使用这个入口。OAuth 模式不向其他服务传递任何模型凭据。
        return None if self.use_oauth else secret(self.token_env)

    @property
    def ready(self) -> bool:
        return self.enabled and (self.use_oauth or bool(self.base_url and self.model and self.api_key))


class EdgeTts(Source):
    type: Literal["edge"]
    languages: list[Literal["zh", "en"]] = ["zh", "en"]
    timeout_s: float = 6
    voices: dict[Literal["zh", "en"], str]
    choices: dict[str, str] = {}
    rate: str = Field("+0%", pattern=r"^[+-]\d+%$")


class HttpTts(Source):
    type: Literal["http"]
    url: Url = ""
    token_env: EnvName | None = None
    auth_header: str = "Authorization"
    auth_scheme: str = "Bearer"
    languages: list[Literal["zh", "en"]] = ["zh", "en"]
    timeout_s: float = 8
    voices: dict[Literal["zh", "en"], str] = {}
    headers: dict[str, str] = {}
    body: dict[str, Any]
    response_path: str = ""
    pcm_sample_rate: int | None = None
    choices: dict[str, str] = {}
    voice_url: Url = ""


class StreamingTts(Source):
    languages: list[Literal["zh", "en"]] = ["zh", "en"]
    timeout_s: float = Field(default=10, ge=1, le=30)
    voices: dict[Literal["zh", "en"], str]
    choices: dict[str, str]

    @model_validator(mode="after")
    def check_voices(self):
        allowed = set(self.choices)
        english = {v.replace("cmn-CN-", "en-US-", 1) for v in allowed}
        if self.voices.get("zh") not in allowed or self.voices.get("en") not in english:
            raise ValueError("请为所选合成服务配置有效的中英文音色")
        return self


class OpenAiTts(StreamingTts):
    type: Literal["openai"]
    model: Literal["gpt-realtime-2.1-mini"] = "gpt-realtime-2.1-mini"


class GoogleTts(StreamingTts):
    type: Literal["google"]


class ToneTts(Source):
    type: Literal["test"]
    languages: list[Literal["zh", "en"]] = ["zh", "en"]
    timeout_s: float = 2
    fail: bool = False


TtsBackend = Annotated[EdgeTts | HttpTts | ToneTts | OpenAiTts | GoogleTts, Field(discriminator="type")]


class Tts(Section):
    order: Names
    backends: dict[str, TtsBackend]
    peak_dbfs: float
    opus_bitrate: int
    cache_entries: int


class Reply(Section):
    modes: dict[Category, ReplyMode]
    siri_tts_supported: bool
    max_chars: int
    silence_after_s: float = Field(1.5, ge=0, allow_inf_nan=False)
    messages: dict[str, str]

    @model_validator(mode="after")
    def _modes_fit_category(self) -> Reply:
        siri = {ReplyMode.PASSTHROUGH, ReplyMode.REWRITE_TEXT_OWN_TTS}
        own = {ReplyMode.OWN_REPLY_OWN_TTS, ReplyMode.OWN_REPLY_KEEP_SIRI_TTS}
        for category in Category:
            allowed = siri if category is Category.PASS_TO_SIRI else own
            if self.modes.get(category) not in allowed:
                raise ValueError(f"回复方式 reply.modes.{category} 只能是 {'、'.join(sorted(allowed))}")
        return self


class Config(Section):
    server: Server = Server()
    proxy: ProxyLink = ProxyLink()
    logging: Logging = Logging()
    data_dir: str
    timezone: str
    records: Records
    apple: Apple
    asr: Asr
    classifier: Classifier
    jev: Jev
    home_assistant: HomeAssistant
    devices: dict[Id, Device] = {}
    assistant: Assistant
    tts: Tts
    reply: Reply

    @model_validator(mode="after")
    def _references_exist(self) -> Config:
        _require_known("asr.order", self.asr.order, self.asr.backends)
        _require_known("tts.order", self.tts.order, self.tts.backends)
        return self

    @model_validator(mode="after")
    def _devices_are_safe(self) -> Config:
        owners: dict[str, str] = {}
        for device_id, device in self.devices.items():
            if device.domain not in self.home_assistant.allowed_domains:
                raise ValueError(
                    f"设备 {device_id} 的类型 {device.domain} 不允许控制，允许的写在 home_assistant.allowed_domains 里"
                )
            for alias in device.aliases:
                heard = normalize(alias)
                if not heard or owners.setdefault(heard, device_id) != device_id:
                    raise ValueError(f"别名“{alias}”是空的，或者同时属于 {owners.get(heard)} 和 {device_id}")
            for name, action in device.actions.items():
                if action.service and action.service.split(".")[0] != device.domain:
                    raise ValueError(f"设备 {device_id} 的动作 {name} 只能调用 {device.domain} 下的服务")
                if not (action.phrases or action.sentences or name in self.classifier.verbs):
                    raise ValueError(
                        f"设备 {device_id} 的动作 {name} 没有说法，请填说法（phrases）或整句说法（sentences）"
                    )
        return self


def _require_known(where: str, names: list[str], known: dict[str, Any]) -> None:
    if missing := [name for name in names if name not in known]:
        raise ValueError(f"{where} 里有没定义的名字：{'、'.join(missing)}")
    if len(set(names)) != len(names):
        raise ValueError(f"{where} 里有重复的名字")


def load_config(path: str | Path | None = None) -> Config:
    return validate(read_config(path))


def read_config(path: str | Path | None = None) -> dict[str, Any]:
    """默认值和配置文件合在一起、换好环境变量，还没有校验。"""
    raw = _read_yaml(Path(__file__).with_name("defaults.yaml"))
    return _expand(merge(raw, _read_yaml(Path(path))) if path else raw)


def validate(raw: dict[str, Any]) -> Config:
    try:
        return Config.model_validate(raw)
    except ValidationError as exc:
        found = problems(exc)
        lines = [f"- {'.'.join(map(str, place)) or '整体'}：{reason}" for place, reason in found]
        raise ConfigError("配置有误：\n" + "\n".join(lines), found) from None


def _read_yaml(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except OSError as exc:
        raise ConfigError(f"读不到配置文件 {path}：{exc.strerror}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"配置文件 {path} 不是合法的 YAML：{exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"配置文件 {path} 的最外层要是键值对")
    return data


def merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """逐层合并键值对；列表和单个值整体替换。"""
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            value = merge(merged[key], value)
        merged[key] = value
    return merged


def _expand(node: Any) -> Any:
    if isinstance(node, dict):
        return {key: _expand(value) for key, value in node.items()}
    if isinstance(node, list):
        return [_expand(item) for item in node]
    if isinstance(node, str):
        return _ENV_REFERENCE.sub(_lookup, node)
    return node


def _lookup(match: re.Match[str]) -> str:
    name, default = match.groups()
    value = os.environ.get(name) or default
    if value is None:
        raise ConfigError(f"配置引用了环境变量 {name}，但没有设置")
    return value
