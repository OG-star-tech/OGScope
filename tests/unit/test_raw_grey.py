"""RAW 马赛克直接出灰度与行噪声校正测试 / Tests for grey straight from the RAW
mosaic and for the row-noise correction."""

from __future__ import annotations

import cv2
import numpy as np
import pytest

from ogscope.domain.camera.raw_grey import (
    BayerGrey,
    build_grey_tone_lut,
    estimate_row_offsets,
    measure_row_offsets,
)

PATTERNS = ("RGGB", "BGGR", "GRBG", "GBRG")


def _mosaic(pattern: str, levels: dict[str, int], shape=(120, 160)) -> np.ndarray:
    raw = np.empty(shape, dtype=np.uint16)
    for y in range(2):
        for x in range(2):
            raw[y::2, x::2] = levels[pattern[2 * y + x]]
    return raw


@pytest.mark.unit
@pytest.mark.parametrize("pattern", PATTERNS)
def test_grey_weighs_each_sensor_colour_by_rec601(pattern) -> None:
    """红绿蓝各按 Rec.601 权重计入 / Red, green and blue count with Rec. 601
    weights, whichever site they are on."""
    raw = _mosaic(pattern, {"R": 800, "G": 400, "B": 100})

    grey = BayerGrey().convert(raw, pattern=pattern, bit_depth=10)

    expected = (0.299 * 800 + 0.587 * 400 + 0.114 * 100) * BayerGrey.scale(10)
    assert np.allclose(grey[2:-2, 2:-2], expected, atol=1)


@pytest.mark.unit
@pytest.mark.parametrize("pattern", PATTERNS)
def test_grey_equals_the_luma_of_bilinear_demosaicing(pattern) -> None:
    """细节与双线性去马赛克后的亮度相同 / Detail equals the luma of bilinear
    demosaicing, without making the colour planes."""
    rng = np.random.default_rng(3)
    raw = rng.integers(60, 1000, size=(120, 160)).astype(np.uint16)
    scale = BayerGrey.scale(10)

    grey = BayerGrey().convert(raw, pattern=pattern, bit_depth=10)

    rgb = cv2.cvtColor(raw * scale, getattr(cv2, f"COLOR_Bayer{pattern}2RGB"))
    luma = rgb.astype(np.float32) @ np.array([0.299, 0.587, 0.114], np.float32)
    # 两边各有取整：至多约 1/20 码值 / Both sides round: at most about 1/20 code.
    assert np.abs(grey.astype(np.float32) - luma)[2:-2, 2:-2].max() <= 1.5


@pytest.mark.unit
def test_float_raw_from_temporal_denoising_matches_integer_raw() -> None:
    """时域降噪后的浮点 RAW 走同样的换算 / Float RAW from temporal denoising
    goes through the same conversion."""
    rng = np.random.default_rng(4)
    raw = rng.integers(60, 1000, size=(64, 96)).astype(np.uint16)

    from_int = BayerGrey().convert(raw, pattern="BGGR", bit_depth=10).copy()
    from_float = BayerGrey().convert(
        raw.astype(np.float32), pattern="BGGR", bit_depth=10
    )

    assert np.array_equal(from_int, from_float)


@pytest.mark.unit
def test_each_sample_is_clipped_at_black_before_neighbours_are_combined() -> None:
    """每个样本先截到黑电平再合并，与彩色路径相同 / Each sample is clipped at
    black before the neighbours are combined, as in the colour path."""
    rng = np.random.default_rng(5)
    black = 65
    raw = np.clip(rng.normal(black, 3.0, (240, 320)), 0, 1023).astype(np.uint16)

    grey = BayerGrey().convert(raw, pattern="BGGR", bit_depth=10, black=black).copy()
    floored = BayerGrey().convert(
        np.maximum(raw, black).astype(np.uint16), pattern="BGGR", bit_depth=10
    )

    assert np.array_equal(grey, floored)


@pytest.mark.unit
def test_a_dark_background_shows_less_grain_with_samples_clipped_first() -> None:
    """暗背景：样本先截黑电平，gamma 底部的颗粒更少，也不堆在零上 / A dark
    background: with samples clipped first, the foot of the gamma curve shows less
    grain and the background does not pile up at zero."""
    rng = np.random.default_rng(6)
    black = 65
    raw = np.clip(rng.normal(black + 1, 3.0, (240, 320)), 0, 1023).astype(np.uint16)
    lut = build_grey_tone_lut(10, black, 1023, gamma=2.2)

    clipped = lut[BayerGrey().convert(raw, pattern="BGGR", bit_depth=10, black=black)]
    combined = lut[BayerGrey().convert(raw, pattern="BGGR", bit_depth=10)]

    assert clipped.std() < 0.8 * combined.std()
    assert (clipped == 0).mean() < 0.05 < 0.15 < (combined == 0).mean()


@pytest.mark.unit
def test_tone_lut_maps_black_to_zero_and_white_to_full() -> None:
    scale = BayerGrey.scale(12)
    lut = build_grey_tone_lut(12, 240, 4095, gamma=2.2)

    assert lut[0] == 0
    assert lut[239 * scale] == 0
    assert lut[240 * scale] == 0
    assert lut[4095 * scale] == 255
    assert lut.shape == (65536,)


