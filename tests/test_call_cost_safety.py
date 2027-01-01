"""A call that may be billed is sent once and always logged."""

from __future__ import annotations

import asyncio
import threading
import time
from concurrent import futures
from typing import Any

import grpc
import httpx
import pytest
from xai_sdk.proto import chat_pb2

from xaikit import (
    AsyncXaiClient,
    InMemoryUsageSink,
    MockChatProvider,
    RetryPolicy,
    UsageMeter,
    XaiClient,
    XaiTimeoutError,
)
from xaikit.base_url import LEGACY_BASE_URL, resolve_base_url
from xaikit.provider import aclose_stream, close_stream
from xaikit.retry import is_retryable

MSG = [{"role": "user", "content": "hi"}]
FAST = RetryPolicy(max_attempts=3, backoff_seconds=0.0)
REST_BASE = "https://proxy.test/llm/v1"


def _meter() -> UsageMeter:
    return UsageMeter(sink=InMemoryUsageSink())


def _client(cls: Any, meter: UsageMeter, **kwargs: Any) -> Any:
    return cls(model="grok-4.7", usage_meter=meter, retry_policy=FAST, **kwargs)


def _chat(client: Any, method: str = "chat") -> Any:
    arg = "hi" if method == "chat_json" else MSG
    out = getattr(client, method)(arg, purpose="p")
    return asyncio.run(out) if isinstance(client, AsyncXaiClient) else out


@pytest.mark.parametrize("cls", [XaiClient, AsyncXaiClient])
@pytest.mark.parametrize("method", ["chat", "chat_json"])
def test_timeout_is_sent_once_and_logged_as_unknown_cost(cls: Any, method: str) -> None:
    meter = _meter()
    provider = MockChatProvider(fail_times=9, fail_exc=XaiTimeoutError("timed out"))
    with pytest.raises(XaiTimeoutError):
        _chat(_client(cls, meter, provider=provider), method)
    assert provider._fail_remaining == 8
    rollup = meter.rollup_by_purpose()[0]
    assert (rollup.event_count, rollup.failure_count) == (1, 1)
    assert rollup.incomplete_cost is True


@pytest.mark.parametrize("method", ["chat", "chat_json"])
@pytest.mark.parametrize(
    ("outcome", "sends"),
    [
        (httpx.ReadTimeout("The read operation timed out"), 1),
        (httpx.RemoteProtocolError("Server disconnected"), 1),
        (httpx.ConnectTimeout("timed out"), 3),
        (httpx.ConnectError("refused"), 3),
        (400, 1),
        (401, 1),
        (504, 1),
        (429, 3),
        (503, 3),
    ],
)
def test_rest_chat_sends(
    monkeypatch: pytest.MonkeyPatch, method: str, outcome: Any, sends: int
) -> None:
    posts: list[str] = []

    def post(url: str, **kwargs: Any) -> httpx.Response:
        posts.append(url)
        if isinstance(outcome, Exception):
            raise outcome
        return httpx.Response(outcome, text="no", request=httpx.Request("POST", url))

    monkeypatch.setattr("xaikit.client.httpx.post", post)
    meter = _meter()
    client = _client(XaiClient, meter, api_key="k", base_url=REST_BASE)
    with pytest.raises(RuntimeError):
        _chat(client, method)
    assert len(posts) == sends
    assert len(meter.events()) == 1


def test_untyped_timeout_text_is_not_retried() -> None:
    assert not is_retryable(RuntimeError("upstream timed out"))
    assert is_retryable(RuntimeError("mock provider transient failure"))


@pytest.mark.parametrize("name", ["RESOURCE_EXHAUSTED", "INTERNAL", "UNAVAILABLE"])
def test_definite_status_is_retried_despite_timeout_text(name: str) -> None:
    class RpcError(Exception):
        def code(self) -> Any:
            return grpc.StatusCode[name]

    assert is_retryable(RpcError("upstream deadline exceeded"))
    assert is_retryable(type("RateLimitError", (Exception,), {})("timeout"))


@pytest.fixture
def unavailable_host() -> Any:
    """A local gRPC server that takes every call, then answers UNAVAILABLE."""
    hits: list[str] = []
    reply = ["busy"]

    class Handler(grpc.GenericRpcHandler):
        def service(self, details: Any) -> Any:
            def refuse(request: Any, context: Any) -> Any:
                hits.append(details.method)
                context.abort(grpc.StatusCode.UNAVAILABLE, reply[0])

            return grpc.unary_unary_rpc_method_handler(refuse)

    server = grpc.server(futures.ThreadPoolExecutor(max_workers=2))
    server.add_generic_rpc_handlers((Handler(),))
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    yield f"http://127.0.0.1:{port}", hits, reply
    server.stop(0)


