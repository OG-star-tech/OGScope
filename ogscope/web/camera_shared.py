"""
统一相机管理与共享帧总线 / Unified camera manager and shared frame bus.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from threading import Lock
from typing import Any, Callable

from ogscope.config import get_settings
from ogscope.domain.camera.encoding import (
    EncodedImage,
    OpenCVEncoder,
    create_preview_encoder,
)
from ogscope.domain.camera.readiness import CaptureReadiness

# 仅缓存少量压缩质量变体，不增加常驻 RAW / Bound compressed variants without retaining RAW.
_STREAM_JPEG_VARIANT_LIMIT = 4
_STREAM_JPEG_VARIANT_BYTE_LIMIT = 1024 * 1024


@dataclass(slots=True)
class SharedFrame:
    """共享帧快照 / Shared frame snapshot."""

    frame_id: int
    timestamp: float
    raw_frame: Any | None
    jpeg_frame: bytes | None
    width: int
    height: int
    source_format: str = "RGB888"


@dataclass(frozen=True, slots=True)
class CapturedFrame:
    """Pixel identity travels with its timing, before encoding / 图像与采集身份、时间绑定，早于编码。"""

    frame: Any
    sequence: int
    timestamp: float
    monotonic: float
    epoch: int


class CameraManager:
    """全局单相机控制器（控制面+数据面）/ Global single-camera controller."""

    def __init__(self) -> None:
        self._camera = None
        self.analysis_readiness = CaptureReadiness()
        self._operation_leases: dict[str, float] = {}
        self._lease_expiry_task: asyncio.Task | None = None
        self._control_lock = asyncio.Lock()
        self._read_lock = Lock()
        # 预览和分析读帧固定在线程中，避免相机图像缓存散落到默认线程池。
        # Pin preview and analysis reads to one worker instead of scattering native image caches.
        self._capture_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="camera-capture"
        )
        self._frame_lock = Lock()
        self._grabber_task: asyncio.Task | None = None
        self._inflight_read_future: asyncio.Future | None = None
        self._inflight_encode_future: asyncio.Future | None = None
        self._idle_shutdown_task: asyncio.Task | None = None
        self._idle_stop_in_progress = False
        self._frame_id = 0
        self._capture_sequence = 0
        self._capture_epoch = 0
        self._reset_pending = 0
        self._latest_raw_capture: CapturedFrame | None = None
        self._last_frame_duration_s = 0.0
        self._latest_raw = None
        self._latest_jpeg: bytes | None = None
        self._latest_ts = 0.0
        self._latest_w = 0
        self._latest_h = 0
        self._stream_jpeg_variants: dict[tuple[int, int], bytes] = {}
        self._stream_jpeg_tasks: dict[tuple[int, int], asyncio.Task] = {}
        self._runtime_overrides: dict[str, Any] = {}
        settings = get_settings()
        self._jpeg_quality = int(settings.preview_jpeg_quality)
        self._preview_encoder = create_preview_encoder(
            getattr(settings, "preview_encoder", "auto"),
            hardware_device=getattr(settings, "preview_hardware_encoder_device", ""),
        )
        self._preview_encoder_requested = getattr(settings, "preview_encoder", "auto")
        self._preview_pipeline_enabled = bool(
            getattr(settings, "preview_pipeline_enabled", False)
        )
        self._last_jpeg_encoder = getattr(self._preview_encoder, "name", "opencv")
        self._last_jpeg_source_format = "RGB888"
        self._jpeg_encode_failures = 0
        self._target_fps = max(1, int(settings.shared_preview_fps))
        self._probe_timeout_sec = max(0.5, float(settings.camera_probe_timeout_sec))
        self._capture_timeout_sec = max(0.5, float(settings.camera_capture_timeout_sec))
        self._grabber_drain_timeout_sec = self._capture_timeout_sec + 1.0
        # 停止预算必须覆盖仍在收敛的最长抓帧，否则一次正常的 1 秒 AE 首帧超时
        # 会把 libcamera 留在不可回收状态。 / Stop must outlive an in-flight
        # long-AE convergence frame or a recoverable startup becomes unrecoverable.
        self._stop_timeout_sec = max(4.0, self._capture_timeout_sec + 2.0)
        self._close_timeout_sec = 2.5
        self._stale_timeout_sec = max(
            0.5, float(settings.camera_frame_stale_timeout_sec)
        )
        self._idle_shutdown_sec = max(0.0, float(settings.camera_idle_shutdown_sec))
        self._max_grab_failures = max(1, int(settings.camera_grab_failures_offline))
        self._health_error: str | None = None
        self._restart_required = False
        self._consecutive_grab_failures = 0
        self._stream_started_at = 0.0
        self._last_capture_success_mono = 0.0
        self._has_successful_capture = False
        self._preview_consumers = 0
        self._analysis_consumers = 0
        self._recording_consumers = 0
        self._capture_timestamps: deque[float] = deque(maxlen=120)
        self._jpeg_timestamps: deque[float] = deque(maxlen=120)
        self._jpeg_encode_ms: deque[float] = deque(maxlen=60)
        self._camera_read_ms: deque[float] = deque(maxlen=60)
        self._jpeg_variant_encode_ms: deque[float] = deque(maxlen=60)
        self._jpeg_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="ogscope-jpeg"
        )
        # 是否常驻 raw 帧缓存；默认关闭以降低内存占用（分析路径可同步抓帧）
        # Whether to retain raw frame cache; default off to reduce RAM (analysis can sync-grab).
        self._keep_raw_cache = bool(settings.keep_raw_cache)
        self._logger = logging.getLogger(__name__)

    @property
    def preview_jpeg_quality(self) -> int:
        """共享抓帧 JPEG 质量（与缓存一致）/ Shared grabber JPEG quality (matches cache)."""
        return int(self._jpeg_quality)

    @property
    def preview_target_fps(self) -> int:
        """共享预览目标帧率 / Shared preview target FPS."""
        return int(self._target_fps)

    def _build_base_config(self) -> dict[str, Any]:
        from ogscope.config import get_settings

        settings = get_settings()
        base = {
            # Picamera2/libcamera 是默认产品路径；V4L2 RAW 必须显式启用。
            # Picamera2/libcamera remains the default; V4L2 RAW requires opt-in.
            "type": settings.camera_type,
            "device": settings.camera_device,
            "v4l2_sensor_subdev": settings.camera_v4l2_sensor_subdev,
            "v4l2_media_device": settings.camera_v4l2_media_device,
            "v4l2_configure_media_pipeline": (
                settings.camera_v4l2_configure_media_pipeline
            ),
            "v4l2_sensor_auto_detect": settings.camera_v4l2_sensor_auto_detect,
            "v4l2_sensor_entity": settings.camera_v4l2_sensor_entity,
            "v4l2_receiver_entity": settings.camera_v4l2_receiver_entity,
            "v4l2_sensor_pad": settings.camera_v4l2_sensor_pad,
            "v4l2_receiver_sink_pad": settings.camera_v4l2_receiver_sink_pad,
            "v4l2_receiver_source_pad": settings.camera_v4l2_receiver_source_pad,
            "v4l2_media_bus_format": settings.camera_v4l2_media_bus_format,
            "v4l2_pixel_format": settings.camera_v4l2_pixel_format,
            "v4l2_bit_depth": settings.camera_v4l2_bit_depth,
            "v4l2_black_level": settings.camera_v4l2_black_level,
            "v4l2_white_level": settings.camera_v4l2_white_level,
            "v4l2_bayer_pattern": settings.camera_v4l2_bayer_pattern,
            "v4l2_gamma": settings.camera_v4l2_gamma,
            "v4l2_temporal_nr_alpha": getattr(
                settings, "camera_v4l2_temporal_nr_alpha", 1.0
            ),
            "v4l2_temporal_nr_seconds": settings.camera_v4l2_temporal_nr_seconds,
            "v4l2_temporal_nr_max_frames": (
                settings.camera_v4l2_temporal_nr_max_frames
            ),
            "v4l2_active_width": settings.camera_v4l2_active_width,
            "v4l2_active_height": settings.camera_v4l2_active_height,
            "v4l2_line_duration_us": settings.camera_v4l2_line_duration_us,
            "v4l2_gain_db_per_step": settings.camera_v4l2_gain_db_per_step,
            "v4l2_auto_gain_max": settings.camera_v4l2_auto_gain_max,
            "v4l2_ae_max_step_stops": settings.camera_v4l2_ae_max_step_stops,
            "v4l2_ae_target_background": (settings.camera_v4l2_ae_target_background),
            "v4l2_ae_target_highlight": settings.camera_v4l2_ae_target_highlight,
            "v4l2_ae_highlight_percentile": (
                settings.camera_v4l2_ae_highlight_percentile
            ),
            "v4l2_ae_trace_enabled": settings.camera_v4l2_ae_trace_enabled,
            "v4l2_ae_trace_dir": str(
                settings.camera_v4l2_ae_trace_dir
                or (settings.data_dir / "camera-ae-traces")
            ),
            "v4l2_ae_trace_max_events": settings.camera_v4l2_ae_trace_max_events,
            "v4l2_ae_trace_raw_sample_interval": (
                settings.camera_v4l2_ae_trace_raw_sample_interval
            ),
            "v4l2_ae_trace_max_raw_samples": (
                settings.camera_v4l2_ae_trace_max_raw_samples
            ),
            "v4l2_ae_trace_raw_max_side": (settings.camera_v4l2_ae_trace_raw_max_side),
            "width": settings.camera_width,
            "height": settings.camera_height,
            "fps": max(1, int(getattr(settings, "camera_fps", 5) or 5)),
            "exposure_us": settings.camera_exposure,
            "analogue_gain": settings.camera_gain,
            "auto_exposure": True,
            "ae_polar_preset": settings.camera_ae_polar_preset,
            "ae_exposure_value": settings.camera_ae_exposure_value,
            "ae_aggressive_enabled": settings.camera_ae_aggressive_enabled,
            "tuning_file": (
                str(settings.camera_tuning_file)
                if getattr(settings, "camera_tuning_file", None)
                else None
            ),
            "auto_exposure_max_us": getattr(
                settings, "camera_auto_exposure_max_us", 3_000_000
            ),
            "capture_timeout_sec": self._capture_timeout_sec,
            "ae_flicker_mode": getattr(settings, "camera_ae_flicker_mode", "off"),
            "noise_reduction_mode": getattr(
                settings, "camera_noise_reduction_mode", "fast"
            ),
            "lores_enabled": bool(getattr(settings, "camera_lores_enabled", True)),
            "lores_width": int(getattr(settings, "camera_lores_width", 320)),
            "lores_height": int(getattr(settings, "camera_lores_height", 240)),
            "lores_format": getattr(settings, "camera_lores_format", "YUV420"),
            "rotation": settings.camera_rotation,
            "hardware_transform": settings.camera_hardware_transform,
            "v4l2_processing": settings.camera_v4l2_processing,
            "v4l2_isp_input_device": settings.camera_v4l2_isp_input_device,
            "v4l2_isp_output_device": settings.camera_v4l2_isp_output_device,
            "v4l2_isp_timeout_sec": settings.camera_v4l2_isp_timeout_sec,
            "flip_horizontal": bool(getattr(settings, "camera_flip_horizontal", False)),
            "flip_vertical": bool(getattr(settings, "camera_flip_vertical", False)),
            "sampling_mode": getattr(settings, "camera_sampling_mode", "native"),
            "noise_reduction": 1,
            "white_balance_mode": getattr(
                settings, "camera_white_balance_mode", "auto"
            ),
            "white_balance_gain_r": getattr(
                settings, "camera_white_balance_gain_r", 1.0
            ),
            "white_balance_gain_b": getattr(
                settings, "camera_white_balance_gain_b", 1.0
            ),
            "contrast": 1.0,
            "brightness": 0.0,
            "saturation": 1.0,
            "sharpness": 1.0,
            "night_mode": bool(getattr(settings, "camera_night_mode", False)),
            "color_mode": getattr(settings, "camera_color_mode", "mono"),
            "v4l2_row_correction": bool(
                getattr(settings, "camera_v4l2_row_correction", True)
            ),
            "v4l2_black_level_probe": bool(
                getattr(settings, "camera_v4l2_black_level_probe", True)
            ),
        }
        return {**base, **self._runtime_overrides}

    def _create_camera_sync(self):
        from ogscope.platform.hardware.camera import create_camera

        config = self._build_base_config()
        camera = create_camera(config)
        if camera and camera.initialize():
            return camera
        if camera and getattr(camera, "requires_service_restart", False):
            self._mark_restart_required(
                "ISP 资源未能安全关闭，需重启服务 / ISP cleanup failed; service restart required"
            )
        return None

    def _encode_preview_jpeg_sync(
        self, frame, *, quality: int | None = None, source_format: str | None = None
    ) -> EncodedImage | None:
        source_format = source_format or str(
            getattr(self._camera, "output_pixel_format", None)
            or getattr(self._camera, "pixel_format", None)
            or "RGB888"
        )
        jpeg_quality = int(self._jpeg_quality if quality is None else quality)
        try:
            encoded = self._preview_encoder.encode_jpeg(
                frame, quality=jpeg_quality, source_format=source_format
            )
            if encoded is not None:
                return encoded
        except Exception as exc:
            self._logger.debug("预览编码失败 / Preview encode failed: %s", exc)
        # TurboJPEG 或首选编码器异常时，当前帧回退 OpenCV；下次仍保留首选项便于热安装后生效
        # Fall back to OpenCV for this frame if the preferred encoder fails.
        try:
            return OpenCVEncoder().encode_jpeg(
                frame, quality=jpeg_quality, source_format=source_format
            )
        except Exception as exc:
            self._logger.debug(
                "OpenCV 回退编码失败 / OpenCV fallback encode failed: %s", exc
            )
            return None

    def _read_frame_sync(self):
        with self._read_lock:
            if self._camera is None or not getattr(self._camera, "is_capturing", False):
                return None
            read_started = time.perf_counter()
            try:
                frame = self._camera.get_video_frame()
            finally:
                with self._frame_lock:
                    self._camera_read_ms.append(
                        (time.perf_counter() - read_started) * 1000.0
                    )
            if frame is not None:
                now = time.monotonic()
                self._capture_sequence += 1
                self._last_capture_success_mono = now
                self._has_successful_capture = True
                self._capture_timestamps.append(now)
                try:
                    info = self._camera.get_camera_info()
                except (
                    Exception
                ):  # Readiness can fall back to fresh frames / 就绪判断可降级为新帧证据。
                    info = {}
                duration = info.get("frame_duration_us") or info.get("exposure_us") or 0
                if isinstance(duration, (int, float)) and 0 < duration <= 60_000_000:
                    self._last_frame_duration_s = duration / 1_000_000
                self.analysis_readiness.observe(self._capture_sequence, info)
            return frame

    def _camera_is_fresh(self) -> bool:
        """判断运行中的相机是否仍有新鲜帧 / Check whether a running camera is still fresh."""
        if self._restart_required:
            return False
        if self._camera is None or not getattr(self._camera, "is_capturing", False):
            return False
        if self._last_capture_success_mono <= 0:
            return False
        return (
            time.monotonic() - self._last_capture_success_mono
        ) <= self._stale_timeout_sec

    def _has_consumers(self) -> bool:
        return (
            len(self._operation_leases)
            + self._preview_consumers
            + self._analysis_consumers
            + self._recording_consumers
        ) > 0

    def _cancel_idle_shutdown(self) -> None:
        # Hardware shutdown already owns the lock; let it finish before reopening.
        # 硬件关闭已取得锁时，让它完成后再重新开启，不能在释放资源中途取消。
        if self._idle_stop_in_progress:
            return
        task = self._idle_shutdown_task
        if task is not None and not task.done():
            task.cancel()
        self._idle_shutdown_task = None

    async def ensure_started(self, *, start_grabber: bool = False) -> None:
        """确保单相机进入采集并启动共享帧抓取 / Ensure capture and shared frame grabber."""
        self._cancel_idle_shutdown()
        if self._restart_required:
            raise RuntimeError(
                self._health_error
                or "相机需要重启服务后恢复 / Camera service restart required"
            )
        if self._camera_is_fresh():
            if start_grabber:
                async with self._control_lock:
                    await self._ensure_grabber_locked()
            self._schedule_idle_shutdown()
            return
        async with self._control_lock:
            if self._restart_required:
                raise RuntimeError(
                    self._health_error
                    or "相机需要重启服务后恢复 / Camera service restart required"
                )
            if self._camera_is_fresh():
                if start_grabber:
                    await self._ensure_grabber_locked()
                self._schedule_idle_shutdown()
                return
            if self._camera is None:
                self._health_error = None
                self._restart_required = False
                self._has_successful_capture = False
                self._camera = await asyncio.to_thread(self._create_camera_sync)
                if self._camera is None:
                    self._health_error = "相机初始化失败 / Camera init failed"
                    raise RuntimeError(self._health_error)
            if not getattr(self._camera, "is_capturing", False):
                self.analysis_readiness.reset()
                ok = await asyncio.to_thread(self._camera.start_capture)
                if not ok:
                    await self._invalidate_camera_locked(
                        "相机启动失败 / Camera start failed"
                    )
                    raise RuntimeError(self._health_error or "相机启动失败")
                self._stream_started_at = time.time()
            # Long 切换可能跳过临时手动帧；启动探测须覆盖驱动的长曝光等待预算。
            # Long transitions discard temporary manual frames; startup must allow the driver's frame budget.
            probe_budget = max(
                self._probe_timeout_sec,
                float(
                    getattr(
                        self._camera, "capture_timeout_sec", self._probe_timeout_sec
                    )
                ),
            )
            probe_ok = await asyncio.to_thread(
                self._probe_stream_health_sync, probe_budget
            )
            if not probe_ok:
                await self._invalidate_camera_locked(
                    "相机无有效帧 / Camera produces no frames"
                )
                raise RuntimeError(self._health_error or "相机无有效帧")
            self._health_error = None
            self._consecutive_grab_failures = 0
            if start_grabber:
                await self._ensure_grabber_locked()
        self._schedule_idle_shutdown()

    async def acquire_preview_consumer(self) -> None:
        """注册预览消费者并启动共享编码 / Register a preview consumer."""
        self._preview_consumers += 1
        try:
            await self.ensure_started(start_grabber=True)
        except (Exception, asyncio.CancelledError):
            self._preview_consumers = max(0, self._preview_consumers - 1)
            raise

    async def release_preview_consumer(self) -> None:
        """释放预览消费者；最后一路离开时停止JPEG流水线 / Release preview consumer."""
        self._preview_consumers = max(0, self._preview_consumers - 1)
        if self._preview_consumers == 0:
            async with self._control_lock:
                await self._stop_grabber_locked()
                with self._frame_lock:
                    self._latest_jpeg = None
            self._schedule_idle_shutdown()

    async def acquire_analysis_consumer(self) -> None:
        """分析会话持有相机，直到结束 / Hold the camera for the analysis session."""
        self._analysis_consumers += 1
        try:
            await self.ensure_started()
        except (Exception, asyncio.CancelledError):
            self._analysis_consumers = max(0, self._analysis_consumers - 1)
            self._schedule_idle_shutdown()
            raise

    async def release_analysis_consumer(self) -> None:
        """结束分析后开始热驻留计时 / Start warm-idle timing after analysis ends."""
        self._analysis_consumers = max(0, self._analysis_consumers - 1)
        self._schedule_idle_shutdown()

    async def acquire_recording_consumer(self) -> None:
        """注册录像消费者 / Register a recording consumer."""
        self._recording_consumers += 1
        try:
            await self.ensure_started()
        except (Exception, asyncio.CancelledError):
            self._recording_consumers = max(0, self._recording_consumers - 1)
            raise

    async def release_recording_consumer(self) -> None:
        """释放录像消费者 / Release a recording consumer."""
        self._recording_consumers = max(0, self._recording_consumers - 1)
        self._schedule_idle_shutdown()

    def update_operation_lease(
        self,
        *,
        lease_id: str | None = None,
        release: bool = False,
        ttl_seconds: float = 60.0,
    ) -> dict[str, Any]:
        """Bound task ownership without opening a fake preview / 用有界任务占用替代假预览保活。"""
        now = time.monotonic()
        if release:
            self._operation_leases.pop(lease_id or "", None)
            if not self._operation_leases and self._lease_expiry_task is not None:
                self._lease_expiry_task.cancel()
                self._lease_expiry_task = None
            self._schedule_idle_shutdown()
            return {"success": True, "released": True}
        if lease_id:
            if self._operation_leases.get(lease_id, 0) <= now:
                self._operation_leases.pop(lease_id, None)
                self._schedule_idle_shutdown()
                return {"success": False, "error": "camera_lease_expired"}
        else:
            if len(self._operation_leases) >= 8:
                return {"success": False, "error": "camera_lease_limit"}
            lease_id = uuid.uuid4().hex
        ttl = max(10.0, min(120.0, float(ttl_seconds)))
        self._operation_leases[lease_id] = now + ttl
        self._cancel_idle_shutdown()
        if self._lease_expiry_task is None or self._lease_expiry_task.done():
            self._lease_expiry_task = asyncio.create_task(
                self._expire_operation_leases()
            )
        return {"success": True, "lease_id": lease_id, "ttl_seconds": ttl}

    async def _expire_operation_leases(self) -> None:
        """A disconnected owner cannot keep hardware awake forever / 失联持有者不能永久阻止休眠。"""
        try:
            while self._operation_leases:
                await asyncio.sleep(
                    max(0.01, min(self._operation_leases.values()) - time.monotonic())
                )
                now = time.monotonic()
                self._operation_leases = {
                    key: expiry
                    for key, expiry in self._operation_leases.items()
                    if expiry > now
                }
                self._schedule_idle_shutdown()
        finally:
            if self._lease_expiry_task is asyncio.current_task():
                self._lease_expiry_task = None

    def lifecycle_status(self) -> dict[str, Any]:
        """Expose ownership and readiness separately / 分别报告占用与分析就绪。"""
        phase = (
            "sleeping"
            if self._camera is None
            else "active" if self._has_consumers() else "warm_idle"
        )
        return {
            "phase": phase,
            "idle_shutdown_seconds": self._idle_shutdown_sec,
            "preview_consumers": self._preview_consumers,
            "analysis_consumers": self._analysis_consumers,
            "recording_consumers": self._recording_consumers,
            "operation_consumers": len(self._operation_leases),
            "analysis_readiness": self.analysis_readiness.snapshot(),
        }

    def _schedule_idle_shutdown(self) -> None:
        if self._has_consumers():
            return
        self._cancel_idle_shutdown()
        self._idle_shutdown_task = asyncio.create_task(
            self._idle_shutdown_after_delay()
        )

    async def _idle_shutdown_after_delay(self) -> None:
        """热驻留结束后释放相机 / Release camera after the warm-idle period."""
        try:
            if self._idle_shutdown_sec > 0:
                await asyncio.sleep(self._idle_shutdown_sec)
            if not self._has_consumers():
                await self.stop()
        except asyncio.CancelledError:
            raise
        finally:
            if asyncio.current_task() is self._idle_shutdown_task:
                self._idle_shutdown_task = None

    async def stop(self, *, force: bool = False) -> None:
        """停止相机采集 / Stop camera capture."""
        current = asyncio.current_task()
        if self._idle_shutdown_task is not current:
            self._cancel_idle_shutdown()
        acquired = False
        try:
            await asyncio.wait_for(self._control_lock.acquire(), timeout=2.0)
            acquired = True
        except asyncio.TimeoutError:
            self._logger.warning(
                "等待相机控制锁超时，跳过优雅停机 / Timed out waiting camera lock, skip graceful stop"
            )
            return
        try:
            # Recheck under the lifecycle lock: a new consumer may have arrived.
            # 在生命周期锁内复核，避免空闲关闭与新消费者启动竞争。
            if current is self._idle_shutdown_task and self._has_consumers():
                return
            if not force and (
                self._analysis_consumers
                or self._operation_leases
                or self._recording_consumers
            ):
                raise RuntimeError("Camera is in use / 相机仍被分析、校准或录像占用")
            self._idle_stop_in_progress = current is self._idle_shutdown_task
            if not await self._stop_grabber_locked():
                return
            if self._camera is None:
                self._restart_required = False
                return
            stop_ok, stop_timed_out = await self._run_lifecycle_step_locked(
                "stop", self._safe_stop_capture_sync, self._stop_timeout_sec
            )
            if stop_timed_out:
                return
            if not stop_ok:
                self._mark_restart_required(
                    "相机采集未能安全停止，需要重启服务 / "
                    "Camera capture did not stop safely; service restart required"
                )
                return
            close_ok, close_timed_out = await self._run_lifecycle_step_locked(
                "close", self._safe_close_camera_sync, self._close_timeout_sec
            )
            if close_timed_out or not close_ok:
                self._mark_restart_required(
                    "相机资源未能安全关闭，需要重启服务 / "
                    "Camera resources did not close safely; service restart required"
                )
                return
            self._clear_camera_state_locked(health_error=None)
        finally:
            self._idle_stop_in_progress = False
            if acquired:
                self._control_lock.release()

    def _safe_stop_capture_sync(self) -> bool:
        camera = self._camera
        if camera is None:
            return True
        if not getattr(camera, "is_capturing", False):
            return True
        try:
            return bool(camera.stop_capture())
        except Exception as e:
            self._logger.warning(
                "停止相机捕获异常 / Failed to stop camera capture: %s", e
            )
            return False

    def _safe_close_camera_sync(self) -> bool:
        camera = self._camera
        if camera is None:
            return True
        try:
            # 驱动级 close() 负责释放 V4L2 fd；Picamera2 继续兼容内部对象关闭。
            # Driver-level close() releases V4L2 fds; Picamera2 keeps its inner close path.
            close_driver = getattr(camera, "close", None)
            if callable(close_driver):
                return close_driver() is not False
            inner_camera = getattr(camera, "camera", None)
            if inner_camera is not None and hasattr(inner_camera, "close"):
                inner_camera.close()
            return True
        except Exception as e:
            self._logger.warning("关闭相机资源异常 / Failed to close camera: %s", e)
            return False

    @property
    def restart_required(self) -> bool:
        """相机故障只能靠重启服务恢复 / The camera fault needs a service restart."""
        return self._restart_required

    def restart_service(self, *, delay_sec: float = 0.5) -> None:
        """重启服务以恢复相机：稍后以非零状态退出，systemd 重新启动 / Restart the
        service to recover the camera: exit non-zero shortly, and systemd starts it
        again (``Restart=on-failure``).

        只在显式启动相机（重试）时调用，预览的自动重连不会触发。卡住的读帧线程可能
        阻止正常退出，因此直接 ``os._exit``；内核随进程回收 V4L2 句柄。
        Called only for an explicit camera start (a retry), never by a preview's
        automatic reconnect. A stuck read worker could hold up a graceful exit, so
        ``os._exit``; the kernel releases the V4L2 handles with the process.
        """
        self._logger.critical(
            "camera_service_restart reason=%s",
            self._health_error or "camera restart required",
        )
        asyncio.get_running_loop().call_later(delay_sec, os._exit, 75)

    def _mark_restart_required(self, reason: str) -> None:
        """标记不可在进程内恢复的相机故障 / Mark a camera fault unsafe for in-process recovery."""
        self._restart_required = True
        self._health_error = reason
        self._logger.critical("camera_restart_required reason=%s", reason)

    def _clear_camera_state_locked(self, *, health_error: str | None) -> None:
        """清除已确认释放的相机状态 / Clear camera state only after confirmed release."""
        self._camera = None
        self.analysis_readiness.reset()
        self._restart_required = False
        self._health_error = health_error
        self._consecutive_grab_failures = 0
        self._stream_started_at = 0.0
        self._last_capture_success_mono = 0.0
        self._has_successful_capture = False
        with self._frame_lock:
            self._capture_epoch += 1
            self._latest_raw_capture = None
            self._latest_raw = None
            self._latest_jpeg = None
            self._stream_jpeg_variants.clear()
            self._latest_ts = 0.0
            self._latest_w = 0
            self._latest_h = 0

    async def _run_lifecycle_step_locked(
        self,
        operation_name: str,
        fn: Callable[[], bool],
        timeout_sec: float,
    ) -> tuple[bool, bool]:
        """在读锁内限时执行生命周期步骤 / Run a bounded lifecycle step under the read lock."""
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(self._call_with_read_lock, fn),
                timeout=max(0.05, float(timeout_sec)),
            )
            return bool(result), False
        except asyncio.TimeoutError:
            self._mark_restart_required(
                f"相机{operation_name}超时，需要重启服务 / "
                f"Camera {operation_name} timed out; service restart required"
            )
            return False, True

    async def pause_grabber(self) -> None:
        """暂停共享抓帧任务（保留采集）/ Pause shared frame grabber only."""
        async with self._control_lock:
            await self._stop_grabber_locked()

    async def resume_grabber(self) -> None:
        """恢复共享抓帧任务 / Resume shared frame grabber."""
        async with self._control_lock:
            if self._camera is not None and getattr(
                self._camera, "is_capturing", False
            ):
                await self._ensure_grabber_locked()

    def _call_with_read_lock(self, fn: Callable[[], Any]) -> Any:
        """在读锁下执行阻塞操作，避免与抓帧并发 / Run blocking op under read lock."""
        with self._read_lock:
            return fn()

    async def reconfigure_camera(
        self,
        operation_name: str,
        fn: Callable[[], Any],
        *,
        timeout_sec: float = 10.0,
    ) -> Any:
        """受控重配置：同一临界区内停抓帧->改参->恢复 / Controlled reconfigure."""
        async with self._control_lock:
            t0 = time.time()
            if not await self._stop_grabber_locked():
                raise RuntimeError(
                    self._health_error
                    or "相机抓帧任务未能停止 / Camera grabber did not stop"
                )
            try:
                result = await asyncio.wait_for(
                    asyncio.to_thread(self._call_with_read_lock, fn),
                    timeout=timeout_sec,
                )
                return result
            except asyncio.TimeoutError:
                self._mark_restart_required(
                    f"相机重配置超时（{operation_name}），需要重启服务 / "
                    f"Camera reconfiguration timed out ({operation_name}); service restart required"
                )
                raise
            finally:
                if (
                    not self._restart_required
                    and self._camera is not None
                    and getattr(self._camera, "is_capturing", False)
                ):
                    await self._ensure_grabber_locked()
                self._logger.info(
                    "camera_reconfigure_done op=%s cost_ms=%.2f",
                    operation_name,
                    (time.time() - t0) * 1000.0,
                )

    def _probe_stream_health_sync(self, timeout_sec: float) -> bool:
        """启动后探测是否能读到至少一帧 / Probe at least one frame after start."""
        deadline = time.time() + max(0.1, float(timeout_sec))
        while time.time() < deadline:
            # 健康探测也复用读帧工作线程 / Health probes reuse the capture worker too.
            frame = self._capture_executor.submit(self._read_frame_sync).result()
            if frame is not None:
                return True
            time.sleep(0.05)
        return False

    async def _invalidate_camera_locked(self, reason: str) -> None:
        """标记相机离线并释放资源（需持有控制锁）/ Mark camera offline and release resources."""
        self._health_error = reason
        current = asyncio.current_task()
        if self._grabber_task and self._grabber_task is not current:
            if not await self._stop_grabber_locked():
                return
        elif self._grabber_task is current:
            self._grabber_task = None
            # 当前循环不能等待自身，但必须收回预读帧再关闭相机。
            # The loop cannot await itself, but must drain prefetched reads before closing the camera.
            if not await self._drain_preview_workers_locked():
                return
        _, stop_timed_out = await self._run_lifecycle_step_locked(
            "stop", self._safe_stop_capture_sync, self._stop_timeout_sec
        )
        if stop_timed_out:
            return
        close_ok, close_timed_out = await self._run_lifecycle_step_locked(
            "close", self._safe_close_camera_sync, self._close_timeout_sec
        )
        if close_timed_out or not close_ok:
            self._mark_restart_required(
                "相机失效后资源未能安全关闭，需要重启服务 / "
                "Camera invalidation could not release resources; service restart required"
            )
            return
        self._clear_camera_state_locked(health_error=reason)

    async def _ensure_grabber_locked(self) -> None:
        if self._grabber_task and not self._grabber_task.done():
            return
        self._grabber_task = asyncio.create_task(self._grabber_loop())

    async def _stop_grabber_locked(self) -> bool:
        if not self._grabber_task:
            return await self._drain_preview_workers_locked()
        task = self._grabber_task
        if task is asyncio.current_task():
            self._grabber_task = None
            return await self._drain_preview_workers_locked()
        task.cancel()
        try:
            await asyncio.wait_for(task, timeout=2.0)
        except asyncio.CancelledError:
            # 抓帧任务被取消属于正常停止流程，不应向上抛出
            # Task cancellation is expected during graceful stop.
            pass
        except Exception:
            pass
        drained = await self._drain_preview_workers_locked()
        self._grabber_task = None
        return drained

    async def _drain_preview_workers_locked(self) -> bool:
        """关闭原生资源前收回所有工作线程 / Drain every worker before closing native resources."""
        inflight = self._inflight_read_future
        if inflight is not None and not inflight.done():
            # 读帧可能仍在等待一帧结算后的新帧（长曝光时远超排空预算）：让它在当前
            # 这帧之后放弃。/ The read may still be waiting for a frame newer than a
            # settle, far beyond the drain budget at long exposures: let it give up
            # after the frame under way.
            abort_read = getattr(self._camera, "abort_read", None)
            if callable(abort_read):
                abort_read()
            try:
                # shield 防止 wait_for 取消仍在工作线程中收尾的读请求。
                # shield keeps wait_for from cancelling the read that is draining in a worker thread.
                await asyncio.wait_for(
                    asyncio.shield(inflight), timeout=self._grabber_drain_timeout_sec
                )
            except asyncio.TimeoutError:
                self._mark_restart_required(
                    "相机抓帧线程未能在超时内退出，需要重启服务 / "
                    "Camera read worker did not drain; service restart required"
                )
                self._grabber_task = None
                return False
            except Exception:
                pass
        if self._inflight_read_future is inflight:
            self._inflight_read_future = None
        encode = self._inflight_encode_future
        if encode is not None and not encode.done():
            try:
                await asyncio.wait_for(
                    asyncio.shield(encode), timeout=self._grabber_drain_timeout_sec
                )
            except asyncio.TimeoutError:
                self._mark_restart_required(
                    "编码线程未能退出 / Encoder worker did not drain"
                )
                self._grabber_task = None
                return False
            except Exception:
                pass
        self._inflight_encode_future = None
        close_encoder = getattr(self._preview_encoder, "close", None)
        if callable(close_encoder):
            # 关闭操作排在已提交编码后面，避免释放使用中的硬件缓冲。
            # Queue close after submitted encodes to avoid freeing buffers still in use.
            closed = asyncio.get_running_loop().run_in_executor(
                self._jpeg_executor, close_encoder
            )
            try:
                await asyncio.wait_for(
                    asyncio.shield(closed), timeout=self._grabber_drain_timeout_sec
                )
            except asyncio.TimeoutError:
                self._mark_restart_required(
                    "硬件编码器关闭超时 / Hardware encoder close timed out"
                )
                self._grabber_task = None
                return False
            except (OSError, BufferError) as exc:
                self._mark_restart_required(
                    f"Hardware encoder close failed / 硬件编码器关闭失败: {exc}"
                )
                self._grabber_task = None
                return False
        self._grabber_task = None
        return True

    def _read_preview_frame_sync(self):
        """在读帧完成时刻取时间，不使用晚到的编码时间 / Timestamp read completion, never delayed encoding completion."""
        with self._frame_lock:
            epoch = self._capture_epoch
        frame = self._read_frame_sync()
        # All reads run on the same capture executor / 所有读帧均使用同一个采集线程。
        return CapturedFrame(
            frame, self._capture_sequence, time.time(), time.monotonic(), epoch
        )

    async def reset_temporal_history(self, camera: Any) -> bool:
        """Invalidate cached/in-flight frames and serialize the driver reset / 失效缓存及在途图像，串行重置驱动。"""
        with self._frame_lock:
            self._capture_epoch += 1
            self._reset_pending += 1
            self._latest_raw = None
            self._latest_raw_capture = None

        def reset() -> bool:
            try:
                hook = getattr(camera, "begin_fresh_capture_epoch", None)
                return bool(hook()) if callable(hook) else False
            finally:
                with self._frame_lock:
                    # Also reject reads queued ahead of the reset / 同时拒绝排在重置前的读帧。
                    self._capture_epoch += 1
                    self._reset_pending -= 1
                    self._latest_raw = None
                    self._latest_raw_capture = None

        return await asyncio.shield(
            asyncio.get_running_loop().run_in_executor(self._capture_executor, reset)
        )

    async def _grabber_loop(self) -> None:
        loop = asyncio.get_running_loop()
        prefetched = None
        try:
            while True:
                interval = 1.0 / float(max(1, self._target_fps))
                t0 = time.time()
                try:
                    read_future = prefetched or loop.run_in_executor(
                        self._capture_executor, self._read_preview_frame_sync
                    )
                    prefetched = None
                    self._inflight_read_future = read_future
                    try:
                        captured = await asyncio.shield(read_future)
                        frame, capture_completed_ts = captured.frame, captured.timestamp
                    finally:
                        if (
                            read_future.done()
                            and self._inflight_read_future is read_future
                        ):
                            self._inflight_read_future = None
                    if frame is not None:
                        # Timestamp the completed sensor read before JPEG work so cached raw
                        # frames retain capture time rather than encoder completion time. /
                        # 在 JPEG 编码前记录传感器读帧完成时刻，避免缓存 raw 帧误用编码完成时间。
                        self._consecutive_grab_failures = 0
                        if self._preview_pipeline_enabled:
                            read_ms = (
                                self._camera_read_ms[-1] if self._camera_read_ms else 0
                            )
                            jpeg_ms = (
                                self._jpeg_encode_ms[-1] if self._jpeg_encode_ms else 0
                            )
                            if read_ms + jpeg_ms >= interval * 1000:
                                # 最多预读一帧，不建立无界队列 / Prefetch at most one frame, never an unbounded queue.
                                prefetched = loop.run_in_executor(
                                    self._capture_executor,
                                    self._read_preview_frame_sync,
                                )
                                self._inflight_read_future = prefetched
                        encode_t0 = time.perf_counter()
                        encode_future = loop.run_in_executor(
                            self._jpeg_executor, self._encode_preview_jpeg_sync, frame
                        )
                        self._inflight_encode_future = encode_future
                        encoded = await asyncio.shield(encode_future)
                        if self._inflight_encode_future is encode_future:
                            self._inflight_encode_future = None
                        encode_ms = (time.perf_counter() - encode_t0) * 1000.0
                        if encoded is None:
                            self._jpeg_encode_failures += 1
                            await asyncio.sleep(max(0.0, interval - (time.time() - t0)))
                            continue
                        jpeg = encoded.data
                        h = int(getattr(frame, "shape", [0, 0])[0] or 0)
                        w = int(getattr(frame, "shape", [0, 0])[1] or 0)
                        with self._frame_lock:
                            self._frame_id += 1
                            # 默认不保留 raw，避免与 JPEG 双份常驻；需要时设 OGSCOPE_KEEP_RAW_CACHE=1
                            # By default do not retain raw to avoid dual large buffers; set env to keep.
                            current_epoch = (
                                captured.epoch == self._capture_epoch
                                and not self._reset_pending
                            )
                            self._latest_raw = (
                                frame
                                if self._keep_raw_cache and current_epoch
                                else None
                            )
                            self._latest_raw_capture = (
                                captured if self._latest_raw is not None else None
                            )
                            self._latest_jpeg = jpeg
                            self._stream_jpeg_variants.clear()
                            self._latest_ts = capture_completed_ts
                            self._latest_w = w
                            self._latest_h = h
                            self._last_jpeg_encoder = encoded.encoder
                            self._last_jpeg_source_format = encoded.source_format
                        now_mono = time.monotonic()
                        self._jpeg_timestamps.append(now_mono)
                        self._jpeg_encode_ms.append(encode_ms)
                    else:
                        self._consecutive_grab_failures += 1
                        if self._consecutive_grab_failures >= self._max_grab_failures:
                            self._logger.warning(
                                "连续抓帧失败，标记相机离线 / Consecutive grab failures, mark camera offline"
                            )
                            async with self._control_lock:
                                await self._invalidate_camera_locked(
                                    "相机数据流中断 / Camera stream lost"
                                )
                            return
                except Exception as e:
                    self._consecutive_grab_failures += 1
                    self._logger.error(f"共享抓帧循环异常 / Shared grabber error: {e}")
                    if self._consecutive_grab_failures >= self._max_grab_failures:
                        async with self._control_lock:
                            await self._invalidate_camera_locked(
                                "相机数据流中断 / Camera stream lost"
                            )
                        return
                spent = time.time() - t0
                await asyncio.sleep(max(0.0, interval - spent))
        except asyncio.CancelledError:
            raise

    def get_camera_instance(self):
        """兼容接口：返回全局相机实例 / Compat accessor for global camera object."""
        return self._camera

    def ensure_camera_instance_sync(self):
        """兼容旧接口：仅返回当前实例，不再在锁外触发初始化 / Compat: return existing camera only."""
        return self._camera

    def attach_camera_instance(self, camera: Any) -> None:
        """注入现有相机实例（测试/兼容）/ Attach existing camera instance (tests/compat)."""
        self._camera = camera
        self._restart_required = False
        self._health_error = None

    async def status(self) -> dict[str, Any]:
        cam = self._camera
        configured_backend = self._build_base_config()["type"]
        if cam is None:
            return {
                "connected": False,
                "streaming": False,
                "error": self._health_error or "相机未初始化 / Camera not initialized",
                "restart_required": bool(self._restart_required),
                "configured_backend": configured_backend,
                "runtime_overrides": self._runtime_overrides,
            }
        initialized = bool(getattr(cam, "is_initialized", False))
        capturing = bool(getattr(cam, "is_capturing", False))
        # 空闲相机不会持续抓帧；一次成功探测即可证明流已建立，实际使用时 ensure_started 会再次探测。
        # Idle cameras do not grab continuously; one successful probe proves stream setup,
        # while ensure_started re-probes before the next real consumer uses it.
        has_successful_capture = self._has_successful_capture
        within_grace = (
            self._stream_started_at > 0
            and (time.time() - self._stream_started_at) <= self._probe_timeout_sec
        )
        offline = (
            self._restart_required
            or bool(self._health_error)
            or self._consecutive_grab_failures >= self._max_grab_failures
            or (capturing and not has_successful_capture and not within_grace)
        )
        if offline:
            reason = self._health_error
            if not reason:
                if self._consecutive_grab_failures >= self._max_grab_failures:
                    reason = "相机数据流中断 / Camera stream lost"
                else:
                    reason = "相机无有效帧 / Camera produces no frames"
            return {
                "connected": False,
                "streaming": False,
                "error": reason,
                "restart_required": bool(self._restart_required),
                "configured_backend": configured_backend,
                "runtime_overrides": self._runtime_overrides,
            }
        info = await asyncio.to_thread(cam.get_camera_info)
        return {
            "connected": initialized and capturing,
            "streaming": capturing and (has_successful_capture or within_grace),
            "restart_required": False,
            "info": info,
            "configured_backend": configured_backend,
            "runtime_overrides": self._runtime_overrides,
        }

    async def get_preview_frame(
        self, since_id: int | None = None, wait_timeout_sec: float = 0.8
    ) -> tuple[int, SharedFrame | None]:
        """读取预览帧；如未更新则返回 304 / Get preview frame; return 304 if unchanged."""
        await self.ensure_started(start_grabber=True)
        deadline = time.time() + max(0.0, float(wait_timeout_sec))
        while True:
            with self._frame_lock:
                if self._frame_id > 0 and self._latest_jpeg is not None:
                    if since_id is not None and since_id == self._frame_id:
                        return 304, None
                    snap = SharedFrame(
                        frame_id=self._frame_id,
                        timestamp=self._latest_ts,
                        raw_frame=self._latest_raw,
                        jpeg_frame=self._latest_jpeg,
                        width=self._latest_w,
                        height=self._latest_h,
                        source_format=self._last_jpeg_source_format,
                    )
                    return 200, snap
            if time.time() >= deadline:
                return 503, None
            await asyncio.sleep(0.02)

    async def get_raw_frame(self) -> tuple[Any, int, float]:
        """读取分析帧 / Get frame for analysis."""
        self._analysis_consumers += 1
        try:
            await self.ensure_started()
            with self._frame_lock:
                cached = self._latest_raw_capture
                max_age = max(
                    0.5, 2 / max(1, self._target_fps), 2 * self._last_frame_duration_s
                )
                if (
                    cached is not None
                    and not self._reset_pending
                    and cached.epoch == self._capture_epoch
                    and 0 <= time.monotonic() - cached.monotonic <= max_age
                ):
                    return cached.frame.copy(), cached.sequence, cached.timestamp
            # Preserve identity before another preview read can advance the global counter.
            # 在下一次预览读帧更新全局序号前保留当前图像身份。
            captured = await asyncio.get_running_loop().run_in_executor(
                self._capture_executor, self._read_preview_frame_sync
            )
            with self._frame_lock:
                if (
                    captured.frame is None
                    or self._reset_pending
                    or captured.epoch != self._capture_epoch
                ):
                    raise RuntimeError("No fresh frame available / 尚无新鲜图像")
            return captured.frame, captured.sequence, captured.timestamp

        finally:
            self._analysis_consumers = max(0, self._analysis_consumers - 1)
            self._schedule_idle_shutdown()

    def get_current_capture_sequence(self) -> int:
        """当前抓帧序号，只读、绝不触发新抓帧 / Current capture sequence,
        read-only, never triggers a new capture.

        用于分析会话启动时建立新鲜度基线：get_raw_frame() 在没有常驻 raw
        缓存时（默认）会同步抓一整帧，可能要等到硬件抓帧循环当前正持有的
        那次曝光完成之后再抓一次全新的——曝光越长这个等待就越长，实测能
        把 analysis/start 拖到 8-10 秒以上，超过调用方的读超时，导致反复
        "启动失败又重试"，会话永远撑不到真正解算一帧。后台抓帧循环本来就
        在持续推进这个序号，只读它本身完全不需要等待任何硬件操作。
        Used to establish a freshness baseline when an analysis session
        starts. get_raw_frame() synchronously grabs a whole frame when
        there is no resident raw cache (the default) - it can end up
        waiting for whatever exposure the background grabber loop is
        currently holding, then grabbing another fresh one after that;
        longer exposures make this wait longer, and it was measured to
        stretch analysis/start past 8-10 seconds, past the caller's own
        read timeout, causing repeated start-failed-then-retry cycles that
        never let a session live long enough to actually solve a frame.
        The background grabber loop is already advancing this number on
        its own, so reading it needs no hardware operation at all.
        """
        return self._capture_sequence

    async def get_cached_frame_snapshot(self) -> SharedFrame | None:
        """读取当前缓存帧快照（不触发 ensure）/ Read cached snapshot without ensure."""
        with self._frame_lock:
            if self._frame_id <= 0:
                return None
            return SharedFrame(
                frame_id=self._frame_id,
                timestamp=self._latest_ts,
                raw_frame=self._latest_raw,
                jpeg_frame=self._latest_jpeg,
                width=self._latest_w,
                height=self._latest_h,
                source_format=self._last_jpeg_source_format,
            )

    def _encode_stream_jpeg_sync(self, snap: SharedFrame, quality: int) -> bytes | None:
        """同一帧的 RAW 可用时优先使用，否则转码共享 JPEG；绝不重新抓帧。
        Use the same frame's RAW when retained, otherwise transcode its shared JPEG;
        never read the camera. A higher output quality cannot recover source JPEG detail.
        JPEG 源的细节上限不因提高输出质量而恢复。
        """
        frame = snap.raw_frame
        source_format = snap.source_format
        if frame is None:
            if snap.jpeg_frame is None:
                return None
            import cv2
            import numpy as np

            # 灰度 JPEG 解成单通道再编成灰度，不经三通道 / A grey JPEG decodes to
            # one channel and is encoded grey again, never through three channels.
            frame = cv2.imdecode(
                np.frombuffer(snap.jpeg_frame, dtype=np.uint8), cv2.IMREAD_UNCHANGED
            )
            if frame is None:
                return None
            source_format = "GREY" if frame.ndim == 2 else "BGR888"
        if frame is None:
            return None
        encode_variant = getattr(self._preview_encoder, "encode_variant", None)
        if callable(encode_variant):
            encoded = encode_variant(
                frame, quality=quality, source_format=source_format
            )
        else:
            encoded = self._encode_preview_jpeg_sync(
                frame, quality=quality, source_format=source_format
            )
        return encoded.data if encoded is not None else None

    async def _encode_and_cache_stream_jpeg(
        self, snap: SharedFrame, quality: int
    ) -> bytes | None:
        key = (snap.frame_id, quality)
        try:
            started = time.perf_counter()
            encoded = await asyncio.get_running_loop().run_in_executor(
                self._jpeg_executor, self._encode_stream_jpeg_sync, snap, quality
            )
            self._jpeg_variant_encode_ms.append(
                (time.perf_counter() - started) * 1000.0
            )
            with self._frame_lock:
                if (
                    encoded is not None
                    and len(encoded) <= _STREAM_JPEG_VARIANT_BYTE_LIMIT
                    and snap.frame_id == self._frame_id
                    and snap.jpeg_frame is self._latest_jpeg
                ):
                    while self._stream_jpeg_variants and (
                        len(self._stream_jpeg_variants) >= _STREAM_JPEG_VARIANT_LIMIT
                        or sum(map(len, self._stream_jpeg_variants.values()))
                        + len(encoded)
                        > _STREAM_JPEG_VARIANT_BYTE_LIMIT
                    ):
                        self._stream_jpeg_variants.pop(
                            next(iter(self._stream_jpeg_variants))
                        )
                    self._stream_jpeg_variants[key] = encoded
            return encoded
        except Exception as exc:
            self._logger.debug(
                "共享 JPEG 转码失败 / Shared JPEG transcode failed: %s", exc
            )
            return None
        finally:
            self._stream_jpeg_tasks.pop(key, None)

    async def get_stream_jpeg(self, snap: SharedFrame, quality: int) -> bytes | None:
        """同帧同质量共享一次转码，断连不会取消其他消费者的编码。
        Share one encode per frame/quality; a disconnect cannot cancel another consumer's work.
        """
        quality = max(10, min(100, int(quality)))
        if quality == self.preview_jpeg_quality:
            return snap.jpeg_frame
        key = (snap.frame_id, quality)
        with self._frame_lock:
            encoded = self._stream_jpeg_variants.get(key)
        if encoded is not None:
            return encoded
        task = self._stream_jpeg_tasks.get(key)
        if task is None:
            task = asyncio.create_task(
                self._encode_and_cache_stream_jpeg(snap, quality)
            )
            self._stream_jpeg_tasks[key] = task
        return await asyncio.shield(task)

    @staticmethod
    def encode_frame(
        raw_frame: Any, image_format: str = "jpeg", quality: int = 75
    ) -> bytes | None:
        """将原始帧编码为图像字节 / Encode raw frame to image bytes."""
        try:
            if image_format.lower() == "png":
                return OpenCVEncoder().encode_png(raw_frame, source_format="RGB888")
            encoded = create_preview_encoder("auto").encode_jpeg(
                raw_frame,
                quality=int(max(10, min(100, quality))),
                source_format="RGB888",
            )
            return encoded.data if encoded is not None else None
        except Exception:
            return None

    def update_runtime_overrides(self, updates: dict[str, Any]) -> None:
        """更新运行时覆盖参数（不落盘）/ Update runtime overrides (memory only)."""
        self._runtime_overrides.update(updates)

    def set_preview_fps(self, fps: int) -> int:
        """独立更新共享预览帧率 / Independently update shared preview FPS."""
        self._target_fps = max(1, min(30, int(fps)))
        return self._target_fps

    @staticmethod
    def _rate(values: deque[float], window_sec: float = 3.0) -> float:
        now = time.monotonic()
        recent = [v for v in values if now - v <= window_sec]
        if len(recent) < 2:
            return 0.0
        span = recent[-1] - recent[0]
        return 0.0 if span <= 0 else (len(recent) - 1) / span

    async def stream_metrics(self) -> dict[str, Any]:
        """返回预览运行指标 / Return preview runtime metrics."""
        cam = self._camera
        info: dict[str, Any] = {}
        if cam is not None:
            info = await asyncio.to_thread(cam.get_camera_info)
        actual_capture_fps = self._rate(self._capture_timestamps)
        actual_preview_fps = self._rate(self._jpeg_timestamps)
        sensor_target_fps = float(info.get("fps", 0) or 0)
        exposure_us = int(
            info.get("actual_exposure_us", info.get("exposure_us", 0)) or 0
        )
        frame_duration_us = int(info.get("frame_duration_us", 0) or 0)
        preview_target_fps = float(self.preview_target_fps)
        effective_target_fps = (
            min(sensor_target_fps, preview_target_fps)
            if sensor_target_fps > 0
            else preview_target_fps
        )
        throttle_reason = None
        if actual_capture_fps > 0 and actual_capture_fps < effective_target_fps * 0.75:
            # 按有效预览目标核对真实曝光/周期，不把主动限帧误报为处理瓶颈。
            # Check duration against the effective target; intentional pacing is not a processing limit.
            long_frame = max(exposure_us, frame_duration_us) > (
                1_000_000.0 / (effective_target_fps * 0.75)
            )
            throttle_reason = (
                "auto_exposure_long"
                if bool(info.get("auto_exposure")) and long_frame
                else "processing_limit"
            )
        elif actual_capture_fps > 0 and preview_target_fps < sensor_target_fps:
            throttle_reason = "preview_rate_limit"
        with self._frame_lock:
            read_times = list(self._camera_read_ms)
            variant_bytes = sum(map(len, self._stream_jpeg_variants.values()))
        memory = self._memory_metrics()
        return {
            "sensor_target_fps": sensor_target_fps,
            "preview_target_fps": int(self._target_fps),
            "actual_capture_fps": round(actual_capture_fps, 2),
            "actual_preview_fps": round(actual_preview_fps, 2),
            "actual_exposure_us": exposure_us,
            "frame_duration_us": frame_duration_us,
            "preview_consumers": int(self._preview_consumers),
            "analysis_consumers": int(self._analysis_consumers),
            "recording_consumers": int(self._recording_consumers),
            "jpeg_average_encode_ms": (
                round(sum(self._jpeg_encode_ms) / len(self._jpeg_encode_ms), 2)
                if self._jpeg_encode_ms
                else 0.0
            ),
            "jpeg_cached_bytes": len(self._latest_jpeg or b""),
            "camera_read_average_ms": (
                round(sum(read_times) / len(read_times), 2) if read_times else 0.0
            ),
            "jpeg_variant_average_encode_ms": (
                round(
                    sum(self._jpeg_variant_encode_ms)
                    / len(self._jpeg_variant_encode_ms),
                    2,
                )
                if self._jpeg_variant_encode_ms
                else 0.0
            ),
            "jpeg_variant_cached_bytes": variant_bytes,
            "preview_encoder": self._last_jpeg_encoder,
            "preview_encoder_requested": self._preview_encoder_requested,
            "preview_pipeline_enabled": self._preview_pipeline_enabled,
            "hardware_encoder_error": getattr(self._preview_encoder, "error", None),
            "jpeg_encode_failures": int(self._jpeg_encode_failures),
            "jpeg_source_format": self._last_jpeg_source_format,
            "camera_driver": str(info.get("driver", "")),
            "camera_backend": str(info.get("backend", "")),
            "lores_enabled": bool(info.get("lores_enabled", False)),
            "lores_available": bool(info.get("lores_available", False)),
            "lores_width": int(info.get("lores_width", 0) or 0),
            "lores_height": int(info.get("lores_height", 0) or 0),
            "lores_format": str(info.get("lores_format", "")),
            "throttle_reason": throttle_reason,
            **memory,
        }

    @staticmethod
    def _memory_metrics() -> dict[str, int]:
        """读取轻量进程与CMA指标 / Read lightweight process and CMA metrics."""
        rss_kb = 0
        swap_kb = 0
        cma_free_kb = 0
        try:
            with open(f"/proc/{os.getpid()}/status", encoding="utf-8") as status_file:
                for line in status_file:
                    if line.startswith("VmRSS:"):
                        rss_kb = int(line.split()[1])
                    elif line.startswith("VmSwap:"):
                        swap_kb = int(line.split()[1])
        except (OSError, ValueError, IndexError):
            pass
        try:
            with open("/proc/meminfo", encoding="utf-8") as meminfo_file:
                for line in meminfo_file:
                    if line.startswith("CmaFree:"):
                        cma_free_kb = int(line.split()[1])
                        break
        except (OSError, ValueError, IndexError):
            pass
        return {
            "process_rss_kb": rss_kb,
            "process_swap_kb": swap_kb,
            "cma_free_kb": cma_free_kb,
        }

    def get_runtime_overrides(self) -> dict[str, Any]:
        """读取运行时覆盖参数 / Read runtime overrides."""
        return dict(self._runtime_overrides)

    def clear_runtime_overrides(self) -> None:
        """清空运行时覆盖参数 / Clear runtime overrides."""
        self._runtime_overrides.clear()


_camera_manager = CameraManager()


def get_camera_manager() -> CameraManager:
    """获取全局相机管理器 / Get global camera manager."""
    return _camera_manager
