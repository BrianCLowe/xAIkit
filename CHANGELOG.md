# Changelog

All notable changes to xaikit-py. Newest entry on top.

## Unreleased

### Changed

- The repository moved to `github.com/Solarian-Industries/xAIkit`. Project links and the public price file address follow it. Old links still redirect.

## 0.6.1 (2027-01-01)

### Changed

- `effort` and `thought_level` on `grok-4.3` keep `medium`, which was sent as `low`, and accept `none` to turn reasoning off. `none` on any other model is omitted with a warning, because xAI rejects it there.

### Fixed

- A default (gRPC) chat call is no longer resent behind the kit's back. `xai-sdk` resent an `UNAVAILABLE` chat up to five times inside each kit attempt, so one call could reach xAI 15 times. Now only `RetryPolicy` resends chat. Creating a batch and adding requests to it are also sent once. Other SDK calls keep the SDK's retry.
- A gRPC chat whose connection drops after the request was sent is not sent again, as REST chat already did.
- Docs name `us.api.grok.com` wherever they describe the US token premium, and list the `create_response` limits.

## 0.6.0 (2027-01-01)

### Added

- `create_response` takes `max_output_tokens` and `max_turns` on both clients. `max_output_tokens` caps visible output, not reasoning or tool calls. `max_turns` asks xAI to cap rounds of built-in tool calls, but live calls with `max_turns=1` still made 4 and 10 searches, so neither is a hard cost cap. It also takes `parallel_tool_calls` and `effort`, sent as `reasoning.effort`. All four are omitted when unset. A limit below 1 raises `ValueError` before any request.

### Changed

- The default base is `https://api.grok.com/v1`, the address xAI's docs now list, for REST calls, the speech and realtime websockets, and the `XAI_*_URL` constants. Network allowlists and test mocks that name `api.x.ai` need the new host. Chat, batch, collections, and the default model list run over gRPC and stay on the `xai-sdk` default host. `base_url="https://api.x.ai/v1"` still selects the old address and behaves as the default did. The 10% US endpoint token premium also applies to `us.api.grok.com`.
- A chat call that times out, or loses its connection after the request was sent, is not sent again, because xAI may bill each send. Connection failures before sending, 429, 500, 502, and 503 are still retried. Other HTTP errors on REST chat, including 400 and 401, are not.

### Fixed

- A `chat_stream` that the caller stops early records one failed usage event (`error="StreamStopped"`) with the usage that had arrived, and closes the connection. With no usage yet, the cost is left unknown and the rollup sets `incomplete_cost`.
- A cancelled `AsyncXaiClient` `chat`, `chat_json`, or `create_response`, for example by `asyncio.wait_for`, records one failed usage event.
- `chat_json` records a usage event when the call itself fails with a `RuntimeError`.

## 0.5.3 (2026-11-25)

### Fixed

