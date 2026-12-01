"""
OpenCode AI client — provider-agnostic, OpenAI-compatible API.

Supports any provider that exposes an OpenAI-compatible chat completions
endpoint (OpenAI, Anthropic via compat layer, Azure OpenAI, local Ollama,
custom gateways, etc.).

Config priority (highest → lowest):
  1. opencode.config.json  in project root (developer override, git-ignored;
     copy opencode.config.example.json to create it)
  2. OPENCODE_API_KEY / OPENCODE_BASE_URL / OPENCODE_MODEL env vars
  3. <Avio data dir>/api_key   (written by Avio Settings modal)
  4. <Avio data dir>/config.json  model / base_url fields
  5. Legacy ~/.sf_tools_config.json  (old SOQL Explorer config)

Optional config.json keys: "max_tokens" (reply limit), "skills_inject",
"skills_local_budget" (see sf_skills.py). OPENCODE_MAX_TOKENS overrides max_tokens.
"""
from __future__ import annotations

import gc
import hashlib
import ipaddress
import json
import logging
import os
import re
import socket
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Generator, Optional
from urllib.parse import urlparse

import openai
from platform_env import avio_data_dir

log = logging.getLogger(__name__)

DEFAULT_MODEL    = "gpt-4o"
# Reasoning models spend part of the limit on hidden thinking (a 4096 limit cut a Claude
# Apex answer off mid-code), so cloud providers get a generous limit. Local servers
# usually run with a ~4K context, so a bigger limit would not help there.
CLOUD_MAX_TOKENS = 16384
LOCAL_MAX_TOKENS = 4096
# If a model rejects the limit as too large, retry with the next smaller value.
_MAX_TOKEN_LADDER = (16384, 8192, 4096, 2048)

# How long a chat request may stay silent (no bytes at all) before Avio gives up. The SDK default
# is 10 minutes, doubled by its retries. Reasoning models can think for minutes before the first
# word, so cloud gets 5; a local model may also have to load, so it gets 15.
CLOUD_CHAT_TIMEOUT = 300
LOCAL_CHAT_TIMEOUT = 900
# The SDK sends a chat request again after a timeout or a 5xx. One retry (its default is two) so a
# host that never answers costs one extra wait, not two.
CHAT_MAX_RETRIES = 1

CONFIG_PATH      = avio_data_dir() / "config.json"
API_KEY_PATH     = avio_data_dir() / "api_key"
OPENCODE_GATEWAY_URL = "https://opencode.ai/inference/openai/v1"
LEGACY_CFG_PATH  = Path.home() / ".sf_tools_config.json"   # legacy — read-only fallback

# opencode.config.json is looked for relative to the project root.
# In production (bundled app) it can sit next to the binary; in dev it lives
# in the repo root. We walk up from __file__ to find it.
def _find_opencode_config() -> Optional[Path]:
    here = Path(__file__).resolve().parent
    for _ in range(5):
        candidate = here / "opencode.config.json"
        if candidate.exists():
            return candidate
        here = here.parent
    return None


def _load_opencode_config() -> dict:
    p = _find_opencode_config()
    if p:
        try:
            return json.loads(p.read_text())
        except Exception:
            pass
    return {}


def _load_avio_config() -> dict:
    try:
        if CONFIG_PATH.exists():
            return json.loads(CONFIG_PATH.read_text())
    except Exception:
        pass
    return {}


def _load_legacy_config() -> dict:
    try:
        if LEGACY_CFG_PATH.exists():
            return json.loads(LEGACY_CFG_PATH.read_text())
    except Exception:
        pass
    return {}


def save_config(
    model:          str  = "",
    base_url:       str  = "",
    theme:          Optional[str]  = None,
    skills_enabled: Optional[bool] = None,
    skills_source:  Optional[str]  = None,
    skills_path:    Optional[str]  = None,
    skills_url:     Optional[str]  = None,
) -> None:
    """Merge model/base_url/theme/skills settings into ~/.avio_config.json."""
    cfg = _load_avio_config()
    if model:
        cfg["model"] = model
    if base_url is not None:
        cfg["base_url"] = base_url
    if theme is not None:
        cfg["theme"] = theme
    if skills_enabled is not None:
        cfg["skills_enabled"] = skills_enabled
    if skills_source is not None:
        cfg["skills_source"] = skills_source
    if skills_path is not None:
        cfg["skills_path"] = skills_path
    if skills_url is not None:
        cfg["skills_url"] = skills_url
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2))


def _load_api_key() -> str:
    """Return API key from the first available source."""
    # 1. opencode.config.json
    oc = _load_opencode_config()
    if oc.get("api_key"):
        return oc["api_key"].strip()
    # 2. env var
    key = os.environ.get("OPENCODE_API_KEY", "") or os.environ.get("ANTHROPIC_API_KEY", "")
    if key:
        return key.strip()
    # 3. ~/.avio_api_key
    if API_KEY_PATH.exists():
        key = API_KEY_PATH.read_text().strip()
        if key:
            return key
    # 4. legacy dotfile paths (read-only fallback for existing installs)
    legacy_key_path = Path.home() / ".avio_api_key"
    if not legacy_key_path.exists():
        legacy_key_path = Path.home() / ".anthropic_key"
    if legacy_key_path.exists():
        key = legacy_key_path.read_text().strip()
        if key:
            return key
    # 5. legacy config file
    legacy = _load_legacy_config()
    key = legacy.get("api_key", "").strip()
    if key:
        return key
    raise RuntimeError(
        "No API key is configured. Open ⚙ Settings, add an AI connection and paste your key "
        "(or set the OPENCODE_API_KEY environment variable)."
    )


def _load_base_url() -> str:
    """Return base_url from the first available source."""
    oc = _load_opencode_config()
    if oc.get("base_url"):
        return oc["base_url"].strip()
    url = os.environ.get("OPENCODE_BASE_URL", "")
    if url:
        return url.strip()
    cfg = _load_avio_config()
    url = cfg.get("base_url", "").strip()
    if url:
        return url
    legacy = _load_legacy_config()
    url = legacy.get("base_url", "").strip()
    if url:
        return url
    # OpenCode Console personal API keys (oc_sk_…) only work on OpenCode's gateway
    try:
        if _load_api_key().startswith("oc_sk_"):
            return OPENCODE_GATEWAY_URL
    except RuntimeError:
        pass
    return ""


