"""剔除已接受匹配中的错误星对 / Drop the pairs that do not belong from an accepted match.

Tetra3 接受姿态后，会把每个质心配给匹配半径（画幅宽度的 1%，12.5° 视场下约 450″）内的
星库恒星。星库外的光点因此可能配到数百角秒外的邻近恒星：38 对中只要有一对错误，RMSE 就由
约 11″ 升至约 67″，并把姿态拉偏约 10″。此处以其余星对为准找出这类星对，用保留的星对重新拟合
姿态、视场与畸变。没有错误星对的解原样返回；大量星对偏差较大的解也原样返回，使其 RMSE 如实偏高。

Once Tetra3 accepts an attitude it pairs every centroid with a catalogue star
within the match radius (1% of the picture's width, about 450 arcsec across a
12.5 degree field). A spot the catalogue does not have can so be paired with a
neighbour hundreds of arcseconds away: one such pair among 38 raises the RMSE
from about 11 to about 67 arcsec and pulls the attitude off by about 10. This
finds those pairs by the others and fits attitude, field of view and distortion
again from the ones kept. A solve without such a pair comes back as it was, and
so does one with many large residuals, whose RMSE has to say so.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np

# 保留的星对不得少于此数：更少时无法判断哪一对错误，也不应使原本可用的解变得不可用。
# Never keep fewer pairs than this: with fewer there is no telling which one is
# wrong, and a solve that was good enough must not fall short of stars.
MIN_KEPT_PAIRS = 8
# 至多剔除的比例；超过时问题在于解算本身 / At most this share may go; beyond it the solve itself is at fault.
MAX_DROPPED_FRACTION = 0.2
# 限值：质心噪声（单轴）的倍数，且不低于数个像素 / The limit: a multiple of the centroids' noise (one axis), and at least a few pixels.
LIMIT_SIGMAS = 5.0
LIMIT_FLOOR_PX = 3.0
# 保留的星对须彼此吻合到此均方根以内，否则其中仍有错误星对 / The pairs kept must agree to this RMS, or a wrong one is still among them.
MAX_KEPT_RMS_PX = 1.5
# 二维残差的中位数与单轴标准差之比 / The median of a two-dimensional residual over the deviation along one axis.
_MEDIAN_PER_SIGMA = math.sqrt(2 * math.log(2))
# 姿态与镜头参数交替拟合的次数 / How often attitude and lens are fitted in turn.
_FIT_PASSES = 4
# 选择星对的最多轮数；通常两三轮即稳定 / The most rounds of choosing pairs; two or three usually settle it.
_MAX_ROUNDS = 8

_Fit = tuple[np.ndarray, float, float]


def _rays(offsets: np.ndarray, focal: float, distortion: float) -> np.ndarray:
    """像面位置的单位视线（前/左/上）/ Unit lines of sight (forward/left/up) of image positions.

    ``offsets`` 为相对画面中心向左、向上的偏移，``focal`` 为焦距，均以半幅宽度为单位；
    畸变定义与 Tetra3 相同：r_u = r_d (1 - k r_d²) / (1 - k)。
    ``offsets`` run left and up from the picture's centre and ``focal`` is the
    focal length, both in half widths; the distortion is Tetra3's:
    r_u = r_d (1 - k r_d²) / (1 - k).
    """
    radius2 = np.sum(offsets**2, axis=1)
    flat = offsets * ((1 - distortion * radius2) / (1 - distortion) / focal)[:, None]
    rays = np.column_stack((np.ones(len(flat)), flat))
    return rays / np.linalg.norm(rays, axis=1)[:, None]


def _fit(
    offsets: np.ndarray,
    sky: np.ndarray,
    focal: float,
    distortion: float,
    *,
    fit_distortion: bool,
) -> _Fit:
    """最小二乘拟合姿态、焦距与畸变 / Least-squares attitude, focal length and distortion.

    姿态固定时，offsets = focal (1 - k) · tangent + k r² · offsets 对两个镜头参数为线性。
    With the attitude held, offsets = focal (1 - k) · tangent + k r² · offsets
    is linear in the two lens terms.
    """
    radius2 = np.sum(offsets**2, axis=1)[:, None]
    rotation = np.eye(3)
    for _ in range(_FIT_PASSES):
        u, _, vt = np.linalg.svd(_rays(offsets, focal, distortion).T @ sky)
        rotation = u @ np.diag([1.0, 1.0, np.linalg.det(u @ vt)]) @ vt
        camera = sky @ rotation.T
        tangent = (camera[:, 1:] / camera[:, :1]).ravel()
        if fit_distortion:
            terms = np.column_stack((tangent, (radius2 * offsets).ravel()))
            scale, distortion = np.linalg.lstsq(terms, offsets.ravel(), rcond=None)[0]
        else:
            scale = float(tangent @ offsets.ravel()) / float(tangent @ tangent)
        focal = float(scale) / (1 - float(distortion))
    return rotation, focal, float(distortion)


def _residuals(offsets: np.ndarray, sky: np.ndarray, fit: _Fit) -> np.ndarray:
    """各星对的角残差（角秒）/ Each pair's angular residual in arcseconds."""
    rotation, focal, distortion = fit
    chord = np.linalg.norm(_rays(offsets, focal, distortion) @ rotation - sky, axis=1)
    return np.degrees(2 * np.arcsin(np.clip(chord / 2, 0, 1))) * 3600


