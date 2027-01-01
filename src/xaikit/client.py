"""xAI (Grok) client — typed transport for XaiKit.

Domain schemas stay in consuming apps; this module is transport only.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections.abc import Iterator, Sequence
from typing import Any

import httpx
from xai_sdk import Client

from xaikit.base_url import (
    XAI_CHAT_COMPLETIONS_URL,
    XAI_DEFERRED_CHAT_URL,
    XAI_EMBEDDINGS_URL,
    XAI_FILES_URL,
    XAI_IMAGE_EDITS_URL,
    XAI_IMAGES_URL,
    XAI_REALTIME_CLIENT_SECRETS_URL,
    XAI_RESPONSES_URL,
    XAI_STT_URL,
    XAI_TOKENIZE_URL,
    XAI_TTS_URL,
    XAI_TTS_VOICES_URL,
    XAI_CUSTOM_VOICES_URL,
    XAI_VIDEO_EXTENSIONS_URL,
    XAI_VIDEO_STATUS_URL,
    XAI_VIDEOS_URL,
    rebase_url,
    resolve_base_url,
)
from xaikit.batch import (
    batch_to_dict,
    call_batch_rpc,
    list_batches_to_dict,
    list_results_to_dict,
    normalize_batch_requests,
)
from xaikit.catalog import (
    BOOTSTRAP_MODEL,
    DEFAULT_IMAGE_MODEL,
    DEFAULT_VIDEO_MODEL,
    ROLE_CHAT,
    ROLE_IMAGE,
    ROLE_SPEECH_TO_TEXT,
    ROLE_VIDEO,
    ROLE_VOICE,
    contract_imagine_aspect_ratio,
    contract_listed_model_for_need,
    contract_model_for_need,
    contract_thought_level,
    fetch_host_catalog,
    imagine_generate_knobs,
    log_host_catalog_fallback,
    normalize_thought_level,
    resolve_model_selection,
    static_fallback_models,
)
from xaikit.errors import (
    RoleUnavailableOnHost,
    raise_sdk_or_runtime,
    reraise_mapped_sdk_error,
    resolve_sdk_timeout,
)
from xaikit.collections import (
    call_collections_rpc,
    collection_to_dict,
    document_to_dict,
    list_collections_to_dict,
    normalize_collection_ids,
    search_to_dict,
)
from xaikit.connect import normalize_api_key
from xaikit.credentials import CredentialStore
from xaikit.custom_voices import (
    CUSTOM_VOICE_LONG_TIMEOUT,
    CUSTOM_VOICE_TIMEOUT,
    OP_CREATE,
    OP_DELETE,
    OP_DOWNLOAD,
    OP_GET,
    OP_LIST,
    OP_UPDATE,
    UNSET,
    CustomVoice,
    CustomVoiceError,
    CustomVoicePage,
    check_limit,
    check_voice_id,
    content_type_from_response,
    custom_voice_failure,
    custom_voice_retryable,
    item_url,
    list_query,
    parse_page,
    parse_voice,
    patch_bytes,
    prepare_create,
    prepare_update,
    redact_secret,
    require_custom_voice_api_key,
)
from xaikit.provider import (
    close_stream,
    ChatProvider,
    ProviderResponse,
    RestSseCursor,
    SdkChatProvider,
    _normalize_tool_calls,
    rest_chat_body,
)
from xaikit.realtime import (
    DEFAULT_REALTIME_VOICE,
    DEFAULT_VOICE_MODEL,
    XAI_REALTIME_URL,
    RealtimeSession,
    connect_realtime_websocket,
    realtime_session_url,
)
from xaikit.stt_stream import (
    DEFAULT_STT_ENCODING,
    DEFAULT_STT_SAMPLE_RATE,
    XAI_STT_WS_URL,
    SttSession,
    connect_stt_websocket,
    stt_session_url,
)
from xaikit.tts_stream import (
    DEFAULT_TTS_CODEC,
    DEFAULT_TTS_WS_LANGUAGE,
    XAI_TTS_WS_URL,
    TtsSession,
    connect_tts_websocket,
    tts_rest_accept,
    tts_rest_body,
    tts_session_url,
)
from xaikit.retry import (
    SDK_CHANNEL_OPTIONS,
    RetryPolicy,
    call_with_retry,
    default_retry_policy,
)
from xaikit.types import ModelSelection
from xaikit.traces import CompletionTracer
from xaikit.types import CompletionResponse, StreamChunk
from xaikit.usage import UsageMeter
from xaikit.video import (
    VideoSink,
    deliver_video_receipt,
    require_video_into,
    video_receipt,
    video_sink_cancelled,
)

logger = logging.getLogger(__name__)

_JSON_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)

DEFAULT_TTS_VOICE_ID = "eve"
XAI_FILE_MAX_BYTES = 50 * 1024 * 1024
XAI_EMBED_MAX_INPUTS = 128
_FILES_TIMEOUT = 120.0
_EMBED_TIMEOUT = 120.0
_TOKENIZE_TIMEOUT = 60.0
_RESPONSES_TIMEOUT = 120.0
_DEFERRED_CHAT_TIMEOUT = 120.0
XAI_RESPONSES_MAX_TOOLS = 128
_SERVICE_TIERS = frozenset({"default", "priority"})
_FILES_EXPIRES_AFTER_MIN = 3600
_FILES_EXPIRES_AFTER_MAX = 2_592_000
DEFAULT_FILE_PURPOSE = "assistants"
_REALTIME_OPEN_TIMEOUT = 30.0
_REALTIME_CLOSE_TIMEOUT = 10.0
_REALTIME_CLIENT_SECRETS_TIMEOUT = 30.0
_TTS_VOICES_TIMEOUT = 30.0

_VIDEO_ASPECT_RATIOS = frozenset({"1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3"})
_VIDEO_RESOLUTIONS = frozenset({"480p", "720p", "1080p"})
_VIDEO_START_TIMEOUT = 60.0
_VIDEO_POLL_TIMEOUT = 60.0
_VIDEO_DOWNLOAD_TIMEOUT = 120.0
_VIDEO_WAIT_TIMEOUT = 600.0
_VIDEO_WAIT_INTERVAL = 5.0
_VIDEO_MAX_REFERENCE_AUDIOS = 3


def _error_class(exc: BaseException) -> str:
    name = type(exc).__name__
    msg = str(exc)
    if len(msg) > 120:
        msg = msg[:117] + "..."
    return f"{name}: {msg}" if msg else name


def _is_unauthorized_status(exc: BaseException) -> bool:
    """True when a transport exception carries HTTP 401 (skip meter, then raise)."""
    for obj in (exc, getattr(exc, "response", None)):
        if obj is None:
            continue
        code = getattr(obj, "status_code", None)
        if code is None:
            code = getattr(obj, "status", None)
        if code == 401:
            return True
    return False


def _usage_so_far(usage: dict[str, Any] | None) -> dict[str, Any] | None:
    """Usage from a stopped stream, or None when every count is still empty.

    Zero counts would price the call at $0. None leaves its cost unknown.
    """
    if not usage or not any(
        isinstance(v, (int, float)) and v > 0 for v in usage.values()
    ):
        return None
    return usage


def _normalize_service_tier(value: str | None) -> str | None:
    """``None`` / blank → omit. Only ``default`` | ``priority``; never invent other values."""
    if value is None:
        return None
    raw = str(value).strip().lower()
    if not raw:
        return None
    if raw not in _SERVICE_TIERS:
        raise ValueError(f"service_tier must be one of {sorted(_SERVICE_TIERS)}")
    return raw


class XaiClient:
    """High-level xAI client: chat, modalities, optional metering + mock provider."""

    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
        *,
        thought_level: str | None = None,
        effort: str | None = None,
        intent: str | None = None,
        task: str | None = None,
        usage_meter: UsageMeter | None = None,
        provider: ChatProvider | None = None,
        retry_policy: RetryPolicy | None = None,
        credential_store: CredentialStore | None = None,
        subject: str | None = None,
        image_model: str | None = None,
        video_model: str | None = None,
        voice_model: str | None = None,
        bootstrap_model: str = BOOTSTRAP_MODEL,
        completion_tracer: CompletionTracer | None = None,
        base_url: str | None = None,
        timeout: float | None = None,
    ) -> None:
        # effort is an alias for thought_level → reasoning_effort on the wire
        self._bind_sdk_timeout(timeout)
        self._apply_base_url(base_url)
        self._injected_provider = provider is not None
        self._chat_sdk = None
        level_in = thought_level if thought_level is not None else effort
        self._remember_role_pins(
            model=model,
            image_model=image_model,
            video_model=video_model,
            voice_model=voice_model,
            intent=intent,
            task=task,
            bootstrap_model=bootstrap_model,
            level_in=level_in,
        )

        if provider is not None:
            self._provider: ChatProvider = provider
            supplied = (api_key or "").strip()
            self.api_key = supplied or "mock"
            self._catalog_api_key = supplied or None
            self._client = None
        else:
            key = normalize_api_key(api_key)
            if not key and credential_store is not None:
                key = normalize_api_key(credential_store.get_api_key(subject))
            if not key:
                raise RuntimeError(
                    "xAI API key is not configured. Pass api_key=, inject a "
                    "CredentialStore, or use provider=MockChatProvider for offline."
                )
            self.api_key = key
            # SDK collections create/upload use the management channel. Pass
            # XAI_MANAGEMENT_KEY through if present — do not store a second key
            # on this client. Search uses the regular API channel.
            management_api_key = (os.environ.get("XAI_MANAGEMENT_KEY") or "").strip() or None
            # Batch and collections stay on the SDK default hosts. Chat gRPC
            # gets its own client only when this base is a bare host or /v1.
            self._client = self._open_sync_sdk(key, management_api_key, chat_host=False)
            if self._resolved.chat_over_rest or self._resolved.grpc_api_host is None:
                chat_sdk = self._client
            else:
                chat_sdk = self._open_sync_sdk(key, management_api_key, chat_host=True)
            self._chat_sdk = chat_sdk
            self._provider = SdkChatProvider(chat_sdk)
            self._catalog_api_key = key or None

        self._finish_role_resolution()
        self._usage_meter = usage_meter
        self._completion_tracer = completion_tracer
        self._retry_policy = (
            retry_policy if retry_policy is not None else default_retry_policy()
        )

    def __repr__(self) -> str:
        base = getattr(self, "base_url", None)
        return f"{type(self).__name__}(base_url={base!r})"

    def _bind_sdk_timeout(self, timeout: float | None) -> None:
        """Store a positive SDK timeout. Never ``None`` or ``0`` (the SDK maps both to 1620s)."""
        self._sdk_timeout = resolve_sdk_timeout(timeout)

    def _apply_base_url(self, base_url: str | None) -> None:
        """Resolve once. Later env changes do not move this client."""
        explicit = (
            str(base_url).strip()
            if base_url is not None and str(base_url).strip()
            else None
        )
        self._resolved = resolve_base_url(base_url)
        self.base_url = self._resolved.base_url
        if explicit is not None:
            self._meter_host = explicit
            return
        env_value = os.environ.get("XAI_BASE_URL")
        if env_value is not None and str(env_value).strip():
            self._meter_host = str(env_value).strip()
            return
        self._meter_host = self.base_url

    def _endpoint(self, url: str) -> str:
        return rebase_url(url, self._resolved)

    def _chat_uses_rest(self) -> bool:
        """Path-prefix chat uses REST unless the caller injected a provider."""
        return bool(self._resolved.chat_over_rest) and not self._injected_provider

    def _open_sync_sdk(
        self,
        key: str,
        management_api_key: str | None,
        *,
        chat_host: bool,
    ) -> Client:
        """Default hosts for batch and collections. Chat may pass host:port.

        ``chat_host`` is set only for gRPC chat on a bare host or ``/v1``.
        A path-prefixed base does not move the shared client off the SDK defaults.
        """
        if (
            chat_host
            and not self._resolved.chat_over_rest
            and self._resolved.grpc_api_host is not None
        ):
            return Client(
                api_key=key,
                management_api_key=management_api_key,
                api_host=self._resolved.grpc_api_host,
                use_insecure_channel=self._resolved.grpc_insecure,
                channel_options=list(SDK_CHANNEL_OPTIONS),
                timeout=self._sdk_timeout,
            )
        return Client(
            api_key=key,
            management_api_key=management_api_key,
            channel_options=list(SDK_CHANNEL_OPTIONS),
            timeout=self._sdk_timeout,
        )

    def _remember_role_pins(
        self,
        *,
        model: str | None,
        image_model: str | None,
        video_model: str | None,
        voice_model: str | None,
        intent: str | None,
        task: str | None,
        bootstrap_model: str,
        level_in: str | None,
    ) -> None:
        chat = (model or "").strip()
        image = (image_model or "").strip()
        video = (video_model or "").strip()
        voice = (voice_model or "").strip()
        self._chat_pinned = bool(model is not None and chat)
        self._image_pinned = bool(image_model is not None and image)
        self._video_pinned = bool(video_model is not None and video)
        self._voice_pinned = bool(voice_model is not None and voice)
        self._chat_model = chat
        self._image_model = image
        self._video_model = video
        self._voice_model = voice
        self._intent = intent
        self._task = task
        self._bootstrap_model = bootstrap_model
        self._level_in = level_in
        self._catalog_api_key: str | None = None
        self._resolve_source = "bootstrap"
        self.thought_level = normalize_thought_level(level_in)
        self._regional_ready = False
        self._regional_models: list[tuple[Any, str]] | None = None
        self._regional_lock = threading.Lock()

    def _uses_regional_catalog(self) -> bool:
        """True when this client's base is not the default host."""
        return bool(self._resolved.models_over_rest)

    def _regional_host(self) -> str:
        """Host label for errors and the catalog warning (``host`` or ``host:port``)."""
        resolved = self._resolved
        if resolved.port is not None:
            return f"{resolved.host}:{resolved.port}"
        return resolved.host

    def _load_regional_models(self) -> list[tuple[Any, str]] | None:
        """Host list for this client instance. None means the fetch failed.

        Cached for the client's lifetime with no TTL. A second client does not
        share this cache. The default host never calls this.
        """
        if self._regional_ready:
            return self._regional_models
        with self._regional_lock:
            if self._regional_ready:
                return self._regional_models
            try:
                models = fetch_host_catalog(
                    self._catalog_api_key or self.api_key or "",
                    self.base_url,
                )
            except Exception:
                log_host_catalog_fallback(self._regional_host())
                models = None
            self._regional_models = models
            self._regional_ready = True
            return models

    def _require_regional_role(self, role: str, *, pinned: bool = False) -> None:
        """Raise before a request when an unpinned role is missing on the host.

        A failed host list does not raise: resolve falls back to the static catalog.
        A pin is sent as given.
        """
        if pinned or not self._uses_regional_catalog():
            return
        loaded = self._load_regional_models()
        if loaded is None:
            return
        if any(listed_role == role for _info, listed_role in loaded):
            return
        raise RoleUnavailableOnHost(role, self._regional_host())

    def _listed_models_for_role(self, role: str) -> list[Any] | None:
        """Listed rows for ``role``, or None to keep the static catalog.

        None is the default host and a failed host list. An empty list means
        the host answered and listed no id for this role.
        """
        if not self._uses_regional_catalog():
            return None
        loaded = self._load_regional_models()
        if loaded is None:
            return None
        return [info for info, listed_role in loaded if listed_role == role]

    def _model_for_need(self, model: str | None, need: str, *, role: str) -> str:
        """Keep or remap ``model`` for ``need``.

        A non-default host with a usable list remaps only to ids that host
        lists for ``role``. No qualifying id raises ``RoleUnavailableOnHost``
        before any request. The default host, and a failed host list, keep
        the static remap.
        """
        listed = self._listed_models_for_role(role)
        if listed is None:
            return contract_model_for_need(model, need, role=role)
        chosen = contract_listed_model_for_need(
            model, need, role=role, catalog=listed
        )
        if chosen is None:
            raise RoleUnavailableOnHost(role, self._regional_host())
        return chosen

    def _selection_for(self, role: str):
        try:
            if self._uses_regional_catalog():
                loaded = self._load_regional_models()
                if loaded is None:
                    return resolve_model_selection(
                        intent=self._intent,
                        task=self._task,
                        thought_level=self._level_in,
                        bootstrap=self._bootstrap_model,
                        role=role,
                        catalog=static_fallback_models(),
                    )
                rows = [info for info, listed_role in loaded if listed_role == role]
                if not rows:
                    raise RoleUnavailableOnHost(role, self._regional_host())
                return resolve_model_selection(
                    intent=self._intent,
                    task=self._task,
                    thought_level=self._level_in,
                    bootstrap=self._bootstrap_model,
                    role=role,
                    catalog=rows,
                )
            return resolve_model_selection(
                intent=self._intent,
                task=self._task,
                thought_level=self._level_in,
                bootstrap=self._bootstrap_model,
                role=role,
                api_key=self._catalog_api_key,
                base_url=self.base_url,
                sdk_timeout=self._sdk_timeout,
            )
        except RoleUnavailableOnHost:
            raise
        except Exception:
            logger.warning("Role resolve failed for %s", role, exc_info=True)
            fallback = {
                ROLE_IMAGE: DEFAULT_IMAGE_MODEL,
                ROLE_VIDEO: DEFAULT_VIDEO_MODEL,
                ROLE_VOICE: DEFAULT_VOICE_MODEL,
            }.get(role, self._bootstrap_model or BOOTSTRAP_MODEL)
            return ModelSelection(
                model_id=fallback,
                thought_level=normalize_thought_level(self._level_in),
                source="bootstrap",
            )

    def _finish_role_resolution(self) -> None:
        if self._uses_regional_catalog():
            # Missing image, video, or voice must raise on the call, not here.
            if self._chat_pinned:
                self._resolve_source = "override"
            return
        if self._chat_pinned:
            self._resolve_source = "override"
        else:
            selection = self._selection_for(ROLE_CHAT)
            self._chat_model = selection.model_id
            self._resolve_source = selection.source
            if self._level_in is None:
                self.thought_level = selection.thought_level
        if not self._image_pinned:
            self._image_model = self._selection_for(ROLE_IMAGE).model_id
        if not self._video_pinned:
            self._video_model = self._selection_for(ROLE_VIDEO).model_id
        if not self._voice_pinned:
            self._voice_model = self._selection_for(ROLE_VOICE).model_id

    @property
    def model(self) -> str:
        if not self._chat_pinned:
            selection = self._selection_for(ROLE_CHAT)
            self._chat_model = selection.model_id
            self._resolve_source = selection.source
        return self._chat_model

    @model.setter
    def model(self, value: str) -> None:
        text = str(value or "").strip()
        self._chat_model = text
        self._chat_pinned = bool(text)

    @property
    def image_model(self) -> str:
        if not self._image_pinned:
            self._image_model = self._selection_for(ROLE_IMAGE).model_id
        return self._image_model or DEFAULT_IMAGE_MODEL

    @image_model.setter
    def image_model(self, value: str) -> None:
        text = str(value or "").strip()
        self._image_model = text
        self._image_pinned = bool(text)

    @property
    def video_model(self) -> str:
        if not self._video_pinned:
            self._video_model = self._selection_for(ROLE_VIDEO).model_id
        return self._video_model or DEFAULT_VIDEO_MODEL

    @video_model.setter
    def video_model(self, value: str) -> None:
        text = str(value or "").strip()
        self._video_model = text
        self._video_pinned = bool(text)

    @property
    def voice_model(self) -> str:
        if not self._voice_pinned:
            self._voice_model = self._selection_for(ROLE_VOICE).model_id
        return self._voice_model or DEFAULT_VOICE_MODEL

    @voice_model.setter
    def voice_model(self, value: str) -> None:
        text = str(value or "").strip()
        self._voice_model = text
        self._voice_pinned = bool(text)

    def _require_purpose_if_metered(self, purpose: str | None) -> str | None:
        if self._usage_meter is None:
            return (purpose or "").strip() or None
        tag = (purpose or "").strip()
        if not tag:
            raise ValueError(
                "purpose tag is required when a UsageMeter is attached "
                "(e.g. purpose='demo.chat')"
            )
        return tag

    def _effective_thought_level(
        self,
        thought_level: str | None = None,
        *,
        effort: str | None = None,
        model: str | None = None,
    ) -> str | None:
        level_in = thought_level if thought_level is not None else effort
        if level_in is not None:
            canonical = normalize_thought_level(level_in)
        else:
            canonical = self.thought_level
        return contract_thought_level(canonical, model or self.model)

    def _rest_chat_request(
        self,
        messages: list[dict[str, Any]],
        *,
        temperature: float,
        max_tokens: int | None,
        thought_level: str | None,
        system_prompt: str | None,
        tools: list[dict[str, Any]] | None,
        tool_choice: str | dict[str, Any] | None,
        parallel_tool_calls: bool | None,
        response_format: Any,
        service_tier: str | None,
        stream: bool = False,
        model: str | None = None,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        """REST chat body used when the base path is not empty and not ``/v1``."""
        body = rest_chat_body(
            messages,
            model=model or self.model,
            temperature=temperature,
            max_tokens=max_tokens,
            thought_level=thought_level,
            system_prompt=system_prompt,
            tools=tools,
            tool_choice=tool_choice,
            parallel_tool_calls=parallel_tool_calls,
            response_format=response_format,
            service_tier=service_tier,
            stream=stream,
        )
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        return self._endpoint(XAI_CHAT_COMPLETIONS_URL), headers, body

    def _rest_chat_parse(
        self, response: httpx.Response, *, model: str | None = None
    ) -> ProviderResponse:
        if response.status_code == 401:
            raise RuntimeError("xAI chat unauthorized. Check the API key.")
        if response.status_code >= 400:
            detail = response.text[:500] if response.text else response.reason_phrase
            raise RuntimeError(f"xAI chat failed ({response.status_code}): {detail}")
        try:
            payload = response.json()
        except json.JSONDecodeError as exc:
            raise RuntimeError("Chat completion returned non-JSON response") from exc
        if not isinstance(payload, dict):
            raise RuntimeError("Chat completion returned unexpected payload")
        choices = payload.get("choices")
        choice = choices[0] if isinstance(choices, list) and choices else {}
        if not isinstance(choice, dict):
            choice = {}
        message = choice.get("message")
        if not isinstance(message, dict):
            message = {}
        content = message.get("content")
        if content is None:
            text = ""
        elif isinstance(content, str):
            text = content
        else:
            text = json.dumps(content)
        usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else None
        reasoning = message.get("reasoning_content")
        finish = choice.get("finish_reason")
        echoed = payload.get("service_tier") or message.get("service_tier")
        echoed_s = str(echoed).strip() if echoed else None
        return ProviderResponse(
            content=text,
            usage=usage,
            model=str(payload.get("model") or model or self.model),
            raw=payload,
            reasoning_content=str(reasoning) if reasoning else None,
            finish_reason=str(finish) if finish is not None else None,
            tool_calls=_normalize_tool_calls(message.get("tool_calls")),
            service_tier=echoed_s or None,
        )

    def _rest_chat_complete(
        self,
        messages: list[dict[str, Any]],
        *,
        temperature: float,
        max_tokens: int | None,
        thought_level: str | None,
        system_prompt: str | None,
        tools: list[dict[str, Any]] | None,
        tool_choice: str | dict[str, Any] | None,
        parallel_tool_calls: bool | None,
        response_format: Any,
        service_tier: str | None,
        model: str | None = None,
    ) -> ProviderResponse:
        url, headers, body = self._rest_chat_request(
            messages,
            temperature=temperature,
            max_tokens=max_tokens,
            thought_level=thought_level,
            system_prompt=system_prompt,
            tools=tools,
            tool_choice=tool_choice,
            parallel_tool_calls=parallel_tool_calls,
            response_format=response_format,
            service_tier=service_tier,
            model=model,
        )
        try:
            response = httpx.post(
                url,
                headers=headers,
                json=body,
                timeout=_DEFERRED_CHAT_TIMEOUT,
            )
        except httpx.HTTPError as exc:
            raise RuntimeError(f"xAI chat request failed: {exc}") from exc
        return self._rest_chat_parse(response, model=model)

    def _rest_chat_stream(
        self,
        messages: list[dict[str, Any]],
        *,
        temperature: float,
        max_tokens: int | None,
        thought_level: str | None,
        system_prompt: str | None,
        tools: list[dict[str, Any]] | None,
        tool_choice: str | dict[str, Any] | None,
        parallel_tool_calls: bool | None,
        response_format: Any,
        service_tier: str | None,
    ) -> Iterator[Any]:
        """SSE chat on ``POST <base>/chat/completions`` with ``stream`` true."""
        url, headers, body = self._rest_chat_request(
            messages,
            temperature=temperature,
            max_tokens=max_tokens,
            thought_level=thought_level,
            system_prompt=system_prompt,
            tools=tools,
            tool_choice=tool_choice,
            parallel_tool_calls=parallel_tool_calls,
            response_format=response_format,
            service_tier=service_tier,
            stream=True,
        )
        try:
            stream_cm = httpx.stream(
                "POST",
                url,
                headers=headers,
                json=body,
                timeout=_DEFERRED_CHAT_TIMEOUT,
            )
            response = stream_cm.__enter__()
        except httpx.HTTPError as exc:
            raise RuntimeError(f"xAI chat request failed: {exc}") from exc
        status = int(getattr(response, "status_code", 200) or 200)
        if status == 401 or status >= 400:
            try:
                response.read()
            except Exception:
                pass
            detail = (getattr(response, "text", "") or getattr(response, "reason_phrase", "") or "")[:500]
            stream_cm.__exit__(None, None, None)
            if status == 401:
                raise RuntimeError("xAI chat unauthorized. Check the API key.")
            raise RuntimeError(f"xAI chat failed ({status}): {detail}")

        def _chunks() -> Iterator[Any]:
            cursor = RestSseCursor()
            try:
                for line in response.iter_lines():
                    piece = cursor.push(line)
                    if piece is not None:
                        yield piece
                    if cursor.done:
                        break
            finally:
                stream_cm.__exit__(None, None, None)

        return _chunks()

    def _complete(
        self,
        messages: list[dict[str, Any]],
        *,
        temperature: float,
        max_tokens: int | None = None,
        thought_level: str | None,
        system_prompt: str | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        parallel_tool_calls: bool | None = None,
        response_format: Any = None,
        service_tier: str | None = None,
        model: str | None = None,
    ):
        chosen = model or self.model

        def _call():
            if self._chat_uses_rest():
                return self._rest_chat_complete(
                    messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    thought_level=thought_level,
                    system_prompt=system_prompt,
                    tools=tools,
                    tool_choice=tool_choice,
                    parallel_tool_calls=parallel_tool_calls,
                    response_format=response_format,
                    service_tier=service_tier,
                    model=chosen,
                )
            try:
                return self._provider.complete(
                    messages,
                    model=chosen,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    thought_level=thought_level,
                    system_prompt=system_prompt,
                    tools=tools,
                    tool_choice=tool_choice,
                    parallel_tool_calls=parallel_tool_calls,
                    response_format=response_format,
                    service_tier=service_tier,
                )
            except Exception as exc:
                reraise_mapped_sdk_error(exc)

        return call_with_retry(
            _call,
            policy=self._retry_policy,
            label="xai.complete",
        )

    def _open_stream(
        self,
        messages: list[dict[str, Any]],
        *,
        temperature: float,
        max_tokens: int | None = None,
        thought_level: str | None,
        system_prompt: str | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        parallel_tool_calls: bool | None = None,
        response_format: Any = None,
        service_tier: str | None = None,
    ):
        def _call():
            if self._chat_uses_rest():
                return self._rest_chat_stream(
                    messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    thought_level=thought_level,
                    system_prompt=system_prompt,
                    tools=tools,
                    tool_choice=tool_choice,
                    parallel_tool_calls=parallel_tool_calls,
                    response_format=response_format,
                    service_tier=service_tier,
                )
            try:
                return self._provider.stream(
                    messages,
                    model=self.model,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    thought_level=thought_level,
                    system_prompt=system_prompt,
                    tools=tools,
                    tool_choice=tool_choice,
                    parallel_tool_calls=parallel_tool_calls,
                    response_format=response_format,
                    service_tier=service_tier,
                )
            except Exception as exc:
                reraise_mapped_sdk_error(exc)

        # Retry only opening the iterator — mid-stream failures are not retried.
        return call_with_retry(
            _call,
            policy=self._retry_policy,
            label="xai.stream",
        )

    def _trace(
        self,
        *,
        messages: list[dict[str, Any]],
        response: str | None,
        system_prompt: str | None,
        purpose: str | None,
        thought_level: str | None,
        success: bool,
        error: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
        modality: str = "chat",
        model: str | None = None,
    ) -> None:
        if self._completion_tracer is None:
            return
        try:
            self._completion_tracer.record(
                messages=messages,
                response=response,
                system_prompt=system_prompt,
                purpose=purpose,
                model=model or self.model,
                thought_level=thought_level,
                success=success,
                error=error,
                modality=modality,
                parent_id=parent_id,
                labels=labels,
            )
        except Exception:
            logger.exception("Failed to record completion trace (purpose=%s)", purpose)

    def _record(
        self,
        *,
        purpose: str | None,
        usage: dict[str, Any] | None,
        parent_id: str | None,
        labels: dict[str, str] | None,
        success: bool,
        thought_level: str | None,
        error: str | None = None,
        modality: str | None = None,
        model: str | None = None,
        apply_price_table: bool = True,
    ) -> None:
        if self._usage_meter is None:
            return
        if not purpose:
            return
        try:
            self._usage_meter.record(
                purpose=purpose,
                model=model or self.model,
                usage=usage,
                parent_id=parent_id,
                labels=labels,
                success=success,
                thought_level=thought_level,
                error=error,
                modality=modality,
                apply_price_table=apply_price_table,
                host=self._meter_host,
            )
        except Exception:
            logger.exception("Failed to record usage event (purpose=%s)", purpose)

    def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str | None = None,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
        temperature: float = 0.7,
        max_tokens: int | None = None,
        system_prompt: str | None = None,
        thought_level: str | None = None,
        effort: str | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        parallel_tool_calls: bool | None = None,
        service_tier: str | None = None,
    ) -> CompletionResponse:
        """Non-streaming chat completion.

        ``model`` pins this call. A pin is sent unchanged.

        ``tools`` are JSON-dict function defs (``name``, ``description``, ``parameters``).
        The kit returns ``tool_calls`` on the response; the app runs tools and sends
        ``role="tool"`` follow-up messages. The kit does not execute tools.
        Message ``content`` may be a string or a list of parts (text / image_url / file).
        ``service_tier`` is ``default`` | ``priority``; omit for default.
        """
        chosen = (model or "").strip() or self.model
        return self._chat_body(
            messages,
            model=chosen,
            purpose=purpose,
            parent_id=parent_id,
            labels=labels,
            temperature=temperature,
            max_tokens=max_tokens,
            system_prompt=system_prompt,
            thought_level=thought_level,
            effort=effort,
            tools=tools,
            tool_choice=tool_choice,
            parallel_tool_calls=parallel_tool_calls,
            service_tier=service_tier,
        )

    def _chat_body(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str,
        purpose: str | None,
        parent_id: str | None,
        labels: dict[str, str] | None,
        temperature: float,
        max_tokens: int | None,
        system_prompt: str | None,
        thought_level: str | None,
        effort: str | None,
        tools: list[dict[str, Any]] | None,
        tool_choice: str | dict[str, Any] | None,
        parallel_tool_calls: bool | None,
        service_tier: str | None,
    ) -> CompletionResponse:
        tag = self._require_purpose_if_metered(purpose)
        level = self._effective_thought_level(thought_level, effort=effort, model=model)
        tier = _normalize_service_tier(service_tier)
        usage: dict[str, Any] | None = None
        try:
            resp = self._complete(
                messages,
                temperature=temperature,
                max_tokens=max_tokens,
                thought_level=level,
                system_prompt=system_prompt,
                tools=tools,
                tool_choice=tool_choice,
                parallel_tool_calls=parallel_tool_calls,
                service_tier=tier,
                model=model,
            )
            text = resp.content or ""
            usage = resp.usage
            self._record(
                purpose=tag,
                usage=usage,
                parent_id=parent_id,
                labels=labels,
                success=True,
                thought_level=level,
                modality="chat",
                model=model,
            )
            self._trace(
                messages=messages,
                response=str(text),
                system_prompt=system_prompt,
                purpose=tag,
                thought_level=level,
                success=True,
                parent_id=parent_id,
                labels=labels,
                model=model,
            )
            return CompletionResponse(
                content=str(text),
                model=model,
                usage=usage,
                reasoning_content=getattr(resp, "reasoning_content", None),
                finish_reason=getattr(resp, "finish_reason", None),
                tool_calls=getattr(resp, "tool_calls", None),
                service_tier=getattr(resp, "service_tier", None) or tier,
            )
        except RoleUnavailableOnHost:
            raise
        except Exception as exc:
            err = _error_class(exc)
            self._record(
                purpose=tag,
                usage=usage,
                parent_id=parent_id,
                labels=labels,
                success=False,
                thought_level=level,
                error=err,
                modality="chat",
                model=model,
            )
            self._trace(
                messages=messages,
                response=None,
                system_prompt=system_prompt,
                purpose=tag,
                thought_level=level,
                success=False,
                error=err,
                parent_id=parent_id,
                labels=labels,
                model=model,
            )
            logger.exception("xAI chat call failed")
            raise_sdk_or_runtime(exc, f"xAI request failed: {exc}")

    def chat_json(
        self,
        user_prompt: str,
        *,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
        system_prompt: str | None = None,
        temperature: float = 0.3,
        thought_level: str | None = None,
        effort: str | None = None,
        schema: Any = None,
        response_format: Any = None,
        service_tier: str | None = None,
    ) -> dict[str, Any]:
        """Return a parsed JSON object from a JSON-only model response.

        Pass ``schema=`` (JSON Schema dict or pydantic ``BaseModel`` subclass) or
        ``response_format=`` (``"json_object"`` / ``"text"`` / schema dict / model)
        to use xAI native structured outputs. Fence-stripping remains the fallback
        when the model still returns fenced JSON.
        """
        tag = self._require_purpose_if_metered(purpose)
        level = self._effective_thought_level(thought_level, effort=effort)
        messages = [{"role": "user", "content": user_prompt}]
        sys = system_prompt or (
            "You return ONLY valid JSON (no markdown fences) matching the requested shape."
        )
        fmt = schema if schema is not None else response_format
        tier = _normalize_service_tier(service_tier)
        usage: dict[str, Any] | None = None
        answered = False
        try:
            resp = self._complete(
                messages,
                temperature=temperature,
                thought_level=level,
                system_prompt=sys,
                response_format=fmt,
                service_tier=tier,
            )
            answered = True
            text = resp.content or ""
            usage = resp.usage
            raw = _JSON_FENCE.sub("", str(text).strip()).strip()
            try:
                data = json.loads(raw)
            except json.JSONDecodeError as exc:
                err = _error_class(exc)
                self._record(
                    purpose=tag,
                    usage=usage,
                    parent_id=parent_id,
                    labels=labels,
                    success=False,
                    thought_level=level,
                    error=err,
                    modality="chat",
                )
                self._trace(
                    messages=messages,
                    response=str(text),
                    system_prompt=sys,
                    purpose=tag,
                    thought_level=level,
                    success=False,
                    error=err,
                    parent_id=parent_id,
                    labels=labels,
                )
                logger.exception("xAI JSON parse failed")
                raise RuntimeError(f"Model returned invalid JSON: {exc}") from exc
            if not isinstance(data, dict):
                err = "RuntimeError: JSON not an object"
                self._record(
                    purpose=tag,
                    usage=usage,
                    parent_id=parent_id,
                    labels=labels,
                    success=False,
                    thought_level=level,
                    error=err,
                    modality="chat",
                )
                self._trace(
                    messages=messages,
                    response=str(text),
                    system_prompt=sys,
                    purpose=tag,
                    thought_level=level,
                    success=False,
                    error=err,
                    parent_id=parent_id,
                    labels=labels,
                )
                raise RuntimeError("Model returned JSON that is not an object")
            self._record(
                purpose=tag,
                usage=usage,
                parent_id=parent_id,
                labels=labels,
                success=True,
                thought_level=level,
                modality="chat",
            )
            self._trace(
                messages=messages,
                response=str(text),
                system_prompt=sys,
                purpose=tag,
                thought_level=level,
                success=True,
                parent_id=parent_id,
                labels=labels,
            )
            return data
        except RuntimeError as exc:
            # A bad answer was already recorded above. A failed call was not.
            if not answered:
                self._record(
                    purpose=tag,
                    usage=None,
                    parent_id=parent_id,
                    labels=labels,
                    success=False,
                    thought_level=level,
                    error=_error_class(exc),
                    modality="chat",
                )
            raise
        except Exception as exc:
            err = _error_class(exc)
            self._record(
                purpose=tag,
                usage=usage,
                parent_id=parent_id,
                labels=labels,
                success=False,
                thought_level=level,
                error=err,
                modality="chat",
            )
            self._trace(
                messages=messages,
                response=None,
                system_prompt=sys,
                purpose=tag,
                thought_level=level,
                success=False,
                error=err,
                parent_id=parent_id,
                labels=labels,
            )
            logger.exception("xAI JSON call failed")
            raise_sdk_or_runtime(exc, f"JSON xAI request failed: {exc}")

    def chat_stream(
        self,
        messages: list[dict[str, Any]],
        *,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
        temperature: float = 0.7,
        max_tokens: int | None = None,
        system_prompt: str | None = None,
        thought_level: str | None = None,
        effort: str | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        parallel_tool_calls: bool | None = None,
        service_tier: str | None = None,
    ) -> Iterator[StreamChunk]:
        """Incremental chat completion — yields deltas as the provider streams them.

        Usage is recorded once when the stream completes, fails, or is stopped
        early by the caller (``success=False``, ``error="StreamStopped"``).
        Mid-stream provider failures are not retried; only opening the stream is.
        Tool-call deltas are surfaced on each chunk when the SDK yields them; the
        last chunk's ``tool_calls`` is the accumulated list. The app owns the loop.
        """
        tag = self._require_purpose_if_metered(purpose)
        level = self._effective_thought_level(thought_level, effort=effort)
        tier = _normalize_service_tier(service_tier)
        usage: dict[str, Any] | None = None
        accumulated = ""
        stream: Any = None
        try:
            stream = self._open_stream(
                messages,
                temperature=temperature,
                max_tokens=max_tokens,
                thought_level=level,
                system_prompt=system_prompt,
                tools=tools,
                tool_choice=tool_choice,
                parallel_tool_calls=parallel_tool_calls,
                service_tier=tier,
            )
            for piece in stream:
                accumulated = piece.accumulated
                if piece.usage:
                    usage = piece.usage
                yield StreamChunk(
                    delta=piece.delta or "",
                    accumulated=accumulated,
                    model=self.model,
                    usage=piece.usage,
                    finish_reason=piece.finish_reason,
                    reasoning_delta=piece.reasoning_delta,
                    tool_call_delta=getattr(piece, "tool_call_delta", None),
                    tool_calls=getattr(piece, "tool_calls", None),
                )
            self._record(
                purpose=tag,
                usage=usage,
                parent_id=parent_id,
                labels=labels,
                success=True,
                thought_level=level,
                modality="chat",
            )
            self._trace(
                messages=messages,
                response=accumulated,
                system_prompt=system_prompt,
                purpose=tag,
                thought_level=level,
                success=True,
                parent_id=parent_id,
                labels=labels,
            )
        except GeneratorExit:
            # The caller stopped early. xAI may still bill what it generated, so
            # log the call. Usage is what had arrived; with none, the cost is unknown.
            self._record(
                purpose=tag,
                usage=_usage_so_far(usage),
                parent_id=parent_id,
                labels=labels,
                success=False,
                thought_level=level,
                error="StreamStopped",
                modality="chat",
            )
            self._trace(
                messages=messages,
                response=accumulated or None,
                system_prompt=system_prompt,
                purpose=tag,
                thought_level=level,
                success=False,
                error="StreamStopped",
                parent_id=parent_id,
                labels=labels,
            )
            raise
        except Exception as exc:
            err = _error_class(exc)
            self._record(
                purpose=tag,
                usage=usage,
                parent_id=parent_id,
                labels=labels,
                success=False,
                thought_level=level,
                error=err,
                modality="chat",
            )
            self._trace(
                messages=messages,
                response=accumulated or None,
                system_prompt=system_prompt,
                purpose=tag,
                thought_level=level,
                success=False,
                error=err,
                parent_id=parent_id,
                labels=labels,
            )
            logger.exception("xAI chat stream failed")
            raise_sdk_or_runtime(exc, f"xAI stream request failed: {exc}")
        finally:
            # Hang up now, so a stopped stream does not keep generating.
            close_stream(stream)

    def _record_deferred_chat(
        self,
        *,
        tag: str | None,
        parent_id: str | None,
        labels: dict[str, str] | None,
        success: bool,
        usage: dict[str, Any] | None = None,
        error: str | None = None,
        model: str | None = None,
    ) -> None:
        self._record(
            purpose=tag,
            usage=usage,
            parent_id=parent_id,
            labels=labels,
            success=success,
            thought_level=None,
            error=error,
            modality="chat",
            model=model,
            apply_price_table=False,
        )

    def _deferred_chat_http(
        self,
        method: str,
        url: str,
        *,
        tag: str | None,
        parent_id: str | None,
        labels: dict[str, str] | None,
        model: str | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self.api_key}"}
        if "json" in kwargs:
            headers["Content-Type"] = "application/json"
        extra_headers = kwargs.pop("headers", None)
        if extra_headers:
            headers.update(extra_headers)
        http_fn = {"POST": httpx.post, "GET": httpx.get}[method]
        try:
            response = http_fn(
                url,
                headers=headers,
                timeout=_DEFERRED_CHAT_TIMEOUT,
                **kwargs,
            )
        except httpx.HTTPError as exc:
            self._record_deferred_chat(
                tag=tag,
                parent_id=parent_id,
                labels=labels,
                success=False,
                error=_error_class(exc),
                model=model,
            )
            logger.exception("xAI deferred chat request failed")
            raise RuntimeError(f"Deferred chat request failed: {exc}") from exc

        if response.status_code == 401:
            raise RuntimeError("xAI deferred chat unauthorized — check API key")
        if response.status_code >= 400:
            detail = response.text[:500] if response.text else response.reason_phrase
            logger.error("xAI deferred chat error %s: %s", response.status_code, detail)
            self._record_deferred_chat(
                tag=tag,
                parent_id=parent_id,
                labels=labels,
                success=False,
                error=f"HTTP{response.status_code}",
                model=model,
            )
            raise RuntimeError(f"Deferred chat failed ({response.status_code}): {detail}")
        return response

    def create_deferred_chat(
        self,
        messages: list[dict[str, Any]],
        *,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
        model: str | None = None,
        temperature: float = 0.7,
        max_tokens: int | None = None,
        system_prompt: str | None = None,
        thought_level: str | None = None,
        effort: str | None = None,
        service_tier: str | None = None,
    ) -> dict[str, Any]:
        """Start a deferred chat completion (REST ``POST /v1/chat/completions``).

        Sends ``deferred: true`` and returns ``{request_id}``. Poll with
        :meth:`get_deferred_chat`. Empty messages are rejected before HTTP.
        The SDK has no ``deferred=`` flag on ``chat.create``, so this path is REST.
        """
        tag = self._require_purpose_if_metered(purpose)
        if not isinstance(messages, list) or not messages:
            raise RuntimeError("Chat messages are empty")
        pin = (model or "").strip() or (self.model or "").strip()
        if not pin:
            raise RuntimeError("model is required for create_deferred_chat")
        tier = _normalize_service_tier(service_tier)
        level = self._effective_thought_level(thought_level, effort=effort, model=pin)
        rest_messages = list(messages)
        if system_prompt:
            rest_messages.insert(0, {"role": "system", "content": system_prompt})
        body: dict[str, Any] = {
            "model": pin,
            "messages": rest_messages,
            "deferred": True,
            "temperature": temperature,
        }
        if max_tokens is not None:
            body["max_tokens"] = max_tokens
        if level:
            body["reasoning_effort"] = level
        if tier is not None:
            body["service_tier"] = tier
        response = self._deferred_chat_http(
            "POST",
            self._endpoint(XAI_CHAT_COMPLETIONS_URL),
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            model=pin,
            json=body,
        )
        if response.status_code != 200:
            raise RuntimeError(
                f"Deferred chat create failed ({response.status_code})"
            )
        try:
            payload = response.json()
        except json.JSONDecodeError as exc:
            raise RuntimeError("Deferred chat create returned non-JSON response") from exc
        out = _parse_deferred_create(payload)
        self._record_deferred_chat(
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            success=True,
            model=pin,
        )
        return out

    def get_deferred_chat(
        self,
        request_id: str,
        *,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Fetch a deferred chat result (REST ``GET /v1/chat/deferred-completion/{id}``).

        200 → ``{status: "complete", …completion}``. 202 → ``{status: "pending"}``
        so callers can poll without treating not-ready as an exception. Result is
        available once within 24 hours. Empty ``request_id`` is rejected before HTTP.
        """
        tag = self._require_purpose_if_metered(purpose)
        url = self._endpoint(_deferred_chat_resource_url(request_id))
        pin = (self.model or "").strip() or "chat"
        response = self._deferred_chat_http(
            "GET",
            url,
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            model=pin,
        )
        if response.status_code == 202:
            self._record_deferred_chat(
                tag=tag,
                parent_id=parent_id,
                labels=labels,
                success=True,
                model=pin,
            )
            return {"status": "pending"}
        try:
            payload = response.json()
        except json.JSONDecodeError as exc:
            raise RuntimeError("Deferred chat get returned non-JSON response") from exc
        if not isinstance(payload, dict):
            raise RuntimeError("Deferred chat get returned unexpected payload")
        usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else None
        out = dict(payload)
        out["status"] = "complete"
        self._record_deferred_chat(
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            success=True,
            usage=usage,
            model=str(payload.get("model") or pin),
        )
        return out

    def transcribe(
        self,
        file_bytes: bytes,
        *,
        filename: str = "recording.webm",
        content_type: str = "audio/webm",
        language: str = "en",
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> str:
        """Transcribe audio via xAI Speech-to-Text (REST file upload)."""
        tag = self._require_purpose_if_metered(purpose)
        if not file_bytes:
            raise RuntimeError("Audio file is empty")
        self._require_regional_role(ROLE_SPEECH_TO_TEXT)

        data = {
            "format": "true",
            "language": language,
        }
        files = {
            "file": (filename, file_bytes, content_type or "application/octet-stream"),
        }
        headers = {"Authorization": f"Bearer {self.api_key}"}

        try:
            response = httpx.post(
                self._endpoint(XAI_STT_URL),
                headers=headers,
                data=data,
                files=files,
                timeout=120.0,
            )
        except httpx.HTTPError as exc:
            self._record(
                purpose=tag,
                usage=None,
                parent_id=parent_id,
                labels=labels,
                success=False,
                thought_level=None,
                error=_error_class(exc),
                modality="stt",
                model="stt",
            )
            logger.exception("xAI STT request failed")
            raise RuntimeError(f"STT request failed: {exc}") from exc

        if response.status_code == 401:
            raise RuntimeError("xAI STT unauthorized — check API key")
        if response.status_code == 413:
            raise RuntimeError("Audio file too large for STT")
        if response.status_code >= 400:
            detail = response.text[:500] if response.text else response.reason_phrase
            logger.error("xAI STT error %s: %s", response.status_code, detail)
            self._record(
                purpose=tag,
                usage=None,
                parent_id=parent_id,
                labels=labels,
                success=False,
                thought_level=None,
                error=f"HTTP{response.status_code}",
                modality="stt",
                model="stt",
            )
            raise RuntimeError(f"STT failed ({response.status_code}): {detail}")

        try:
            payload = response.json()
        except json.JSONDecodeError as exc:
            message = "STT returned non-JSON response"
            self._record(
                purpose=tag,
                usage=None,
                parent_id=parent_id,
                labels=labels,
                success=False,
                thought_level=None,
                error=message,
                modality="stt",
                model="stt",
            )
            raise RuntimeError(message) from exc

        text = payload.get("text") if isinstance(payload, dict) else None
        if text is None:
            message = "STT response missing text field"
            self._record(
                purpose=tag,
                usage=None,
                parent_id=parent_id,
                labels=labels,
                success=False,
                thought_level=None,
                error=message,
                modality="stt",
                model="stt",
            )
            raise RuntimeError(message)
        self._record(
            purpose=tag,
            usage=None,
            parent_id=parent_id,
            labels=labels,
            success=True,
            thought_level=None,
            modality="stt",
            model="stt",
        )
        return str(text)

    def synthesize_speech(
        self,
        text: str,
        *,
        voice_id: str = DEFAULT_TTS_VOICE_ID,
        language: str = "en",
        codec: str | None = None,
        sample_rate: int | None = None,
        bit_rate: int | None = None,
        output_format: dict[str, Any] | None = None,
        speed: float | None = None,
        optimize_streaming_latency: int | None = None,
        text_normalization: bool | None = None,
        with_timestamps: bool | None = None,
        replace: dict[str, str] | None = None,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> tuple[bytes, str]:
        """Synthesize spoken audio via xAI Text-to-Speech (REST).

        Optional knobs match :meth:`open_tts_session` names. ``codec`` /
        ``sample_rate`` / ``bit_rate`` nest as ``output_format`` on the wire
        (or pass ``output_format=``). Unset knobs are omitted. Empty text and
        text over 15,000 characters are rejected before HTTP.
        ``with_timestamps=True`` returns the JSON envelope as bytes with
        ``application/json``; the default path stays raw audio bytes.
        """
        tag = self._require_purpose_if_metered(purpose)
        self._require_regional_role(ROLE_VOICE, pinned=self._voice_pinned)
        body = tts_rest_body(
            text,
            voice_id=voice_id or DEFAULT_TTS_VOICE_ID,
            language=language or "en",
            codec=codec,
            sample_rate=sample_rate,
            bit_rate=bit_rate,
            output_format=output_format,
            speed=speed,
            optimize_streaming_latency=optimize_streaming_latency,
            text_normalization=text_normalization,
            with_timestamps=with_timestamps,
            replace=replace,
        )

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Accept": tts_rest_accept(with_timestamps=with_timestamps),
        }

        try:
            response = httpx.post(
                self._endpoint(XAI_TTS_URL),
                headers=headers,
                json=body,
                timeout=120.0,
            )
        except httpx.HTTPError as exc:
            self._record(
                purpose=tag,
                usage=None,
                parent_id=parent_id,
                labels=labels,
                success=False,
                thought_level=None,
                error=_error_class(exc),
                modality="tts",
                model="tts",
            )
            logger.exception("xAI TTS request failed")
            raise RuntimeError(f"TTS request failed: {exc}") from exc

        if response.status_code == 401:
            raise RuntimeError("xAI TTS unauthorized — check API key")
        if response.status_code >= 400:
            detail = response.text[:500] if response.text else response.reason_phrase
            logger.error("xAI TTS error %s: %s", response.status_code, detail)
            self._record(
                purpose=tag,
                usage=None,
                parent_id=parent_id,
                labels=labels,
                success=False,
                thought_level=None,
                error=f"HTTP{response.status_code}",
                modality="tts",
                model="tts",
            )
            raise RuntimeError(f"TTS failed ({response.status_code}): {detail}")

        audio = response.content
        if not audio:
            message = "TTS returned empty audio"
            self._record(
                purpose=tag,
                usage=None,
                parent_id=parent_id,
                labels=labels,
                success=False,
                thought_level=None,
                error=message,
                modality="tts",
                model="tts",
            )
            raise RuntimeError(message)

        content_type = response.headers.get("content-type") or ""
        content_type = content_type.split(";")[0].strip()
        if not content_type:
            content_type = "application/json" if with_timestamps else "audio/mpeg"
        self._record(
            purpose=tag,
            usage=None,
            parent_id=parent_id,
            labels=labels,
            success=True,
            thought_level=None,
            modality="tts",
            model="tts",
        )
        return audio, content_type

    def _record_tts_voices(
        self,
        *,
        tag: str | None,
        parent_id: str | None,
        labels: dict[str, str] | None,
        success: bool,
        error: str | None = None,
    ) -> None:
        self._record(
            purpose=tag,
            usage=None,
            parent_id=parent_id,
            labels=labels,
            success=success,
            thought_level=None,
            error=error,
            modality="tts",
            model="tts",
            apply_price_table=False,
        )

    def _tts_voices_http(
        self,
        url: str,
        *,
        tag: str | None,
        parent_id: str | None,
        labels: dict[str, str] | None,
    ) -> httpx.Response:
        key = self._require_tts_api_key()
        headers = {"Authorization": f"Bearer {key}"}
        try:
            response = httpx.get(
                url,
                headers=headers,
                timeout=_TTS_VOICES_TIMEOUT,
            )
        except httpx.HTTPError as exc:
            self._record_tts_voices(
                tag=tag,
                parent_id=parent_id,
                labels=labels,
                success=False,
                error=_error_class(exc),
            )
            logger.exception("xAI TTS voices request failed")
            raise RuntimeError(f"TTS voices request failed: {exc}") from exc

        if response.status_code == 401:
            raise RuntimeError("xAI TTS voices unauthorized — check API key")
        if response.status_code >= 400:
            detail = response.text[:500] if response.text else response.reason_phrase
            logger.error("xAI TTS voices error %s: %s", response.status_code, detail)
            self._record_tts_voices(
                tag=tag,
                parent_id=parent_id,
                labels=labels,
                success=False,
                error=f"HTTP{response.status_code}",
            )
            raise RuntimeError(f"TTS voices failed ({response.status_code}): {detail}")
        return response

    def list_tts_voices(
        self,
        *,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """List built-in TTS voices via ``GET /v1/tts/voices``.

        Returns the upstream ``voices`` array as JSON dicts (``voice_id``,
        ``name``, ``language``). Team custom voices use
        :meth:`create_custom_voice`, :meth:`list_custom_voices`, and
        :meth:`get_custom_voice`.
        """
        tag = self._require_purpose_if_metered(purpose)
        response = self._tts_voices_http(
            self._endpoint(XAI_TTS_VOICES_URL),
            tag=tag,
            parent_id=parent_id,
            labels=labels,
        )
        try:
            payload = response.json()
        except json.JSONDecodeError as exc:
            message = "TTS voices returned non-JSON response"
            self._record_tts_voices(
                tag=tag,
                parent_id=parent_id,
                labels=labels,
                success=False,
                error=message,
            )
            raise RuntimeError(message) from exc
        try:
            voices = _tts_voice_rows(payload)
        except RuntimeError as exc:
            self._record_tts_voices(
                tag=tag,
                parent_id=parent_id,
                labels=labels,
                success=False,
                error=str(exc),
            )
            raise
        self._record_tts_voices(
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            success=True,
        )
        return voices

    def get_tts_voice(
        self,
        voice_id: str,
        *,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Fetch one built-in TTS voice via ``GET /v1/tts/voices/{voice_id}``."""
        tag = self._require_purpose_if_metered(purpose)
        url = self._endpoint(_tts_voice_resource_url(voice_id))
        response = self._tts_voices_http(
            url,
            tag=tag,
            parent_id=parent_id,
            labels=labels,
        )
        try:
            payload = response.json()
        except json.JSONDecodeError as exc:
            message = "TTS voice returned non-JSON response"
            self._record_tts_voices(
                tag=tag,
                parent_id=parent_id,
                labels=labels,
                success=False,
                error=message,
            )
            raise RuntimeError(message) from exc
        if not isinstance(payload, dict):
            message = "TTS voice returned unexpected payload"
            self._record_tts_voices(
                tag=tag,
                parent_id=parent_id,
                labels=labels,
                success=False,
                error=message,
            )
            raise RuntimeError(message)
        self._record_tts_voices(
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            success=True,
        )
        return payload

    def _record_custom_voice(
        self,
        *,
        tag: str | None,
        parent_id: str | None,
        labels: dict[str, str] | None,
        success: bool,
        operation: str,
        error: str | None = None,
    ) -> None:
        self._record(
            purpose=tag,
            usage=None,
            parent_id=parent_id,
            labels=labels,
            success=success,
            thought_level=None,
            error=error,
            modality="tts",
            model=operation,
            apply_price_table=False,
        )

    def _finish_custom_voice(
        self,
        response: httpx.Response,
        parser: Any,
        *,
        tag: str | None,
        parent_id: str | None,
        labels: dict[str, str] | None,
        operation: str,
    ) -> Any:
        try:
            parsed = parser(response)
        except Exception as exc:
            self._record_custom_voice(
                tag=tag,
                parent_id=parent_id,
                labels=labels,
                success=False,
                operation=operation,
                error=type(exc).__name__,
            )
            raise
        self._record_custom_voice(
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            success=True,
            operation=operation,
        )
        return parsed

    def _custom_voice_http(
        self,
        method: str,
        url: str,
        *,
        timeout: float,
        tag: str | None,
        parent_id: str | None,
        labels: dict[str, str] | None,
        operation: str,
        retry: bool,
        extra_headers: dict[str, str] | None = None,
        **request_kwargs: Any,
    ) -> httpx.Response:
        """Send one custom-voices request. Validation belongs to the caller.

        POST create passes ``retry=False`` so a 500 cannot mint a second voice.
        GET, PATCH, and DELETE retry HTTP 500 and transport errors only.
        """
        key = require_custom_voice_api_key(self.api_key)
        headers = {"Authorization": f"Bearer {key}"}
        if extra_headers:
            headers.update(extra_headers)

        def attempt() -> httpx.Response:
            response = httpx.request(
                method,
                url,
                headers=headers,
                timeout=timeout,
                **request_kwargs,
            )
            if response.status_code >= 400:
                err = custom_voice_failure(response, key)
                logger.error("custom voice error %s: %s", err.status_code, err)
                raise err
            return response

        try:
            if retry:
                response = call_with_retry(
                    attempt,
                    policy=self._retry_policy,
                    is_retryable_fn=custom_voice_retryable,
                    label="custom voice",
                )
            else:
                response = attempt()
        except CustomVoiceError as exc:
            self._record_custom_voice(
                tag=tag,
                parent_id=parent_id,
                labels=labels,
                success=False,
                operation=operation,
                error=type(exc).__name__,
            )
            raise
        except httpx.HTTPError as exc:
            safe = redact_secret(str(exc), key)
            self._record_custom_voice(
                tag=tag,
                parent_id=parent_id,
                labels=labels,
                success=False,
                operation=operation,
                error=type(exc).__name__,
            )
            logger.error("custom voice request failed: %s", safe)
            raise RuntimeError(f"Custom voice request failed: {safe}") from None
        return response

    def create_custom_voice(
        self,
        file: Any = None,
        *,
        name: str | None = None,
        description: str | None = None,
        gender: str | None = None,
        accent: str | None = None,
        age: str | None = None,
        language: str | None = None,
        use_case: str | None = None,
        tone: str | None = None,
        filename: str | None = None,
        content_type: str | None = None,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> CustomVoice:
        """Create a custom voice with ``POST /v1/custom-voices`` (multipart).

        ``file`` is a path, bytes, or a binary file object. Unset optional
        fields are omitted. This call is not retried. Timeout is 120 seconds.
        """
        tag = self._require_purpose_if_metered(purpose)
        data, chosen_name, chosen_type, fields = prepare_create(
            file,
            name=name,
            description=description,
            gender=gender,
            accent=accent,
            age=age,
            language=language,
            use_case=use_case,
            tone=tone,
            filename=filename,
            content_type=content_type,
        )
        request_kwargs: dict[str, Any] = {
            "files": {"file": (chosen_name, data, chosen_type)},
        }
        if fields:
            request_kwargs["data"] = fields
        response = self._custom_voice_http(
            "POST",
            self._endpoint(XAI_CUSTOM_VOICES_URL),
            timeout=CUSTOM_VOICE_LONG_TIMEOUT,
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            operation=OP_CREATE,
            retry=False,
            **request_kwargs,
        )
        return self._finish_custom_voice(
            response,
            parse_voice,
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            operation=OP_CREATE,
        )

    def list_custom_voices(
        self,
        *,
        limit: int | None = None,
        pagination_token: str | None = None,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> CustomVoicePage:
        """List custom voices. Omit ``limit`` to use the server default.

        An empty ``voices`` list is a valid page. Timeout is 30 seconds.
        """
        tag = self._require_purpose_if_metered(purpose)
        checked_limit = check_limit(limit)
        params = list_query(checked_limit, pagination_token)
        request_kwargs: dict[str, Any] = {}
        if params is not None:
            request_kwargs["params"] = params
        response = self._custom_voice_http(
            "GET",
            self._endpoint(XAI_CUSTOM_VOICES_URL),
            timeout=CUSTOM_VOICE_TIMEOUT,
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            operation=OP_LIST,
            retry=True,
            **request_kwargs,
        )
        return self._finish_custom_voice(
            response,
            parse_page,
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            operation=OP_LIST,
        )

    def iter_custom_voices(
        self,
        *,
        limit: int | None = None,
        pagination_token: str | None = None,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> Iterator[CustomVoice]:
        """Yield every custom voice, following ``pagination_token`` until it is null."""
        token = pagination_token
        while True:
            page = self.list_custom_voices(
                limit=limit,
                pagination_token=token,
                purpose=purpose,
                parent_id=parent_id,
                labels=labels,
            )
            yield from page.voices
            if not page.pagination_token:
                return
            token = page.pagination_token

    def get_custom_voice(
        self,
        voice_id: str,
        *,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> CustomVoice:
        """Fetch one custom voice via ``GET /v1/custom-voices/{voice_id}``."""
        tag = self._require_purpose_if_metered(purpose)
        checked = check_voice_id(voice_id)
        response = self._custom_voice_http(
            "GET",
            self._endpoint(item_url(checked)),
            timeout=CUSTOM_VOICE_TIMEOUT,
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            operation=OP_GET,
            retry=True,
        )
        return self._finish_custom_voice(
            response,
            parse_voice,
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            operation=OP_GET,
        )

    def update_custom_voice(
        self,
        voice_id: str,
        *,
        name: Any = UNSET,
        description: Any = UNSET,
        gender: Any = UNSET,
        accent: Any = UNSET,
        age: Any = UNSET,
        language: Any = UNSET,
        use_case: Any = UNSET,
        tone: Any = UNSET,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> CustomVoice:
        """PATCH one voice. Omitted fields stay unchanged. ``None`` clears a field.

        An empty string is rejected. A call with no fields is rejected. Both
        happen before HTTP. Timeout is 30 seconds.
        """
        tag = self._require_purpose_if_metered(purpose)
        checked, body = prepare_update(
            voice_id,
            {
                "name": name,
                "description": description,
                "gender": gender,
                "accent": accent,
                "age": age,
                "language": language,
                "use_case": use_case,
                "tone": tone,
            },
        )
        response = self._custom_voice_http(
            "PATCH",
            self._endpoint(item_url(checked)),
            timeout=CUSTOM_VOICE_TIMEOUT,
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            operation=OP_UPDATE,
            retry=True,
            extra_headers={"Content-Type": "application/json"},
            content=patch_bytes(body),
        )
        return self._finish_custom_voice(
            response,
            parse_voice,
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            operation=OP_UPDATE,
        )

    def delete_custom_voice(
        self,
        voice_id: str,
        *,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> bool:
        """Delete one custom voice. Any 2xx response returns ``True``."""
        tag = self._require_purpose_if_metered(purpose)
        checked = check_voice_id(voice_id)
        self._custom_voice_http(
            "DELETE",
            self._endpoint(item_url(checked)),
            timeout=CUSTOM_VOICE_TIMEOUT,
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            operation=OP_DELETE,
            retry=True,
        )
        self._record_custom_voice(
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            success=True,
            operation=OP_DELETE,
        )
        return True

    def download_custom_voice_audio(
        self,
        voice_id: str,
        *,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> tuple[bytes, str]:
        """Download the original audio. Returns ``(bytes, content_type)``.

        A missing ``Content-Type`` becomes ``application/octet-stream``.
        Timeout is 120 seconds.
        """
        tag = self._require_purpose_if_metered(purpose)
        checked = check_voice_id(voice_id)
        response = self._custom_voice_http(
            "GET",
            self._endpoint(item_url(checked, audio=True)),
            timeout=CUSTOM_VOICE_LONG_TIMEOUT,
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            operation=OP_DOWNLOAD,
            retry=True,
        )
        self._record_custom_voice(
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            success=True,
            operation=OP_DOWNLOAD,
        )
        return response.content, content_type_from_response(response)

    def _record_files(
        self,
        *,
        tag: str | None,
        parent_id: str | None,
        labels: dict[str, str] | None,
        success: bool,
        error: str | None = None,
    ) -> None:
        self._record(
            purpose=tag,
            usage=None,
            parent_id=parent_id,
            labels=labels,
            success=success,
            thought_level=None,
            error=error,
            modality="files",
            model="files",
        )

    def _files_http(
        self,
        method: str,
        url: str,
        *,
        tag: str | None,
        parent_id: str | None,
        labels: dict[str, str] | None,
        **kwargs: Any,
    ) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self.api_key}"}
        extra_headers = kwargs.pop("headers", None)
        if extra_headers:
            headers.update(extra_headers)
        http_fn = {"POST": httpx.post, "GET": httpx.get, "DELETE": httpx.delete}[method]
        try:
            response = http_fn(
                url,
                headers=headers,
                timeout=_FILES_TIMEOUT,
                **kwargs,
            )
        except httpx.HTTPError as exc:
            self._record_files(
                tag=tag,
                parent_id=parent_id,
                labels=labels,
                success=False,
                error=_error_class(exc),
            )
            logger.exception("xAI Files request failed")
            raise RuntimeError(f"Files request failed: {exc}") from exc

        if response.status_code == 401:
            raise RuntimeError("xAI Files unauthorized — check API key")
        if response.status_code == 413:
            self._record_files(
                tag=tag,
                parent_id=parent_id,
                labels=labels,
                success=False,
                error="HTTP413",
            )
            raise RuntimeError("File too large for Files API")
        if response.status_code >= 400:
            detail = response.text[:500] if response.text else response.reason_phrase
            logger.error("xAI Files error %s: %s", response.status_code, detail)
            self._record_files(
                tag=tag,
                parent_id=parent_id,
                labels=labels,
                success=False,
                error=f"HTTP{response.status_code}",
            )
            raise RuntimeError(f"Files failed ({response.status_code}): {detail}")
        return response

    def upload_file(
        self,
        data: bytes,
        filename: str,
        *,
        purpose: str | None = None,
        content_type: str | None = None,
        file_purpose: str = DEFAULT_FILE_PURPOSE,
        expires_after: int | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Upload bytes via xAI Files REST (multipart). Returns metadata including ``id``."""
        tag = self._require_purpose_if_metered(purpose)
        name = (filename or "").strip()
        if not name:
            raise RuntimeError("Filename is empty")
        if not data:
            raise RuntimeError("File data is empty")
        if len(data) > XAI_FILE_MAX_BYTES:
            raise RuntimeError(
                f"File exceeds {XAI_FILE_MAX_BYTES} byte Files API limit"
            )
        if expires_after is not None and not (
            _FILES_EXPIRES_AFTER_MIN <= expires_after <= _FILES_EXPIRES_AFTER_MAX
        ):
            raise RuntimeError(
                "expires_after must be between 3600 and 2592000 seconds"
            )

        # Dict (not a list of tuples): httpx multipart encoding calls `.items()`
        # on `data` when `files` is also set. Insertion order keeps expires_after
        # before purpose; httpx then appends the file part.
        form: dict[str, str] = {}
        if expires_after is not None:
            form["expires_after"] = str(expires_after)
        form["purpose"] = (file_purpose or "").strip() or DEFAULT_FILE_PURPOSE
        files = {
            "file": (
                name,
                data,
                content_type or "application/octet-stream",
            ),
        }
        response = self._files_http(
            "POST",
            self._endpoint(XAI_FILES_URL),
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            data=form,
            files=files,
        )
        try:
            payload = response.json()
        except json.JSONDecodeError as exc:
            raise RuntimeError("Files upload returned non-JSON response") from exc
        out = _parse_file_metadata(payload)
        self._record_files(
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            success=True,
        )
        return out

    def get_file(
        self,
        file_id: str,
        *,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Fetch Files metadata for an opaque ``file_id`` (GET /v1/files/{id})."""
        tag = self._require_purpose_if_metered(purpose)
        url = self._endpoint(_file_resource_url(file_id))
        response = self._files_http(
            "GET",
            url,
            tag=tag,
            parent_id=parent_id,
            labels=labels,
        )
        try:
            payload = response.json()
        except json.JSONDecodeError as exc:
            raise RuntimeError("Files get returned non-JSON response") from exc
        out = _parse_file_metadata(payload)
        self._record_files(
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            success=True,
        )
        return out

    def delete_file(
        self,
        file_id: str,
        *,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Delete a stored file (DELETE /v1/files/{id})."""
        tag = self._require_purpose_if_metered(purpose)
        url = self._endpoint(_file_resource_url(file_id))
        response = self._files_http(
            "DELETE",
            url,
            tag=tag,
            parent_id=parent_id,
            labels=labels,
        )
        try:
            payload = response.json()
        except json.JSONDecodeError as exc:
            raise RuntimeError("Files delete returned non-JSON response") from exc
        if not isinstance(payload, dict):
            raise RuntimeError("Files delete returned unexpected payload")
        deleted = payload.get("deleted")
        raw_id = payload.get("id")
        out: dict[str, Any] = {
            "id": str(raw_id).strip() if raw_id is not None else (file_id or "").strip(),
            "deleted": bool(deleted) if deleted is not None else True,
        }
        if "object" in payload:
            out["object"] = payload.get("object")
        self._record_files(
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            success=True,
        )
        return out

    def _record_embed(
        self,
        *,
        tag: str | None,
        model: str,
        parent_id: str | None,
        labels: dict[str, str] | None,
        success: bool,
        usage: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> None:
        self._record(
            purpose=tag,
            usage=usage,
            parent_id=parent_id,
            labels=labels,
            success=success,
            thought_level=None,
            error=error,
            modality="embed",
            model=model,
            apply_price_table=False,
        )

    def embed(
        self,
        texts: str | list[str],
        *,
        model: str,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Embed text via xAI REST ``POST /v1/embeddings``.

        *model* is required (no kit default). OpenAPI's ``v1`` is an example
        id and may 404; list ``GET /v1/embedding-models``. Returns the REST envelope
        ``{object, model, data, usage}`` where ``data`` is
        ``[{index, embedding}, ...]``.
        """
        tag = self._require_purpose_if_metered(purpose)
        pin = (model or "").strip()
        if not pin:
            raise RuntimeError("model is required for embed")
        payload_input = _normalize_embed_texts(texts)
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        body = {"model": pin, "input": payload_input}
        try:
            response = httpx.post(
                self._endpoint(XAI_EMBEDDINGS_URL),
                headers=headers,
                json=body,
                timeout=_EMBED_TIMEOUT,
            )
        except httpx.HTTPError as exc:
            self._record_embed(
                tag=tag,
                model=pin,
                parent_id=parent_id,
                labels=labels,
                success=False,
                error=_error_class(exc),
            )
            logger.exception("xAI embeddings request failed")
            raise RuntimeError(f"Embeddings request failed: {exc}") from exc

        if response.status_code == 401:
            raise RuntimeError("xAI embeddings unauthorized — check API key")
        if response.status_code >= 400:
            detail = response.text[:500] if response.text else response.reason_phrase
            logger.error("xAI embeddings error %s: %s", response.status_code, detail)
            self._record_embed(
                tag=tag,
                model=pin,
                parent_id=parent_id,
                labels=labels,
                success=False,
                error=f"HTTP{response.status_code}",
            )
            raise RuntimeError(f"Embeddings failed ({response.status_code}): {detail}")

        try:
            payload = response.json()
        except json.JSONDecodeError as exc:
            raise RuntimeError("Embeddings returned non-JSON response") from exc
        out = _parse_embed_response(payload, fallback_model=pin)
        self._record_embed(
            tag=tag,
            model=str(out.get("model") or pin),
            parent_id=parent_id,
            labels=labels,
            success=True,
            usage=out.get("usage") if isinstance(out.get("usage"), dict) else None,
        )
        return out

    def _record_tokenize(
        self,
        *,
        tag: str | None,
        model: str,
        parent_id: str | None,
        labels: dict[str, str] | None,
        success: bool,
        count: int | None = None,
        error: str | None = None,
    ) -> None:
        usage = None
        if count is not None:
            usage = {"prompt_tokens": count, "total_tokens": count}
        self._record(
            purpose=tag,
            usage=usage,
            parent_id=parent_id,
            labels=labels,
            success=success,
            thought_level=None,
            error=error,
            modality="tokenize",
            model=model,
            apply_price_table=False,
        )

    def tokenize(
        self,
        text: str,
        *,
        model: str | None = None,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Tokenize text via xAI REST ``POST /v1/tokenize-text``.

        Returns ``{tokens, count, model}`` where ``tokens`` is a list of
        JSON dicts ``{token_id, string, token_bytes}`` (no protobuf types).
        *model* defaults to this client's chat model. Empty text is rejected
        before HTTP. Works with ``provider=`` mocks (httpx is patched in
        tests); a live SDK client is not required.
        """
        tag = self._require_purpose_if_metered(purpose)
        pin = (model or "").strip() or (self.model or "").strip()
        if not pin:
            raise RuntimeError("model is required for tokenize")
        payload_text = _normalize_tokenize_text(text)
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        body = {"text": payload_text, "model": pin}
        try:
            response = httpx.post(
                self._endpoint(XAI_TOKENIZE_URL),
                headers=headers,
                json=body,
                timeout=_TOKENIZE_TIMEOUT,
            )
        except httpx.HTTPError as exc:
            self._record_tokenize(
                tag=tag,
                model=pin,
                parent_id=parent_id,
                labels=labels,
                success=False,
                error=_error_class(exc),
            )
            logger.exception("xAI tokenize request failed")
            raise RuntimeError(f"Tokenize request failed: {exc}") from exc

        if response.status_code == 401:
            raise RuntimeError("xAI tokenize unauthorized — check API key")
        if response.status_code >= 400:
            detail = response.text[:500] if response.text else response.reason_phrase
            logger.error("xAI tokenize error %s: %s", response.status_code, detail)
            self._record_tokenize(
                tag=tag,
                model=pin,
                parent_id=parent_id,
                labels=labels,
                success=False,
                error=f"HTTP{response.status_code}",
            )
            raise RuntimeError(f"Tokenize failed ({response.status_code}): {detail}")

        try:
            payload = response.json()
        except json.JSONDecodeError as exc:
            raise RuntimeError("Tokenize returned non-JSON response") from exc
        out = _parse_tokenize_response(payload, fallback_model=pin)
        self._record_tokenize(
            tag=tag,
            model=str(out.get("model") or pin),
            parent_id=parent_id,
            labels=labels,
            success=True,
            count=int(out["count"]),
        )
        return out

    def _record_responses(
        self,
        *,
        tag: str | None,
        model: str,
        parent_id: str | None,
        labels: dict[str, str] | None,
        success: bool,
        usage: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> None:
        self._record(
            purpose=tag,
            usage=usage,
            parent_id=parent_id,
            labels=labels,
            success=success,
            thought_level=None,
            error=error,
            modality="responses",
            model=model,
            apply_price_table=False,
        )

    def _responses_http(
        self,
        method: str,
        url: str,
        *,
        tag: str | None,
        model: str,
        parent_id: str | None,
        labels: dict[str, str] | None,
        **kwargs: Any,
    ) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self.api_key}"}
        if "json" in kwargs:
            headers["Content-Type"] = "application/json"
        extra_headers = kwargs.pop("headers", None)
        if extra_headers:
            headers.update(extra_headers)
        http_fn = {"POST": httpx.post, "GET": httpx.get}[method]
        try:
            response = http_fn(
                url,
                headers=headers,
                timeout=_RESPONSES_TIMEOUT,
                **kwargs,
            )
        except httpx.HTTPError as exc:
            self._record_responses(
                tag=tag,
                model=model,
                parent_id=parent_id,
                labels=labels,
                success=False,
                error=_error_class(exc),
            )
            logger.exception("xAI responses request failed")
            raise RuntimeError(f"Responses request failed: {exc}") from exc

        if response.status_code == 401:
            raise RuntimeError("xAI responses unauthorized — check API key")
        if response.status_code >= 400:
            detail = response.text[:500] if response.text else response.reason_phrase
            logger.error("xAI responses error %s: %s", response.status_code, detail)
            self._record_responses(
                tag=tag,
                model=model,
                parent_id=parent_id,
                labels=labels,
                success=False,
                error=f"HTTP{response.status_code}",
            )
            raise RuntimeError(f"Responses failed ({response.status_code}): {detail}")
        return response

    def create_response(
        self,
        input: str | list[Any],
        *,
        model: str | None = None,
        tools: list[dict[str, Any]] | None = None,
        service_tier: str | None = None,
        max_output_tokens: int | None = None,
        max_turns: int | None = None,
        parallel_tool_calls: bool | None = None,
        effort: str | None = None,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Create a response via xAI REST ``POST /v1/responses``.

        Additive to ``chat`` / ``chat_stream`` — those stay the paved text
        path. Built-in tools (web, X, code, collections, image) are opt-in:
        they are sent only when *tools* is passed. Returns the REST JSON
        object. *model* defaults to this client's chat model. Empty input is
        rejected before HTTP. Optional ``service_tier`` is ``default`` | ``priority``.

        *max_output_tokens* caps visible output, not reasoning or tool calls.
        *max_turns* asks xAI to cap rounds of built-in tool calls.
        ``parallel_tool_calls=False`` asks for one tool call at a time.
        *effort* (``low`` to ``xhigh``, or ``none`` on grok-4.3) sets how much
        the model reasons, adjusted to what the model accepts; the client's own thought level is not applied here. Each is omitted when
        ``None``.

        None of these caps the cost. In live tests with ``max_turns=1``, one
        question made 10 web searches ($0.21), and 4 ($0.08) with parallel
        calls off and ``effort="low"``.
        """
        tag = self._require_purpose_if_metered(purpose)
        pin = (model or "").strip() or (self.model or "").strip()
        if not pin:
            raise RuntimeError("model is required for create_response")
        payload_input = _normalize_response_input(input)
        body: dict[str, Any] = {"model": pin, "input": payload_input}
        normalized_tools = _normalize_response_tools(tools)
        if normalized_tools is not None:
            body["tools"] = normalized_tools
        tier = _normalize_service_tier(service_tier)
        if tier is not None:
            body["service_tier"] = tier
        body.update(_response_limits(max_output_tokens, max_turns))
        if parallel_tool_calls is not None:
            body["parallel_tool_calls"] = parallel_tool_calls
        level = contract_thought_level(effort, pin)
        if level is not None:
            body["reasoning"] = {"effort": level}
        response = self._responses_http(
            "POST",
            self._endpoint(XAI_RESPONSES_URL),
            tag=tag,
            model=pin,
            parent_id=parent_id,
            labels=labels,
            json=body,
        )
        try:
            payload = response.json()
        except json.JSONDecodeError as exc:
            raise RuntimeError("Responses returned non-JSON response") from exc
        out = _parse_response_payload(payload)
        usage = out.get("usage") if isinstance(out.get("usage"), dict) else None
        self._record_responses(
            tag=tag,
            model=str(out.get("model") or pin),
            parent_id=parent_id,
            labels=labels,
            success=True,
            usage=usage,
        )
        return out

    def get_response(
        self,
        response_id: str,
        *,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Fetch a stored response via xAI REST ``GET /v1/responses/{id}``."""
        tag = self._require_purpose_if_metered(purpose)
        url = self._endpoint(_response_resource_url(response_id))
        pin = (self.model or "").strip() or "responses"
        response = self._responses_http(
            "GET",
            url,
            tag=tag,
            model=pin,
            parent_id=parent_id,
            labels=labels,
        )
        try:
            payload = response.json()
        except json.JSONDecodeError as exc:
            raise RuntimeError("Responses get returned non-JSON response") from exc
        out = _parse_response_payload(payload)
        # GET is a fetch, not a generation — do not re-count stored usage tokens.
        self._record_responses(
            tag=tag,
            model=str(out.get("model") or pin),
            parent_id=parent_id,
            labels=labels,
            success=True,
        )
        return out

    def _record_batch(
        self,
        *,
        tag: str | None,
        parent_id: str | None,
        labels: dict[str, str] | None,
        success: bool,
        error: str | None = None,
    ) -> None:
        self._record(
            purpose=tag,
            usage=None,
            parent_id=parent_id,
            labels=labels,
            success=success,
            thought_level=None,
            error=error,
            modality="batch",
            model="batch",
            apply_price_table=False,
        )

    def _batch_rpc(
        self,
        operation: str,
        *,
        tag: str | None,
        parent_id: str | None,
        labels: dict[str, str] | None,
        failed: str,
        **kwargs: Any,
    ) -> Any:
        try:
            return call_batch_rpc(
                operation,
                sdk_client=self._client,
                **kwargs,
            )
        except Exception as exc:
            self._record_batch(
                tag=tag,
                parent_id=parent_id,
                labels=labels,
                success=False,
                error=_error_class(exc),
            )
            logger.exception("xAI batch %s failed", operation)
            raise_sdk_or_runtime(exc, f"{failed}: {exc}")

    def create_batch(
        self,
        name: str,
        *,
        input_file_id: str | None = None,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Create a batch job (SDK ``client.batch.create``). Returns ``{id, name, …}``."""
        tag = self._require_purpose_if_metered(purpose)
        cleaned = (name or "").strip()
        if not cleaned:
            raise RuntimeError("Batch name is empty")
        file_id = (input_file_id or "").strip() or None
        raw = self._batch_rpc(
            "create",
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            failed="Batch create failed",
            name=cleaned,
            input_file_id=file_id,
        )
        try:
            out = batch_to_dict(raw)
        except Exception as exc:
            self._record_batch(
                tag=tag,
                parent_id=parent_id,
                labels=labels,
                success=False,
                error=_error_class(exc),
            )
            raise RuntimeError(f"Batch create failed: {exc}") from exc
        self._record_batch(
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            success=True,
        )
        return out

    def _contract_batch_requests(
        self, requests: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        # Placeholder only. Omitted rows are replaced below; a row pin is
        # contracted on its own so an unknown pin does not depend on the
        # client model having a listed batch id.
        drafted = normalize_batch_requests(requests, default_model="pending")
        fallback: str | None = None

        def _fallback() -> str:
            nonlocal fallback
            if fallback is None:
                fallback = self._model_for_need(self.model, "batch", role=ROLE_CHAT)
            return fallback

        for source, row in zip(requests, drafted):
            explicit = ""
            if isinstance(source, dict):
                explicit = str(source.get("model") or "").strip()
            if explicit:
                row["model"] = self._model_for_need(explicit, "batch", role=ROLE_CHAT)
            else:
                row["model"] = _fallback()
        return drafted

    def add_batch_requests(
        self,
        batch_id: str,
        requests: list[dict[str, Any]],
        *,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Add chat-shaped request dicts to a batch (SDK ``client.batch.add``).

        Live Batch rejects ``grok-4.6`` / ``grok-4.5``. ``grok-4.7`` is documented
        Batch API not supported (same 4.6+ extras family). Omitted model and those
        known SKUs remap via ``need=batch`` (official examples use ``grok-4.3``).
        Unknown pins stay. On a non-default host the remap uses only listed
        chat ids. When none include ``batch``, this raises
        ``RoleUnavailableOnHost`` and does not call the batch RPC.
        """
        tag = self._require_purpose_if_metered(purpose)
        bid = (batch_id or "").strip()
        if not bid:
            raise RuntimeError("Batch id is empty")
        normalized = self._contract_batch_requests(requests)
        raw = self._batch_rpc(
            "add",
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            failed="Batch add failed",
            batch_id=bid,
            requests=normalized,
        )
        out: dict[str, Any]
        if raw is None:
            out = {"id": bid}
        elif isinstance(raw, dict):
            out = dict(raw)
            out.setdefault("id", bid)
        else:
            out = {"id": bid}
        self._record_batch(
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            success=True,
        )
        return out

    def get_batch(
        self,
        batch_id: str,
        *,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Fetch batch status (SDK ``client.batch.get``). Poll ``state`` for progress."""
        tag = self._require_purpose_if_metered(purpose)
        bid = (batch_id or "").strip()
        if not bid:
            raise RuntimeError("Batch id is empty")
        raw = self._batch_rpc(
            "get",
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            failed="Batch get failed",
            batch_id=bid,
        )
        try:
            out = batch_to_dict(raw)
        except Exception as exc:
            self._record_batch(
                tag=tag,
                parent_id=parent_id,
                labels=labels,
                success=False,
                error=_error_class(exc),
            )
            raise RuntimeError(f"Batch get failed: {exc}") from exc
        self._record_batch(
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            success=True,
        )
        return out

    def cancel_batch(
        self,
        batch_id: str,
        *,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Cancel a batch (SDK ``client.batch.cancel``)."""
        tag = self._require_purpose_if_metered(purpose)
        bid = (batch_id or "").strip()
        if not bid:
            raise RuntimeError("Batch id is empty")
        raw = self._batch_rpc(
            "cancel",
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            failed="Batch cancel failed",
            batch_id=bid,
        )
        try:
            out = batch_to_dict(raw)
        except Exception as exc:
            self._record_batch(
                tag=tag,
                parent_id=parent_id,
                labels=labels,
                success=False,
                error=_error_class(exc),
            )
            raise RuntimeError(f"Batch cancel failed: {exc}") from exc
        self._record_batch(
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            success=True,
        )
        return out

    def list_batches(
        self,
        *,
        limit: int | None = None,
        pagination_token: str | None = None,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """List batches (SDK ``client.batch.list``). Returns ``{batches, pagination_token}``."""
        tag = self._require_purpose_if_metered(purpose)
        raw = self._batch_rpc(
            "list",
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            failed="Batch list failed",
            limit=limit,
            pagination_token=(pagination_token or "").strip() or None,
        )
        try:
            out = list_batches_to_dict(raw)
        except Exception as exc:
            self._record_batch(
                tag=tag,
                parent_id=parent_id,
                labels=labels,
                success=False,
                error=_error_class(exc),
            )
            raise RuntimeError(f"Batch list failed: {exc}") from exc
        self._record_batch(
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            success=True,
        )
        return out

    def list_batch_results(
        self,
        batch_id: str,
        *,
        limit: int | None = None,
        pagination_token: str | None = None,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """List batch results (SDK ``client.batch.list_batch_results``)."""
        tag = self._require_purpose_if_metered(purpose)
        bid = (batch_id or "").strip()
        if not bid:
            raise RuntimeError("Batch id is empty")
        raw = self._batch_rpc(
            "list_results",
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            failed="Batch list results failed",
            batch_id=bid,
            limit=limit,
            pagination_token=(pagination_token or "").strip() or None,
        )
        try:
            out = list_results_to_dict(raw)
        except Exception as exc:
            self._record_batch(
                tag=tag,
                parent_id=parent_id,
                labels=labels,
                success=False,
                error=_error_class(exc),
            )
            raise RuntimeError(f"Batch list results failed: {exc}") from exc
        self._record_batch(
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            success=True,
        )
        return out

    def _record_collections(
        self,
        *,
        tag: str | None,
        parent_id: str | None,
        labels: dict[str, str] | None,
        success: bool,
        error: str | None = None,
    ) -> None:
        self._record(
            purpose=tag,
            usage=None,
            parent_id=parent_id,
            labels=labels,
            success=success,
            thought_level=None,
            error=error,
            modality="collections",
            model="collections",
            apply_price_table=False,
        )

    def _collections_rpc(
        self,
        operation: str,
        *,
        tag: str | None,
        parent_id: str | None,
        labels: dict[str, str] | None,
        failed: str,
        **kwargs: Any,
    ) -> Any:
        try:
            return call_collections_rpc(
                operation,
                sdk_client=self._client,
                **kwargs,
            )
        except Exception as exc:
            self._record_collections(
                tag=tag,
                parent_id=parent_id,
                labels=labels,
                success=False,
                error=_error_class(exc),
            )
            logger.exception("xAI collections %s failed", operation)
            raise_sdk_or_runtime(exc, f"{failed}: {exc}")

    def create_collection(
        self,
        name: str,
        *,
        model_name: str | None = None,
        chunk_configuration: dict[str, Any] | None = None,
        description: str | None = None,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Create a collection (SDK ``client.collections.create``). Returns ``{id, name, …}``.

        Live create/get/list/delete/upload use the management API. Set
        ``XAI_MANAGEMENT_KEY`` in the environment; this client does not take a
        second key argument.
        """
        tag = self._require_purpose_if_metered(purpose)
        cleaned = (name or "").strip()
        if not cleaned:
            raise RuntimeError("Collection name is empty")
        pin = (model_name or "").strip() or None
        desc = (description or "").strip() or None
        raw = self._collections_rpc(
            "create",
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            failed="Collection create failed",
            name=cleaned,
            model_name=pin,
            chunk_configuration=chunk_configuration,
            description=desc,
        )
        try:
            out = collection_to_dict(raw)
        except Exception as exc:
            self._record_collections(
                tag=tag,
                parent_id=parent_id,
                labels=labels,
                success=False,
                error=_error_class(exc),
            )
            raise RuntimeError(f"Collection create failed: {exc}") from exc
        self._record_collections(
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            success=True,
        )
        return out

    def get_collection(
        self,
        collection_id: str,
        *,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Fetch collection metadata (SDK ``client.collections.get``)."""
        tag = self._require_purpose_if_metered(purpose)
        cid = (collection_id or "").strip()
        if not cid:
            raise RuntimeError("Collection id is empty")
        raw = self._collections_rpc(
            "get",
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            failed="Collection get failed",
            collection_id=cid,
        )
        try:
            out = collection_to_dict(raw)
        except Exception as exc:
            self._record_collections(
                tag=tag,
                parent_id=parent_id,
                labels=labels,
                success=False,
                error=_error_class(exc),
            )
            raise RuntimeError(f"Collection get failed: {exc}") from exc
        self._record_collections(
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            success=True,
        )
        return out

    def list_collections(
        self,
        *,
        limit: int | None = None,
        pagination_token: str | None = None,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """List collections (SDK ``client.collections.list``). Returns ``{collections, pagination_token}``."""
        tag = self._require_purpose_if_metered(purpose)
        raw = self._collections_rpc(
            "list",
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            failed="Collection list failed",
            limit=limit,
            pagination_token=(pagination_token or "").strip() or None,
        )
        try:
            out = list_collections_to_dict(raw)
        except Exception as exc:
            self._record_collections(
                tag=tag,
                parent_id=parent_id,
                labels=labels,
                success=False,
                error=_error_class(exc),
            )
            raise RuntimeError(f"Collection list failed: {exc}") from exc
        self._record_collections(
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            success=True,
        )
        return out

    def delete_collection(
        self,
        collection_id: str,
        *,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Delete a collection (SDK ``client.collections.delete``)."""
        tag = self._require_purpose_if_metered(purpose)
        cid = (collection_id or "").strip()
        if not cid:
            raise RuntimeError("Collection id is empty")
        raw = self._collections_rpc(
            "delete",
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            failed="Collection delete failed",
            collection_id=cid,
        )
        out: dict[str, Any]
        if isinstance(raw, dict):
            out = dict(raw)
            out.setdefault("id", cid)
            out.setdefault("deleted", True)
        else:
            out = {"id": cid, "deleted": True}
        self._record_collections(
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            success=True,
        )
        return out

    def upload_document(
        self,
        collection_id: str,
        name: str,
        data: bytes,
        *,
        fields: dict[str, str] | None = None,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Upload document bytes into a collection (SDK ``client.collections.upload_document``)."""
        tag = self._require_purpose_if_metered(purpose)
        cid = (collection_id or "").strip()
        if not cid:
            raise RuntimeError("Collection id is empty")
        filename = (name or "").strip()
        if not filename:
            raise RuntimeError("Document name is empty")
        if not data:
            raise RuntimeError("Document data is empty")
        raw = self._collections_rpc(
            "upload_document",
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            failed="Document upload failed",
            collection_id=cid,
            name=filename,
            data=data,
            fields=fields,
        )
        try:
            out = document_to_dict(raw)
        except Exception as exc:
            self._record_collections(
                tag=tag,
                parent_id=parent_id,
                labels=labels,
                success=False,
                error=_error_class(exc),
            )
            raise RuntimeError(f"Document upload failed: {exc}") from exc
        self._record_collections(
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            success=True,
        )
        return out

    def search_collections(
        self,
        query: str,
        collection_ids: str | list[str] | tuple[str, ...],
        *,
        limit: int | None = None,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Search collections (SDK ``client.collections.search``). Returns ``{matches}``.

        *collection_ids* may be one id string or a list. Search uses the regular
        API key (not the management key).
        """
        tag = self._require_purpose_if_metered(purpose)
        cleaned = (query or "").strip()
        if not cleaned:
            raise RuntimeError("Search query is empty")
        ids = normalize_collection_ids(collection_ids)
        raw = self._collections_rpc(
            "search",
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            failed="Collection search failed",
            query=cleaned,
            collection_ids=ids,
            limit=limit,
        )
        try:
            out = search_to_dict(raw)
        except Exception as exc:
            self._record_collections(
                tag=tag,
                parent_id=parent_id,
                labels=labels,
                success=False,
                error=_error_class(exc),
            )
            raise RuntimeError(f"Collection search failed: {exc}") from exc
        self._record_collections(
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            success=True,
        )
        return out

    def _submit_imagine(
        self,
        endpoint: str,
        body: dict[str, Any],
        *,
        image_model: str,
        tag: str | None,
        parent_id: str | None,
        labels: dict[str, str] | None,
        request_failed: str,
        http_failed: str,
    ) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        try:
            response = httpx.post(
                endpoint,
                headers=headers,
                json=body,
                timeout=180.0,
            )
        except httpx.HTTPError as exc:
            self._record(
                purpose=tag,
                usage=None,
                parent_id=parent_id,
                labels=labels,
                success=False,
                thought_level=None,
                error=_error_class(exc),
                modality="imagine",
                model=image_model,
            )
            logger.exception("xAI Imagine request failed")
            raise RuntimeError(f"{request_failed}: {exc}") from exc

        if response.status_code == 401:
            raise RuntimeError("xAI Imagine unauthorized — check API key")
        if response.status_code >= 400:
            detail = response.text[:500] if response.text else response.reason_phrase
            logger.error("xAI Imagine error %s: %s", response.status_code, detail)
            self._record(
                purpose=tag,
                usage=None,
                parent_id=parent_id,
                labels=labels,
                success=False,
                thought_level=None,
                error=f"HTTP{response.status_code}",
                modality="imagine",
                model=image_model,
            )
            raise RuntimeError(f"{http_failed} ({response.status_code}): {detail}")

        try:
            payload = response.json()
        except json.JSONDecodeError as exc:
            message = "Imagine returned non-JSON response"
            self._record(
                purpose=tag,
                usage=None,
                parent_id=parent_id,
                labels=labels,
                success=False,
                thought_level=None,
                error=message,
                modality="imagine",
                model=image_model,
            )
            raise RuntimeError(message) from exc

        parsed = _parse_imagine_result(payload)
        self._record(
            purpose=tag,
            usage=_imagine_meter_usage(parsed, body),
            parent_id=parent_id,
            labels=labels,
            success=True,
            thought_level=None,
            modality="imagine",
            model=image_model,
        )
        return _imagine_response(parsed, image_model)

    def generate_image(
        self,
        prompt: str,
        *,
        model: str | None = None,
        aspect_ratio: str | None = None,
        n: int = 1,
        resolution: str | None = None,
        quality: str | None = None,
        response_format: str | None = None,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Generate an image via xAI Imagine (REST ``/v1/images/generations``).

        ``quality`` is sent only for ``grok-imagine-image-2.0``. Unknown
        ``aspect_ratio`` / ``resolution`` are omitted (not rejected).
        ``n`` is clamped from 1 to 4. ``url``, ``b64_json``, and ``file_id``
        are the first returned image. ``images`` lists every returned image,
        in order.
        """
        tag = self._require_purpose_if_metered(purpose)
        cleaned = (prompt or "").strip()
        if not cleaned:
            raise RuntimeError("Image prompt is empty")

        image_model = (model or self.image_model or DEFAULT_IMAGE_MODEL).strip()
        body: dict[str, Any] = {
            "model": image_model,
            "prompt": cleaned,
            "n": max(1, min(int(n or 1), 4)),
        }
        body.update(
            imagine_generate_knobs(
                image_model,
                aspect_ratio=aspect_ratio,
                resolution=resolution,
                quality=quality,
                response_format=response_format,
            )
        )

        return self._submit_imagine(
            self._endpoint(XAI_IMAGES_URL),
            body,
            image_model=image_model,
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            request_failed="Image generation request failed",
            http_failed="Image generation failed",
        )

    def edit_image(
        self,
        prompt: str,
        image: str | dict[str, Any] | None = None,
        *,
        image_url: str | None = None,
        image_file_id: str | None = None,
        images: Sequence[Any] | None = None,
        model: str | None = None,
        aspect_ratio: str | None = None,
        n: int = 1,
        response_format: str | None = None,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Edit an image via xAI Imagine JSON ``POST /v1/images/edits`` (not multipart).

        One source (``image`` / ``image_url`` / ``image_file_id``) wires ``image``.
        Two or three sources via ``images=`` wire ``images``. Prompt may refer to
        ``<IMAGE_0>`` / ``<IMAGE_1>`` / ``<IMAGE_2>``; the kit does not rewrite it.
        Default output aspect follows the first input; ``aspect_ratio`` overrides
        (unknown values omitted, same list as generate). The result uses the
        same shape as ``generate_image`` (first image on the top-level fields,
        every returned image on ``images``).
        """
        tag = self._require_purpose_if_metered(purpose)
        cleaned = (prompt or "").strip()
        if not cleaned:
            raise RuntimeError("Image prompt is empty")

        image_model = (model or self.image_model or DEFAULT_IMAGE_MODEL).strip()
        body: dict[str, Any] = {
            "model": image_model,
            "prompt": cleaned,
            "n": max(1, min(int(n or 1), 4)),
        }
        body.update(
            _imagine_edit_source_fields(
                image, url=image_url, file_id=image_file_id, images=images
            )
        )
        aspect = contract_imagine_aspect_ratio(aspect_ratio)
        if aspect:
            body["aspect_ratio"] = aspect
        if response_format:
            body["response_format"] = response_format

        return self._submit_imagine(
            self._endpoint(XAI_IMAGE_EDITS_URL),
            body,
            image_model=image_model,
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            request_failed="Image edit request failed",
            http_failed="Image edit failed",
        )

    def _video_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    def _effective_video_model(
        self, model: str | None, *, need: str | None = None
    ) -> str:
        slug = (model or self.video_model or DEFAULT_VIDEO_MODEL).strip()
        if not need:
            return slug
        return self._model_for_need(slug, need, role=ROLE_VIDEO)

    def _record_video_failed(
        self,
        *,
        tag: str | None,
        parent_id: str | None,
        labels: dict[str, str] | None,
        error: str,
        video_model: str,
        usage: dict[str, Any] | None = None,
    ) -> None:
        self._record(
            purpose=tag,
            usage=usage,
            parent_id=parent_id,
            labels=labels,
            success=False,
            thought_level=None,
            error=error,
            modality="video",
            model=video_model,
        )

    def generate_video(
        self,
        prompt: str | None = None,
        *,
        model: str | None = None,
        duration: int | None = None,
        aspect_ratio: str | None = None,
        resolution: str | None = None,
        image_url: str | None = None,
        image_file_id: str | None = None,
        image: dict[str, Any] | None = None,
        reference_images: list[Any] | None = None,
        reference_audios: list[Any] | None = None,
        into: VideoSink,
        wait: bool = True,
        timeout: float = _VIDEO_WAIT_TIMEOUT,
        interval: float = _VIDEO_WAIT_INTERVAL,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Generate a video via xAI Imagine (REST ``/v1/videos/generations``).

        ``into=`` is required — a :class:`~xaikit.video.VideoInbox`, list, or
        callback the app keeps. The kit delivers ``request_id`` as soon as xAI
        accepts the job, then the terminal result. Do not rely on the return
        value alone: a sibling failure can cancel the await.

        Default ``wait=True`` polls until ``done``. Pass ``wait=False`` to return
        the start payload (``request_id``) and call :meth:`poll_video` yourself.

        ``1080p`` is kept on ``grok-imagine-video-1.5`` and
        ``grok-imagine-video-1.5-lite`` text-to-video and image-to-video;
        reference-to-video and older ``grok-imagine-video`` contract it to
        ``720p``.
        """
        tag = self._require_purpose_if_metered(purpose)
        sink = require_video_into(into)
        video_model = self._effective_video_model(model)
        image_obj = _video_media_ref(image, url=image_url, file_id=image_file_id)
        ref_images = _video_reference_images(reference_images)
        ref_audios = _video_reference_audios(reference_audios)
        if image_obj is not None and ref_images:
            raise ValueError("image and reference_images cannot be combined")

        cleaned = (prompt or "").strip()
        is_i2v = image_obj is not None
        is_r2v = bool(ref_images) or bool(ref_audios)
        if not is_i2v and not cleaned:
            raise RuntimeError("Video prompt is empty")
        if is_r2v and not cleaned:
            raise RuntimeError("Video prompt is empty")

        if duration is not None and not (1 <= int(duration) <= 15):
            raise ValueError("duration must be between 1 and 15 seconds")
        aspect = _optional_aspect_ratio(aspect_ratio)
        res = _contract_video_resolution(resolution, video_model, is_r2v=is_r2v)

        body: dict[str, Any] = {"model": video_model}
        if cleaned:
            body["prompt"] = cleaned
        if duration is not None:
            body["duration"] = int(duration)
        if aspect:
            body["aspect_ratio"] = aspect
        if res:
            body["resolution"] = res
        if image_obj is not None:
            body["image"] = image_obj
        if ref_images:
            body["reference_images"] = ref_images
        if ref_audios:
            body["reference_audios"] = ref_audios

        return self._start_and_maybe_wait_video(
            self._endpoint(XAI_VIDEOS_URL),
            body,
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            video_model=video_model,
            into=sink,
            wait=wait,
            timeout=timeout,
            interval=interval,
            resolution=res,
            requested_duration=int(duration) if duration is not None else None,
            action="Video generation",
        )

    def extend_video(
        self,
        prompt: str,
        *,
        video_url: str | None = None,
        video_file_id: str | None = None,
        video: dict[str, Any] | None = None,
        model: str | None = None,
        duration: int | None = None,
        into: VideoSink,
        wait: bool = True,
        timeout: float = _VIDEO_WAIT_TIMEOUT,
        interval: float = _VIDEO_WAIT_INTERVAL,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Extend a video via xAI Imagine (REST ``/v1/videos/extensions``).

        ``into=`` is required — same durable receive path as :meth:`generate_video`.

        ``1.5`` and ``1.5-lite`` cannot extend. Omitted model or a known SKU
        missing ``video_extend`` remaps to the job's ``best`` (quality).
        On a non-default host that remap reads listed ids whose static role
        is video. When none include ``video_extend``, this raises
        ``RoleUnavailableOnHost`` and does not POST.
        """
        tag = self._require_purpose_if_metered(purpose)
        sink = require_video_into(into)
        video_model = self._effective_video_model(model, need="video_extend")
        cleaned = (prompt or "").strip()
        if not cleaned:
            raise RuntimeError("Video prompt is empty")
        video_obj = _video_media_ref(video, url=video_url, file_id=video_file_id)
        if not video_obj:
            raise RuntimeError("Video url or file_id is required to extend")
        if duration is not None and not (2 <= int(duration) <= 10):
            raise ValueError("extend duration must be between 2 and 10 seconds")

        body: dict[str, Any] = {
            "model": video_model,
            "prompt": cleaned,
            "video": video_obj,
        }
        if duration is not None:
            body["duration"] = int(duration)

        return self._start_and_maybe_wait_video(
            self._endpoint(XAI_VIDEO_EXTENSIONS_URL),
            body,
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            video_model=video_model,
            into=sink,
            wait=wait,
            timeout=timeout,
            interval=interval,
            resolution=None,
            requested_duration=int(duration) if duration is not None else None,
            action="Video extension",
        )

    def poll_video(self, request_id: str) -> dict[str, Any]:
        """Single GET of ``/v1/videos/{request_id}`` (no wait loop).

        Failed / expired payloads include ``error`` (same text the wait path
        raises and puts on :class:`~xaikit.video.VideoReceipt`).
        """
        rid = (request_id or "").strip()
        if not rid:
            raise RuntimeError("Video request_id is empty")
        payload = self._get_video_status(rid)
        return _normalize_video_payload(payload, request_id=rid)

    def download_video(self, url: str) -> bytes:
        """GET a generated video URL and return the bytes."""
        cleaned = (url or "").strip()
        if not cleaned:
            raise RuntimeError("Video URL is empty")
        try:
            response = httpx.get(
                cleaned,
                timeout=_VIDEO_DOWNLOAD_TIMEOUT,
                follow_redirects=True,
            )
        except httpx.HTTPError as exc:
            logger.exception("xAI video download failed")
            raise RuntimeError(f"Video download failed: {exc}") from exc
        if response.status_code == 401:
            raise RuntimeError("xAI video download unauthorized — check API key")
        if response.status_code >= 400:
            detail = response.text[:500] if response.text else response.reason_phrase
            raise RuntimeError(
                f"Video download failed ({response.status_code}): {detail}"
            )
        if not response.content:
            raise RuntimeError("Video download returned empty body")
        return response.content

    def _effective_voice_model(self, model: str | None) -> str:
        return (model or self.voice_model or DEFAULT_VOICE_MODEL).strip()

    def _require_realtime_api_key(self) -> str:
        key = (self.api_key or "").strip()
        if not key:
            raise RuntimeError(
                "xAI credentials not configured. Pass api_key= or inject a "
                "CredentialStore before realtime API calls."
            )
        return key

    def open_realtime_session(
        self,
        *,
        model: str | None = None,
        voice: str | None = None,
        instructions: str | None = None,
        turn_detection: Any = ...,
        tools: list[dict[str, Any]] | None = None,
        audio: dict[str, Any] | None = None,
        reasoning_effort: str | None = None,
        session: dict[str, Any] | None = None,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> RealtimeSession:
        """Open a speech-to-speech WebSocket session (documented realtime protocol).

        Connects to the realtime websocket (``?model=…``) with
        ``Authorization: Bearer <api_key>``, then sends ``session.update``.
        ``voice`` is a built-in id (``eve``, ``ara``, …) or an opaque custom
        ``voice_id``; empty/whitespace keeps the default. REST STT/TTS stay on
        :meth:`transcribe` / :meth:`synthesize_speech`.
        """
        tag = self._require_purpose_if_metered(purpose)
        key = self._require_realtime_api_key()
        voice_model = self._effective_voice_model(model)
        url = realtime_session_url(voice_model, base=self._endpoint(XAI_REALTIME_URL))
        headers = {"Authorization": f"Bearer {key}"}

        session_body = _realtime_session_body(
            voice=voice,
            instructions=instructions,
            turn_detection=turn_detection,
            tools=tools,
            audio=audio,
            reasoning_effort=reasoning_effort,
            session=session,
        )

        try:
            ws = connect_realtime_websocket(
                url,
                additional_headers=headers,
                open_timeout=_REALTIME_OPEN_TIMEOUT,
                close_timeout=_REALTIME_CLOSE_TIMEOUT,
            )
        except Exception as exc:
            if _is_unauthorized_status(exc):
                raise RuntimeError("xAI realtime unauthorized — check API key") from exc
            self._record(
                purpose=tag,
                usage=None,
                parent_id=parent_id,
                labels=labels,
                success=False,
                thought_level=None,
                error=_error_class(exc),
                modality="realtime",
                model=voice_model,
            )
            logger.exception("xAI realtime connect failed")
            raise RuntimeError(f"Realtime session connect failed: {exc}") from exc

        rt = RealtimeSession(
            ws,
            model=voice_model,
            purpose=tag,
            parent_id=parent_id,
            labels=labels,
            record=self._record,
            error_class=_error_class,
        )
        rt.update_session(session_body)
        return rt

    def _record_realtime_client_secret(
        self,
        *,
        tag: str | None,
        parent_id: str | None,
        labels: dict[str, str] | None,
        success: bool,
        error: str | None = None,
    ) -> None:
        # Mint is not an STS audio-minute. Purpose/success only — no duration,
        # no tokens, no price table (estimates stay None).
        self._record(
            purpose=tag,
            usage=None,
            parent_id=parent_id,
            labels=labels,
            success=success,
            thought_level=None,
            error=error,
            modality="realtime",
            model=self.voice_model or DEFAULT_VOICE_MODEL,
            apply_price_table=False,
        )

    def create_realtime_client_secret(
        self,
        *,
        expires_after: int = 300,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Mint a short-lived realtime client secret (server-side).

        ``POST /v1/realtime/client_secrets`` with the long-lived API key so
        browsers/mobile never see it. Returns upstream JSON as-is (callers
        typically read ``value``). Does not send ``session`` or
        ``expires_after.anchor`` (unsupported by xAI).
        """
        tag = self._require_purpose_if_metered(purpose)
        key = self._require_realtime_api_key()
        seconds = _normalize_realtime_client_secret_expires_after(expires_after)
        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        }
        # Documented body only — do not invent session / anchor fields.
        body: dict[str, Any] = {"expires_after": {"seconds": seconds}}
        try:
            response = httpx.post(
                self._endpoint(XAI_REALTIME_CLIENT_SECRETS_URL),
                headers=headers,
                json=body,
                timeout=_REALTIME_CLIENT_SECRETS_TIMEOUT,
            )
        except httpx.HTTPError as exc:
            self._record_realtime_client_secret(
                tag=tag,
                parent_id=parent_id,
                labels=labels,
                success=False,
                error=_error_class(exc),
            )
            logger.exception("xAI realtime client secret request failed")
            raise RuntimeError(
                f"Realtime client secret request failed: {exc}"
            ) from exc

        if response.status_code == 401:
            raise RuntimeError(
                "xAI realtime client secret unauthorized — check API key"
            )
        if response.status_code >= 400:
            detail = response.text[:500] if response.text else response.reason_phrase
            logger.error(
                "xAI realtime client secret error %s: %s",
                response.status_code,
                detail,
            )
            self._record_realtime_client_secret(
                tag=tag,
                parent_id=parent_id,
                labels=labels,
                success=False,
                error=f"HTTP{response.status_code}",
            )
            raise RuntimeError(
                f"Realtime client secret failed ({response.status_code}): {detail}"
            )

        try:
            payload = response.json()
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                "Realtime client secret returned non-JSON response"
            ) from exc
        if not isinstance(payload, dict):
            raise RuntimeError(
                "Realtime client secret returned non-object JSON"
            )
        self._record_realtime_client_secret(
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            success=True,
        )
        return payload

    def open_stt_session(
        self,
        *,
        sample_rate: int = DEFAULT_STT_SAMPLE_RATE,
        encoding: str = DEFAULT_STT_ENCODING,
        interim_results: bool | None = None,
        endpointing: int | None = None,
        language: str | None = None,
        diarize: bool | None = None,
        filler_words: bool | None = None,
        multichannel: bool | None = None,
        channels: int | None = None,
        keyterm: str | Sequence[str] | None = None,
        smart_turn: float | None = None,
        smart_turn_timeout: int | None = None,
        vad_threshold: float | None = None,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> SttSession:
        """Open a streaming speech-to-text WebSocket (not speech-to-speech).

        Connects to the streaming STT websocket with query knobs and
        ``Authorization: Bearer <api_key>``, then waits for
        ``transcript.created`` before the caller sends audio. REST file
        transcription stays on :meth:`transcribe`. STS stays on
        :meth:`open_realtime_session`.
        """
        tag = self._require_purpose_if_metered(purpose)
        self._require_regional_role(ROLE_SPEECH_TO_TEXT)
        key = self._require_stt_api_key()
        url = stt_session_url(
            base=self._endpoint(XAI_STT_WS_URL),
            sample_rate=sample_rate,
            encoding=encoding,
            interim_results=interim_results,
            endpointing=endpointing,
            language=language,
            diarize=diarize,
            filler_words=filler_words,
            multichannel=multichannel,
            channels=channels,
            keyterm=keyterm,
            smart_turn=smart_turn,
            smart_turn_timeout=smart_turn_timeout,
            vad_threshold=vad_threshold,
        )
        headers = {"Authorization": f"Bearer {key}"}

        try:
            ws = connect_stt_websocket(
                url,
                additional_headers=headers,
                open_timeout=_REALTIME_OPEN_TIMEOUT,
                close_timeout=_REALTIME_CLOSE_TIMEOUT,
            )
        except Exception as exc:
            if _is_unauthorized_status(exc):
                raise RuntimeError("xAI STT unauthorized — check API key") from exc
            self._record(
                purpose=tag,
                usage=None,
                parent_id=parent_id,
                labels=labels,
                success=False,
                thought_level=None,
                error=_error_class(exc),
                modality="stt",
                model="stt",
            )
            logger.exception("xAI STT stream connect failed")
            raise RuntimeError(f"STT session connect failed: {exc}") from exc

        session = SttSession(
            ws,
            purpose=tag,
            parent_id=parent_id,
            labels=labels,
            record=self._record,
            error_class=_error_class,
            model="stt",
        )
        try:
            session.wait_ready(timeout=_REALTIME_OPEN_TIMEOUT)
        except Exception:
            session.close(success=False)
            raise
        return session

    def open_tts_session(
        self,
        *,
        voice: str = DEFAULT_TTS_VOICE_ID,
        language: str = DEFAULT_TTS_WS_LANGUAGE,
        codec: str = DEFAULT_TTS_CODEC,
        sample_rate: int | None = None,
        bit_rate: int | None = None,
        speed: float | None = None,
        optimize_streaming_latency: int | None = None,
        text_normalization: bool | None = None,
        with_timestamps: bool | None = None,
        purpose: str | None = None,
        parent_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> TtsSession:
        """Open a streaming text-to-speech WebSocket (not speech-to-speech).

        Connects to the streaming TTS websocket with query knobs and
        ``Authorization: Bearer <api_key>``. REST unary synthesis stays on
        :meth:`synthesize_speech`. STS stays on :meth:`open_realtime_session`.
        """
        tag = self._require_purpose_if_metered(purpose)
        self._require_regional_role(ROLE_VOICE, pinned=self._voice_pinned)
        key = self._require_tts_api_key()
        url = tts_session_url(
            base=self._endpoint(XAI_TTS_WS_URL),
            voice=voice,
            language=language,
            codec=codec,
            sample_rate=sample_rate,
            bit_rate=bit_rate,
            speed=speed,
            optimize_streaming_latency=optimize_streaming_latency,
            text_normalization=text_normalization,
            with_timestamps=with_timestamps,
        )
        headers = {"Authorization": f"Bearer {key}"}

        try:
            ws = connect_tts_websocket(
                url,
                additional_headers=headers,
                open_timeout=_REALTIME_OPEN_TIMEOUT,
                close_timeout=_REALTIME_CLOSE_TIMEOUT,
            )
        except Exception as exc:
            if _is_unauthorized_status(exc):
                raise RuntimeError("xAI TTS unauthorized — check API key") from exc
            self._record(
                purpose=tag,
                usage=None,
                parent_id=parent_id,
                labels=labels,
                success=False,
                thought_level=None,
                error=_error_class(exc),
                modality="tts",
                model="tts",
                apply_price_table=False,
            )
            logger.exception("xAI TTS stream connect failed")
            raise RuntimeError(f"TTS session connect failed: {exc}") from exc

        return TtsSession(
            ws,
            purpose=tag,
            parent_id=parent_id,
            labels=labels,
            record=self._record,
            error_class=_error_class,
            model="tts",
        )

    def _require_stt_api_key(self) -> str:
        key = (self.api_key or "").strip()
        if not key:
            raise RuntimeError(
                "xAI credentials not configured. Pass api_key= or inject a "
                "CredentialStore before opening an STT session."
            )
        return key

    def _require_tts_api_key(self) -> str:
        key = (self.api_key or "").strip()
        if not key:
            raise RuntimeError(
                "xAI credentials not configured. Pass api_key= or inject a "
                "CredentialStore before TTS API calls."
            )
        return key

    def _start_and_maybe_wait_video(
        self,
        url: str,
        body: dict[str, Any],
        *,
        tag: str | None,
        parent_id: str | None,
        labels: dict[str, str] | None,
        video_model: str,
        into: VideoSink,
        wait: bool,
        timeout: float,
        interval: float,
        resolution: str | None,
        requested_duration: int | None,
        action: str,
    ) -> dict[str, Any]:
        headers = self._video_headers()
        try:
            response = httpx.post(
                url,
                headers=headers,
                json=body,
                timeout=_VIDEO_START_TIMEOUT,
            )
        except httpx.HTTPError as exc:
            self._record_video_failed(
                tag=tag,
                parent_id=parent_id,
                labels=labels,
                error=_error_class(exc),
                video_model=video_model,
            )
            logger.exception("xAI %s request failed", action)
            raise RuntimeError(f"{action} request failed: {exc}") from exc

        if response.status_code == 401:
            raise RuntimeError(f"xAI {action.lower()} unauthorized — check API key")
        if response.status_code >= 400:
            detail = response.text[:500] if response.text else response.reason_phrase
            logger.error("xAI %s error %s: %s", action, response.status_code, detail)
            self._record_video_failed(
                tag=tag,
                parent_id=parent_id,
                labels=labels,
                error=f"HTTP{response.status_code}",
                video_model=video_model,
            )
            raise RuntimeError(f"{action} failed ({response.status_code}): {detail}")

        try:
            payload = response.json()
        except json.JSONDecodeError as exc:
            message = f"{action} returned non-JSON response"
            self._record_video_failed(
                tag=tag,
                parent_id=parent_id,
                labels=labels,
                error=message,
                video_model=video_model,
            )
            raise RuntimeError(message) from exc
        if not isinstance(payload, dict):
            message = f"{action} returned unexpected payload"
            self._record_video_failed(
                tag=tag,
                parent_id=parent_id,
                labels=labels,
                error=message,
                video_model=video_model,
            )
            raise RuntimeError(message)

        request_id = str(payload.get("request_id") or "").strip()
        if not request_id:
            message = f"{action} response missing request_id"
            self._record_video_failed(
                tag=tag,
                parent_id=parent_id,
                labels=labels,
                error=message,
                video_model=video_model,
            )
            raise RuntimeError(message)

        started = _normalize_video_payload(
            {"request_id": request_id, "status": "pending", "model": video_model},
            request_id=request_id,
        )
        deliver_video_receipt(
            into, video_receipt(started, request_id=request_id, status="pending")
        )
        start_usage = _video_meter_usage(
            None,
            requested_duration=requested_duration,
            resolution=resolution,
        )
        if not wait:
            self._record(
                purpose=tag,
                usage=start_usage,
                parent_id=parent_id,
                labels=labels,
                success=True,
                thought_level=None,
                modality="video",
                model=video_model,
            )
            return started

        return self._wait_for_video(
            request_id,
            tag=tag,
            parent_id=parent_id,
            labels=labels,
            video_model=video_model,
            into=into,
            timeout=timeout,
            interval=interval,
            resolution=resolution,
            requested_duration=requested_duration,
            action=action,
        )

    def _wait_for_video(
        self,
        request_id: str,
        *,
        tag: str | None,
        parent_id: str | None,
        labels: dict[str, str] | None,
        video_model: str,
        into: VideoSink,
        timeout: float,
        interval: float,
        resolution: str | None,
        requested_duration: int | None,
        action: str,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + max(0.0, float(timeout))
        poll_interval = max(0.0, float(interval))
        while True:
            if video_sink_cancelled(into, request_id):
                self._record_video_failed(
                    tag=tag,
                    parent_id=parent_id,
                    labels=labels,
                    error="video_cancelled",
                    video_model=video_model,
                    usage=_video_meter_usage(
                        None,
                        requested_duration=requested_duration,
                        resolution=resolution,
                    ),
                )
                raise RuntimeError(f"{action} cancelled: request_id={request_id}")
            try:
                payload = self._get_video_status(request_id)
            except Exception as exc:
                if not _is_unauthorized_status(exc):
                    self._record_video_failed(
                        tag=tag,
                        parent_id=parent_id,
                        labels=labels,
                        error=_error_class(exc),
                        video_model=video_model,
                    )
                raise

            status = str(payload.get("status") or "").strip().lower()
            if status == "done":
                usage = _video_meter_usage(
                    payload,
                    requested_duration=requested_duration,
                    resolution=resolution,
                )
                self._record(
                    purpose=tag,
                    usage=usage,
                    parent_id=parent_id,
                    labels=labels,
                    success=True,
                    thought_level=None,
                    modality="video",
                    model=str(payload.get("model") or video_model),
                )
                done = _normalize_video_payload(payload, request_id=request_id)
                deliver_video_receipt(
                    into, video_receipt(done, request_id=request_id, status="done")
                )
                return done
            if status in {"failed", "expired"}:
                message = _video_error_message(payload) or status
                self._record_video_failed(
                    tag=tag,
                    parent_id=parent_id,
                    labels=labels,
                    error=f"video_{status}",
                    video_model=video_model,
                    usage=_video_meter_usage(
                        payload,
                        requested_duration=requested_duration,
                        resolution=resolution,
                    ),
                )
                failed = _normalize_video_payload(payload, request_id=request_id)
                deliver_video_receipt(
                    into,
                    video_receipt(
                        failed,
                        request_id=request_id,
                        status=status,
                        error=failed.get("error") or message,
                    ),
                )
                raise RuntimeError(f"{action} {status}: {message}")
            if time.monotonic() >= deadline:
                self._record_video_failed(
                    tag=tag,
                    parent_id=parent_id,
                    labels=labels,
                    error="video_timeout",
                    video_model=video_model,
                )
                raise RuntimeError(f"{action} timed out waiting for request_id={request_id}")
            remaining = deadline - time.monotonic()
            sleep_for = poll_interval if poll_interval > 0 else 0.0
            if sleep_for > remaining:
                sleep_for = max(0.0, remaining)
            if sleep_for > 0:
                time.sleep(sleep_for)

    def _get_video_status(self, request_id: str) -> dict[str, Any]:
        url = self._endpoint(XAI_VIDEO_STATUS_URL.format(request_id=request_id))
        headers = {"Authorization": f"Bearer {self.api_key}"}
        try:
            response = httpx.get(url, headers=headers, timeout=_VIDEO_POLL_TIMEOUT)
        except httpx.HTTPError as exc:
            logger.exception("xAI video poll request failed")
            raise RuntimeError(f"Video poll request failed: {exc}") from exc
        if response.status_code == 401:
            err = RuntimeError("xAI video poll unauthorized — check API key")
            err.status_code = 401  # type: ignore[attr-defined]
            raise err
        if response.status_code >= 400:
            detail = response.text[:500] if response.text else response.reason_phrase
            logger.error("xAI video poll error %s: %s", response.status_code, detail)
            raise RuntimeError(f"Video poll failed ({response.status_code}): {detail}")
        if response.status_code == 202:
            if response.text.strip():
                try:
                    payload = response.json()
                    if isinstance(payload, dict):
                        return payload
                except json.JSONDecodeError:
                    pass
            return {"status": "pending", "request_id": request_id}
        try:
            payload = response.json()
        except json.JSONDecodeError as exc:
            raise RuntimeError("Video poll returned non-JSON response") from exc
        if not isinstance(payload, dict):
            raise RuntimeError("Video poll returned unexpected payload")
        return payload


def _tts_voice_entry_ok(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    voice_id = entry.get("voice_id")
    return isinstance(voice_id, str) and bool(voice_id.strip())


def _tts_voice_rows(payload: Any) -> list[Any]:
    """Return the voices array, or raise the existing missing-list error.

    Each entry must be an object with a non-blank string ``voice_id``.
    ``{"voices": [1, 2]}`` is the same failure as an empty list.
    """
    voices = payload.get("voices") if isinstance(payload, dict) else None
    if (
        not isinstance(voices, list)
        or not voices
        or any(not _tts_voice_entry_ok(entry) for entry in voices)
    ):
        raise RuntimeError("TTS voices response missing voices list")
    return voices


def _tts_voice_resource_url(voice_id: str) -> str:
    cleaned = (voice_id or "").strip()
    if not cleaned:
        raise RuntimeError("voice_id is empty")
    return f"{XAI_TTS_VOICES_URL}/{cleaned}"


def _file_resource_url(file_id: str) -> str:
    cleaned = (file_id or "").strip()
    if not cleaned:
        raise RuntimeError("file_id is empty")
    return f"{XAI_FILES_URL}/{cleaned}"


def _response_resource_url(response_id: str) -> str:
    cleaned = (response_id or "").strip()
    if not cleaned:
        raise RuntimeError("Response id is empty")
    return f"{XAI_RESPONSES_URL}/{cleaned}"


def _deferred_chat_resource_url(request_id: str) -> str:
    cleaned = (request_id or "").strip()
    if not cleaned:
        raise RuntimeError("Deferred chat request_id is empty")
    return f"{XAI_DEFERRED_CHAT_URL}/{cleaned}"


def _parse_deferred_create(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise RuntimeError("Deferred chat create response is not a JSON object")
    raw_id = payload.get("request_id")
    if raw_id is None or not str(raw_id).strip():
        raise RuntimeError("Deferred chat create missing request_id")
    return {"request_id": str(raw_id).strip()}


def _normalize_realtime_client_secret_expires_after(expires_after: Any) -> int:
    """Reject empty / non-positive TTL before HTTP. Default is 300 seconds."""
    if expires_after is None or expires_after == "":
        raise ValueError("expires_after is required")
    try:
        seconds = int(expires_after)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            "expires_after must be a positive number of seconds"
        ) from exc
    if seconds <= 0:
        raise ValueError("expires_after must be a positive number of seconds")
    return seconds


def _normalize_response_input(value: Any) -> str | list[Any]:
    """Reject empty input before HTTP. OpenAPI ``ModelInput`` is string or list."""
    if isinstance(value, str):
        if not value.strip():
            raise RuntimeError("Response input is empty")
        return value
    if isinstance(value, list):
        if not value:
            raise RuntimeError("Response input is empty")
        return value
    raise RuntimeError("Response input must be a string or list")


def _normalize_response_tools(
    tools: list[dict[str, Any]] | None,
) -> list[dict[str, Any]] | None:
    """Pass tools through when given. Omit (None) means never default-on."""
    if tools is None:
        return None
    if not isinstance(tools, list):
        raise RuntimeError("Response tools must be a list")
    if len(tools) > XAI_RESPONSES_MAX_TOOLS:
        raise RuntimeError(
            f"Response tools list exceeds {XAI_RESPONSES_MAX_TOOLS} items"
        )
    return tools


def _response_limits(
    max_output_tokens: int | None, max_turns: int | None
) -> dict[str, int]:
    """Spending limits for the request body. A bad value fails before HTTP."""
    out: dict[str, int] = {}
    for name, value in (("max_output_tokens", max_output_tokens), ("max_turns", max_turns)):
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(f"{name} must be a whole number of at least 1")
        out[name] = value
    return out


def _parse_response_payload(payload: Any) -> dict[str, Any]:
    """Return the documented REST object; require ``id``."""
    if not isinstance(payload, dict):
        raise RuntimeError("Responses response is not a JSON object")
    raw_id = payload.get("id")
    if raw_id is None or not str(raw_id).strip():
        raise RuntimeError("Responses response missing id")
    out = dict(payload)
    out["id"] = str(raw_id).strip()
    return out


def _parse_file_metadata(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise RuntimeError("Files response is not a JSON object")
    raw_id = payload.get("id")
    if raw_id is None or not str(raw_id).strip():
        raise RuntimeError("Files response missing id")
    out: dict[str, Any] = {
        "id": str(raw_id).strip(),
        "filename": payload.get("filename"),
        "bytes": payload.get("bytes"),
        "created_at": payload.get("created_at"),
        "expires_at": payload.get("expires_at"),
        "object": payload.get("object"),
        "purpose": payload.get("purpose"),
    }
    for key in ("public_url", "public_url_expires_at"):
        if key in payload:
            out[key] = payload[key]
    return out


def _normalize_embed_texts(texts: str | list[str]) -> str | list[str]:
    """Reject empty input before HTTP. Documented max list length is 128."""
    if isinstance(texts, str):
        if not texts.strip():
            raise RuntimeError("Embed input is empty")
        return texts
    if isinstance(texts, list):
        if not texts:
            raise RuntimeError("Embed input is empty")
        if len(texts) > XAI_EMBED_MAX_INPUTS:
            raise RuntimeError(
                f"Embed input list exceeds {XAI_EMBED_MAX_INPUTS} items"
            )
        for item in texts:
            if not isinstance(item, str):
                raise RuntimeError("Embed input items must be strings")
            if not item.strip():
                raise RuntimeError("Embed input is empty")
        return texts
    raise RuntimeError("Embed input must be a string or list of strings")


def _parse_embed_usage(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    for key in ("prompt_tokens", "total_tokens"):
        if raw.get(key) is not None:
            out[key] = raw[key]
    return out or None


def _parse_embed_response(payload: Any, *, fallback_model: str) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise RuntimeError("Embeddings response is not a JSON object")
    raw_data = payload.get("data")
    if not isinstance(raw_data, list) or not raw_data:
        raise RuntimeError("Embeddings response missing data")
    rows: list[dict[str, Any]] = []
    for item in raw_data:
        if not isinstance(item, dict):
            raise RuntimeError("Embeddings response data item is invalid")
        if "embedding" not in item:
            raise RuntimeError("Embeddings response missing embedding")
        index = item.get("index")
        row: dict[str, Any] = {
            "index": int(index) if index is not None else len(rows),
            "embedding": item.get("embedding"),
        }
        if "object" in item:
            row["object"] = item.get("object")
        rows.append(row)
    rows.sort(key=lambda row: int(row["index"]))
    model = payload.get("model")
    return {
        "object": payload.get("object") or "list",
        "model": str(model).strip() if model is not None and str(model).strip() else fallback_model,
        "data": rows,
        "usage": _parse_embed_usage(payload.get("usage")),
    }


def _normalize_tokenize_text(text: str) -> str:
    """Reject empty input before HTTP."""
    if not isinstance(text, str):
        raise RuntimeError("Tokenize text must be a string")
    if not text.strip():
        raise RuntimeError("Tokenize text is empty")
    return text


def _token_bytes_list(raw: Any) -> list[int] | None:
    if raw is None:
        return None
    if isinstance(raw, (bytes, bytearray)):
        return list(raw)
    if isinstance(raw, str):
        return [ord(ch) for ch in raw]
    if isinstance(raw, list):
        out: list[int] = []
        for item in raw:
            try:
                out.append(int(item))
            except (TypeError, ValueError) as exc:
                raise RuntimeError("Tokenize token_bytes item is invalid") from exc
        return out
    raise RuntimeError("Tokenize token_bytes is invalid")


def _parse_tokenize_token(item: Any) -> dict[str, Any]:
    """Map OpenAPI/proto token fields to JSON-dict ``{token_id, string, …}``."""
    if not isinstance(item, dict):
        raise RuntimeError("Tokenize token is invalid")
    raw_id = item.get("token_id")
    if raw_id is None:
        raise RuntimeError("Tokenize token missing token_id")
    try:
        token_id = int(raw_id)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("Tokenize token_id is invalid") from exc
    string_val = item.get("string")
    if string_val is None:
        string_val = item.get("string_token")
    row: dict[str, Any] = {
        "token_id": token_id,
        "string": "" if string_val is None else str(string_val),
    }
    token_bytes = _token_bytes_list(item.get("token_bytes"))
    if token_bytes is not None:
        row["token_bytes"] = token_bytes
    return row


def _parse_tokenize_response(payload: Any, *, fallback_model: str) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise RuntimeError("Tokenize response is not a JSON object")
    raw_tokens = payload.get("token_ids")
    if raw_tokens is None:
        raw_tokens = payload.get("tokens")
    if not isinstance(raw_tokens, list):
        raise RuntimeError("Tokenize response missing tokens")
    tokens = [_parse_tokenize_token(item) for item in raw_tokens]
    model = payload.get("model")
    return {
        "tokens": tokens,
        "count": len(tokens),
        "model": (
            str(model).strip()
            if model is not None and str(model).strip()
            else fallback_model
        ),
    }


def _imagine_file_id(
    item: dict[str, Any], payload: dict[str, Any] | None = None
) -> str | None:
    sources: list[dict[str, Any]] = [item]
    if isinstance(payload, dict):
        sources.append(payload)
    for source in sources:
        raw = source.get("file_id")
        if raw is not None and str(raw).strip():
            return str(raw).strip()
        output = source.get("file_output")
        if isinstance(output, dict):
            nested = output.get("file_id")
            if nested is not None and str(nested).strip():
                return str(nested).strip()
    return None


def _parse_imagine_item(
    item: Any, payload: dict[str, Any] | None
) -> dict[str, str | None]:
    row = item if isinstance(item, dict) else {}
    raw_url = row.get("url")
    raw_b64 = row.get("b64_json")
    return {
        "url": str(raw_url) if raw_url else None,
        "b64_json": str(raw_b64) if raw_b64 else None,
        "file_id": _imagine_file_id(row, payload),
    }


def _parse_imagine_result(payload: Any) -> dict[str, Any]:
    """Every ``data`` item, in order. Top-level fields stay the first item."""
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list) or not data:
        raise RuntimeError("Imagine response missing data")
    body = payload if isinstance(payload, dict) else None
    images = [
        _parse_imagine_item(item, body if index == 0 else None)
        for index, item in enumerate(data)
    ]
    if not any(
        image["url"] or image["b64_json"] or image["file_id"] for image in images
    ):
        raise RuntimeError("Imagine response missing url and b64_json")
    first = images[0]
    return {
        "url": first["url"],
        "b64_json": first["b64_json"],
        "file_id": first["file_id"],
        "images": images,
    }


def _imagine_response(parsed: dict[str, Any], image_model: str) -> dict[str, Any]:
    """Public imagine payload. First item stays on the top-level fields."""
    return {
        "url": parsed["url"],
        "b64_json": parsed["b64_json"],
        "model": image_model,
        "file_id": parsed["file_id"],
        "images": parsed["images"],
    }


def _imagine_meter_usage(
    parsed: dict[str, Any], body: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Bill images returned, not the n that was requested.

    Tier inputs come from the request body that was sent: the contracted
    ``resolution`` and ``quality``, and ``input_images`` as the number of
    edit sources (``image`` is one, ``images`` counts each entry).
    """
    usage: dict[str, Any] = {"image_count": len(parsed["images"])}
    sent = body or {}
    for key in ("resolution", "quality"):
        value = sent.get(key)
        if isinstance(value, str) and value.strip():
            usage[key] = value.strip()
    sources = sent.get("images")
    if isinstance(sources, list) and sources:
        usage["input_images"] = len(sources)
    elif sent.get("image"):
        usage["input_images"] = 1
    return usage


_IMAGINE_EDIT_MAX_SOURCES = 3


def _imagine_edit_image_ref(
    explicit: str | dict[str, Any] | None,
    *,
    url: str | None = None,
    file_id: str | None = None,
) -> dict[str, Any]:
    source: dict[str, Any] = dict(explicit) if isinstance(explicit, dict) else {}
    if isinstance(explicit, str):
        raw = explicit.strip()
        if raw.startswith(("http://", "https://", "data:")):
            url = url or raw
        elif raw:
            file_id = file_id or raw
    url_val = url or source.get("url") or source.get("image_url")
    file_val = file_id or source.get("file_id")
    url_s = str(url_val).strip() if url_val else ""
    file_s = str(file_val).strip() if file_val else ""
    if url_s and file_s:
        raise ValueError("url and file_id are mutually exclusive")
    if url_s:
        return {"url": url_s, "type": "image_url"}
    if file_s:
        return {"file_id": file_s}
    raise RuntimeError("Image url or file_id is empty")


def _imagine_edit_single_provided(
    image: str | dict[str, Any] | None,
    *,
    url: str | None,
    file_id: str | None,
) -> bool:
    if isinstance(image, str):
        if image.strip():
            return True
    elif image is not None:
        return True
    if url and str(url).strip():
        return True
    if file_id and str(file_id).strip():
        return True
    return False


def _imagine_edit_parse_images(images: Sequence[Any] | None) -> list[dict[str, Any]]:
    if not images:
        return []
    out: list[dict[str, Any]] = []
    for item in images:
        if isinstance(item, str):
            out.append(_imagine_edit_image_ref(item))
        elif isinstance(item, dict):
            out.append(_imagine_edit_image_ref(item))
        else:
            raise ValueError(
                "images entries must be url strings, data URIs, or {url|file_id} dicts"
            )
    return out


def _imagine_edit_source_fields(
    image: str | dict[str, Any] | None = None,
    *,
    url: str | None = None,
    file_id: str | None = None,
    images: Sequence[Any] | None = None,
) -> dict[str, Any]:
    """Wire one source as ``image``; two or three as ``images`` (max 3)."""
    has_single = _imagine_edit_single_provided(image, url=url, file_id=file_id)
    parsed = _imagine_edit_parse_images(images)
    if has_single and parsed:
        raise ValueError("image and images cannot be combined")
    if len(parsed) > _IMAGINE_EDIT_MAX_SOURCES:
        raise ValueError(
            f"images accepts at most {_IMAGINE_EDIT_MAX_SOURCES} source images"
        )
    if len(parsed) >= 2:
        return {"images": parsed}
    if len(parsed) == 1:
        return {"image": parsed[0]}
    return {"image": _imagine_edit_image_ref(image, url=url, file_id=file_id)}


def _optional_aspect_ratio(value: str | None) -> str | None:
    raw = (value or "").strip()
    if not raw:
        return None
    if raw not in _VIDEO_ASPECT_RATIOS:
        raise ValueError(
            f"aspect_ratio must be one of {sorted(_VIDEO_ASPECT_RATIOS)}"
        )
    return raw


def _optional_resolution(value: str | None) -> str | None:
    raw = (value or "").strip()
    if not raw:
        return None
    if raw not in _VIDEO_RESOLUTIONS:
        raise ValueError(f"resolution must be one of {sorted(_VIDEO_RESOLUTIONS)}")
    return raw


_VIDEO_1080P_SKU_MARK = "imagine-video-1.5"


def _video_supports_1080p(model: str | None, *, is_r2v: bool = False) -> bool:
    """True for Imagine Video 1.5 and 1.5 Lite text-to-video / image-to-video."""
    if is_r2v:
        return False
    slug = (model or "").strip().lower().replace("_", "-")
    return _VIDEO_1080P_SKU_MARK in slug


def _contract_video_resolution(
    value: str | None,
    model: str | None,
    *,
    is_r2v: bool = False,
) -> str | None:
    """Allowlist then clamp ``1080p`` → ``720p`` when the SKU/mode rejects it.

    Official docs: 1080p is Imagine Video 1.5 (including ``-lite``) T2V/I2V
    only; R2V is capped at 720p; older ``grok-imagine-video`` has no 1080p.
    Unknown values still raise via :func:`_optional_resolution` (do not invent 4k).
    """
    raw = _optional_resolution(value)
    if raw is None:
        return None
    if raw == "1080p" and not _video_supports_1080p(model, is_r2v=is_r2v):
        return "720p"
    return raw


def _video_media_ref(
    explicit: dict[str, Any] | None,
    *,
    url: str | None = None,
    file_id: str | None = None,
) -> dict[str, str] | None:
    source = dict(explicit) if isinstance(explicit, dict) else {}
    url_val = url or source.get("url") or source.get("image_url")
    file_val = file_id or source.get("file_id")
    url_s = str(url_val).strip() if url_val else ""
    file_s = str(file_val).strip() if file_val else ""
    if url_s and file_s:
        raise ValueError("url and file_id are mutually exclusive")
    if url_s:
        return {"url": url_s}
    if file_s:
        return {"file_id": file_s}
    return None


def _video_reference_images(items: list[Any] | None) -> list[dict[str, str]]:
    if not items:
        return []
    out: list[dict[str, str]] = []
    for item in items:
        if isinstance(item, str):
            ref = _video_media_ref(None, url=item)
        elif isinstance(item, dict):
            ref = _video_media_ref(item)
        else:
            raise ValueError("reference_images entries must be url strings or {url|file_id} dicts")
        if not ref:
            raise ValueError("reference_images entry missing url or file_id")
        out.append(ref)
    return out


def _video_reference_audios(items: list[Any] | None) -> list[dict[str, str]]:
    if not items:
        return []
    if len(items) > _VIDEO_MAX_REFERENCE_AUDIOS:
        raise ValueError(
            f"reference_audios accepts at most {_VIDEO_MAX_REFERENCE_AUDIOS} voices"
        )
    out: list[dict[str, str]] = []
    for item in items:
        if isinstance(item, str):
            voice = item.strip()
        elif isinstance(item, dict):
            voice = str(item.get("voice_id") or "").strip()
        else:
            raise ValueError("reference_audios entries must be voice_id strings or {voice_id} dicts")
        if not voice:
            raise ValueError("reference_audios entry missing voice_id")
        out.append({"voice_id": voice})
    return out


def _video_error_message(payload: dict[str, Any]) -> str | None:
    err = payload.get("error")
    if isinstance(err, dict):
        msg = err.get("message")
        if msg:
            return str(msg)
    elif isinstance(err, str) and err.strip():
        return err.strip()
    message = payload.get("message")
    if message:
        return str(message)
    return None


def _video_meter_usage(
    payload: dict[str, Any] | None,
    *,
    requested_duration: int | None,
    resolution: str | None,
) -> dict[str, Any] | None:
    """Best-effort usage dict for the meter. Never raises."""
    try:
        out: dict[str, Any] = {}
        usage = payload.get("usage") if isinstance(payload, dict) else None
        if isinstance(usage, dict):
            for key in (
                "cost_in_usd_ticks",
                "input_tokens",
                "output_tokens",
                "prompt_tokens",
                "completion_tokens",
                "total_tokens",
            ):
                if usage.get(key) is not None:
                    out[key] = usage[key]
        video = payload.get("video") if isinstance(payload, dict) else None
        duration = None
        if isinstance(video, dict) and video.get("duration") is not None:
            duration = video.get("duration")
        if duration is None:
            duration = requested_duration
        if duration is not None:
            out["duration"] = duration
        if resolution:
            out["resolution"] = resolution
        return out or None
    except Exception:
        return None


def _normalize_video_payload(
    payload: dict[str, Any],
    *,
    request_id: str | None = None,
) -> dict[str, Any]:
    video = payload.get("video") if isinstance(payload.get("video"), dict) else {}
    rid = (request_id or payload.get("request_id") or "") or None
    if rid:
        rid = str(rid)
    return {
        "request_id": rid,
        "status": payload.get("status"),
        "url": video.get("url"),
        "duration": video.get("duration"),
        "model": payload.get("model"),
        "respect_moderation": video.get("respect_moderation"),
        "error": _video_error_message(payload),
    }


def _realtime_session_body(
    *,
    voice: str | None,
    instructions: str | None,
    turn_detection: Any,
    tools: list[dict[str, Any]] | None,
    audio: dict[str, Any] | None,
    reasoning_effort: str | None,
    session: dict[str, Any] | None,
) -> dict[str, Any]:
    extras = dict(session) if isinstance(session, dict) else {}
    body: dict[str, Any] = {}
    if "voice" not in extras:
        body["voice"] = DEFAULT_REALTIME_VOICE
    if "turn_detection" not in extras and turn_detection is ...:
        body["turn_detection"] = {"type": "server_vad"}
    body.update(extras)
    # No allowlist: built-in names and opaque custom voice_id strings both pass through.
    if voice is not None:
        cleaned = str(voice).strip()
        if cleaned:
            body["voice"] = cleaned
    if instructions is not None:
        cleaned = str(instructions).strip()
        if cleaned:
            body["instructions"] = cleaned
    if turn_detection is not ...:
        if turn_detection is False:
            body["turn_detection"] = None
        else:
            body["turn_detection"] = turn_detection
    if tools is not None:
        body["tools"] = tools
    if audio is not None:
        body["audio"] = audio
    if reasoning_effort is not None:
        effort = str(reasoning_effort).strip()
        if effort:
            reasoning = dict(body.get("reasoning") or {})
            if isinstance(body.get("reasoning"), dict):
                reasoning = dict(body["reasoning"])
            reasoning["effort"] = effort
            body["reasoning"] = reasoning
    return body