def _load_model() -> str:
    """Return model from the first available source."""
    oc = _load_opencode_config()
    if oc.get("model"):
        return oc["model"].strip()
    model = os.environ.get("OPENCODE_MODEL", "")
    if model:
        return model.strip()
    cfg = _load_avio_config()
    return cfg.get("model", "").strip() or DEFAULT_MODEL


@dataclass(frozen=True)
class Resolved:
    """Everything needed to talk to one provider: a saved connection (see connections.py)
    or the legacy single-key configuration."""
    base_url: str
    model: str
    api_key: str
    conn_id: Optional[str] = None
    label: str = ""

    @property
    def local(self) -> bool:
        return _is_local(self.base_url)


def dev_overrides() -> dict:
    """Fields set by opencode.config.json (first) or an OPENCODE_* environment variable:
    any of api_key, base_url, model. These developer overrides apply on top of the default
    connection, as they always beat Settings; an explicitly chosen connection ignores them."""
    oc = _load_opencode_config()
    out = {}
    for field, env in (("api_key", "OPENCODE_API_KEY"), ("base_url", "OPENCODE_BASE_URL"), ("model", "OPENCODE_MODEL")):
        value = (oc.get(field) or "").strip() or os.environ.get(env, "").strip()
        if value:
            out[field] = value
    return out


def has_dev_override() -> bool:
    return bool(dev_overrides())


def resolve_legacy() -> Resolved:
    """Provider settings from the pre-connections sources (override file, env vars,
    config.json, legacy dotfiles). Raises RuntimeError with a helpful message if no key."""
    url = _load_base_url()
    try:
        key = _load_api_key()
    except RuntimeError:
        if not _is_local(url):
            raise                 # a cloud provider needs a key
        key = ""                  # Ollama / LM Studio run without one
    return Resolved(base_url=url, model=_load_model(), api_key=key)


# Presets shown in Settings. Every one speaks the OpenAI-compatible API
# (chat/completions + /models); Azure OpenAI is not included because it needs
# per-deployment URLs and an api-version.
PROVIDER_PRESETS = [
    {"id": "opencode",   "label": "OpenCode (Console gateway)",       "base_url": OPENCODE_GATEWAY_URL,                                       "key_hint": "oc_sk_…"},
    {"id": "openai",     "label": "OpenAI (ChatGPT models)",          "base_url": "https://api.openai.com/v1",                                "key_hint": "sk-…"},
    {"id": "anthropic",  "label": "Anthropic (Claude)",               "base_url": "https://api.anthropic.com/v1",                             "key_hint": "sk-ant-…"},
    {"id": "google",     "label": "Google (Gemini)",                  "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",  "key_hint": "AIza…"},
    {"id": "openrouter", "label": "OpenRouter (Llama and many more)", "base_url": "https://openrouter.ai/api/v1",
     # Where requests are processed. EU and US need OpenRouter's Business or Enterprise plan, and an
     # account guardrail can restrict which of these addresses it accepts.
     "regions": [
         {"id": "global", "label": "Global", "base_url": "https://openrouter.ai/api/v1"},
         {"id": "eu",     "label": "EU",     "base_url": "https://eu.openrouter.ai/api/v1"},
         {"id": "us",     "label": "US",     "base_url": "https://us.openrouter.ai/api/v1"},
     ],
     "key_hint": "sk-or-…"},
    {"id": "groq",       "label": "Groq (Llama, fast)",               "base_url": "https://api.groq.com/openai/v1",                           "key_hint": "gsk_…"},
    {"id": "ollama",     "label": "Ollama (local Llama)",             "base_url": "http://localhost:11434/v1",                                "key_hint": "not needed", "needs_key": False},
    {"id": "custom",     "label": "Custom gateway",                   "base_url": "",                                                         "key_hint": "your gateway key"},
]

def same_key_scope(a: str, b: str) -> bool:
    """Whether a key saved for URL `a` may be sent to URL `b`: the same URL, or two regions of one
    provider's own preset (OpenRouter's global, EU and US addresses are one service and one key,
    so switching region keeps the key). Any other pair of URLs is a different provider."""
    na, nb = (a or "").strip().rstrip("/"), (b or "").strip().rstrip("/")
    if na == nb:
        return True
    for p in PROVIDER_PRESETS:
        urls = {r["base_url"].rstrip("/") for r in p.get("regions", [])}
        if na in urls and nb in urls:
            return True
    return False


_NON_CHAT_HINTS = ("embed", "whisper", "tts", "dall-e", "moderation", "davinci", "babbage",
                   "transcribe", "realtime", "rerank", "image", "audio")


# What counts as a local model server (Ollama, LM Studio, ...): it gets condensed skills, a smaller
# reply limit, the longer local chat timeout and no key requirement. Mirrored by isLocalUrl() in
# frontend/src/api/client.js; keep the two in step.
_LOCAL_NETS = tuple(ipaddress.ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16",   # private and link-local IPv4
    "fc00::/7", "fe80::/10"))                                              # unique-local and link-local IPv6
# Only 127.0.0.1 and ::1 of the loopback range: the browser tests use the hostname avio.test (hosts entry to 127.0.0.1) as a stand-in cloud provider.
_LOOPBACK = (ipaddress.ip_address("127.0.0.1"), ipaddress.ip_address("::1"))
_LOCAL_SUFFIXES = (".local", ".lan", ".internal", ".home.arpa", ".localhost")   # .internal covers host.docker.internal
_LOCAL_PORTS = (11434, 1234)                                                     # Ollama, LM Studio defaults


def _cloud_hosts() -> set:
    """Hosts of the built-in cloud presets: never local, whatever the port."""
    hosts = set()
    for p in PROVIDER_PRESETS:
        for u in [p["base_url"]] + [r["base_url"] for r in p.get("regions", [])]:
            h = (urlparse(u).hostname or "").lower()
            if h and p.get("needs_key", True):
                hosts.add(h)
    return hosts


