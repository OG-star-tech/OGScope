# Core REST Contract v1

## Explicit polar target

`POST /api/core/v1/analysis/start` accepts `target_pole: north | south` (default north for legacy clients). System status advertises `capabilities.polar_target_selection=true`. The start response and each produced solve echo the selected pole. An active session rejects a different pole with `success=false, error_code=ANALYSIS_TARGET_CONFLICT` without stopping the existing session; stop and restart to change targets.

Both policies preserve `target_kind=north_celestial_pole | south_celestial_pole`. Consumers must verify the requested pole and policy before motion in either hemisphere. Explicit legacy `catalog_visual_v1` retains catalog Dec +90° / −90° and unchanged correction flags. Product clients use `current_pole_v1` as described below; software contract checks do not establish physical alignment precision.

English | [中文](core-rest-v1.md)

This document defines the **minimal stable REST surface** for callers integrating with OGScope.

> Developer/debug/experimental APIs are isolated under `/api/dev/*` and are hidden from the default docs. See `docs/contracts/dev-rest-v1.md`.

## Design principles

- OGScope exposes a stable REST contract only; implementation details for a specific integrator are not guaranteed.
- New fields must remain backward compatible; do not remove stable fields.
- Errors use HTTP status codes plus `detail` text.

## Endpoints

### 1) Start Analysis

- `POST /api/core/v1/analysis/start`
- Request body (optional):
  - `hint_ra_deg`
  - `hint_dec_deg`
  - `fov_estimate`
  - `fov_max_error`
  - `solve_timeout_ms`
  - `solve_context` (optional sensor context)
    - `quality.time_fresh`: optional; when explicitly `false`, time is not used for sensor prediction
    - `quality.camera_pose_calibrated`: optional; when explicitly `false`, mount angles are not used as camera-pose prediction
    - Omitting both fields preserves legacy-client behavior
    - When either field is `false`, OGScope returns `sensor_status=unavailable` for diagnostics without changing the plate solver's `MATCH_FOUND` result
- Response:
  - `success: bool`
  - `session_id: str`
  - `state: "running" | "stopped"`
  - `message: str`

A new `session_id` is generated whenever analysis starts from the stopped state;
upstream consumers should ignore results from an older session.

### 2) Get Analysis Result