def _consistent_pairs(
    offsets: np.ndarray,
    sky: np.ndarray,
    focal: float,
    distortion: float,
    *,
    fit_distortion: bool,
    pixel_arcsec: float,
) -> tuple[np.ndarray, _Fit, np.ndarray] | None:
    """属于该解的星对、其拟合与全部残差 / The pairs that belong, their fit, and every residual.

    无需或无法剔除时返回 None，解保持原样。先只用残差最小的五分之四拟合，使错误星对无法
    拉偏判断它们的那次拟合；再按噪声定限，收回限值内的全部星对。
    None leaves the solve alone. The closest four fifths are fitted first, so
    that a wrong pair cannot pull the fit that judges it; then the noise sets
    the limit, and every pair within it is taken back.
    """
    count = len(offsets)
    allowed = min(int(count * MAX_DROPPED_FRACTION), count - MIN_KEPT_PAIRS)
    floor = LIMIT_FLOOR_PX * pixel_arcsec
    if allowed < 1:
        return None

    def fitted(chosen: np.ndarray) -> tuple[_Fit, np.ndarray]:
        fit = _fit(
            offsets[chosen],
            sky[chosen],
            focal,
            distortion,
            fit_distortion=fit_distortion,
        )
        return fit, _residuals(offsets, sky, fit)

    kept = np.ones(count, dtype=bool)
    fit, residuals = fitted(kept)
    if residuals.max() <= floor:
        return None
    for _ in range(_MAX_ROUNDS):
        closest = np.zeros(count, dtype=bool)
        closest[np.argsort(residuals, kind="stable")[: count - allowed]] = True
        if np.array_equal(closest, kept):
            break
        kept = closest
        fit, residuals = fitted(kept)
    for _ in range(_MAX_ROUNDS):
        sigma = float(np.median(residuals)) / _MEDIAN_PER_SIGMA
        within = residuals <= max(floor, LIMIT_SIGMAS * sigma)
        if count - int(within.sum()) > allowed:
            # 偏差大的星对过多：问题在解算本身，保留其高 RMSE / Too many are off: the solve is at fault, and its RMSE says so.
            return None
        if np.array_equal(within, kept):
            break
        kept = within
        fit, residuals = fitted(kept)
    rms = float(np.sqrt(np.mean(residuals[kept] ** 2)))
    if kept.all() or rms > MAX_KEPT_RMS_PX * pixel_arcsec:
        # 其余星对彼此也不一致：这不是个别错误星对 / The rest do not agree either: this is no matter of a stray pair.
        return None
    return kept, fit, residuals