@pytest.mark.parametrize("cls", [XaiClient, AsyncXaiClient])
@pytest.mark.parametrize(
    ("details", "attempts", "sends"),
    [
        ("busy", 1, 1),
        ("busy", 3, 3),
        ("Stream removed (Socket closed)", 3, 1),
        ("recvmsg:Connection reset by peer", 3, 1),
    ],
)
def test_only_the_retry_policy_resends_grpc_chat(
    unavailable_host: Any, cls: Any, details: str, attempts: int, sends: int
) -> None:
    url, hits, reply = unavailable_host
    reply[0] = details
    meter = _meter()

    async def chat() -> None:
        client = cls(
            api_key="k",
            model="grok-4.7",
            base_url=url,
            usage_meter=meter,
            retry_policy=RetryPolicy(max_attempts=attempts, backoff_seconds=0.0),
        )
        out = client.chat(MSG, purpose="p")
        if cls is AsyncXaiClient:
            await out

    with pytest.raises(RuntimeError):
        asyncio.run(chat())
    assert hits == ["/xai_api.Chat/GetCompletion"] * sends
    assert len(meter.events()) == 1


def test_sdk_keeps_its_own_retry_for_reads(unavailable_host: Any) -> None:
    url, hits, _ = unavailable_host
    sdk = XaiClient(api_key="k", model="grok-4.7", base_url=url)._chat_sdk
    for call in (lambda: sdk.batch.get("b"), lambda: sdk.batch.create("b")):
        with pytest.raises(grpc.RpcError):
            call()
    assert hits.count("/xai_api.BatchMgmt/GetBatch") == 5
    assert hits.count("/xai_api.BatchMgmt/CreateBatch") == 1


def test_connection_that_never_opened_is_retried() -> None:
    class RpcError(Exception):
        def code(self) -> Any:
            return grpc.StatusCode.UNAVAILABLE

        def details(self) -> str:
            return "failed to connect to all addresses; last error: Connection reset by peer"

    assert is_retryable(RpcError())


@pytest.fixture
def sdk_stream_host() -> Any:
    """A local gRPC server that streams until the client hangs up."""
    hung_up = threading.Event()

    def stream(request: Any, context: Any) -> Any:
        context.add_callback(hung_up.set)
        while context.is_active():
            chunk = chat_pb2.GetChatCompletionChunk()
            chunk.outputs.add().delta.content = "a"
            yield chunk
            time.sleep(0.01)

    class Handler(grpc.GenericRpcHandler):
        def service(self, details: Any) -> Any:
            return grpc.unary_stream_rpc_method_handler(
                stream,
                request_deserializer=chat_pb2.GetCompletionsRequest.FromString,
                response_serializer=chat_pb2.GetChatCompletionChunk.SerializeToString,
            )

    server = grpc.server(futures.ThreadPoolExecutor(max_workers=2))
    server.add_generic_rpc_handlers((Handler(),))
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    yield f"http://127.0.0.1:{port}", hung_up
    server.stop(0)


@pytest.mark.parametrize("cls", [XaiClient, AsyncXaiClient])
def test_stopped_sdk_stream_ends_the_call(cls: Any, sdk_stream_host: Any) -> None:
    base, hung_up = sdk_stream_host
    meter = _meter()
    kwargs = {"api_key": "k", "base_url": base, "image_model": "i", "video_model": "v"}
    kwargs["voice_model"] = "s"
    if cls is XaiClient:
        stream = _client(cls, meter, **kwargs).chat_stream(MSG, purpose="p")
        next(stream)
        stream.close()
        assert hung_up.wait(5)
    else:

        async def go() -> bool:
            stream = _client(cls, meter, **kwargs).chat_stream(MSG, purpose="p")
            await stream.__anext__()
            await stream.aclose()
            return await asyncio.to_thread(hung_up.wait, 5)

        assert asyncio.run(go())
    assert meter.events()[0].error == "StreamStopped"


def test_close_error_does_not_replace_the_stop() -> None:
    class Bad:
        def close(self) -> None:
            raise RuntimeError("close failed")

        async def aclose(self) -> None:
            raise RuntimeError("close failed")

    close_stream(Bad())
    asyncio.run(aclose_stream(Bad()))


class _Stream(MockChatProvider):
    """Reports whether the client hung up on the stream."""

    closed = False

    def stream(self, *args: Any, **kwargs: Any) -> Any:
        try:
            yield from super().stream(*args, **kwargs)
        finally:
            self.closed = True


def test_stopped_stream_is_logged_and_closed() -> None:
    meter = _meter()
    provider = _Stream(replies="hello there", stream_chunk_size=2)
    stream = _client(XaiClient, meter, provider=provider).chat_stream(MSG, purpose="p")
    next(stream)
    stream.close()
    (event,) = meter.events()
    assert (event.success, event.error) == (False, "StreamStopped")
    assert provider.closed