def is_local_url(url: str) -> bool:
    """True when `url` points at a model server on this machine, the LAN or Docker: localhost,
    127.0.0.1 / ::1, a private or link-local IP address, host.docker.internal, a *.local / *.lan /
    *.internal / *.home.arpa name, a single-label host name (no dot, e.g. a Docker service "ollama"),
    or Ollama's / LM Studio's default port (11434 / 1234) on any host that is not a built-in cloud
    provider. Public names and public IP addresses are cloud. Ignores per-connection overrides
    (see _is_local)."""
    try:
        parts = urlparse((url or "").strip())
        host = (parts.hostname or "").lower().rstrip(".")
        port = parts.port
    except ValueError:                       # malformed URL or port
        return False
    if not host or parts.scheme.lower() not in ("http", "https"):
        return False
    if host == "localhost" or host.endswith(_LOCAL_SUFFIXES):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if ip in _LOOPBACK or any(ip in n for n in _LOCAL_NETS if n.version == ip.version):
            return True
    elif "." not in host:
        return True                          # single-label name: resolvable only on the LAN / in Docker
    return port in _LOCAL_PORTS and host not in _cloud_hosts()


def _local_override(url: str) -> Optional[bool]:
    """A saved connection's "local": true/false for this URL (config.json only, not in the UI)."""
    want = (url or "").strip().rstrip("/")
    if not want:
        return None
    recs = _load_avio_config().get("connections")
    for c in recs if isinstance(recs, list) else []:
        if (isinstance(c, dict) and isinstance(c.get("local"), bool)
                and (c.get("base_url") or "").strip().rstrip("/") == want):
            return c["local"]
    return None


def _is_local(url: str) -> bool:
    """is_local_url(), unless a saved connection with this URL sets "local" in config.json."""
    override = _local_override(url)
    return is_local_url(url) if override is None else override


def is_local_provider() -> bool:
    """True when the configured base URL is a local server (Ollama, LM Studio, ...)."""
    return _is_local(_load_base_url())


def _load_max_tokens(url: str) -> int:
    """Reply limit: OPENCODE_MAX_TOKENS, then config.json "max_tokens", then a per-provider default."""
    for raw in (os.environ.get("OPENCODE_MAX_TOKENS"), _load_avio_config().get("max_tokens")):
        try:
            n = int(raw)
            if n > 0:
                return n
        except (TypeError, ValueError):
            pass
    return LOCAL_MAX_TOKENS if _is_local(url) else CLOUD_MAX_TOKENS


def _load_chat_timeout(url: str) -> int:
    """Seconds of silence after which a chat request is given up: config.json "chat_timeout_seconds"
    (10 to 3600), else a default for cloud or local providers."""
    try:
        n = int(_load_avio_config().get("chat_timeout_seconds"))
        if 10 <= n <= 3600:
            return n
    except (TypeError, ValueError):
        pass
    return LOCAL_CHAT_TIMEOUT if _is_local(url) else CLOUD_CHAT_TIMEOUT


def _is_timeout(exc: BaseException) -> bool:
    """True for the SDK's own timeout and for the raw HTTP-library timeouts that surface while a reply
    is streaming (matched by class name: the HTTP library differs between environments)."""
    return isinstance(exc, openai.APITimeoutError) or any(
        c.__name__ in ("TimeoutException", "ReadTimeout", "ConnectTimeout", "WriteTimeout", "PoolTimeout")
        for c in type(exc).__mro__)


@dataclass
class StreamFinish:
    """Yielded last by AIClient.stream(): why the model stopped ("stop", "length", ...)."""
    reason: Optional[str]

    @property
    def truncated(self) -> bool:
        return self.reason == "length"   # hit the token limit; the answer is incomplete


class ProviderStreamError(RuntimeError):
    """An error the provider reported inside an otherwise successful stream. OpenRouter, for one,
    sends a limit that is hit mid-reply as an event with finish_reason "error" after the HTTP 200,
    so the SDK raises nothing and the reply would look like a normal (short) finish."""

    def __init__(self, status=None, message: str = "", provider: Optional[str] = None, raw: str = ""):
        super().__init__(message or "The provider stopped the reply with an error.")
        self.status = _as_int(status)
        self.message = message or ""
        self.provider = provider
        self.raw = raw or ""


def _as_int(value) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _clip(text: object, limit: int = 220) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    return s if len(s) <= limit else s[: limit - 1].rstrip() + "…"


def _retry_seconds(headers) -> Optional[int]:
    """How long the provider says to wait, from Retry-After(-Ms) or OpenRouter's X-RateLimit-Reset
    (epoch milliseconds). None when no usable hint is present."""
    if headers is None:
        return None
    try:
        get = headers.get
        if get("retry-after-ms"):
            secs = float(get("retry-after-ms")) / 1000
        elif get("retry-after"):
            secs = float(get("retry-after"))
        elif get("x-ratelimit-reset"):
            v = float(get("x-ratelimit-reset"))
            secs = v / 1000 - time.time() if v > 1e12 else (v - time.time() if v > 1e9 else v)
        else:
            return None
    except (TypeError, ValueError, AttributeError):
        return None
    return int(secs) + 1 if 0 < secs <= 86400 else None


def _human_wait(secs: Optional[int]) -> str:
    if not secs:
        return "a minute"
    if secs < 90:
        return f"about {secs} seconds"
    if secs < 5400:
        return f"about {round(secs / 60)} minutes"
    return f"about {round(secs / 3600)} hours"