def _row_noise_frame(seed: int, *, extra=None) -> tuple[np.ndarray, np.ndarray]:
    rng = np.random.default_rng(seed)
    height, width = 480, 640
    offsets = rng.normal(0.0, 1.0, height).astype(np.float32)
    frame = rng.normal(200.0, 2.0, (height, width)).astype(np.float32)
    frame += offsets[:, np.newaxis]
    if extra is not None:
        extra(frame)
    return np.clip(np.rint(frame), 0, 1023).astype(np.uint16), offsets


@pytest.mark.unit
def test_row_offsets_are_recovered() -> None:
    raw, offsets = _row_noise_frame(6)

    estimate = estimate_row_offsets(raw)

    residual = offsets - offsets.mean() - estimate
    assert residual[20:-20].std() < 0.35 * offsets.std()


@pytest.mark.unit
def test_stars_steps_and_gradients_do_not_count_as_row_offsets() -> None:
    """星点、台阶边缘和渐变不算行偏移 / Stars, step edges and gradients are not
    row offsets."""
    rng = np.random.default_rng(8)
    height, width = 480, 640
    frame = rng.normal(200.0, 2.0, (height, width)).astype(np.float32)
    frame += np.linspace(0, 40, height, dtype=np.float32)[:, np.newaxis]
    frame[300:, :] += 30
    for y, x in zip(rng.integers(0, height, 400), rng.integers(0, width, 400)):
        frame[y, x] = 1000
    raw = np.clip(np.rint(frame), 0, 1023).astype(np.uint16)

    estimate = estimate_row_offsets(raw)

    # 只剩估计噪声：远小于 1 码值的行噪声 / Only estimate noise is left: far
    # below row noise of 1 code.
    assert estimate[4:-4].std() < 0.25
    assert np.abs(estimate[4:-4]).max() < 1.0


@pytest.mark.unit
def test_strong_row_noise_gets_the_full_correction() -> None:
    """行噪声远大于估计噪声时几乎原样扣除 / Row noise far above the estimation
    noise is removed almost in full."""
    raw, _offsets = _row_noise_frame(10)

    _estimate, weight = measure_row_offsets(raw)

    assert weight > 0.9


@pytest.mark.unit
def test_weak_row_noise_is_never_made_worse() -> None:
    """行噪声与估计噪声相当（SC230AI：像素 1.2 码值、行 0.05 码值）时，校正后
    的行噪声不比校正前多。
    When row noise is at the estimation noise (SC230AI: 1.2 codes per pixel,
    0.05 per row), correcting leaves no more row noise than before."""
    rng = np.random.default_rng(11)
    height, width = 1080, 1920
    offsets = rng.normal(0.0, 0.05, height).astype(np.float32)
    frame = rng.normal(65.0, 1.2, (height, width)).astype(np.float32)
    frame += offsets[:, np.newaxis]
    raw = np.clip(np.rint(frame), 0, 1023).astype(np.uint16)

    estimate, weight = measure_row_offsets(raw)

    centred = offsets - offsets.mean()
    assert 0.0 < weight < 0.8
    assert (centred - estimate)[20:-20].std() < centred[20:-20].std()


@pytest.mark.unit
def test_a_scene_that_changes_row_by_row_gets_no_lines_added() -> None:
    """画面本身逐行明暗不同时（左边一块横条纹），校正不给平坦的右边加横纹。
    When the scene itself changes from row to row (a striped patch on the
    left), the correction adds no lines to the flat right-hand side."""
    rng = np.random.default_rng(12)
    height, width = 1080, 1920
    offsets = rng.normal(0.0, 0.05, height).astype(np.float32)
    frame = rng.normal(65.0, 1.2, (height, width)).astype(np.float32)
    frame += offsets[:, np.newaxis]
    stripes = 40.0 * (np.arange(height) % 6 < 3).astype(np.float32)
    frame[:, : width * 2 // 5] += stripes[:, np.newaxis]
    raw = np.clip(np.rint(frame), 0, 1023).astype(np.uint16)

    estimate, weight = measure_row_offsets(raw)

    flat = offsets - offsets.mean()
    assert weight < 0.5
    assert (flat - estimate)[20:-20].std() <= 1.05 * flat[20:-20].std()


@pytest.mark.unit
def test_a_flat_frame_gets_no_correction() -> None:
    raw = np.full((240, 320), 240, dtype=np.uint16)

    estimate, weight = measure_row_offsets(raw)

    assert weight == 0.0
    assert not estimate.any()


@pytest.mark.unit
def test_row_correction_removes_stripes_from_the_grey() -> None:
    raw, _offsets = _row_noise_frame(9)
    grey = BayerGrey()

    plain = grey.convert(raw, pattern="BGGR", bit_depth=10).astype(np.float32)
    plain_stripes = plain[20:-20].mean(axis=1).std()
    corrected = grey.convert(
        raw, pattern="BGGR", bit_depth=10, row_offsets=estimate_row_offsets(raw)
    ).astype(np.float32)
    corrected_stripes = corrected[20:-20].mean(axis=1).std()

    assert corrected_stripes < 0.4 * plain_stripes
    assert abs(corrected.mean() - plain.mean()) < 0.5 * BayerGrey.scale(10)
