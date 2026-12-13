"""
大尺度背景减除单元测试 / Unit tests for large-scale background flattening.
"""

import cv2
import numpy as np
import pytest

from ogscope.algorithms.plate_solve.solver import subtract_large_scale_background_bgr


@pytest.mark.unit
def test_subtract_large_scale_background_bgr_shape_and_range() -> None:
    """输出与输入同形且值域在 uint8 / Output shape matches and values in uint8 range."""
    h, w = 120, 160
    bgr = np.zeros((h, w, 3), dtype=np.uint8)
    bgr[:, :, 1] = np.linspace(0, 80, w, dtype=np.uint8)
    out = subtract_large_scale_background_bgr(bgr, downsample_max_side=64)
    assert out.shape == bgr.shape
    assert out.dtype == np.uint8
    assert int(out.min()) >= 0 and int(out.max()) <= 255


@pytest.mark.unit
def test_subtract_large_scale_background_bgr_non_bgr_passthrough() -> None:
    """既非三通道彩色也非灰度的图原样返回 / Frames that are neither 3-channel
    colour nor grey pass through unchanged."""
    rgba = np.zeros((10, 10, 4), dtype=np.uint8)
    assert subtract_large_scale_background_bgr(rgba, downsample_max_side=32) is rgba


@pytest.mark.unit
def test_grey_frame_gets_the_correction_of_an_equal_channel_bgr_frame() -> None:
    """灰度帧与三通道相同的彩色帧得到同样的校正 / A grey frame is corrected
    exactly like a colour frame whose three channels equal it."""
    rng = np.random.default_rng(7)
    gray = rng.integers(0, 256, size=(96, 128), dtype=np.uint8)
    bgr = np.dstack([gray, gray, gray])

    out_grey = subtract_large_scale_background_bgr(gray, downsample_max_side=64)
    out_bgr = subtract_large_scale_background_bgr(bgr, downsample_max_side=64)

    assert out_grey.shape == gray.shape
    assert np.array_equal(out_grey, out_bgr[..., 0])


@pytest.mark.unit
def test_background_optimization_matches_reference_math() -> None:
    """复用缓冲后的结果应与原公式一致 / Buffer reuse must preserve reference output."""
    rng = np.random.default_rng(42)
    bgr = rng.integers(0, 256, size=(96, 128, 3), dtype=np.uint8)
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY).astype(np.float32)
    sw, sh = 64, 48
    small = cv2.resize(gray, (sw, sh), interpolation=cv2.INTER_AREA)
    bg_small = cv2.GaussianBlur(small, (0, 0), sigmaX=2.0, sigmaY=2.0)
    bg = cv2.resize(bg_small, (128, 96), interpolation=cv2.INTER_LINEAR).astype(
        np.float32
    )
    corr = np.clip(gray - bg + float(np.mean(gray)), 1e-3, 255.0)
    ratio = np.clip(corr / np.maximum(gray, 1e-3), 0.0, 4.0)
    expected = np.clip(
        np.round(bgr.astype(np.float32) * ratio[..., np.newaxis]), 0, 255
    ).astype(np.uint8)

    actual = subtract_large_scale_background_bgr(bgr, downsample_max_side=64)
    np.testing.assert_array_equal(actual, expected)


@pytest.mark.unit
def test_centroid_preview_takes_a_grey_frame_like_its_colour_twin() -> None:
    """提星接受单通道灰度，结果与三通道相同的彩色帧一致 / Centroid extraction
    takes a single-channel grey frame and finds what its colour twin finds."""
    from ogscope.algorithms.plate_solve.solver import (
        CentroidExtractionParams,
        centroid_extraction_preview,
    )

    rng = np.random.default_rng(21)
    grey = rng.normal(20, 2, size=(240, 320)).clip(0, 255).astype(np.uint8)
    for y, x in zip(rng.integers(10, 230, 25), rng.integers(10, 310, 25)):
        cv2.circle(grey, (int(x), int(y)), 2, 230, -1)
    colour = np.dstack([grey, grey, grey])
    params = CentroidExtractionParams()

    grey_result = centroid_extraction_preview(
        grey, max_stars=50, centroid_params=params, max_image_side=640
    )
    colour_result = centroid_extraction_preview(
        colour, max_stars=50, centroid_params=params, max_image_side=640
    )

    assert grey_result["success"] is True
    assert grey_result["detected_stars"] == colour_result["detected_stars"] > 10