def _error_parts(exc: Exception) -> dict:
    """Status, provider message and extras from an SDK error or a ProviderStreamError."""
    if isinstance(exc, ProviderStreamError):
        return {"status": exc.status, "message": exc.message, "code": None,
                "provider": exc.provider, "raw": exc.raw, "headers": None}
    body = getattr(exc, "body", None)
    err = body.get("error") if isinstance(body, dict) and isinstance(body.get("error"), dict) else \
        (body if isinstance(body, dict) else {})
    meta = err.get("metadata") if isinstance(err.get("metadata"), dict) else {}
    resp = getattr(exc, "response", None)
    # A stream chunk carrying an "error" object makes the SDK raise a plain APIError, which has no
    # HTTP status (the 200 was already sent); the status is the error object's own numeric code.
    return {"status": getattr(exc, "status_code", None) or _as_int(err.get("code")),
            "message": str(err.get("message") or getattr(exc, "message", "") or ""),
            "code": err.get("code") or getattr(exc, "code", None),
            "provider": meta.get("provider_name"),
            "raw": meta.get("raw") or "",
            "headers": getattr(resp, "headers", None)}


_OR_REGION_NAMES = {"openrouter.ai": "Global", "eu.openrouter.ai": "EU", "us.openrouter.ai": "US"}
_OR_GUARDRAILS = "openrouter.ai → Workspaces → Default → Guardrails"


def _openrouter_403_message(p: dict, r: "Resolved", model: Optional[str]) -> str:
    """OpenRouter answers 403 when an account guardrail refuses a request: a data region that does not
    include the address Avio used, or a model, provider or spending rule. Say which, and that Avio's
    settings and the guardrail have to agree."""
    host = urlparse(r.base_url).hostname or "openrouter.ai"
    region = _OR_REGION_NAMES.get(host, host)
    msg = p["message"] or ""
    parts = [f"OpenRouter refused this request (403) for {model or r.model}."]
    if re.search(r"requires a business or enterprise plan|business or enterprise", msg, re.IGNORECASE):
        # Not a guardrail: the account's plan does not include regional routing, so the EU and US
        # addresses refuse every request, whatever the model.
        parts.append(f"Your OpenRouter plan doesn't include {region} routing. The EU and US addresses need the "
                     "Business or Enterprise plan (openrouter.ai/settings/manage-plan). This is about your account, "
                     "not the model you chose.")
        parts.append("Until you upgrade, set this connection's region to Global in ⚙ Settings → AI Model. A guardrail "
                     "that limits Data regions to EU or US needs the same plan, so allow Global there too (or leave it "
                     "unrestricted), or Global requests are refused as well. Global still follows your guardrail's allowed "
                     "models and providers; what it can't promise is that prompts are processed in one region.")
        parts.append(f'OpenRouter said: "{_clip(msg)}"')
        return "\n\n".join(parts)
    m = re.search(r"hostnames?:\s*([\w.\-]+(?:\s*,\s*[\w.\-]+)*)", msg, re.IGNORECASE)
    if "data region" in msg.lower() or m:
        allowed = [h.strip().rstrip(".").lower() for h in m.group(1).split(",")] if m else []
        names = [_OR_REGION_NAMES.get(h, h) for h in allowed]
        parts.append(f"Your OpenRouter guardrail only accepts requests through {' or '.join(names) or 'other regions'}"
                     f", but this connection sends them through the {region} address ({host}).")
        parts.append("Fix it either way: in ⚙ Settings → AI Model, set this connection's OpenRouter region to "
                     f"{' or '.join(names) or 'an allowed one'}; or add {region} under Data regions in the guardrail "
                     f"({_OR_GUARDRAILS}).")
    else:
        parts.append("This is almost always an account guardrail refusing the request: the model or provider may not "
                     "be on its allowlist, or a spending limit or data policy applies.")
        parts.append(f"Make the guardrail match Avio's settings ({_OR_GUARDRAILS}): allow this model, and include the "
                     f"{region} region that this connection uses.")
    if msg:
        parts.append(f'OpenRouter said: "{_clip(msg)}"')
    return "\n\n".join(parts)


# What a 5xx status means, in the words used in the panel. 520-527 are Cloudflare's codes for "the
# server behind me did not answer properly"; most AI providers sit behind Cloudflare.
_SERVER_ERRORS = {
    500: "an internal error on its side",
    502: "a bad gateway (the server behind it gave no valid answer)",
    503: "service unavailable",
    504: "a gateway timeout (the server behind it took too long)",
    520: "an unknown error from the server behind it",
    521: "the server behind it is down",
    522: "a connection timeout (the server behind it could not be reached in time)",
    523: "the server behind it is unreachable",
    524: "a timeout (the server behind it took too long to answer)",
    529: "the provider is overloaded",
}
_OR_SERVER_ERRORS = {
    502: "the model's host is down or returned an invalid response",
    503: "no host is available for this model right now",
}


def _server_error_detail(p: dict, body: object = None) -> str:
    """The provider's own words for a server error, or "" when there is nothing worth quoting: an
    HTML error page is reduced to its title, and the SDK's bare "Error code: 522" is dropped.
    `body` is the SDK error's body, which is plain text (often that HTML page) when it is not JSON."""
    detail = str(p["raw"] or (body if isinstance(body, str) and body.strip() else "") or p["message"] or "")
    if re.search(r"<\s*(!doctype|html|head|body)\b", detail, re.IGNORECASE):
        title = re.search(r"<title[^>]*>(.*?)</title>", detail, re.IGNORECASE | re.DOTALL)
        detail = re.sub(r"<[^>]+>", " ", title.group(1)) if title else ""
    detail = _clip(detail)
    return "" if re.fullmatch(r"(error code:?\s*)?\d{3}\.?", detail, re.IGNORECASE) else detail


