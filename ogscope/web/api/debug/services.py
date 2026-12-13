"""
调试控制台服务层
"""

import asyncio
import json
import logging
import os
import tempfile
import time
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from fastapi import HTTPException

from ogscope.domain.camera.sidecar import merge_capture_sidecar_into_info
from ogscope.domain.shared.filesystem import (
    DEV_CAPTURES_DIR,
    IMAGE_EXTENSIONS,
    VIDEO_EXTENSIONS,
    dev_captures_storage_info,
    ensure_safe_basename,
)
from ogscope.web.camera_shared import get_camera_manager

# 兼容旧命名，测试与遗留调用仍可能引用 / Backward-compatible alias.
DEBUG_CAPTURES_DIR = DEV_CAPTURES_DIR

# 全局变量存储相机状态（相机单例在 CameraManager）/ Global state (camera singleton lives in CameraManager).
is_recording = False
recording_task = None
recording_state_lock: Optional[asyncio.Lock] = None
# 录制会话元数据（用于停止时写入侧车） / Recording session metadata (for sidecar on stop)
recording_stem: Optional[str] = None
recording_t0_mono: Optional[float] = None
recording_fps_value: float = 15.0
recording_media_filename: Optional[str] = None
recording_codec_fourcc: str = "MJPG"
recording_container: str = "AVI"
# 焦点会话只锁定会影响星点轮廓的运行时参数，结束时恢复 / Focus session restores runtime imaging controls.
focus_session_snapshot: Optional[dict[str, Any]] = None
focus_session_state_lock: Optional[asyncio.Lock] = None

_CAMERA_ENV_KEY_MAP = {
    "width": "OGSCOPE_CAMERA_WIDTH",
    "height": "OGSCOPE_CAMERA_HEIGHT",
    "fps": "OGSCOPE_CAMERA_FPS",
    "sampling_mode": "OGSCOPE_CAMERA_SAMPLING_MODE",
    "exposure_us": "OGSCOPE_CAMERA_EXPOSURE",
    "analogue_gain": "OGSCOPE_CAMERA_GAIN",
    "flip_horizontal": "OGSCOPE_CAMERA_FLIP_HORIZONTAL",
    "flip_vertical": "OGSCOPE_CAMERA_FLIP_VERTICAL",
    "white_balance_mode": "OGSCOPE_CAMERA_WHITE_BALANCE_MODE",
    "white_balance_gain_r": "OGSCOPE_CAMERA_WHITE_BALANCE_GAIN_R",
    "white_balance_gain_b": "OGSCOPE_CAMERA_WHITE_BALANCE_GAIN_B",
    "night_mode": "OGSCOPE_CAMERA_NIGHT_MODE",
    "auto_exposure_max_us": "OGSCOPE_CAMERA_AUTO_EXPOSURE_MAX_US",
    "ae_flicker_mode": "OGSCOPE_CAMERA_AE_FLICKER_MODE",
    "noise_reduction_mode": "OGSCOPE_CAMERA_NOISE_REDUCTION_MODE",
}

# 串行化 ensure/start，避免并发 to_thread 竞争；与阻塞相机调用分离出事件循环
# Serialize ensure/start; offload blocking camera calls from asyncio event loop.
_camera_ensure_lock = asyncio.Lock()


def _build_debug_capture_archive() -> tuple[Path, str]:
    """在持久化卷上构建导出包 / Build export archive on the capture volume."""
    archive_name = f"ogscope_debug_captures_{datetime.now():%Y%m%d_%H%M%S}.zip"
    fd, temporary_name = tempfile.mkstemp(
        prefix=".ogscope-debug-captures-",
        suffix=".zip",
        dir=str(DEBUG_CAPTURES_DIR.parent),
    )
    os.close(fd)
    archive_path = Path(temporary_name)
    try:
        with zipfile.ZipFile(
            archive_path, mode="w", compression=zipfile.ZIP_DEFLATED
        ) as archive:
            for source_path in sorted(
                DEBUG_CAPTURES_DIR.iterdir(), key=lambda item: item.name
            ):
                if source_path.is_file() and not source_path.is_symlink():
                    archive.write(source_path, arcname=source_path.name)
        return archive_path, archive_name
    except Exception:
        archive_path.unlink(missing_ok=True)
        raise


def _get_recording_state_lock() -> asyncio.Lock:
    """懒加载录制状态锁 / Lazy-init lock for recording state."""
    global recording_state_lock
    if recording_state_lock is None:
        recording_state_lock = asyncio.Lock()
    return recording_state_lock


def _get_focus_session_state_lock() -> asyncio.Lock:
    """懒加载焦点会话锁 / Lazy-init focus-session lock."""
    global focus_session_state_lock
    if focus_session_state_lock is None:
        focus_session_state_lock = asyncio.Lock()
    return focus_session_state_lock


def is_recording_active() -> bool:
    """是否正在录制 / Whether recording is active."""
    return bool(is_recording)


def i18n_payload(
    message_key: str, message: str, message_params: Optional[dict[str, Any]] = None
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "message_key": message_key,
        "message": message,
    }
    if message_params:
        payload["message_params"] = message_params
    return payload


def _persist_env_updates(updates: dict[str, Any]) -> Path:
    """将键值写入项目 .env（存在则覆盖，不存在则追加）/ Persist key-values into project .env."""
    env_path = Path.cwd() / ".env"
    if env_path.exists():
        lines = env_path.read_text(encoding="utf-8").splitlines()
    else:
        lines = []

    pending = {str(k): str(v) for k, v in updates.items()}
    new_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            new_lines.append(line)
            continue
        key, _, _ = line.partition("=")
        key = key.strip()
        if key in pending:
            new_lines.append(f"{key}={pending.pop(key)}")
        else:
            new_lines.append(line)
    for key, value in pending.items():
        new_lines.append(f"{key}={value}")
    env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    return env_path


def get_camera_instance():
    """获取相机实例 / Get camera instance"""
    manager = get_camera_manager()
    return manager.get_camera_instance()


def _attach_manager_camera_if_needed(camera: Any) -> None:
    """将兼容层返回的相机实例挂到共享管理器（测试与旧代码兼容）/ Attach compat camera to shared manager."""
    manager = get_camera_manager()
    if camera is not None and manager.get_camera_instance() is None:
        manager.attach_camera_instance(camera)


def _capture_timestamp_for_stem() -> str:
    """生成带毫秒的时间戳，降低同秒碰撞 / Timestamp with milliseconds to reduce same-second collisions"""
    dt = datetime.now()
    return dt.strftime("%Y%m%d_%H%M%S") + f"_{dt.microsecond // 1000:03d}"