- `GET /api/core/v1/analysis/result`
- Response:
  - `success: bool`
  - `session_id: str`
  - `state: "running" | "completed" | "stopped"`
  - `result: object | null`
    - `observation_time_utc`: optional exposure-midpoint UTC for the current frame; astronomical coordinate conversion should prefer it
    - `capture_completed_at_utc`, `capture_exposure_us`: optional capture diagnostics
    - `fov_estimate_deg`, `fov_estimate_source`: optional; the horizontal FOV the solve started from and its source: `request` (`fov_estimate` of `analysis/start`), `camera` (the camera's `info.optics.effective_fov_deg`, the default) or `settings` (`solver_fov_deg` when the camera gives none); `fov_deg` is still the solved field
    - `matches`, `rmse_arcsec`, `ra_deg`/`dec_deg`/`roll_deg`, `fov_deg`, `solve_overlay.stars_matched`: of the star pairs that belong to the solve. The match radius is 1% of the picture's width, so a spot the catalogue lacks can be paired with a star hundreds of arcseconds away; pairs off by more than 3 pixels and 5 times the noise are dropped (at most a fifth, and never below 8 pairs) and the rest fitted again. `tetra.mismatched_pairs` counts them and is there only when some were dropped; a solve with many pairs far off is left alone and keeps its high `rmse_arcsec`
    - `centroid_quality`: optional extraction and obstruction-fallback diagnostics; `strategy`, `normal_status`, `fallback_attempted`, and `fallback_status` describe the path actually used
      - `scene` is analyzed only after a normal solve failure; `has_structural_evidence` requires a large bright region or long structural edges, and star density alone is never obstruction evidence
      - `metrics.filter_limited=true` means filtering reached its conservative cap and retained the remaining candidates; callers must not turn this developer diagnostic into a user error
  - `last_error: str`
  - `frame_count: int`
  - `fullsolve_count: int`

While Core realtime analysis is active, developer single-frame camera solves return `SKIPPED_BUSY` so debug polling cannot contend with product alignment for camera and CPU resources. File solves can still be submitted and queue serially with realtime solves.

Realtime solving, snapshot encoding and developer image analysis share one worker to limit native image caches and concurrent memory peaks on low-memory devices. Stopping a session cancels its wait and discards later results from that session. Native work already running finishes on its own; the next solve waits for it to finish.

A normal `MATCH_FOUND` result is authoritative and is never overturned by scene classification. Only after a normal failure with independent structural evidence does OGScope remove dense or collinear candidates that overlap that evidence and retry once. At most 35% of the reserve candidate pool is removed.

### Shared visual alignment target

Product clients request `astronomy: {policy: "current_pole_v1", refraction: {mode: "off"}}` and `target_pole: "north" | "south"`. The response echoes the frozen policy and pole. Changing policy, pole or observer during a session returns HTTP 409 (`ANALYSIS_TARGET_CONFLICT`). 产品调用必须显式请求当前极轴策略；会话冻结策略、半球与地点，运行中变更返回 409。

`capabilities.current_pole_target` and `polar_target_selection` advertise support. Each successful solve returns `astronomy` validity, exposure UTC, effective corrections, observer and fitted camera attitude. A valid current target appears in `overlay_ext.polar_guide`, in `observed_enu` with a site or `cirs` without one. 原始星库解算保持不变，当前目标与实际修正另行输出；条件不足时仅保留原始解算，禁止运动。

Read [current-pole-v1](current-pole-v1.md) for model, refraction, provenance, camera-axis and consumer validation rules. `angular_sep_deg` is the centre-to-target distance; `image_offset_deg.dx/dy` is right/down positive. 所有消费方复用该目标，不得另算岁差章动或重复旋转画面。

For backward compatibility only, old Core v1 requests omitting `astronomy` retain `catalog_visual_v1` (fixed J2000 pole, all corrections false). New product clients must negotiate current-pole support and never silently use this legacy path. 仅未声明策略的旧 v1 请求保留历史语义；新产品入口不允许退回旧目标。 Developer analysis defaults to the current pole.

### 3) Stop Analysis

- `POST /api/core/v1/analysis/stop`
- Response:
  - `success: bool`
  - `session_id: str`
  - `state: "running" | "stopped"`
  - `message: str`

### 4) Get System Status

- `GET /api/core/v1/system/status`
- Response:
  - `success: bool`
  - `health: str` (`healthy` | `degraded`)
  - `health_reasons: string[]` — stable degradation codes when not healthy (e.g. `camera_not_connected`, `network_wifi_not_configured`); empty when `healthy`
  - `version: str`
  - `capabilities: object`
  - `system: object`
  - `camera: object` — camera online and runtime summary
  - `network: object` — WiFi mode / signal / connection; includes `managed_by`, `in_health_scope`; when subordinate or minimal deploy without OGScope WiFi config, status is `delegated` and **does not** affect `health`
  - `sensors: object` — temperature / CPU / memory, etc.

### 5) Camera Runtime & Preview (MJPEG / single-frame)

- `GET /api/core/v1/camera/status` — connection, stream state, runtime overrides, and optional `ambient_hint`
  - Optional `configured_backend` reports the final process/runtime selection for diagnosis. `info.image_processing` describes both backends: Picamera2 reports `libcamera_isp`, V4L2 reports `software` or `bcm2835_isp`; required-ISP failure reports `unavailable`, and auto fallback reports `fallback_active=true`.
  - `ambient_hint` is advisory ambient-light telemetry for upstream display/interaction policy. Typical fields: `available`, `dark_score` (0.0 bright to 1.0 dark), `lux`, `exposure_us`, `digital_gain`
  - Optional `info.optics` describes product optics. `lens` carries nominal 16mm F1.4, 5MP optical rating, M12, and IR-cut properties; `full_sensor_fov_deg` describes the 1920×1080 optical field, while `effective_fov_deg` is the product-calibrated field for the active capture mode. Upstream solving and sky search should prefer `effective_fov_deg`, with a local fallback for older servers.
  - Optional `info.driver` / `info.backend` and `info.capabilities` describe backend capabilities. V4L2 RAW uses OGScope software AE while preserving the same RGB888, frame-identity, and solve contracts. Failed hardware-control readback may leave `info.actual_exposure_us` / `info.actual_analogue_gain` as `null`.
  - Optional experimental `info.image_processing` reports requested/effective processing, errors and `frames_processed`; a configured ISP does not imply a valid processed frame.
  - Optional experimental `info.hardware_transform` describes readback-confirmed sensor flips. Output still includes the necessary residual software transform; the meaning of `rotation` is unchanged.
  - Optional `info.rotation` is the configured picture rotation, `info.sensor_rotation` the module's own mounting rotation (the device tree's `rotation`, read from the driver), `info.output_rotation` their sum, all counterclockwise. At 90 or 270 the pictures are upright and taller than wide: `info.output_width`/`output_height` keep the size before the rotation, `effective_fov_deg` and a solve's `frame_shape` follow the picture.
  - Upstream business logic must not branch on driver names; it consumes Core v1 readiness, `info.optics.effective_fov_deg`, optional capability/ambient telemetry, and existing analysis results.
  - `info.ae_scene_mode` and `info.ae_requested_exposure_mode` diagnose autonomous AE. `starfield` means OGScope independently requested the shutter-first long-exposure curve and does not depend on an upstream work mode. A request does not prove the driver applied it.
  - Optional Picamera2 diagnostics: `info.ae_actual_exposure_mode` comes from completed-frame mode metadata; `info.ae_exposure_mode_status` is `unknown`, `awaiting_metadata`, `verified`, `unverified`, or `unsupported`. `verified` confirms only the mode acknowledgement; actual exposure/gain still come from frame metadata. `info.actual_auto_exposure` / `info.actual_auto_gain` are `null` when mode metadata is unavailable. Long selection for libcamera 0.5.2 pauses AE and resumes it after frame acknowledgement. If unconfirmed within 8 seconds, AE resumes with `exposure_mode_not_confirmed` rather than false success.
  - `info.auto_exposure_max_us` is an adjustable frame-duration ceiling capped at 3 seconds for both Picamera2 and V4L2. The Long curve extends shutter before raising gain. Long exposures reduce actual frame rate; a ceiling does not force every frame to use the longest exposure.
  - Optional V4L2 `info.ae_policy` reports policy version, acquisition/fine-step limits and settling policy. `info.ae_phase` describes acquisition/fine tuning; `info.ae_scene_mode` is `daylight`/`starfield`. Optional `info.color_pipeline` reports color version, linear-domain WB, effective RGB gains and AWB state. Auto means real software AWB with low-light hold. Consumers must tolerate missing diagnostics on older servers and must not branch product logic on policy version.