def _server_error_message(exc: Exception, p: dict, r: Optional["Resolved"], model: Optional[str]) -> str:
    """A 5xx is the provider's failure, not a wrong key or setting: say so, say whether Avio already
    retried, and say what to do. Without this the panel showed the raw error, sometimes a whole
    HTML error page."""
    status = p["status"]
    host = (urlparse(r.base_url).hostname or "the provider") if r else "the provider"
    label = (model or (r.model if r else "") or "").strip()
    openrouter = bool(r) and _is_openrouter(r.base_url)
    meaning = (_OR_SERVER_ERRORS.get(status) if openrouter else None) or _SERVER_ERRORS.get(status, "a server error")
    # An HTTP status error is raised before any text arrives, after the SDK's own retry. An error
    # reported inside the stream has no HTTP status of its own and is not retried.
    before_reply = getattr(exc, "status_code", None) is not None
    if before_reply:
        first = f"{host} could not answer" + (f" for {label}" if label else "") + f": error {status}, {meaning}."
    else:
        first = f"The reply from {host}" + (f" for {label}" if label else "") + f" stopped with error {status}: {meaning}."
    cause = "This is a problem on the provider's side, not your API key or Avio's settings."
    if before_reply and CHAT_MAX_RETRIES:
        cause += " Avio already tried again " + ("once" if CHAT_MAX_RETRIES == 1 else f"{CHAT_MAX_RETRIES} times") + "."
    parts = [first, cause]
    if r and r.local:
        parts.append("Check that the local model server is still running and the model is loaded, then send again.")
    elif openrouter:
        wait = _retry_seconds(p["headers"])
        parts.append(("Wait " + _human_wait(wait) + " and send again." if wait else "Send the message again in a moment.") +
                     " If it keeps happening, pick another model, or allow a second provider for this model in your "
                     "OpenRouter guardrail: a model with one allowed host in your region has no fallback.")
    else:
        parts.append("Send the message again in a moment. If it keeps happening, check the provider's status page "
                     "or use another connection.")
    detail = _server_error_detail(p, getattr(exc, "body", None))
    if detail:
        who = f" ({p['provider']})" if p["provider"] else ""
        parts.append(f'The provider said{who}: "{detail}"')
    return "\n\n".join(parts)


def describe_error(exc: Exception, r: Optional["Resolved"] = None, model: Optional[str] = None) -> str:
    """The text shown in the AI panel for a failed request. Rate limits (429), server errors (5xx),
    OpenRouter refusals (403) and timeouts get a plain explanation of what happened and what to do;
    every other error keeps its original text, except an error reported mid-stream, which now
    surfaces instead of passing as a finish."""
    if _is_timeout(exc):
        host = (urlparse(r.base_url).hostname or "the provider") if r else "the provider"
        secs = _load_chat_timeout(r.base_url if r else "")
        waited = f"{secs // 60} minutes" if secs % 60 == 0 and secs >= 120 else f"{secs} seconds"
        label = (model or (r.model if r else "") or "").strip()
        parts = [f"No reply from {host}" + (f" for {label}" if label else "") + f" in {waited}, so Avio stopped waiting."]
        if r and r.local:
            parts.append("A local model may still be loading, or the model server is not running. Check that it is "
                         "up and that the model is pulled, then send again.")
        else:
            parts.append("The provider may be overloaded or down, or the model may be thinking for a very long time "
                         "(reasoning models can). Send again. If it repeats, pick another model, or one that more than one "
                         "host serves" + (" in your region" if r and _is_openrouter(r.base_url) else "") + ".")
        parts.append('To wait longer, set "chat_timeout_seconds" in Avio\'s config.json (seconds, 10 to 3600).')
        return "\n\n".join(parts)
    p = _error_parts(exc)
    if p["status"] == 403 and r and _is_openrouter(r.base_url):
        return _openrouter_403_message(p, r, model)
    if is_context_length_error(exc):
        label = (model or (r.model if r else "") or "").strip()
        parts = [("The context of " + (label or "this model") + " is too small for this prompt plus "
                  "Avio's Salesforce skills."),
                 "Pick a model with a larger context, or shorten the conversation (start a new chat)."]
        detail = p["raw"] or p["message"]
        if detail:
            who = f" ({p['provider']})" if p["provider"] else ""
            parts.append(f'The provider said{who}: "{_clip(detail)}"')
        return "\n\n".join(parts)
    if p["status"] is not None and 500 <= p["status"] <= 599:
        return _server_error_message(exc, p, r, model)
    if p["status"] != 429:
        if isinstance(exc, ProviderStreamError):
            code = f" (code {p['status']})" if p["status"] else ""
            return f"The provider stopped the reply with an error{code}: {_clip(p['message'] or p['raw'], 300)}".rstrip(": ")
        return str(exc)

    host = (urlparse(r.base_url).hostname or "the provider") if r else "the provider"
    model = model or (r.model if r else "") or ""
    openrouter = bool(r) and _is_openrouter(r.base_url)
    openai_host = host.endswith("openai.com")
    wait = _human_wait(_retry_seconds(p["headers"]))
    low = f"{p['message']} {p['raw']} {p['code'] or ''}".lower()
    skills_note = ("Avio adds Salesforce guidance to each AI message, which counts toward token limits; "
                   "⚙ Settings → Skills can switch it off for a test.")

    parts = [f"Rate limited (429) by {host}" + (f" for {model}" if model else "") + "."]
    if p["code"] == "insufficient_quota" or (openai_host and ("quota" in low or "billing" in low)):
        parts += ["This 429 is about billing, not speed: the account has no usable credit or quota.",
                  "Add credit on the provider's billing page. A ChatGPT or Claude subscription does not cover API use."]
    elif openrouter and model.endswith(":free"):
        parts += ["Free models have strict limits (20 requests a minute; 50 a day, or 1,000 a day once you have "
                  "bought $10 or more of credit), and the free provider behind them is often at capacity.",
                  f"Wait {wait}, or switch to the paid model: in ⚙ Settings choose {model[:-5]} (without ':free').",
                  skills_note]
    elif openrouter:
        parts += ["Every provider serving this model is busy right now (OpenRouter already tried the others).",
                  f"Wait {wait} and send again."]
    else:
        parts += ["Requests or tokens are arriving faster than your plan allows.",
                  f"Wait {wait} and send again. If it keeps happening, check the provider's rate limits.",
                  skills_note]

    detail = p["raw"] or p["message"]
    if detail:
        who = f" ({p['provider']})" if p["provider"] else ""
        parts.append(f'The provider said{who}: "{_clip(detail)}"')
    return "\n\n".join(parts)