def _to_json_safe(value: Any) -> Any:
    """将嵌套结构转为可 JSON 序列化的类型 / Convert nested structures to JSON-serializable types"""
    if isinstance(value, dict):
        return {str(k): _to_json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_json_safe(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def build_param_slug(camera_info: dict[str, Any]) -> str:
    """从相机信息生成简短、文件名安全的参数片段 / Short filesystem-safe param slug from camera info"""
    if not camera_info:
        return ""
    parts: list[str] = []
    exp = camera_info.get("exposure_us")
    if exp is not None:
        try:
            parts.append(f"e{int(exp)}us")
        except (TypeError, ValueError):
            pass
    ag = camera_info.get("analogue_gain")
    if ag is not None:
        try:
            parts.append(f"ag{float(ag):.1f}".replace(".", "p"))
        except (TypeError, ValueError):
            pass
    dg = camera_info.get("digital_gain")
    if dg is not None:
        try:
            if abs(float(dg) - 1.0) > 0.01:
                parts.append(f"dg{float(dg):.1f}".replace(".", "p"))
        except (TypeError, ValueError):
            pass
    fps = camera_info.get("fps")
    if fps is not None:
        try:
            parts.append(f"{float(fps):g}fps")
        except (TypeError, ValueError):
            pass
    sm = camera_info.get("sampling_mode")
    if sm and str(sm) != "native":
        parts.append(str(sm)[:24])
    ow = camera_info.get("output_width") or camera_info.get("width")
    oh = camera_info.get("output_height") or camera_info.get("height")
    if ow and oh:
        try:
            parts.append(f"{int(ow)}x{int(oh)}")
        except (TypeError, ValueError):
            pass
    slug = "_".join(parts)
    for bad in '<>:"/\\|?*':
        slug = slug.replace(bad, "-")
    return slug[:120]


def generate_capture_stem(prefix: str, camera_info: dict[str, Any]) -> str:
    """生成带参数摘要的文件名主干（无扩展名）/ File stem (no extension) with param summary"""
    ts = _capture_timestamp_for_stem()
    slug = build_param_slug(camera_info)
    if slug:
        return f"{prefix}_{ts}_{slug}"
    return f"{prefix}_{ts}"


def save_capture_sidecar(
    stem: str,
    camera_params: dict[str, Any],
    *,
    kind: str,
    media_filename: str,
    file_size: int,
    extra: Optional[dict[str, Any]] = None,
) -> None:
    """将完整拍摄/录制参数写入同名 .txt 侧车 / Write full capture params to sidecar .txt file"""
    info_file = DEBUG_CAPTURES_DIR / f"{stem}.txt"
    payload: dict[str, Any] = {
        "kind": kind,
        "media_file": media_filename,
        "sidecar_version": 2,
        "created_at": datetime.now().isoformat(),
        "file_size_bytes": file_size,
        "camera": _to_json_safe(camera_params),
    }
    if extra:
        payload["extra"] = _to_json_safe(extra)
    with open(info_file, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)


class DebugCameraService:
    """调试相机服务 / Debug camera service"""

    @staticmethod
    def get_camera_instance():
        """提供给路由的获取实例入口（兼容 routes 中的调用） / Obtain instance entry provided for routing (compatible with calls in routes)"""
        return globals()["get_camera_instance"]()

    @staticmethod
    async def get_camera_status():
        """获取调试相机状态 / Get debug camera status"""
        camera = await asyncio.to_thread(get_camera_instance)
        _attach_manager_camera_if_needed(camera)
        status = await get_camera_manager().status()
        if not status.get("connected"):
            return {
                "connected": False,
                "streaming": False,
                "recording": is_recording,
                "error": status.get("error") or "相机未初始化",
                "configured_backend": status.get("configured_backend"),
                "lifecycle": get_camera_manager().lifecycle_status(),
            }
        return {
            "lifecycle": get_camera_manager().lifecycle_status(),
            "connected": bool(status.get("connected")),
            "streaming": bool(status.get("streaming")),
            "recording": is_recording,
            "info": status.get("info", {}),
            "configured_backend": status.get("configured_backend"),
            "runtime_overrides": status.get("runtime_overrides", {}),
        }

    @staticmethod
    async def get_runtime_overrides():
        """获取运行时预览覆盖参数 / Get runtime preview overrides."""
        manager = get_camera_manager()
        return {"runtime_overrides": manager.get_runtime_overrides()}

    @staticmethod
    async def clear_runtime_overrides():
        """清空运行时预览覆盖参数 / Clear runtime preview overrides."""
        manager = get_camera_manager()
        manager.clear_runtime_overrides()
        return {
            "success": True,
            **i18n_payload(
                "server.runtimeOverridesCleared",
                "运行时预览参数已清空",
            ),
        }

    @staticmethod
    async def apply_runtime_overrides_as_defaults():
        """将运行时覆盖参数确认写入系统默认 .env / Persist runtime overrides to .env defaults."""
        manager = get_camera_manager()
        overrides = manager.get_runtime_overrides()
        if not overrides:
            return {
                "success": True,
                "applied": {},
                "skipped": {},
                **i18n_payload(
                    "server.runtimeOverridesEmpty",
                    "当前没有待确认的运行时参数",
                ),
            }
        applied: dict[str, Any] = {}
        skipped: dict[str, Any] = {}
        for key, value in overrides.items():
            env_key = _CAMERA_ENV_KEY_MAP.get(key)
            if env_key:
                applied[env_key] = value
            else:
                skipped[key] = value
        env_path = None
        if applied:
            env_path = _persist_env_updates(applied)
        return {
            "success": True,
            "applied": applied,
            "skipped": skipped,
            "env_path": str(env_path) if env_path else None,
            **i18n_payload(
                "server.runtimeOverridesAppliedAsDefaults",
                "运行时参数已写入系统默认配置",
            ),
        }

    @staticmethod
    async def start_camera():
        """启动调试相机 / Start the debug camera"""
        camera = await asyncio.to_thread(get_camera_instance)
        _attach_manager_camera_if_needed(camera)
        await get_camera_manager().ensure_started()
        return {"success": True, **i18n_payload("server.cameraStarted", "相机启动成功")}

    @staticmethod
    async def ensure_camera_streaming():
        """确保相机已采集并刷新预览（分析台与 /api/camera 共用单例，避免重复打开设备）/ Ensure capture + preview; shared singleton for lab and /api/camera."""
        camera = await asyncio.to_thread(get_camera_instance)
        _attach_manager_camera_if_needed(camera)
        await get_camera_manager().ensure_started()

    @staticmethod
    async def stop_camera():
        """停止调试相机 / Stop debugging camera"""
        camera = await asyncio.to_thread(get_camera_instance)
        _attach_manager_camera_if_needed(camera)
        if focus_session_snapshot is not None:
            await DebugCameraService.stop_focus_session()
        manager = get_camera_manager()
        ownership = manager.lifecycle_status()
        from ogscope.core.realtime import realtime_solve_service

        if (
            realtime_solve_service.state.running
            or ownership["analysis_consumers"]
            or ownership["operation_consumers"]
            or ownership["recording_consumers"]
        ):
            return {
                "success": False,
                "message": "Camera is in use; stop its task first / 相机正在使用，请先停止分析、校准或录像任务",
            }
        try:
            await manager.stop()
        except RuntimeError as exc:
            return {"success": False, "message": str(exc)}
        return {"success": True, **i18n_payload("server.cameraStopped", "相机停止成功")}

    @staticmethod
    async def get_preview(since_frame_id: int | None = None):
        """获取调试相机预览 / Get debug camera preview"""
        from fastapi.responses import Response

        manager = get_camera_manager()
        code, frame = await manager.get_preview_frame(since_frame_id)
        if code == 304:
            return Response(status_code=304)
        if code != 200 or frame is None or frame.jpeg_frame is None:
            # 预览仅消费共享 JPEG 缓存，避免触发 raw 抓取与二次编码导致内存尖峰
            # Preview consumes shared JPEG cache only; avoid raw grab + re-encode spikes.
            raise HTTPException(
                status_code=503,
                detail="暂无预览帧，请稍后重试 / No preview frame yet, retry shortly",
            )
        return Response(
            content=frame.jpeg_frame,
            media_type="image/jpeg",
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
                "X-Frame-Id": str(frame.frame_id),
                "X-Frame-Ts": str(frame.timestamp),
                "X-Frame-Width": str(frame.width),
                "X-Frame-Height": str(frame.height),
            },
        )

    @staticmethod
    async def get_stream_frame_bytes(
        image_format: str = "jpeg",
        quality: int = 75,
        *,
        since_frame_id: int | None = None,
    ) -> tuple[int, bytes | None, int]:
        """读取共享流帧并编码 / Read shared frame and encode.

        返回 (code, data, snap_frame_id)。snap_frame_id 供 MJPEG 循环写入 since_frame_id，
        在共享缓存未前进时返回 304 以避免 PNG/自定义质量下的疯狂同步抓帧。
        Returns (code, data, snap_frame_id). snap_frame_id is fed back as since_frame_id for
        the MJPEG loop; returns 304 when the shared cache has not advanced to avoid sync grabs.
        """
        manager = get_camera_manager()
        await manager.ensure_started()
        snap = await manager.get_cached_frame_snapshot()
        if snap is None:
            return 503, None, 0

        fmt = image_format.lower()
        q = int(max(10, min(100, int(quality))))
        if since_frame_id is not None and since_frame_id == snap.frame_id:
            return 304, None, snap.frame_id

        if fmt == "jpeg":
            # 质量变体仍来自同一共享帧，不因客户端质量不同额外抓 RAW。
            # Quality variants use the same shared frame, never an extra camera read.
            encoded = await manager.get_stream_jpeg(snap, q)
            return (200 if encoded is not None else 500), encoded, snap.frame_id

        raw, _fid, _ts = await manager.get_raw_frame()
        encoded = await asyncio.to_thread(manager.encode_frame, raw, image_format, q)
        if encoded is None:
            return 500, None, snap.frame_id
        snap2 = await manager.get_cached_frame_snapshot()
        sid = int(snap2.frame_id) if snap2 is not None else int(snap.frame_id)
        return 200, encoded, sid

    @staticmethod
    async def capture_image():
        """拍摄单张图片 / Take a single picture"""
        manager = get_camera_manager()
        await manager.ensure_started()
        camera = manager.get_camera_instance()
        if not camera or not camera.is_capturing:
            raise Exception("相机未运行")

        try:
            import cv2

            try:
                image, _rfid, _rts = await manager.get_raw_frame()
            except RuntimeError as exc:
                raise Exception("图像捕获失败") from exc
            if image is None:
                raise Exception("图像捕获失败")

            camera_info = await asyncio.to_thread(camera.get_camera_info)
            expected_w = int(
                camera_info.get("output_width", camera_info.get("width", 0)) or 0
            )
            expected_h = int(
                camera_info.get("output_height", camera_info.get("height", 0)) or 0
            )
            actual_h, actual_w = image.shape[:2]
            rotation = int(camera_info.get("rotation", 0) or 0)
            if rotation in (90, 270):
                expected_w, expected_h = expected_h, expected_w
            if (
                expected_w > 0
                and expected_h > 0
                and (int(actual_w) != expected_w or int(actual_h) != expected_h)
            ):
                raise Exception(
                    f"拍照分辨率与当前设置不一致: expected={expected_w}x{expected_h}, actual={actual_w}x{actual_h}"
                )

            # 生成文件名（含参数摘要）/ File name with param summary in stem
            stem = generate_capture_stem("IMG", camera_info)
            image_path = DEBUG_CAPTURES_DIR / f"{stem}.jpg"

            # 相机输出为 RGB888，OpenCV 写文件前需要转 BGR，避免红蓝通道互换。
            # Camera output is RGB888; convert to BGR before OpenCV writes files to avoid R/B swap.
            image_for_write = image
            try:
                if getattr(image, "ndim", 0) == 3 and int(image.shape[2]) >= 3:
                    image_for_write = cv2.cvtColor(image, cv2.COLOR_RGB2BGR)
            except Exception:
                image_for_write = image

            # 保存图像 / Save image
            success = cv2.imwrite(str(image_path), image_for_write)
            if not success:
                raise Exception("图像保存失败")

            # 保存拍摄信息侧车 / Save capture sidecar (.txt)
            file_size = image_path.stat().st_size
            save_capture_sidecar(
                stem,
                camera_info,
                kind="photo",
                media_filename=f"{stem}.jpg",
                file_size=file_size,
                extra={
                    "actual_saved_width": int(actual_w),
                    "actual_saved_height": int(actual_h),
                    "expected_output_width": int(expected_w),
                    "expected_output_height": int(expected_h),
                },
            )

            return {
                "success": True,
                "filename": f"{stem}.jpg",
                "path": str(image_path),
                "size": file_size,
                "actual_saved_width": int(actual_w),
                "actual_saved_height": int(actual_h),
                "expected_output_width": int(expected_w),
                "expected_output_height": int(expected_h),
            }

        except ImportError:
            raise Exception("OpenCV未安装")
        except Exception as e:
            raise Exception(f"拍摄失败: {str(e)}")

    @staticmethod
    async def set_rotation(rotation: int):
        """设置图像旋转角度 / Set image rotation angle"""
        camera = get_camera_instance()
        if not camera:
            raise Exception("相机未初始化")

        if camera.set_rotation(rotation):
            get_camera_manager().update_runtime_overrides({"rotation": int(rotation)})
            return {
                "success": True,
                **i18n_payload(
                    "server.rotationSet",
                    f"旋转角度设置为: {rotation}度",
                    {"rotation": rotation},
                ),
            }
        else:
            raise Exception("设置旋转角度失败")

    @staticmethod
    async def set_mirror(flip_horizontal: bool, flip_vertical: bool):
        """设置水平/垂直镜像（采集管线内，与解算一致）/ Set mirror in capture pipeline."""
        camera = get_camera_instance()
        if not camera:
            raise Exception("相机未初始化")
        if not hasattr(camera, "set_flip"):
            raise Exception("相机不支持镜像设置")
        fh = bool(flip_horizontal)
        fv = bool(flip_vertical)
        if camera.set_flip(fh, fv):
            get_camera_manager().update_runtime_overrides(
                {"flip_horizontal": fh, "flip_vertical": fv}
            )
            return {
                "success": True,
                "flip_horizontal": fh,
                "flip_vertical": fv,
                **i18n_payload(
                    "server.mirrorSet",
                    f"镜像: 水平={'开' if fh else '关'}, 垂直={'开' if fv else '关'}",
                    {"flip_horizontal": fh, "flip_vertical": fv},
                ),
            }
        raise Exception("设置镜像失败")

    @staticmethod
    async def start_recording():
        """开始录制视频 / Start recording video"""
        global is_recording, recording_task, recording_stem, recording_t0_mono, recording_fps_value
        global recording_media_filename, recording_codec_fourcc, recording_container

        async with _get_recording_state_lock():
            if is_recording:
                raise Exception("已在录制中")
            try:
                from ogscope.web.api.analysis.services import analysis_service

                if analysis_service.is_realtime_source_busy("camera"):
                    raise Exception("画面解析进行中，无法开始录制")
            except ImportError:
                pass

            manager = get_camera_manager()
            await manager.acquire_recording_consumer()
            camera = manager.get_camera_instance()

            try:
                import cv2

                camera_info = camera.get_camera_info()
                stem = generate_capture_stem("VID", camera_info)
                video_path = DEBUG_CAPTURES_DIR / f"{stem}.avi"

                # 优先使用 AVI 友好编码，按候选顺序探测可用编码器 / Prefer AVI-friendly codecs.
                codec_candidates = [
                    ("MJPG", "AVI"),
                    ("XVID", "AVI"),
                    ("DIVX", "AVI"),
                ]
                width = int(
                    camera_info.get("output_width", camera_info.get("width", 1920))
                )
                height = int(
                    camera_info.get("output_height", camera_info.get("height", 1080))
                )
                # 将录制写盘帧率限制在 1-3 FPS，进一步降低开发板负载 / Clamp record-write FPS to 1-3.
                source_fps = float(camera_info.get("fps", 15))
                fps = max(1.0, min(3.0, source_fps))
                recording_fps_value = fps

                video_writer = None
                chosen_codec = None
                chosen_container = None
                for codec_tag, container in codec_candidates:
                    fourcc = cv2.VideoWriter_fourcc(*codec_tag)
                    candidate_writer = cv2.VideoWriter(
                        str(video_path), fourcc, fps, (width, height)
                    )
                    if candidate_writer.isOpened():
                        video_writer = candidate_writer
                        chosen_codec = codec_tag
                        chosen_container = container
                        break
                    candidate_writer.release()

                if video_writer is None or not video_writer.isOpened():
                    raise Exception("视频写入器创建失败（AVI编码器不可用）")

                recording_stem = stem
                recording_t0_mono = time.monotonic()
                recording_media_filename = f"{stem}.avi"
                recording_codec_fourcc = str(chosen_codec or "MJPG")
                recording_container = str(chosen_container or "AVI")
                is_recording = True

                async def record_video():
                    nonlocal video_writer
                    try:
                        mgr = get_camera_manager()
                        while is_recording:
                            try:
                                image, _, _ = await mgr.get_raw_frame()
                            except RuntimeError:
                                image = None
                            if image is not None:
                                try:
                                    # 彩色写入器需要三通道；灰度帧复制成三通道写入。
                                    # The colour writer needs three channels; a
                                    # grey frame is written as three copies.
                                    bgr = cv2.cvtColor(
                                        image,
                                        (
                                            cv2.COLOR_GRAY2BGR
                                            if getattr(image, "ndim", 3) == 2
                                            else cv2.COLOR_RGB2BGR
                                        ),
                                    )
                                except Exception:
                                    bgr = image
                                video_writer.write(bgr)
                            await asyncio.sleep(1 / max(fps, 1))
                    finally:
                        video_writer.release()

                recording_task = asyncio.create_task(record_video())
                return {
                    "success": True,
                    "filename": f"{stem}.avi",
                    "path": str(video_path),
                }
            except ImportError:
                await manager.release_recording_consumer()
                raise Exception("OpenCV未安装")
            except Exception as e:
                await manager.release_recording_consumer()
                raise Exception(f"录制启动失败: {str(e)}")

    @staticmethod
    async def stop_recording():
        """停止录制视频 / Stop recording video"""
        global is_recording, recording_task, recording_stem, recording_t0_mono, recording_fps_value
        global recording_media_filename, recording_codec_fourcc, recording_container

        async with _get_recording_state_lock():
            if not is_recording:
                raise Exception("未在录制中")

            stem = recording_stem
            t0 = recording_t0_mono
            nominal_fps = recording_fps_value
            media_filename = recording_media_filename
            codec_fourcc = recording_codec_fourcc
            container = recording_container

            is_recording = False

            if recording_task:
                try:
                    # 最多等待短时间优雅结束，避免停止录制长时间卡住 / Wait briefly for graceful stop.
                    await asyncio.wait_for(recording_task, timeout=2.0)
                except asyncio.TimeoutError:
                    recording_task.cancel()
                    try:
                        await asyncio.wait_for(recording_task, timeout=1.0)
                    except asyncio.CancelledError:
                        pass
                    except Exception as e:
                        logging.getLogger(__name__).warning(
                            "停止录制时等待录制任务取消异常: %s", e
                        )
                except asyncio.CancelledError:
                    pass
                recording_task = None

            if stem:
                media_filename = media_filename or f"{stem}.avi"
                video_path = DEBUG_CAPTURES_DIR / media_filename
                duration_s = 0.0
                if t0 is not None:
                    duration_s = max(0.0, time.monotonic() - t0)
                file_size = int(video_path.stat().st_size) if video_path.exists() else 0
                camera = get_camera_instance()
                camera_info = camera.get_camera_info() if camera else {}
                save_capture_sidecar(
                    stem,
                    camera_info,
                    kind="video",
                    media_filename=media_filename,
                    file_size=file_size,
                    extra={
                        "duration_s": round(duration_s, 3),
                        "nominal_fps": nominal_fps,
                        "codec_fourcc": codec_fourcc,
                        "container": container,
                    },
                )
            recording_stem = None
            recording_t0_mono = None
            recording_media_filename = None
            recording_codec_fourcc = "MJPG"
            recording_container = "AVI"
            await get_camera_manager().release_recording_consumer()

        return {
            "success": True,
            **i18n_payload("server.recordingStopped", "录制已停止"),
        }

    @staticmethod
    async def set_size(width: int, height: int):
        """仅切换分辨率（宽高），不影响当前帧率；必要时重启预览抓取 / Only switches the resolution (width and height) without affecting the current frame rate; restart preview capture if necessary"""
        camera = get_camera_instance()
        if not camera or not camera.is_initialized:
            raise Exception("相机未初始化")

        # 验证输入参数 / Validate input parameters
        if width <= 0 or height <= 0:
            raise Exception("分辨率参数无效")

        # 检查当前分辨率是否相同 / Check if the current resolutions are the same
        info = camera.get_camera_info()
        current_width = info.get("output_width", info.get("width", 0))
        current_height = info.get("output_height", info.get("height", 0))

        if current_width == width and current_height == height:
            return {
                "success": True,
                "info": info,
                **i18n_payload("server.resolutionUnchanged", "分辨率未变化"),
            }

        try:
            success = await get_camera_manager().reconfigure_camera(
                "set_resolution",
                lambda: camera.set_resolution(int(width), int(height)),
                timeout_sec=10.0,
            )
            if not success:
                raise Exception("相机设置分辨率失败")
        except asyncio.TimeoutError:
            raise Exception("设置分辨率超时，请重试")
        except Exception as e:
            raise Exception(f"设置分辨率失败: {str(e)}")

        # 校验是否已生效（以相机报告的尺寸为准） / Verify whether the verification has taken effect (subject to the size reported by the camera)
        info = camera.get_camera_info()
        # 在supersample模式下，检查output_width和output_height / In supersample mode, check output_width and output_height
        if info.get("sampling_mode") == "supersample":
            applied = int(info.get("output_width", 0)) == int(width) and int(
                info.get("output_height", 0)
            ) == int(height)
        else:
            applied = int(info.get("width", 0)) == int(width) and int(
                info.get("height", 0)
            ) == int(height)

        if not applied:
            # 如果设置未生效，记录警告但不抛出异常 / If the setting does not take effect, log a warning but do not throw an exception
            current_res = f"{info.get('width', 0)}x{info.get('height', 0)}"
            if info.get("sampling_mode") == "supersample":
                current_res = (
                    f"{info.get('output_width', 0)}x{info.get('output_height', 0)}"
                )
            logging.getLogger(__name__).warning(
                f"分辨率设置可能未完全生效，当前分辨率: {current_res}"
            )

        get_camera_manager().update_runtime_overrides(
            {"width": int(width), "height": int(height)}
        )
        return {
            "success": True,
            "info": info,
            **i18n_payload("server.resolutionUpdated", "分辨率已更新"),
        }

    @staticmethod
    async def set_sampling_mode(mode: str):
        """切换采样模式（supersample | native | crop）"""
        camera = get_camera_instance()
        if not camera or not camera.is_initialized:
            raise Exception("相机未初始化")

        # 验证输入参数 / Validate input parameters
        if mode not in ["supersample", "native", "crop"]:
            raise Exception(f"不支持的采样模式: {mode}")

        try:
            ok = await get_camera_manager().reconfigure_camera(
                "set_sampling_mode",
                lambda: camera.set_sampling_mode(mode),
                timeout_sec=10.0,
            )
            if not ok:
                raise Exception("相机设置采样模式失败")
        except Exception as e:
            raise Exception(f"设置采样模式失败: {str(e)}")

        # 验证设置是否生效 / Verify whether the settings take effect
        info = camera.get_camera_info()
        current_mode = info.get("sampling_mode", "unknown")
        requested_mode = mode
        if requested_mode == "supersample" and current_mode == "native":
            # 在高分辨率场景下会自动降级为 native，这是预期行为 / In high-resolution scenarios, it is expected to automatically downgrade to native.
            pass
        elif current_mode != requested_mode:
            raise Exception(f"采样模式设置未生效，当前模式: {current_mode}")

        get_camera_manager().update_runtime_overrides({"sampling_mode": mode})
        return {
            "success": True,
            "info": info,
            "requested_mode": requested_mode,
            "effective_mode": current_mode,
            **i18n_payload(
                "server.samplingModeSet",
                f"采样模式请求为 {requested_mode}，实际生效为 {current_mode}",
                {"requested_mode": requested_mode, "effective_mode": current_mode},
            ),
        }

    @staticmethod
    async def set_fps(fps: int):
        """仅设置帧率，尽量不影响当前预览 / Only set the frame rate and try not to affect the current preview"""
        camera = get_camera_instance()
        if not camera or not camera.is_initialized:
            raise Exception("相机未初始化")

        # 验证输入参数 / Validate input parameters
        if fps <= 0 or fps > 60:
            raise Exception(f"帧率参数无效: {fps} (应在1-60之间)")

        try:
            ok = False
            if hasattr(camera, "set_fps"):
                ok = await get_camera_manager().reconfigure_camera(
                    "set_fps",
                    lambda: camera.set_fps(int(fps)),
                    timeout_sec=10.0,
                )
            else:
                info = camera.get_camera_info()
                ok = await get_camera_manager().reconfigure_camera(
                    "set_fps_by_set_resolution",
                    lambda: camera.set_resolution(
                        info.get("width", 640), info.get("height", 360), int(fps)
                    ),
                    timeout_sec=10.0,
                )

            if not ok:
                raise Exception("相机设置帧率失败")

            # 验证设置是否生效 / Verify whether the settings take effect
            info = camera.get_camera_info()
            current_fps = info.get("fps", 0)
            if current_fps != int(fps):
                # 如果设置未生效，尝试重新设置一次 / If the setting does not take effect, try setting it again
                try:
                    if hasattr(camera, "set_fps"):
                        ok = await get_camera_manager().reconfigure_camera(
                            "retry_set_fps",
                            lambda: camera.set_fps(int(fps)),
                            timeout_sec=10.0,
                        )
                    else:
                        ok = await get_camera_manager().reconfigure_camera(
                            "retry_set_fps_by_set_resolution",
                            lambda: camera.set_resolution(
                                info.get("width", 640),
                                info.get("height", 360),
                                int(fps),
                            ),
                            timeout_sec=10.0,
                        )
                    if ok:
                        info = camera.get_camera_info()
                        current_fps = info.get("fps", 0)
                except Exception:
                    pass

                if current_fps != int(fps):
                    raise Exception(f"帧率设置未生效，当前帧率: {current_fps}")

            get_camera_manager().update_runtime_overrides({"fps": int(fps)})
            return {
                "success": True,
                "info": info,
                **i18n_payload(
                    "server.fpsSet", f"帧率设置为 {int(fps)}", {"fps": int(fps)}
                ),
            }
        except Exception as e:
            raise Exception(f"设置帧率失败: {str(e)}")

    # ==================== 内部：预览抓取器 ==================== / ==================== Internal: Preview Grabber ====================
    @staticmethod
    async def _ensure_preview_grabber():
        await get_camera_manager().resume_grabber()

    @staticmethod
    async def _stop_preview_grabber():
        await get_camera_manager().pause_grabber()

    @staticmethod
    async def _restart_preview_grabber():
        await get_camera_manager().pause_grabber()
        await get_camera_manager().resume_grabber()

    @staticmethod
    async def set_auto_exposure_mode(enabled: bool):
        """仅切换自动曝光模式 / Toggle auto-exposure mode only"""
        camera = get_camera_instance()
        if not camera or not camera.is_initialized:
            raise Exception("相机未初始化")

        if not hasattr(camera, "set_auto_exposure"):
            raise Exception("当前相机不支持自动曝光切换")

        applied = await get_camera_manager().reconfigure_camera(
            "set_auto_exposure",
            lambda: camera.set_auto_exposure(bool(enabled)),
            timeout_sec=10.0,
        )
        if not applied:
            raise Exception("设置自动曝光模式失败")

        get_camera_manager().update_runtime_overrides({"auto_exposure": bool(enabled)})
        return {
            "success": True,
            **i18n_payload("server.autoExposureUpdated", "曝光模式已更新"),
            "auto_exposure": bool(enabled),
        }

    @staticmethod
    async def update_settings(settings: dict[str, Any]):
        """更新调试相机设置 / Update debug camera settings"""
        camera = get_camera_instance()
        if not camera or not camera.is_initialized:
            raise Exception("相机未初始化")

        try:
            # 整组设置在同一个相机事务中执行，避免与 capture_request 并发访问 libcamera。
            # Apply the full settings batch in one camera transaction to avoid racing capture_request.
            def _apply_settings_sync() -> bool:
                auto_exposure = settings.get(
                    "autoExposure", getattr(camera, "auto_exposure", False)
                )
                if "autoExposure" in settings:
                    if not hasattr(camera, "set_auto_exposure"):
                        raise Exception("当前相机驱动不支持自动曝光")
                    if not camera.set_auto_exposure(bool(auto_exposure)):
                        raise Exception("设置自动曝光模式失败")

                if not auto_exposure and "exposure" in settings:
                    camera.set_exposure(settings["exposure"])

                if (
                    not auto_exposure
                    and "gain" in settings
                    and "digitalGain" in settings
                ):
                    camera.set_gain(settings["gain"], settings.get("digitalGain", 1.0))
                elif not auto_exposure and "gain" in settings:
                    camera.set_gain(settings["gain"])

                if any(
                    key in settings
                    for key in ["contrast", "brightness", "saturation", "sharpness"]
                ) and hasattr(camera, "set_image_enhancement"):
                    camera.set_image_enhancement(
                        settings.get("contrast", 1.0),
                        settings.get("brightness", 0.0),
                        settings.get("saturation", 1.0),
                        settings.get("sharpness", 1.0),
                    )

                if "noiseReductionMode" in settings and hasattr(
                    camera, "set_noise_reduction_mode"
                ):
                    camera.set_noise_reduction_mode(settings["noiseReductionMode"])
                elif "noiseReduction" in settings and hasattr(
                    camera, "set_noise_reduction"
                ):
                    camera.set_noise_reduction(settings["noiseReduction"])

                if "aeFlickerMode" in settings and hasattr(
                    camera, "set_ae_flicker_mode"
                ):
                    camera.set_ae_flicker_mode(settings["aeFlickerMode"])
                if (
                    "autoExposureMaxUs" in settings
                    and settings["autoExposureMaxUs"]
                    and hasattr(camera, "set_auto_exposure_max_us")
                ):
                    camera.set_auto_exposure_max_us(settings["autoExposureMaxUs"])

                if "whiteBalanceMode" in settings and hasattr(
                    camera, "set_white_balance"
                ):
                    camera.set_white_balance(
                        settings["whiteBalanceMode"],
                        settings.get("whiteBalanceGainR", 1.0),
                        settings.get("whiteBalanceGainB", 1.0),
                    )

                if "colorMode" in settings and hasattr(camera, "set_color_mode"):
                    camera.set_color_mode(settings["colorMode"])
                return True

            logging.getLogger(__name__).info(
                "camera_settings_apply fields=%s", ",".join(sorted(settings))
            )
            await get_camera_manager().reconfigure_camera(
                "update_settings", _apply_settings_sync, timeout_sec=10.0
            )

            overrides: dict[str, Any] = {}
            if "exposure" in settings:
                overrides["exposure_us"] = settings["exposure"]
            if "gain" in settings:
                overrides["analogue_gain"] = settings["gain"]
            if "digitalGain" in settings:
                overrides["digital_gain"] = settings["digitalGain"]
            if "autoExposure" in settings:
                overrides["auto_exposure"] = bool(settings["autoExposure"])
            if "noiseReductionMode" in settings:
                overrides["noise_reduction_mode"] = settings["noiseReductionMode"]
            elif "noiseReduction" in settings:
                # 兼容旧控制台数值降噪 / Compat numeric NR control from legacy console.
                level = int(settings.get("noiseReduction") or 0)
                overrides["noise_reduction_mode"] = (
                    "off" if level <= 0 else "fast" if level <= 2 else "high_quality"
                )
            if "aeFlickerMode" in settings:
                overrides["ae_flicker_mode"] = settings["aeFlickerMode"]
            if "autoExposureMaxUs" in settings:
                overrides["auto_exposure_max_us"] = settings["autoExposureMaxUs"]
            if "colorMode" in settings:
                overrides["color_mode"] = settings["colorMode"]
            if "whiteBalanceMode" in settings:
                overrides["white_balance_mode"] = settings["whiteBalanceMode"]
                overrides["white_balance_gain_r"] = settings.get(
                    "whiteBalanceGainR", 1.0
                )
                overrides["white_balance_gain_b"] = settings.get(
                    "whiteBalanceGainB", 1.0
                )
            if overrides:
                get_camera_manager().update_runtime_overrides(overrides)

            return {
                "success": True,
                **i18n_payload("server.cameraSettingsUpdated", "相机设置已更新"),
                "settings": settings,
            }
        except Exception as e:
            raise Exception(f"更新设置失败: {str(e)}")

    @staticmethod
    async def start_focus_session() -> dict[str, Any]:
        """锁定曝光/增益并关闭降噪，保存可恢复快照 / Lock imaging controls with a restorable snapshot."""
        global focus_session_snapshot
        async with _get_focus_session_state_lock():
            if focus_session_snapshot is not None:
                return {
                    "success": True,
                    "active": True,
                    "already_active": True,
                    "locked": focus_session_snapshot["locked"],
                }

            camera = get_camera_instance()
            if not camera or not camera.is_initialized:
                raise Exception("相机未初始化")
            info = (
                camera.get_camera_info() if hasattr(camera, "get_camera_info") else {}
            )
            snapshot_settings = {
                "autoExposure": bool(getattr(camera, "auto_exposure", False)),
                "exposure": int(getattr(camera, "exposure_us", 10_000)),
                "gain": float(getattr(camera, "analogue_gain", 1.0)),
                "digitalGain": float(getattr(camera, "digital_gain", 1.0)),
                "noiseReductionMode": str(
                    getattr(camera, "noise_reduction_mode", "fast")
                ),
            }
            locked = {
                "autoExposure": False,
                "exposure": max(
                    1,
                    int(
                        info.get("actual_exposure_us") or snapshot_settings["exposure"]
                    ),
                ),
                "gain": max(
                    0.1,
                    float(
                        info.get("actual_analogue_gain") or snapshot_settings["gain"]
                    ),
                ),
                "digitalGain": max(
                    0.1,
                    float(
                        info.get("actual_digital_gain")
                        or snapshot_settings["digitalGain"]
                    ),
                ),
                "noiseReductionMode": "off",
            }
            runtime_overrides = get_camera_manager().get_runtime_overrides()
            await DebugCameraService.update_settings(locked)
            focus_session_snapshot = {
                "settings": snapshot_settings,
                "runtime_overrides": runtime_overrides,
                "locked": locked,
            }
            return {
                "success": True,
                "active": True,
                "already_active": False,
                "locked": locked,
            }

    @staticmethod
    async def stop_focus_session() -> dict[str, Any]:
        """恢复焦点会话前的相机参数 / Restore camera controls from before focus mode."""
        global focus_session_snapshot
        async with _get_focus_session_state_lock():
            snapshot = focus_session_snapshot
            if snapshot is None:
                return {"success": True, "active": False, "restored": False}

            camera = get_camera_instance()
            restored = bool(camera and camera.is_initialized)
            if restored:
                restore_settings = snapshot["settings"]
                if restore_settings["autoExposure"]:
                    # 先恢复手动基线，再重新开启 AE；否则批量设置会按 AE 语义跳过曝光/增益。
                    # Restore the manual baseline before re-enabling AE; AE batches skip exposure/gain.
                    await DebugCameraService.update_settings(
                        {**restore_settings, "autoExposure": False}
                    )
                    await DebugCameraService.update_settings({"autoExposure": True})
                else:
                    await DebugCameraService.update_settings(restore_settings)
            manager = get_camera_manager()
            manager.clear_runtime_overrides()
            manager.update_runtime_overrides(snapshot["runtime_overrides"])
            focus_session_snapshot = None
            return {
                "success": True,
                "active": False,
                "restored": restored,
                "restored_settings": snapshot["settings"],
            }

    @staticmethod
    async def reset_camera():
        """重置相机到默认设置 / Reset camera to default settings"""
        from ogscope.config import get_settings

        settings = get_settings()
        camera = get_camera_instance()

        if camera and camera.is_initialized:
            camera.set_exposure(settings.camera_exposure)
            camera.set_gain(settings.camera_gain)

        return {
            "success": True,
            **i18n_payload("server.cameraReset", "相机已重置到默认设置"),
        }

    @staticmethod
    async def get_image_quality():
        """获取图像质量指标 / Get image quality metrics"""
        # 仅使用当前已存在实例，不触发懒初始化，避免后台轮询造成反复 acquire 冲突
        # Use existing instance only; avoid lazy init from background polling.
        camera = get_camera_manager().get_camera_instance()
        if camera is None:
            # 测试环境兼容：允许使用 monkeypatch 注入的相机实例
            # Test compatibility: allow monkeypatched injected camera instance.
            try:
                camera = get_camera_instance()
                _attach_manager_camera_if_needed(camera)
            except Exception:
                camera = None
        if not camera or not getattr(camera, "is_initialized", False):
            return {
                "success": False,
                "available": False,
                "quality": {
                    "noise_level": 0.0,
                    "exposure_adequacy": 0.0,
                    "gain_level": 0.0,
                },
                **i18n_payload("server.cameraNotRunning", "相机未运行"),
            }
        quality_metrics = camera.get_image_quality_metrics()
        return {"success": True, "available": True, "quality": quality_metrics}

    @staticmethod
    async def set_noise_reduction(level: int):
        """设置降噪级别 / Set noise reduction level"""
        camera = get_camera_instance()
        if not camera or not camera.is_initialized:
            raise Exception("相机未初始化")

        if camera.set_noise_reduction(level):
            return {
                "success": True,
                **i18n_payload(
                    "server.noiseReductionSet",
                    f"降噪级别设置为: {level}",
                    {"level": level},
                ),
            }
        else:
            raise Exception("设置降噪级别失败")

    @staticmethod
    async def set_white_balance(mode: str, gain_r: float = 1.0, gain_b: float = 1.0):
        """设置白平衡 / Set white balance"""
        camera = get_camera_instance()
        if not camera or not camera.is_initialized:
            raise Exception("相机未初始化")

        if camera.set_white_balance(mode, gain_r, gain_b):
            get_camera_manager().update_runtime_overrides(
                {
                    "white_balance_mode": mode,
                    "white_balance_gain_r": float(gain_r),
                    "white_balance_gain_b": float(gain_b),
                }
            )
            return {
                "success": True,
                **i18n_payload(
                    "server.whiteBalanceSet",
                    f"白平衡模式设置为: {mode}",
                    {"mode": mode},
                ),
            }
        else:
            raise Exception("设置白平衡失败")

    @staticmethod
    async def set_image_enhancement(
        contrast: float = 1.0,
        brightness: float = 0.0,
        saturation: float = 1.0,
        sharpness: float = 1.0,
    ):
        """设置图像增强参数 / Set image enhancement parameters"""
        camera = get_camera_instance()
        if not camera or not camera.is_initialized:
            raise Exception("相机未初始化")

        if camera.set_image_enhancement(contrast, brightness, saturation, sharpness):
            return {
                "success": True,
                **i18n_payload("server.imageEnhancementSet", "图像增强参数已设置"),
            }
        else:
            raise Exception("设置图像增强参数失败")

    @staticmethod
    async def set_night_mode(enabled: bool):
        """设置夜间模式 / Set night mode"""
        camera = get_camera_instance()
        if not camera or not camera.is_initialized:
            raise Exception("相机未初始化")

        if camera.set_night_mode(enabled):
            overrides = {"night_mode": bool(enabled)}
            if enabled:
                overrides.update(
                    {
                        "white_balance_mode": "night",
                        "white_balance_gain_r": 1.1,
                        "white_balance_gain_b": 0.9,
                    }
                )
            else:
                overrides.update(
                    {
                        "white_balance_mode": "auto",
                        "white_balance_gain_r": 1.0,
                        "white_balance_gain_b": 1.0,
                    }
                )
            get_camera_manager().update_runtime_overrides(overrides)
            mode_text = "启用" if enabled else "关闭"
            return {
                "success": True,
                **i18n_payload(
                    "server.nightModeSet",
                    f"夜间模式已{mode_text}",
                    {"state": mode_text},
                ),
            }
        else:
            raise Exception("设置夜间模式失败")

    @staticmethod
    async def apply_night_mode_preset():
        """应用夜间模式预设 / Apply night mode preset"""
        camera = get_camera_instance()
        if not camera or not camera.is_initialized:
            raise Exception("相机未初始化")

        try:
            # 夜间模式预设参数 / Night mode preset parameters
            night_preset = {
                "exposure_us": 50000,
                "analogue_gain": 8.0,
                "digital_gain": 2.0,
                "noise_reduction": 2,
                "white_balance_mode": "night",
                "contrast": 1.2,
                "brightness": 0.1,
                "saturation": 0.8,
                "sharpness": 1.1,
                "night_mode": True,
            }

            # 应用预设 / Apply preset
            camera.set_exposure(night_preset["exposure_us"])
            camera.set_gain(night_preset["analogue_gain"], night_preset["digital_gain"])
            camera.set_noise_reduction(night_preset["noise_reduction"])
            camera.set_white_balance(night_preset["white_balance_mode"])
            camera.set_image_enhancement(
                night_preset["contrast"],
                night_preset["brightness"],
                night_preset["saturation"],
                night_preset["sharpness"],
            )
            camera.set_night_mode(night_preset["night_mode"])

            return {
                "success": True,
                "preset": night_preset,
                **i18n_payload("server.nightPresetApplied", "夜间模式预设已应用"),
            }
        except Exception as e:
            raise Exception(f"应用夜间模式预设失败: {str(e)}")

    @staticmethod
    async def save_current_settings_backup():
        """保存当前设置作为备份 / Save current settings as backup"""
        camera = get_camera_instance()
        if not camera or not camera.is_initialized:
            raise Exception("相机未初始化")

        try:
            backup_data = {
                "timestamp": datetime.now().isoformat(),
                "settings": camera.get_camera_info(),
            }

            backup_file = DEBUG_CAPTURES_DIR / "settings_backup.json"
            with open(backup_file, "w", encoding="utf-8") as f:
                json.dump(backup_data, f, indent=2, ensure_ascii=False)

            return {
                "success": True,
                "backup_file": str(backup_file),
                **i18n_payload("server.settingsBackedUp", "当前设置已备份"),
            }
        except Exception as e:
            raise Exception(f"保存设置备份失败: {str(e)}")

    @staticmethod
    async def restore_settings_backup():
        """从备份恢复设置 / Restore settings from backup"""
        camera = get_camera_instance()
        if not camera or not camera.is_initialized:
            raise Exception("相机未初始化")

        try:
            backup_file = DEBUG_CAPTURES_DIR / "settings_backup.json"
            if not backup_file.exists():
                raise Exception("未找到设置备份文件")

            with open(backup_file, encoding="utf-8") as f:
                backup_data = json.load(f)

            settings = backup_data.get("settings", {})

            # 恢复设置 / Restore settings
            if "exposure_us" in settings:
                camera.set_exposure(settings["exposure_us"])
            if "analogue_gain" in settings and "digital_gain" in settings:
                camera.set_gain(settings["analogue_gain"], settings["digital_gain"])
            if "noise_reduction" in settings:
                camera.set_noise_reduction(settings["noise_reduction"])
            if "white_balance_mode" in settings:
                camera.set_white_balance(settings["white_balance_mode"])
            if "contrast" in settings and "brightness" in settings:
                camera.set_image_enhancement(
                    settings.get("contrast", 1.0),
                    settings.get("brightness", 0.0),
                    settings.get("saturation", 1.0),
                    settings.get("sharpness", 1.0),
                )
            if "night_mode" in settings:
                camera.set_night_mode(settings["night_mode"])
            if "flip_horizontal" in settings and "flip_vertical" in settings:
                if hasattr(camera, "set_flip"):
                    camera.set_flip(
                        bool(settings["flip_horizontal"]),
                        bool(settings["flip_vertical"]),
                    )

            return {
                "success": True,
                **i18n_payload("server.settingsRestored", "设置已从备份恢复"),
            }
        except Exception as e:
            raise Exception(f"恢复设置备份失败: {str(e)}")

    @staticmethod
    async def set_color_mode(color_mode: str):
        """设置颜色模式 / Set color mode"""
        camera = get_camera_instance()
        if not camera or not camera.is_initialized:
            raise Exception("相机未初始化")

        if color_mode not in ["color", "mono"]:
            raise Exception("不支持的颜色模式，只支持 'color' 或 'mono'")

        try:
            if hasattr(camera, "set_color_mode"):
                success = await get_camera_manager().reconfigure_camera(
                    "set_color_mode",
                    lambda: camera.set_color_mode(color_mode),
                    timeout_sec=10.0,
                )
                if success:
                    get_camera_manager().update_runtime_overrides(
                        {"color_mode": color_mode}
                    )
                    mode_name = "彩色" if color_mode == "color" else "黑白"
                    return {
                        "success": True,
                        **i18n_payload(
                            "server.colorModeSwitched",
                            f"颜色模式已切换为{mode_name}模式",
                            {"mode": mode_name},
                        ),
                        "color_mode": color_mode,
                    }
                else:
                    raise Exception("相机不支持颜色模式切换")
            else:
                raise Exception("相机驱动不支持颜色模式切换")
        except Exception as e:
            raise Exception(f"设置颜色模式失败: {str(e)}")


class DebugPresetService:
    """调试预设服务 / Debug default service"""

    @staticmethod
    async def get_presets():
        """获取相机预设列表 / Get a list of camera presets"""
        presets_file = DEBUG_CAPTURES_DIR / "presets.json"

        if not presets_file.exists():
            return {"presets": []}

        try:
            with open(presets_file, encoding="utf-8") as f:
                data = json.load(f)
            return {"presets": data.get("presets", [])}
        except Exception as e:
            raise Exception(f"读取预设失败: {str(e)}")

    @staticmethod
    async def save_preset(preset_data: dict[str, Any]):
        """保存相机预设 / Save camera presets"""
        presets_file = DEBUG_CAPTURES_DIR / "presets.json"

        # 读取现有预设 / Read existing preset
        presets = []
        if presets_file.exists():
            try:
                with open(presets_file, encoding="utf-8") as f:
                    data = json.load(f)
                    presets = data.get("presets", [])
            except Exception:
                presets = []

        # 检查是否已存在同名预设 / Check if a preset with the same name already exists
        for i, existing_preset in enumerate(presets):
            if existing_preset["name"] == preset_data["name"]:
                presets[i] = preset_data
                break
        else:
            # 检查预设数量限制 / Check preset quantity limits
            if len(presets) >= 10:
                raise Exception("预设数量已达上限(10个)")
            presets.append(preset_data)

        # 保存预设 / save preset
        try:
            with open(presets_file, "w", encoding="utf-8") as f:
                json.dump({"presets": presets}, f, indent=2, ensure_ascii=False)

            return {
                "success": True,
                **i18n_payload("server.presetSaved", "预设保存成功"),
            }
        except Exception as e:
            raise Exception(f"保存预设失败: {str(e)}")

    @staticmethod
    async def apply_preset(preset_name: str):
        """应用相机预设 / Apply camera presets"""
        presets_file = DEBUG_CAPTURES_DIR / "presets.json"

        if not presets_file.exists():
            raise Exception("预设文件不存在")

        try:
            with open(presets_file, encoding="utf-8") as f:
                data = json.load(f)
                presets = data.get("presets", [])

            # 查找预设 / Find a preset
            preset = None
            for p in presets:
                if p["name"] == preset_name:
                    preset = p
                    break

            if not preset:
                raise Exception("预设不存在")

            # 应用预设到相机 / Apply preset to camera
            camera = get_camera_instance()
            if camera and camera.is_initialized:
                # 自动曝光优先，避免手动参数与AE冲突 / Automatic exposure priority to avoid conflicts between manual parameters and AE
                auto_exposure = preset.get("auto_exposure", False)
                if hasattr(camera, "set_auto_exposure"):
                    camera.set_auto_exposure(auto_exposure)

                # 基础参数 / Basic parameters
                if not auto_exposure:
                    camera.set_exposure(preset["exposure_us"])
                    camera.set_gain(
                        preset["analogue_gain"], preset.get("digital_gain", 1.0)
                    )

                # 图像增强参数 / Image enhancement parameters
                if any(
                    key in preset
                    for key in ["contrast", "brightness", "saturation", "sharpness"]
                ):
                    contrast = preset.get("contrast", 1.0)
                    brightness = preset.get("brightness", 0.0)
                    saturation = preset.get("saturation", 1.0)
                    sharpness = preset.get("sharpness", 1.0)

                    if hasattr(camera, "set_image_enhancement"):
                        camera.set_image_enhancement(
                            contrast, brightness, saturation, sharpness
                        )

                # 高级参数 / Advanced parameters
                if "noise_reduction" in preset:
                    if hasattr(camera, "set_noise_reduction"):
                        camera.set_noise_reduction(preset["noise_reduction"])

                # 白平衡设置 / White balance settings
                if "white_balance_mode" in preset:
                    mode = preset["white_balance_mode"]
                    gain_r = preset.get("white_balance_gain_r", 1.0)
                    gain_b = preset.get("white_balance_gain_b", 1.0)

                    if hasattr(camera, "set_white_balance"):
                        camera.set_white_balance(mode, gain_r, gain_b)

                # 旋转角度 / rotation angle
                if "rotation" in preset:
                    if hasattr(camera, "set_rotation"):
                        camera.set_rotation(preset["rotation"])

                if "flip_horizontal" in preset or "flip_vertical" in preset:
                    if hasattr(camera, "set_flip"):
                        fh = bool(preset.get("flip_horizontal", False))
                        fv = bool(preset.get("flip_vertical", False))
                        camera.set_flip(fh, fv)
                        get_camera_manager().update_runtime_overrides(
                            {"flip_horizontal": fh, "flip_vertical": fv}
                        )

                # 颜色模式 / color mode
                if "color_mode" in preset:
                    if hasattr(camera, "set_color_mode"):
                        camera.set_color_mode(preset["color_mode"])

            return {
                "success": True,
                "preset": preset,
                **i18n_payload(
                    "server.presetApplied",
                    f"预设 '{preset_name}' 已应用",
                    {"name": preset_name},
                ),
            }

        except Exception as e:
            raise Exception(f"应用预设失败: {str(e)}")

    @staticmethod
    async def delete_preset(preset_name: str):
        """删除相机预设 / Delete camera preset"""
        presets_file = DEBUG_CAPTURES_DIR / "presets.json"

        if not presets_file.exists():
            raise Exception("预设文件不存在")

        try:
            with open(presets_file, encoding="utf-8") as f:
                data = json.load(f)
                presets = data.get("presets", [])

            # 删除预设 / Delete preset
            original_count = len(presets)
            presets = [p for p in presets if p["name"] != preset_name]

            if len(presets) == original_count:
                raise Exception("预设不存在")

            # 保存更新后的预设 / Save updated preset
            with open(presets_file, "w", encoding="utf-8") as f:
                json.dump({"presets": presets}, f, indent=2, ensure_ascii=False)

            return {
                "success": True,
                **i18n_payload(
                    "server.presetDeleted",
                    f"预设 '{preset_name}' 已删除",
                    {"name": preset_name},
                ),
            }

        except Exception as e:
            raise Exception(f"删除预设失败: {str(e)}")


class DebugFileService:
    """调试文件服务 / Debug file service"""

    @staticmethod
    async def get_files():
        """获取拍摄文件列表 / Get shooting file list"""
        try:
            files = []
            for file_path in DEBUG_CAPTURES_DIR.iterdir():
                if file_path.is_file():
                    suffix = file_path.suffix.lower()
                    if suffix in IMAGE_EXTENSIONS or suffix in VIDEO_EXTENSIONS:
                        files.append(
                            {
                                "name": file_path.name,
                                "size": file_path.stat().st_size,
                                "modified": datetime.fromtimestamp(
                                    file_path.stat().st_mtime
                                ).isoformat(),
                                "type": (
                                    "image" if suffix in IMAGE_EXTENSIONS else "video"
                                ),
                            }
                        )

            # 按修改时间排序（最新的在前） / Sort by modification time (newest first)
            files.sort(key=lambda x: x["modified"], reverse=True)

            return {
                "files": files,
                "storage": dev_captures_storage_info(DEBUG_CAPTURES_DIR),
            }

        except Exception as e:
            raise Exception(f"获取文件列表失败: {str(e)}")

    @staticmethod
    async def create_export_archive() -> tuple[Path, str]:
        """创建调试拍摄导出包 / Create a debug-capture export archive."""
        return await asyncio.to_thread(_build_debug_capture_archive)

    @staticmethod
    async def get_file_info(filename: str):
        """获取文件信息 / Get file information"""
        safe_name = ensure_safe_basename(filename)
        file_path = DEBUG_CAPTURES_DIR / safe_name
        info_path = DEBUG_CAPTURES_DIR / f"{file_path.stem}.txt"

        if not file_path.exists():
            raise Exception("文件不存在")

        try:
            suffix = file_path.suffix.lower()
            file_type = "image" if suffix in IMAGE_EXTENSIONS else "video"

            info = {
                "filename": filename,
                "size": file_path.stat().st_size,
                "modified": datetime.fromtimestamp(
                    file_path.stat().st_mtime
                ).isoformat(),
                "type": file_type,
            }

            # 读取拍摄信息；将 camera 内字段展开到顶层以兼容前端详情 / Read sidecar; flatten camera for UI
            if info_path.exists():
                with open(info_path, encoding="utf-8") as f:
                    capture_info = json.load(f)
                    if isinstance(capture_info, dict):
                        merge_capture_sidecar_into_info(info, capture_info)

            return info

        except Exception as e:
            raise Exception(f"获取文件信息失败: {str(e)}")

    @staticmethod
    async def delete_file(filename: str):
        """删除文件 / Delete files"""
        try:
            safe_name = ensure_safe_basename(filename)
            file_path = DEBUG_CAPTURES_DIR / safe_name
            info_path = DEBUG_CAPTURES_DIR / f"{file_path.stem}.txt"

            if not file_path.exists():
                raise Exception("文件不存在")

            # 删除主文件 / Delete master file
            file_path.unlink()

            # 删除对应的参数文件（如果存在） / Delete the corresponding parameter file (if it exists)
            if info_path.exists():
                info_path.unlink()

            return i18n_payload(
                "server.fileDeleted",
                f"文件 {safe_name} 删除成功",
                {"filename": safe_name},
            )

        except Exception as e:
            raise Exception(f"删除文件失败: {str(e)}")