- The model watcher baseline no longer lists retired slugs that left the public docs (#138). New ids are reported on the first scan. A dropped slug or resolution is reported only after a second miss, and `scripts/data/xai_models_watch_pending.json` is committed by the workflow step "Commit watch pending file when the scan changes" (#139). A drop stays quiet only when a Dropped line lists that id. `reported_at` is stamped for an id written on a Dropped line of a drop issue on that run, and for an id already on a Dropped line of an open `xai-models` issue (`--select-unlisted` stamps it and the mark step commits the pending file), so the next scan stays quiet; an id named only on a New line, a title, or a comment is not stamped. A scan with any pending id on a scanned side logs the first-miss and still-absent ids instead of the committed-baseline match line. A side (slugs or resolutions) that extracts nothing is skipped: it is not a miss, its pending ids stay in the pending file, they are omitted from the pending log (the run prints `xAI public docs watch unscanned: slugs skipped` or `xAI public docs watch unscanned: resolutions skipped`), and the match line can still print for the scanned side.
- Dropped the shipped `grok-build-0.1` price. `price_for` and `estimate_usd` return None for that id, and `UsageMeter.record()` does not restore the old rates from the public price gap file.

## 0.5.2 (2026-11-10)

### Changed

- The default image model is `grok-imagine-image-2.0`. Retired `grok-imagine-image-quality` and `grok-imagine-image-pro` are no longer defaults, and the model watcher does not commit a price extract that fails the price tests or drops a shipped image id. (#119)
- `grok-imagine-image-2.0` has a $0.04 base (the 1k low rate) and shipped image tiers. An image estimate uses a tier only when resolution and quality both match, otherwise the base, and adds the media-input charge per input image. (#120)
- Retired Imagine quality and pro families, their `-latest` alias, and their dated snapshots no longer win image best, economy, or cheapest while a non-retired image id is listed, and `price_for` gives them no prefix price. A pinned retired id is still sent unchanged but has no static price. An all-retired pool still ranks normally. (RQB-AC-1a, RQB-AC-1b)
- Imagine generate accepts `resolution="1.5k"` on every model. Image usage meters the resolution, quality, and input-image count that were sent, so the metered cost equals the direct estimate, including with a cached catalog row at the shipped base rate. The model watcher extracts `1.5k`. (TM-AC-1, TM-AC-2)

### Fixed

- Unlisted dated quality and pro snapshots take the image role, have no price, and are left out of image selection. (#122)
- The model watcher reports dropped slugs and resolutions, and a failing price guard reports the failing ids and pytest node ids. (#121, #128, #130)
- README, MediaRest, and Catalog docs name `grok-imagine-image-2.0` as the image default and state its $0.04 base. (IDS-1)

## 0.5.1 (2026-10-21)

### Added

- Static role lookup treats an unknown dated image or video snapshot as its family. An exact role-map id still wins. Families are only the shipped image and video price-table ids plus undated role-map ids such as `grok-imagine-video-1.5-preview`. Already-dated ids and `-latest` aliases are not families. Otherwise the longest such family that the candidate starts with, plus a dashed (`YYYY-MM-DD`) or compact (`YYYYMMDD`) calendar date, supplies that family's role on the sync and async clients. A prefix with no date suffix stays chat. `-latest` is not a date. The role map keys are unchanged. Ranking is unchanged. (DS-AC-1, DS-AC-2)

## 0.5.0 (2026-10-21)

### Added

- `XaiClient` and `AsyncXaiClient` wrap the six `/v1/custom-voices` endpoints: `create_custom_voice`, `list_custom_voices`, `iter_custom_voices`, `get_custom_voice`, `update_custom_voice`, `delete_custom_voice`, and `download_custom_voice_audio`. Models are `CustomVoice` and `CustomVoicePage`. HTTP failures raise `CustomVoiceError`. Client checks run before any request. Create is not retried. (XK-CV-AC-1, XK-CV-AC-2, XK-CV-AC-3, XK-CV-AC-4, XK-CV-AC-5, XK-CV-AC-6, XK-CV-AC-7, XK-CV-AC-8, XK-CV-AC-9)
- Static role map includes exact image ids `grok-imagine-image-quality-latest`, `grok-imagine-image-2026-03-02`, and `grok-imagine-image-quality-20260403`, and exact video ids `grok-imagine-video-1.5-2026-05-30` and `grok-imagine-video-1.5-preview`. Lookup stays an exact id plus strip. A host that lists only those ids resolves image and video. (MR-AC-1, MR-AC-2)

### Fixed

- A malformed HTTP 200 from STT, REST TTS, the TTS voice roster, and `get_tts_voice` records one failed usage event, then raises the existing error. A 401 still records nothing. (MM-AC-1, MM-AC-2)
- On a non-default host, video extend and batch remaps use only ids that host lists, and raise `RoleUnavailableOnHost` when none qualify. `AsyncXaiClient` loads that list with the async host fetch before the remap. The default host is unchanged. (HR-AC-1, HR-AC-2)
- Image best, economy, and cheapest skip a dated-only family when it is strictly cheaper than a family in the same pool that has a plain id or a `-latest` alias. On a host that lists `grok-imagine-image-quality-latest`, `grok-imagine-image-2026-03-02`, and `grok-imagine-image-quality-20260403`, all three intents resolve to `grok-imagine-image-quality-latest`. A dated-only image pool is unchanged. (IB-AC-1)

## 0.4.1 (2026-10-14)

### Added

- `AsyncXaiClient` fetches a non-default host model list with `httpx.AsyncClient` inside awaited calls, so the event loop is not blocked. The fetch timeout is the resolved SDK timeout capped at 30 seconds. Sync `XaiClient` is unchanged. A failed list still warns once and uses the static catalog. (XK-AHC-1, XK-AHC-2, XK-AHC-3)

### Fixed

- Direct catalog calls with no timeout honor `XAI_SDK_TIMEOUT_SECONDS`, otherwise 180. A failed fetch stores its persist, fixture, or bootstrap fallback on that timeout, including the 60 second deadline window, and a newer fallback replaces the previous one. One latest live snapshot is shared across timeouts. A successful live load clears every per-timeout fallback. Caller inject and an explicit fixture or persist load still replace the shared snapshot. (XK-CTF-1, XK-CTF-2, XK-CTF-3)
- Non-default host model lists keep `created` (Unix seconds) and `owned_by` from `GET /v1/models`. Image best and economy on that host use those created times. A missing or non-integer `created` stays unset, payload prices are ignored, and the default host is unchanged. (XK-HCC-1, XK-HCC-2, XK-HCC-3)

## 0.4.0 (2026-10-14)

### Added

- `XaiClient` and `AsyncXaiClient` take keyword-only `timeout` (seconds). `XAI_SDK_TIMEOUT_SECONDS` is the fallback, then 180. Every xai-sdk client gets that timeout. A gRPC deadline raises `XaiTimeoutError`. Callers with long streams should raise timeout= on the client. (XK-TO-1, XK-TO-2, XK-TO-3)

### Fixed

- `list_models` checks `sdk_timeout` before the fetch. A bad value raises `ValueError` and does not cache. A deadline (`XaiTimeoutError` or gRPC `DEADLINE_EXCEEDED`) uses the same persist, fixture, and bootstrap fallbacks as any other SDK failure, cached for 60 seconds (`CATALOG_TIMEOUT_RETRY_SECONDS`) instead of the full TTL. If every SDK list fails and any error is a deadline, that deadline is the one raised.

## 0.3.1 (2026-10-13)

### Added

- `XaiClient` and `AsyncXaiClient` take `base_url`, with `XAI_BASE_URL` as a fallback and `https://api.x.ai/v1` as the default. REST calls and the stt, tts, and realtime websockets use that base. Chat on an empty path or `/v1` stays on gRPC; any other path uses REST `/chat/completions`. Invalid URLs raise `ValueError` without echoing credentials. Collections, batch, OAuth connect, and the usage meter price fetch do not follow `base_url`. (#93)
- Non-default `base_url` hosts restrict best and economy to that host's `GET /v1/models` list (fetched once per client, roles from the static catalog). An unpinned role with no listed model raises `RoleUnavailableOnHost` before the request. A failed model list warns and uses the static catalog, still on the configured host. The default host is unchanged. (#94)
- The usage meter applies the documented 10% US endpoint token premium on `us.api.x.ai` to input, cached input, output, and image input tokens. The rate is one hardcoded host table. Server `cost_in_usd_ticks` stay unchanged. Other hosts and per-unit fees stay at the base price. (#95)

## 0.3.0

Best-model picks change in this release. If you rely on `best` or `economy` model selection, review the ranking notes below.

### Changed

- Best-model ranking: snapshot-dated ids now rank behind the plain id and `-latest` alias for both `best` and `economy`. Undotted `grok-4` and `grok-5` date suffixes are no longer parsed as a minor version. (#90)
- Best-model ranking: `-lite` models rank last for `best` in every role unless a lite model is the only option. The extend, edit, and r2v extras are offered only on the unversioned `grok-imagine-video`. (#91)
- Best-model ranking: stable models rank ahead of preview models for `best` (XK-AC-RANK-4..6). (#89)
- Best-model ranking: plain Imagine Video 1.5 ranks above its snapshots, and transcribe ids are kept off voice. (#87)

### Fixed

- Imagine image generation returns every image when `n` is greater than 1, and usage metering counts the images actually returned. (#88)

### Dependencies

- Bump multidict from 6.7.1 to 6.9.1. (#86)