- `POST /api/core/v1/camera/start`
  - Returns `success=true` only when the start command succeeds and status confirms both `connected=true` and `streaming=true`
  - `applied` includes `action`, `hardware_plane_ok`, `ready`, `connected`, and `streaming`; callers should use `ready` before requesting frames
- `POST /api/core/v1/camera/stop`
- `GET /api/core/v1/camera/preview/stream?quality=75`
  - JPEG previews always consume shared frames; a different client quality never triggers another camera read. Same-frame, same-quality requests share a bounded variant cache. Without retained RAW, variants transcode the shared JPEG; a higher output quality cannot restore source detail.
  - Product MJPEG preview using the shared preview consumer and concurrency limiter
  - `quality` ranges from `10` to `100`; omission uses the server preview-quality setting
  - Responses are non-cacheable; at the client limit, the stream with the oldest send progress is evicted to make room for the new connection
- `POST /api/core/v1/camera/reset-temporal-history`
  - No request body. The upstream caller explicitly invokes this after a mount move has settled to discard cross-frame denoising history; OGScope does not infer mount motion
  - Uses the camera-control response shape. `applied.temporal_history_reset` reports whether the driver implements the reset hook; drivers without cross-frame history, such as Picamera2, return `false`
  - Also invalidates analysis RAW cache and pre-reset in-flight frames; the driver hook runs serially on the capture worker. `applied` describes the driver hook, not application-cache invalidation. The response shape is unchanged.
  - This is an integration hook for avoiding pre-move history on V4L2. Until the upstream caller invokes it, end-to-end reset after movement is not in effect

Stream diagnostics and single-frame JPEG preview (polling, `since_frame_id`, debug rate limits) remain developer-only:

- `GET /api/dev/debug/camera/stream?quality=75` — developer entry backed by the shared Core preview implementation
- `GET /api/dev/debug/camera/stream/status` — `max_clients`, `active_clients`, grab timeout and target preview FPS; `preview_pipeline_enabled` reports the configured prefetch switch, while `hardware_encoder_error` explains software fallback after a hardware-encoding failure (`null` when no failure occurred).
  - `camera_read_average_ms` includes driver capture and processing. `jpeg_average_encode_ms` measures shared-preview encoding; `jpeg_variant_average_encode_ms` and `jpeg_variant_cached_bytes` describe client-quality variants.
  - Throughput uses the lower sensor/preview target. `preview_rate_limit` reports an intentional preview cap; `auto_exposure_long` requires actual exposure/frame-duration evidence relative to that effective target; other low throughput reports `processing_limit`.
- `GET /api/dev/debug/camera/preview` — single-frame preview

### 6) Camera Tuning

- `POST /api/core/v1/camera/tune`
  - Optional incremental fields:
    - Exposure/gain: `exposure_us`, `analogue_gain`, `digital_gain`, `auto_exposure`
    - Capture: `fps`, `width`, `height`, `sampling_mode`
    - Orientation: `rotation`, `flip_horizontal`, `flip_vertical`
    - Color: `color_mode`, `white_balance_mode`, `white_balance_gain_r`, `white_balance_gain_b`