def drop_mismatched_pairs(
    solution: dict[str, Any], solve_shape: tuple[int, int]
) -> dict[str, Any]:
    """返回剔除错误星对后的解 / The solution without the pairs that do not belong.

    ``solution`` 为 ``solve_from_centroids(..., return_matches=True)`` 的输出，
    ``solve_shape`` 为解算图像的 (高, 宽)。剔除时更新 RA、Dec、Roll、FOV、distortion、RMSE、
    P90E、MAXE、Matches 与 matched_*，定义均与 Tetra3 相同，并以 ``mismatched_pairs`` 给出
    剔除数；Prob 仍为 Tetra3 接受该匹配时的值。没有可剔除的星对时返回 ``solution`` 本身。
    ``solution`` is what ``solve_from_centroids(..., return_matches=True)`` gave
    and ``solve_shape`` the solved picture's (height, width). When pairs go, RA,
    Dec, Roll, FOV, distortion, RMSE, P90E, MAXE, Matches and matched_* are
    those of the pairs kept, each defined as Tetra3 defines it, and
    ``mismatched_pairs`` counts the ones dropped; Prob stays the one Tetra3
    accepted the match with. With nothing to drop it is ``solution`` itself.
    """
    centroids = solution.get("matched_centroids")
    stars = solution.get("matched_stars")
    if not centroids or not stars or len(centroids) != len(stars):
        return solution
    # 未求畸变的解（distortion 为 None）只拟合焦距 / A solve without a distortion gets the focal length only.
    fit_distortion = solution.get("distortion") is not None
    try:
        height, width = float(solve_shape[0]), float(solve_shape[1])
        fov_deg = float(solution["FOV"])
        positions = np.asarray(centroids, dtype=np.float64)[:, :2]
        offsets = (np.array([height, width]) / 2 - positions)[:, ::-1] * (2 / width)
        ra, dec = np.radians(np.asarray(stars, dtype=np.float64)[:, :2]).T
        sky = np.column_stack(
            (np.cos(dec) * np.cos(ra), np.cos(dec) * np.sin(ra), np.sin(dec))
        )
        chosen = _consistent_pairs(
            offsets,
            sky,
            1 / math.tan(math.radians(fov_deg) / 2),
            float(solution["distortion"]) if fit_distortion else 0.0,
            fit_distortion=fit_distortion,
            pixel_arcsec=fov_deg * 3600 / width,
        )
    except (
        KeyError,
        TypeError,
        ValueError,
        IndexError,
        ZeroDivisionError,
        np.linalg.LinAlgError,
    ):
        # 复核失败不得使有效解失效 / A check that cannot be made never costs a valid solve.
        return solution
    if chosen is None:
        return solution
    kept, (rotation, focal, distortion), residuals = chosen
    errors = np.sort(residuals[kept])
    result = {
        **solution,
        "RA": math.degrees(math.atan2(rotation[0, 1], rotation[0, 0])) % 360,
        "Dec": math.degrees(math.asin(float(np.clip(rotation[0, 2], -1, 1)))),
        "Roll": math.degrees(math.atan2(rotation[1, 2], rotation[2, 2])) % 360,
        "FOV": math.degrees(2 * math.atan(1 / focal)),
        "distortion": distortion if fit_distortion else None,
        "RMSE": float(np.sqrt(np.mean(errors**2))),
        "P90E": float(errors[int(0.9 * (len(errors) - 1))]),
        "MAXE": float(errors[-1]),
        "Matches": len(errors),
        "mismatched_pairs": len(kept) - len(errors),
    }
    for key in ("matched_centroids", "matched_stars", "matched_catID"):
        rows = solution.get(key)
        if rows is not None and len(rows) == len(kept):
            result[key] = [row for row, keep in zip(rows, kept) if keep]
    return result