def _client_kwargs(api_key: str, url: str) -> dict:
    """Constructor kwargs for openai.OpenAI, with per-vendor quirks applied."""
    key = (api_key or "").strip()
    if not key:
        if _is_local(url):
            key = "not-needed"   # Ollama / LM Studio ignore the key but the SDK requires one
        else:
            key = _load_api_key()   # raises a helpful error if none is configured
    kwargs: dict = {"api_key": key}
    if url:
        kwargs["base_url"] = url
    if "anthropic.com" in url:
        # Anthropic's /models endpoint rejects requests without a version header
        kwargs["default_headers"] = {"anthropic-version": "2023-06-01"}
    return kwargs


def needs_key(url: str) -> bool:
    return not _is_local(url)


def fetch_models(api_key: Optional[str] = None, base_url: Optional[str] = None) -> list[str]:
    """List chat-capable model ids from the provider's OpenAI-compatible /models endpoint.

    Pass api_key/base_url to test unsaved Settings values; otherwise the saved
    config is used. Raises on failure so the caller can fall back.
    """
    url = (base_url or "").strip() or _load_base_url()
    key = (api_key or "").strip()
    scope = ""
    if not key and url.rstrip("/") == OPENCODE_GATEWAY_URL.rstrip("/"):
        # OpenCode's model catalog is public: it answers a request with no Authorization header
        # (and rejects a made-up key), so list it without one. The full list then shows as soon
        # as the provider is chosen, before any key is entered.
        raw_ids = _fetch_public_model_ids(url)
    else:
        # Don't mix a typed-in URL with a different vendor's saved key by accident: a blank
        # key falls back to the saved one, which is the normal "just refresh" case.
        kwargs = _client_kwargs(key, url)
        kwargs.update(timeout=10.0, max_retries=0)
        raw_ids = None
        if _is_openrouter(url):
            # An OpenRouter key belongs to a workspace, and the workspace's guardrails (plus the
            # account's privacy settings and the region of this address) decide what it may use.
            # /models/user lists exactly that, so the dropdown never offers a model that would be
            # refused. If it can't be read, fall back to the ordinary list below.
            _check_openrouter_key(url, kwargs["api_key"])      # raises a plain message for a bad key / refused region
            try:
                raw_ids = _fetch_openrouter_workspace_models(url, kwargs["api_key"])
                scope = "workspace"
            except Exception:
                raw_ids = None
            if raw_ids is not None and not raw_ids:
                raise RuntimeError("Your OpenRouter workspace allows no models. Check its guardrails "
                                   "(allowed models and providers) and your account privacy settings.")
        if raw_ids is None:
            listed = openai.OpenAI(**kwargs).models.list().data
            _remember_contexts(url, [dict(m.model_extra or {}, id=m.id) for m in listed])
            raw_ids = [m.id for m in listed]
    ids = ModelIds()
    ids.scope = scope
    for rid in raw_ids:
        mid = rid.removeprefix("models/")   # Gemini prefixes ids with "models/"
        if not any(h in mid.lower() for h in _NON_CHAT_HINTS):
            ids.append(mid)
    if "anthropic.com" not in url:
        ids.sort(key=str.lower)   # Anthropic already returns newest first
    return ids


class ModelIds(list):
    """Model ids from fetch_models, plus where the list came from: scope "workspace" when OpenRouter
    filtered it by the key's workspace guardrails, account privacy settings and region."""
    scope: str = ""


def _is_openrouter(url: str) -> bool:
    """openrouter.ai or one of its subdomains (the eu. and us. regional addresses); not lookalikes."""
    host = (urlparse(url or "").hostname or "").lower()
    return host == "openrouter.ai" or host.endswith(".openrouter.ai")