### 7) Video Metadata

- `GET /api/core/v1/camera/videos` — list recorded videos (video entries only)
- `GET /api/core/v1/camera/videos/{filename}` — sidecar metadata (exposure, gain, resolution, duration, etc.)

## Errors and versioning

- `4xx`: invalid parameters or contract validation failure.
- `5xx`: internal failure or underlying capability unavailable.
- Contract version is fixed at `/v1/`. Add fields as optional extensions without breaking existing consumers.

## Capture preparation and task ownership (additive)

- `analysis/start` adds `camera_preparation_supported: true`. `analysis/result` adds `phase` (`waking_camera`, `preparing_camera`, `analyzing`, `failed`, `stopped`) and `camera_preparation` (ready, reason, stable_frames, frame_sequence, last_frame_age_s, elapsed_ms, timeout_seconds). Existing `state` is unchanged.
- Successful startup confirms capture only. Preparation takes up to 30 seconds, proceeds immediately when ready and does not increment `fullsolve_count`. Failure reports `CAMERA_NOT_READY` and releases analysis ownership. No fresh frame for 30 seconds also terminates. Restart clears old readiness evidence.
- V4L2 uses AE state/readback; Picamera2 uses stable exposure×gain across distinct frames. A reported dark limit, manual exposure or a fresh virtual frame can proceed. Without telemetry, three fresh frames permit a declared `metadata_unavailable` fallback, not verified exposure convergence. Readiness does not require stars or a brightness threshold.
- `camera/status.lifecycle` includes phase (sleeping/active/warm_idle), consumer counts, idle timeout and analysis_readiness. Status reads do not wake capture.
- `POST /api/core/v1/camera/lease`: omit lease_id to acquire, supply it to renew, set release=true to release. TTL is 10–120 seconds, default 60; at most 8 leases. Returns success, lease_id, ttl_seconds. Expired renewals return success=false/error=camera_lease_expired; repeated release is idempotent. Unknown request keys are rejected with 422.
- A lease neither opens the camera nor occupies a preview slot. It prevents idle shutdown; lost owners expire before the existing idle policy releases hardware. Lease counts do not replace Core access controls.
- camera/stop returns success=false/busy while analysis, a task lease or recording owns capture. The hardware plane cannot bypass this guard. End the owning task first; task release must preserve another consumer's preview.
- Lab camera single-frame solving shares readiness and ownership. File solving is unchanged. Preparation is reported separately from solver timeout.
- Callers must separate preparation from solve/retry budgets. Old clients can ignore the fields; old servers cannot provide the new guarantee.


### 分析会话所有权与失联恢复 / Analysis ownership and disconnected clients

`analysis/start`接受可选`owner_token`（调用方生成，1–128字符）；控制响应增加
`ownership_supported=true`与可选`error_code`。不同调用方不能接管正在运行的会话：
返回`success=false, error_code=ANALYSIS_BUSY`，保留原会话、参数和结果。

`analysis/stop`接受`session_id`和`owner_token`。受保护会话需要两者同时匹配；
无条件停止、旧会话清理或其他调用方的停止返回`ANALYSIS_NOT_OWNED`。
停止请求完成资源清理后才允许启动下一会话。内部进程退出可强制清理，API不提供强制接管。

调用方正常轮询`GET analysis/result?owner_token=...`即可续期，建议间隔不超过15秒。
只有匹配的调用方续期有效，旁观者读取不续期；约60秒未续期则自动停止并释放相机。
准备曝光阶段也要续期。关闭页面、进程崩溃或开始响应丢失不会永久占用分析。

旧客户端可继续启动、停止无主会话，但不能停止受保护会话；新集成应使用本契约。
开发者实时分析与Core共享同一个协调器。结果的`session_id`始终来自实际分析，
即使会话由开发者入口创建也不返回另一份旧Core身份。

The optional caller-generated `owner_token` protects one analysis. A different
caller receives `success=false` / `ANALYSIS_BUSY`; parameters and frames remain
unchanged. Protected cleanup requires both `session_id` and `owner_token`, with
`ANALYSIS_NOT_OWNED` on mismatch. Old cleanup cannot stop a new task. Cleanup
finishes before another start acquires the resource. Only internal shutdown can
force cleanup; the API has no force-takeover operation.

Poll `GET analysis/result?owner_token=...` at most 15 seconds apart, including
camera preparation, to renew the roughly 60-second ownership timeout. Other
readers never renew it. A disconnected/crashed caller releases capture on expiry.
Legacy unowned sessions remain compatible but cannot control protected sessions.
Core and developer realtime routes share this coordinator and actual session ID.