@pytest.mark.parametrize("how", ["close", "cancel"])
def test_stopped_async_stream_is_logged(how: str) -> None:
    meter = _meter()
    provider = MockChatProvider(replies="hello there", stream_chunk_size=2)
    client = _client(AsyncXaiClient, meter, provider=provider)

    async def go() -> None:
        stream = client.chat_stream(MSG, purpose="p")
        await stream.__anext__()
        if how == "close":
            await stream.aclose()
        else:
            with pytest.raises(asyncio.CancelledError):
                await stream.athrow(asyncio.CancelledError())

    asyncio.run(go())
    (event,) = meter.events()
    assert (event.success, event.error) == (False, "StreamStopped")


@pytest.mark.parametrize("usage", [None, {"prompt_tokens": 0, "completion_tokens": 0}])
def test_stopped_stream_without_counts_has_unknown_cost(usage: Any) -> None:
    from types import SimpleNamespace

    class Provider(MockChatProvider):
        def stream(self, *args: Any, **kwargs: Any) -> Any:
            for text in ("a", "ab"):
                yield SimpleNamespace(
                    delta=text[-1],
                    accumulated=text,
                    usage=usage,
                    finish_reason=None,
                    reasoning_delta=None,
                )

    meter = _meter()
    stream = _client(XaiClient, meter, provider=Provider()).chat_stream(MSG, purpose="p")
    next(stream)
    stream.close()
    assert meter.events()[0].estimated_usd is None
    assert meter.rollup_by_purpose()[0].incomplete_cost is True


@pytest.mark.parametrize("method", ["chat", "chat_json", "create_response"])
def test_cancelled_async_call_is_logged(method: str) -> None:
    meter = _meter()

    class Hang(MockChatProvider):
        async def async_complete(self, *args: Any, **kwargs: Any) -> Any:
            await asyncio.sleep(30)

    client = _client(AsyncXaiClient, meter, provider=Hang())

    async def hang(*args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(30)

    client._http_request = hang

    async def go() -> None:
        arg = MSG if method == "chat" else "hi"
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(getattr(client, method)(arg, purpose="p"), 0.05)

    asyncio.run(go())
    (event,) = meter.events()
    assert (event.success, event.error) == (False, "CancelledError")


@pytest.mark.parametrize("cls", [XaiClient, AsyncXaiClient])
def test_create_response_limits(monkeypatch: pytest.MonkeyPatch, cls: Any) -> None:
    bodies: list[dict[str, Any]] = []

    def reply(url: str, body: Any) -> httpx.Response:
        bodies.append(body)
        return httpx.Response(200, json={"id": "r"}, request=httpx.Request("POST", url))

    monkeypatch.setattr("xaikit.client.httpx.post", lambda url, **kw: reply(url, kw["json"]))
    client = cls(model="grok-4.7", provider=MockChatProvider())
    if cls is AsyncXaiClient:

        async def request(method: str, url: str, **kw: Any) -> httpx.Response:
            return reply(url, kw["json"])

        client._http_request = request

    def call(**kwargs: Any) -> Any:
        out = client.create_response("hi", **kwargs)
        return asyncio.run(out) if cls is AsyncXaiClient else out

    call(max_output_tokens=6000, max_turns=6)
    assert (bodies[0]["max_output_tokens"], bodies[0]["max_turns"]) == (6000, 6)
    call()
    assert set(bodies[1]) == {"model", "input"}
    for bad in (0, -1, True, 1.5):
        with pytest.raises(ValueError, match="max_turns"):
            call(max_turns=bad)
    assert len(bodies) == 2
    call(parallel_tool_calls=False, effort="low")
    assert bodies[2]["parallel_tool_calls"] is False
    assert bodies[2]["reasoning"] == {"effort": "low"}
    call(model="grok-4.5", effort="xhigh")
    assert bodies[3]["reasoning"] == {"effort": "high"}
    for effort in ("none", "medium"):
        call(model="grok-4.3", effort=effort)
        assert bodies[-1]["reasoning"] == {"effort": effort}


def test_legacy_address_keeps_sdk_routing() -> None:
    legacy = resolve_base_url(LEGACY_BASE_URL)
    assert legacy.base_url == "https://api.x.ai/v1"
    assert legacy.models_over_rest is False
    assert legacy.grpc_api_host is None
    client = XaiClient(provider=MockChatProvider(), model="grok-4.7", base_url=LEGACY_BASE_URL)
    assert client._endpoint("https://api.grok.com/v1/responses") == (
        "https://api.x.ai/v1/responses"
    )
