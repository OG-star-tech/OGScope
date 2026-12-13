"""RAW 马赛克直接出灰度 / Grey straight from the RAW Bayer mosaic.

不重建 RGB：OpenCV 的 Bayer→GRAY 把每个像素的灰度算成它自己的样本加上相邻
异色样本的加权和，权重正是双线性去马赛克后取 Rec.601 亮度会得到的权重。
细节与彩色路径相同，但不产生三个颜色平面；权重之和为 1，所以黑电平、白电平
和伽马都可以放到最后一张查找表里，黑电平以下的噪声在相邻样本合并之前也不会
被截成零。白平衡只作用于彩色模式：灰度直接按传感器的原始颜色加权。
No RGB is reconstructed: OpenCV's Bayer-to-GRAY makes each pixel's grey its
own sample plus a weighted sum of its differently coloured neighbours, with
exactly the weights that bilinear demosaicing followed by Rec. 601 luma would
give. Detail matches the colour path, but no colour planes are made. The
weights sum to 1, so the black level, white level and gamma all go into one
final lookup table, and noise below black is not clipped to zero before the
neighbours are combined. White balance only applies to colour mode: grey
weighs the sensor's own colours.

行噪声校正在合并之前、在 RAW 码值上估计并扣除：见 estimate_row_offsets。
Row noise is estimated in RAW codes and removed before the neighbours are
combined: see estimate_row_offsets.
"""

from __future__ import annotations

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

# 线性灰度用 15 位：留出 int16 原地扣除行偏移的余地，又保留插值的亚码值精度。
# Linear grey uses 15 bits: room to remove row offsets in place as int16, and
# the sub-code precision of the interpolation is kept.
LINEAR_BITS = 15

# 参考的同色行数：越长估计噪声越小，但越难跟上画面里快速的明暗变化。
# Same-colour rows in the references: longer means less estimation noise, but
# follows quick brightness changes in the scene less well.
ROW_REFERENCE_ROWS = 31


def estimate_row_offsets(
    raw: np.ndarray, *, column_step: int = 4, window: int = ROW_REFERENCE_ROWS
) -> np.ndarray:
    """估计每个传感器行的加性偏移（RAW 码值）/ Estimate each sensor row's
    additive offset, in RAW codes.

    见 measure_row_offsets；这里只返回偏移。
    See measure_row_offsets; this returns only the offsets.
    """
    return measure_row_offsets(raw, column_step=column_step, window=window)[0]