def _check_openrouter_key(url: str, api_key: str) -> None:
    """Confirm OpenRouter accepts this key on this address, before its model list is called "the
    workspace's". /models/user answers an unknown or mistyped key with the ordinary unfiltered list
    instead of an error, so without this check a wrong key would show "N models your workspace
    allows". GET /key rejects a bad key (401), and a guardrail that does not allow this region
    address refuses it (403), which is better learned here than on the first chat message.
    Raises RuntimeError with a plain message for those two; other failures (network, 5xx) are
    ignored and the caller falls back to the ordinary list."""
    import urllib.request
    import urllib.error
    req = urllib.request.Request(url.rstrip("/") + "/key",
                                 headers={"Authorization": f"Bearer {api_key}", "User-Agent": "Avio"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read()
    except urllib.error.HTTPError as e:
        if e.code not in (401, 403):
            return
        try:
            msg = str(json.loads(e.read().decode("utf-8")).get("error", {}).get("message", ""))
        except Exception:
            msg = ""
        if e.code == 401:
            raise RuntimeError("OpenRouter rejected this API key (401). Check that it is correct and has not been revoked.")
        raise RuntimeError(_openrouter_403_message({"message": msg}, Resolved(url, "", ""), None))
    except Exception:
        return


def _fetch_openrouter_workspace_models(url: str, api_key: str) -> list[str]:
    """GET <url>/models/user with the key: the models this key's workspace may actually use."""
    import urllib.request
    req = urllib.request.Request(url.rstrip("/") + "/models/user",
                                 headers={"Authorization": f"Bearer {api_key}", "User-Agent": "Avio"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    _remember_contexts(url, data.get("data", []))
    return [m["id"] for m in data.get("data", []) if isinstance(m, dict) and m.get("id")]


def _fetch_public_model_ids(url: str) -> list[str]:
    """GET <url>/models with no credentials and return the model ids (OpenAI list format)."""
    import urllib.request
    req = urllib.request.Request(url.rstrip("/") + "/models", headers={"User-Agent": "Avio"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    _remember_contexts(url, data.get("data", []))
    return [m["id"] for m in data.get("data", [])
            if isinstance(m, dict) and m.get("id") and not _is_free_model(m)]


# ---------------------------------------------------------------------------
# Context windows: how many tokens a model accepts, when its provider's model list says so
# ---------------------------------------------------------------------------
# Filled from every model list Avio reads (OpenRouter /models and /models/user report
# "context_length", Groq "context_window", OpenCode's catalog "limit"), keyed by (base URL, model id).
_CONTEXT_LENGTHS: dict = {}
# Catalogs fetched at chat time when a model is not in the table yet: base URL -> retry-after time.
_CONTEXT_FETCHED: dict = {}
_CONTEXT_TTL_OK = 3600.0
_CONTEXT_TTL_FAIL = 300.0


def _context_of(entry) -> Optional[int]:
    """The context window (tokens) in one model-list entry, or None. OpenCode's catalog also gives
    an input limit; the usable window is then at most that plus the reply limit."""
    if not isinstance(entry, dict):
        return None
    n = _as_int(entry.get("context_length")) or _as_int(entry.get("context_window"))
    lim = entry.get("limit") if isinstance(entry.get("limit"), dict) else {}
    if not n:
        n = _as_int(lim.get("context"))
        inp, out = _as_int(lim.get("input")), _as_int(lim.get("output"))
        if n and inp and out and inp + out < n:
            n = inp + out
    return n if n and n > 0 else None


def _remember_contexts(url: str, entries) -> None:
    base = (url or "").strip().rstrip("/")
    for e in entries or []:
        n = _context_of(e)
        if n and isinstance(e.get("id"), str):
            _CONTEXT_LENGTHS[(base, e["id"])] = n
            _CONTEXT_LENGTHS[(base, e["id"].removeprefix("models/"))] = n


def model_context_length(r: "Resolved", model: Optional[str] = None) -> Optional[int]:
    """The model's context window in tokens, or None when unknown. Uses the model lists already
    read (Settings → refresh). For OpenRouter and the OpenCode gateway, whose catalogs are public,
    a missing model triggers one catalog read without credentials (cached for an hour)."""
    base = (r.base_url or "").strip().rstrip("/")
    model = (model or r.model or "").strip()
    if not model:
        return None
    hit = _CONTEXT_LENGTHS.get((base, model))
    if hit or r.local:
        return hit
    if not (_is_openrouter(base) or base == OPENCODE_GATEWAY_URL.rstrip("/")):
        return None
    now = time.monotonic()
    if now < _CONTEXT_FETCHED.get(base, 0.0):
        return None
    ok = False
    try:
        import urllib.request
        req = urllib.request.Request(base + "/models", headers={"User-Agent": "Avio"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            _remember_contexts(base, json.loads(resp.read().decode("utf-8")).get("data", []))
        ok = True
    except Exception as e:
        log.debug("context lengths: could not read %s/models: %s", base, type(e).__name__)
    _CONTEXT_FETCHED[base] = now + (_CONTEXT_TTL_OK if ok else _CONTEXT_TTL_FAIL)
    return _CONTEXT_LENGTHS.get((base, model))


def estimate_tokens(system: Optional[str], messages: list) -> int:
    """Rough prompt size in tokens (characters / 4, plus a little per message)."""
    chars = len(system or "")
    for m in messages or []:
        c = m.get("content", "") if isinstance(m, dict) else m
        chars += len(c if isinstance(c, str) else json.dumps(c, default=str)) + 16
    return chars // 4


def load_max_tokens(url: str) -> int:
    """The reply limit Avio asks for on this provider (see _load_max_tokens)."""
    return _load_max_tokens(url)


_CONTEXT_ERROR_RE = re.compile(
    r"context_length_exceeded|maximum context length|context length|context window|"
    r"prompt is too long|request too large|too many tokens", re.IGNORECASE)


def is_context_length_error(exc: BaseException) -> bool:
    """True when the provider refused the request because the prompt (plus the reply limit) does not
    fit the model's context: a 400/413, or an in-stream error, whose text says so."""
    if _is_timeout(exc):
        return False
    p = _error_parts(exc)
    if p["status"] not in (400, 413, None) and not isinstance(exc, ProviderStreamError):
        return False
    text = f"{p['message']} {p['raw']} {p['code'] or ''}"
    if not p["message"] and not p["raw"]:
        text += " " + str(exc)
    return bool(_CONTEXT_ERROR_RE.search(text))


def _is_free_model(entry: dict) -> bool:
    """True for a catalog entry priced at $0 for both input and output text tokens. OpenCode's
    docs say its free models require the OpenCode app ("use paid models or Go from other
    clients"), so listing them in Avio would mostly offer models that fail. A missing or odd
    price is treated as paid, so an unexpected catalog shape never hides models."""
    try:
        text = entry["cost"]["text"]
        return float(text["input"]["price"]) == 0 and float(text["output"]["price"]) == 0
    except (KeyError, TypeError, ValueError):
        return False


def _find_socket(root, max_depth: int = 10) -> Optional[socket.socket]:
    """The socket under an openai.Stream's httpx response (breadth-first through the object graph, so it keeps
    working when httpx/httpcore move their private attributes). The shared connection pool is not entered:
    it also holds other requests' sockets."""
    seen = {id(root)}
    frontier = [root]
    for _ in range(max_depth):
        nxt = []
        for o in frontier:
            for r in gc.get_referents(o):
                if isinstance(r, socket.socket):
                    return r
                if id(r) in seen or isinstance(r, (type, str, bytes, int, float, bool)) or callable(r) and not hasattr(r, "__dict__"):
                    continue
                if type(r).__name__ in ("ConnectionPool", "HTTPTransport", "Client", "OpenAI"):
                    continue
                seen.add(id(r))
                nxt.append(r)
        frontier = nxt
    return None


class AIClient:
    def __init__(self):
        # One SDK client per (URL, key): different panels can use different connections at once.
        self._clients: dict = {}
        # Streams that are open right now, by request id, so the Stop button can close one.
        self._lock = threading.Lock()
        self._live: dict = {}
        self._cancelled: set = set()

    def invalidate(self) -> None:
        """Drop cached clients (call after connections or keys change)."""
        self._clients.clear()

    def _client_for(self, r: Resolved) -> openai.OpenAI:
        timeout = _load_chat_timeout(r.base_url)
        key = (r.base_url, hashlib.sha256(r.api_key.encode("utf-8")).hexdigest()[:16], timeout)
        client = self._clients.get(key)
        if client is None:
            kwargs = _client_kwargs(r.api_key, r.base_url)
            # `read` is the longest silence allowed.
            kwargs.update(timeout=openai.Timeout(connect=15.0, read=float(timeout), write=60.0, pool=15.0),
                          max_retries=CHAT_MAX_RETRIES)
            client = openai.OpenAI(**kwargs)
            self._clients[key] = client
        return client

    # ------------------------------------------------------------------
    # Stop: close a reply that is still streaming
    # ------------------------------------------------------------------
    def cancel(self, request_id: str) -> bool:
        """Close the provider connection of a running request, so the provider stops generating (and
        billing) and the blocked read ends. If the request has not opened its stream yet, it is
        dropped as soon as it does. Returns True if a stream was open."""
        with self._lock:
            if len(self._cancelled) > 200:        # ids of requests that had already finished
                self._cancelled.clear()
            self._cancelled.add(request_id)
            live = self._live.get(request_id)
        if live is None:
            return False
        # close() alone does not wake a thread blocked reading the socket on macOS/Linux (it does on Windows):
        # shut the socket down first so the read ends now instead of when the provider next sends something.
        try:
            sock = _find_socket(getattr(live, "response", None))
            if sock is not None:
                sock.shutdown(socket.SHUT_RDWR)
        except Exception as e:
            log.debug("shutting down stream %s: %s", request_id, type(e).__name__)
        try:
            live.close()
        except Exception as e:                    # closing from another thread can raise; the read still ends
            log.debug("closing stream %s: %s", request_id, type(e).__name__)
        return True

    def _is_cancelled(self, request_id: Optional[str]) -> bool:
        if not request_id:
            return False
        with self._lock:
            return request_id in self._cancelled

    def _release(self, request_id: Optional[str]) -> None:
        if request_id:
            with self._lock:
                self._live.pop(request_id, None)
                self._cancelled.discard(request_id)

    @staticmethod
    def _prepare(messages: list[dict], system: Optional[str]) -> list[dict]:
        """System prompt + messages, keeping only role/content. The UI stores extra fields
        on messages (e.g. `system: true`), which strict providers reject."""
        full: list[dict] = []
        if system:
            full.append({"role": "system", "content": system})
        for m in messages:
            full.append({"role": m.get("role", "user"), "content": m.get("content", "")})
        return full

    def _create(self, r: Resolved, model: str, messages: list[dict], max_tokens: int, stream: bool):
        """chat.completions.create with two compatibility retries on a 400 about the limit:
        providers differ on the parameter name (OpenAI's newer models want
        max_completion_tokens and reject max_tokens) and on the largest allowed value."""
        client = self._client_for(r)
        param = "max_completion_tokens" if "api.openai.com" in r.base_url else "max_tokens"
        switched = False
        for _ in range(5):
            try:
                return client.chat.completions.create(
                    model=model, messages=messages, stream=stream, **{param: max_tokens})
            except openai.BadRequestError as e:
                msg = str(e).lower()
                if "max_tokens" not in msg and "max_completion_tokens" not in msg:
                    raise
                other = "max_tokens" if param == "max_completion_tokens" else "max_completion_tokens"
                if not switched and other in msg and ("unsupported" in msg or "not supported" in msg):
                    param, switched = other, True
                    continue
                smaller = next((n for n in _MAX_TOKEN_LADDER if n < max_tokens), None)
                if smaller is None:
                    raise
                max_tokens = smaller
        raise RuntimeError("could not find a token limit the provider accepts")

    # ------------------------------------------------------------------
    # One-shot (returns full text)
    # ------------------------------------------------------------------
    def ask(
        self,
        messages: list[dict],
        system: Optional[str] = None,
        max_tokens: Optional[int] = None,
        model: Optional[str] = None,
        resolved: Optional[Resolved] = None,
    ) -> str:
        r = resolved or resolve_legacy()
        resp = self._create(
            r,
            model or r.model,
            self._prepare(messages, system),
            max_tokens or _load_max_tokens(r.base_url),
            stream=False,
        )
        return resp.choices[0].message.content or ""

    # ------------------------------------------------------------------
    # Streaming (yields text deltas, then one StreamFinish)
    # ------------------------------------------------------------------
    def stream(
        self,
        messages: list[dict],
        system: Optional[str] = None,
        max_tokens: Optional[int] = None,
        model: Optional[str] = None,
        resolved: Optional[Resolved] = None,
        request_id: Optional[str] = None,
    ) -> Generator[object, None, None]:
        """`request_id` lets cancel() stop this reply. A cancelled reply just ends (no StreamFinish)."""
        r = resolved or resolve_legacy()
        finish: Optional[str] = None
        try:
            if self._is_cancelled(request_id):
                return
            with self._create(
                r,
                model or r.model,
                self._prepare(messages, system),
                max_tokens or _load_max_tokens(r.base_url),
                stream=True,
            ) as stream:
                if request_id:
                    with self._lock:
                        self._live[request_id] = stream
                    if self._is_cancelled(request_id):     # Stop arrived while the request was being opened
                        return
                try:
                    for chunk in stream:
                        # An error reported inside the stream (HTTP 200 already sent): raise it, or the
                        # reply would end as if it had finished normally.
                        err = (getattr(chunk, "model_extra", None) or {}).get("error")
                        if err:
                            meta = err.get("metadata") if isinstance(err, dict) and isinstance(err.get("metadata"), dict) else {}
                            raise ProviderStreamError(
                                err.get("code") if isinstance(err, dict) else None,
                                str(err.get("message") or "") if isinstance(err, dict) else str(err),
                                meta.get("provider_name"), str(meta.get("raw") or ""))
                        if not chunk.choices:        # e.g. Azure's leading chunk, or a usage-only chunk
                            continue
                        choice = chunk.choices[0]
                        if choice.finish_reason == "error":
                            raise ProviderStreamError()
                        if choice.delta.content:
                            yield choice.delta.content
                        if choice.finish_reason:
                            finish = choice.finish_reason
                except Exception:
                    if self._is_cancelled(request_id):     # the connection was closed on purpose
                        return
                    raise
            if self._is_cancelled(request_id):
                return
            yield StreamFinish(finish)
        finally:
            self._release(request_id)