def measure_row_offsets(
    raw: np.ndarray,
    *,
    column_step: int = 4,
    window: int = ROW_REFERENCE_ROWS,
    clip: float = 3.0,
) -> tuple[np.ndarray, float]:
    """估计行偏移并按估计噪声缩小 / Estimate the row offsets, scaled down by
    their own estimation noise.

    两种估计在不同的画面里出错，所以每行取二者中绝对值较小的那个：
    Two estimates, which go wrong in different scenes, so each row takes the
    one with the smaller magnitude:

    - 行估计：每个颜色平面的每一行取四分位间均值，减去上下同色行的滑动中值。
      渐变和横贯画面的台阶边缘原样保留；但画面超过四分之一宽的逐行条纹会被
      当成行噪声。
      Row estimate: each plane row's interquartile mean minus a running median
      over the rows above and below of the same colour. Gradients and step
      edges across the frame pass through unchanged, but stripes in the scene
      wider than a quarter of the frame count as row noise.
    - 列估计：每个像素减去本列上下同色行的均值，差值超过 clip 倍噪声的像素
      （星点、条纹、边缘）不计，其余按行平均。条纹和渐变不影响它；但正好沿
      一行的边缘附近会偏。
      Column estimate: each pixel minus the mean of its own column's rows
      above and below of the same colour; pixels further off than clip times
      the noise (stars, stripes, edges) are left out, and the rest averaged
      per row. Stripes and gradients do not move it, but it is biased next to
      an edge that runs exactly along a row.

    行噪声横贯整行，两种估计都看得到；画面带来的偏差通常只有一种有。
    Row noise spans the whole row, so both see it; a scene usually fools only
    one of them.

    画面按列分成四块，第 1、3 块和第 2、4 块各估计一次。两半之差只剩估计噪声
    和画面内容带进来的部分，于是偏移乘以 1 − 差异方差 / 偏移方差：行噪声远大
    于二者的传感器（CM0 上约 0.97）几乎原样扣除；行噪声只有估计噪声那么大
    （SC230AI 约 0.15–0.4）时只扣一小部分，校正因此不会比不校正留下更多横纹。
    The frame is split into four column blocks, and blocks 1 and 3 and blocks
    2 and 4 are each estimated on their own. Their difference holds only the
    estimation noise and whatever the scene brings in, so the offsets are
    multiplied by 1 − difference variance / offset variance: a sensor whose
    row noise is far above both (about 0.97 on the CM0) gets almost the full
    correction; when the row noise is only as large as the estimation noise
    (about 0.15–0.4 on the SC230AI), only a small part is removed, so
    correcting never leaves more lines than not correcting.

    只看每 column_step 列中的一列，以节省时间。
    Only every column_step-th column of a plane is read, to save time.

    Args:
        raw: 二维 RAW 帧（整数码值或时域降噪后的浮点）/ 2-D RAW frame (integer
            codes, or float after temporal denoising).
        column_step: 每个平面隔几列取一列 / Read one plane column in this many.
        window: 参考的同色行数（奇数）/ Same-colour rows in the references (odd).
        clip: 列估计里不计的偏差，噪声的倍数 / Deviation, in noise multiples,
            beyond which the column estimate leaves a pixel out.

    Returns:
        (每个传感器行一个偏移 float32, 所乘的权重 0–1) / (one offset per sensor
        row as float32, the weight it was multiplied by, 0–1).
    """
    import cv2

    rows, cols = raw.shape[:2]
    offsets = np.zeros(rows, dtype=np.float32)
    height = rows - rows % 2
    width = cols - cols % 2
    step = max(1, int(column_step)) * 2
    window = max(3, int(window) | 1)
    half = window // 2
    count = len(range(0, width, step))
    if height < 4 or count < 8:
        return offsets, 0.0
    edge = np.linspace(0, count, 5).astype(int)
    first = int(edge[1] - edge[0] + edge[3] - edge[2])
    halves = (slice(0, first), slice(first, None))
    levels = np.empty((4, 2, height // 2), dtype=np.float32)
    residuals = []
    for plane_index, (y, x) in enumerate(((0, 0), (0, 1), (1, 0), (1, 1))):
        plane = raw[y:height:2, x:width:step]
        # 一次拷贝，把第 1、3 块排在前面：两半都成了连续切片。
        # One copy with blocks 1 and 3 first: both halves become plain slices.
        ordered = np.concatenate(
            (
                plane[:, edge[0] : edge[1]],
                plane[:, edge[2] : edge[3]],
                plane[:, edge[1] : edge[2]],
                plane[:, edge[3] : edge[4]],
            ),
            axis=1,
        )
        for h, columns in enumerate(halves):
            sample = ordered[:, columns]
            taken = sample.shape[1]
            low = taken // 4
            high = max(low + 1, taken - taken // 4)
            part = np.partition(sample, (low, high - 1), axis=1)
            levels[plane_index, h] = part[:, low:high].mean(axis=1, dtype=np.float32)
        column_mean = cv2.boxFilter(
            ordered, cv2.CV_32F, (1, window), borderType=cv2.BORDER_REPLICATE
        )
        residual = ordered.astype(np.float32) - column_mean
        # 均值里含像素自己的 1/window，乘回来 / The mean holds 1/window of the
        # pixel itself; scale that back out.
        residual *= window / (window - 1)
        residuals.append((y, residual))

    # 行估计的参考：两半的平均做一次滑动中值，两半共用。
    # Row estimate's reference: one running median of both halves' mean,
    # shared by the two halves.
    padded = np.pad(levels.mean(axis=1), ((0, 0), (half, half)), mode="edge")
    reference = np.median(sliding_window_view(padded, window, axis=1), axis=2)
    by_row = np.zeros((2, height), dtype=np.float32)
    by_column = np.zeros((2, height), dtype=np.float32)
    for plane_index, (y, _residual) in enumerate(residuals):
        by_row[:, y:height:2] += 0.5 * (
            levels[plane_index] - reference[plane_index].astype(np.float32)
        )

    sample = np.concatenate([r[::8, ::2].ravel() for _, r in residuals])
    limit = clip * max(1.4826 * float(np.median(np.abs(sample))), 1e-6)
    for y, residual in residuals:
        kept = np.abs(residual) < limit
        masked = residual * kept
        for h, columns in enumerate(halves):
            used = kept[:, columns].sum(axis=1)
            total = masked[:, columns].sum(axis=1)
            mean = np.where(used >= 8, total / np.maximum(used, 1), 0.0)
            by_column[h, y:height:2] += 0.5 * mean.astype(np.float32)

    smaller = np.abs(by_row.sum(axis=0)) <= np.abs(by_column.sum(axis=0))
    chosen = np.where(smaller, by_row, by_column)
    full = 0.5 * (chosen[0] + chosen[1])
    noise = 0.25 * float(np.var(chosen[0] - chosen[1]))
    variance = float(np.var(full))
    weight = float(np.clip(1.0 - noise / variance, 0.0, 1.0)) if variance > 0 else 0.0
    offsets[:height] = full * weight
    return offsets, weight


_GRAY_CODES = {
    "RGGB": "COLOR_BayerRGGB2GRAY",
    "BGGR": "COLOR_BayerBGGR2GRAY",
    "GRBG": "COLOR_BayerGRBG2GRAY",
    "GBRG": "COLOR_BayerGBRG2GRAY",
}


class BayerGrey:
    """复用缓冲的马赛克转线性灰度 / Mosaic to linear grey, with a reused buffer."""

    def __init__(self) -> None:
        self._mosaic: np.ndarray | None = None

    @staticmethod
    def scale(bit_depth: int) -> int:
        """一个 RAW 码值在线性灰度里的单位数 / Linear-grey units per RAW code."""
        return 1 << max(0, LINEAR_BITS - int(bit_depth))

    def convert(
        self,
        raw: np.ndarray,
        *,
        pattern: str,
        bit_depth: int,
        row_offsets: np.ndarray | None = None,
        black: float | None = None,
    ) -> np.ndarray:
        """返回线性灰度 uint16（未减黑电平，每码值 scale(bit_depth) 个单位）。

        给出 black 时，每个样本先截到黑电平再与相邻样本合并，与彩色路径相同：
        暗背景的噪声不展宽，gamma 曲线底部的颗粒更少，暗星也不被淹没。

        Return linear grey as uint16: black not yet subtracted, scale(bit_depth)
        units per RAW code. Rows and columns are trimmed to even counts. With
        black given, each sample is clipped at black before neighbouring samples
        are combined, as the colour path does: the noise of a dark background is
        not widened, so the foot of the gamma curve shows less grain and faint
        stars stand out.
        """
        import cv2

        rows, cols = raw.shape[:2]
        shape = (rows - rows % 2, cols - cols % 2)
        source = raw[: shape[0], : shape[1]]
        scale = self.scale(bit_depth)
        if self._mosaic is None or self._mosaic.shape != shape:
            self._mosaic = np.empty(shape, dtype=np.uint16)
        mosaic = self._mosaic
        ceiling = (1 << LINEAR_BITS) - 1
        if np.issubdtype(source.dtype, np.integer):
            np.left_shift(source, scale.bit_length() - 1, out=mosaic, casting="unsafe")
        else:
            # 时域降噪后的浮点 RAW 保留亚码值精度。
            # Float RAW from temporal denoising keeps sub-code precision.
            np.copyto(
                mosaic,
                np.clip(np.rint(source * scale), 0, ceiling),
                casting="unsafe",
            )
        if row_offsets is not None:
            shift = np.clip(
                np.rint(row_offsets[: shape[0]] * scale), -ceiling, ceiling
            ).astype(np.int16)
            # 样本都在 15 位以内，可当 int16 原地扣除，再把负数截回 0。
            # Samples fit in 15 bits, so they subtract in place as int16; any
            # that went negative are then clipped back to 0.
            signed = mosaic.view(np.int16)
            signed -= shift[:, np.newaxis]
            cv2.max(signed, 0, dst=signed)
        if black is not None:
            # 每个样本先截到黑电平 / Each sample is clipped at black first.
            floor = int(round(min(float(ceiling), max(0.0, float(black) * scale))))
            cv2.max(mosaic, floor, dst=mosaic)
        return cv2.cvtColor(mosaic, getattr(cv2, _GRAY_CODES[pattern]))


def build_grey_tone_lut(
    bit_depth: int, black: float, white: float, gamma: float
) -> np.ndarray:
    """线性灰度到 8 位：减黑电平、按白电平归一、伽马 / Linear grey to 8 bits:
    subtract black, normalise to white, gamma."""
    scale = BayerGrey.scale(bit_depth)
    span = max(1.0, float(white) - float(black))
    # 65536 项：任何 uint16 都是合法下标 / 65536 entries: any uint16 is a valid index.
    codes = np.arange(1 << 16, dtype=np.float32) / scale
    linear = np.clip((codes - float(black)) / span, 0.0, 1.0)
    return np.rint(np.power(linear, 1.0 / max(1.0, gamma)) * 255).astype(np.uint8)
