"""错误星对的剔除与重新拟合 / Dropping wrong star pairs and fitting again."""

import math

import numpy as np
import pytest
from scipy.spatial.transform import Rotation

from ogscope.algorithms.plate_solve import solver as solver_module
from ogscope.algorithms.plate_solve.mismatched_pairs import (
    MIN_KEPT_PAIRS,
    drop_mismatched_pairs,
)
from ogscope.domain.analysis.astrometry import attach_polar_solution
from ogscope.vendor.tetra3 import Tetra3

HEIGHT, WIDTH = 720, 1280
FOV_DEG = 12.57
DISTORTION = 0.002
ARCSEC_PER_PX = FOV_DEG * 3600 / WIDTH
# 质心噪声（二维均方根）与错误星对的距离，取自真实夜空解算 / The centroid noise (two-dimensional RMS) and how far off a wrong pair is, as real solves have them.
NOISE_ARCSEC = 11.0
WRONG_ARCSEC = 415.0
STARS = 40
ATTITUDE = Rotation.from_euler("zyx", [123.0, -41.0, 17.0], degrees=True).as_matrix().T


def _focal_px() -> float:
    return WIDTH / (2 * math.tan(math.radians(FOV_DEG) / 2))


def _layout() -> np.ndarray:
    """互相远离的恒星像面位置（y, x）/ Image positions (y, x) of stars well apart from each other."""
    rng = np.random.default_rng(3)
    spread: list[np.ndarray] = []
    while len(spread) < STARS:
        spot = rng.uniform([20, 20], [HEIGHT - 20, WIDTH - 20])
        # 匹配半径为 12.8 像素 / The match radius is 12.8 pixels.
        if all(np.linalg.norm(spot - other) > 60 for other in spread):
            spread.append(spot)
    return np.array(spread)


def _sky(spots: np.ndarray) -> np.ndarray:
    """图像位置对应的天球单位矢量，独立于被测实现 / Sky directions of image positions, apart from the code under test."""
    offset = spots - [HEIGHT / 2, WIDTH / 2]
    radius2 = np.sum(offset**2, axis=1) / (WIDTH / 2) ** 2
    flat = offset * ((1 - DISTORTION * radius2) / (1 - DISTORTION))[:, None]
    rays = np.column_stack((np.full(len(flat), _focal_px()), -flat[:, 1], -flat[:, 0]))
    rays /= np.linalg.norm(rays, axis=1)[:, None]
    return rays @ ATTITUDE


@pytest.fixture(scope="module")
def tetra(tmp_path_factory):
    """只含本星场的真实 Tetra3 与图案库 / The real Tetra3 with a pattern database of this field only."""
    folder = tmp_path_factory.mktemp("mismatched_pairs")
    sky = _sky(_layout())
    table = np.zeros((STARS, 6), dtype=np.float32)
    table[:, 0] = np.arctan2(sky[:, 1], sky[:, 0]) % (2 * math.pi)
    table[:, 1] = np.arcsin(sky[:, 2])
    table[:, 5] = np.linspace(1, 6, STARS)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            Tetra3,
            "_build_catalog_path",
            staticmethod(lambda _: ("hip_main", folder / "synthetic")),
        )
        patch.setattr(
            Tetra3,
            "_load_catalog",
            staticmethod(lambda *args: (table, np.arange(STARS), 2000.0)),
        )
        made = Tetra3(load_database=None)
        database = folder / "synthetic_database"
        made.generate_database(
            max_fov=13,
            save_as=database,
            lattice_field_oversampling=10,
            patterns_per_lattice_field=20,
            verification_stars_per_fov=100,
            star_max_magnitude=7,
            epoch_proper_motion=2026,
        )
        made.load_database(database)
    return made


def _spots(
    wrong: int, *, pairs: int = 38, noise_arcsec: float = NOISE_ARCSEC, seed: int = 1
) -> np.ndarray:
    """``pairs`` 个光点，末 ``wrong`` 个在没有成像的恒星旁 / ``pairs`` spots, the last ``wrong`` beside stars that gave none."""
    rng = np.random.default_rng(seed)
    spots = _layout()[:pairs].copy()
    spots += rng.normal(size=spots.shape) * noise_arcsec / math.sqrt(2) / ARCSEC_PER_PX
    for index in range(pairs - wrong, pairs):
        angle = rng.uniform(0, 2 * math.pi)
        spots[index] = _layout()[index] + (WRONG_ARCSEC / ARCSEC_PER_PX) * np.array(
            [math.sin(angle), math.cos(angle)]
        )
    return spots


def _solve(tetra, spots: np.ndarray) -> dict:
    return tetra.solve_from_centroids(
        spots, (HEIGHT, WIDTH), fov_estimate=FOV_DEG, return_matches=True
    )


def _result(raw: dict, spots: np.ndarray):
    return solver_module._tetra_dict_to_result(
        raw,
        len(spots),
        "test",
        centroids_yx=spots,
        frame_shape_original=(HEIGHT, WIDTH),
        solve_shape=(HEIGHT, WIDTH),
    )


def _pointing_error_arcsec(ra_deg: float, dec_deg: float) -> float:
    ra, dec = math.radians(ra_deg), math.radians(dec_deg)
    view = [math.cos(dec) * math.cos(ra), math.cos(dec) * math.sin(ra), math.sin(dec)]
    return math.degrees(float(np.linalg.norm(np.array(view) - ATTITUDE[0]))) * 3600


@pytest.mark.parametrize("wrong,before", [(1, 66), (2, 95)])
def test_wrong_pairs_leave_no_trace(tetra, wrong, before):
    spots = _spots(wrong)
    raw = _solve(tetra, spots)
    # Tetra3 接受了错误星对，RMSE 与现场记录一致 / Tetra3 took the wrong pairs, with the RMSE seen in the field.
    assert raw["Matches"] == 38
    assert raw["RMSE"] == pytest.approx(before, abs=6)
    assert _pointing_error_arcsec(raw["RA"], raw["Dec"]) > 5

    result = _result(raw, spots)
    assert result.status == "MATCH_FOUND"
    assert result.matches == 38 - wrong
    assert result.raw["mismatched_pairs"] == wrong
    assert result.rmse_arcsec < 14
    assert result.raw["P90E"] <= result.raw["MAXE"] < 3 * ARCSEC_PER_PX
    assert _pointing_error_arcsec(result.ra_deg, result.dec_deg) < 4
    assert result.fov_deg == pytest.approx(FOV_DEG, abs=0.005)
    assert result.raw["distortion"] == pytest.approx(DISTORTION, abs=0.002)
    # 叠加层与星号同步，错误光点仍列在全部质心中 / The overlay follows; the stray spots stay among all the centroids.
    matched = result.solve_overlay["stars_matched"]
    assert len(matched) == len(result.raw["matched_catID"]) == 38 - wrong
    for spot in spots[38 - wrong :]:
        assert not any(
            math.hypot(star["y"] - spot[0], star["x"] - spot[1]) < 1 for star in matched
        )
    assert len(result.solve_overlay["stars_all_centroids"]) == 38


def test_the_attitude_fitted_for_the_pole_is_clean_too(tetra, monkeypatch):
    spots = _spots(1)
    raw = _solve(tetra, spots)

    def astronomy(result) -> dict:
        row = {
            **result.to_dict(),
            "observation_time_utc": "2026-10-31T00:00:00Z",
        }
        return attach_polar_solution(row)["astronomy"]

    clean = astronomy(_result(raw, spots))
    monkeypatch.setattr(solver_module, "drop_mismatched_pairs", lambda out, _: out)
    pulled = astronomy(_result(raw, spots))
    assert pulled["fit_rmse_arcsec"] > 60
    assert clean["fit_rmse_arcsec"] < 14
    assert clean["matched_stars"] == pulled["matched_stars"] - 1


def test_a_clean_solve_stays_exactly_as_it_was(tetra):
    raw = _solve(tetra, _spots(0))
    assert raw["RMSE"] < 14
    assert drop_mismatched_pairs(raw, (HEIGHT, WIDTH)) is raw


@pytest.mark.parametrize(
    "spots",
    [
        pytest.param(_spots(0, noise_arcsec=110.0), id="every pair far off"),
        pytest.param(_spots(12), id="a third of the pairs wrong"),
    ],
)
def test_a_bad_solve_keeps_its_high_rmse(tetra, spots):
    raw = _solve(tetra, spots)
    assert raw["RMSE"] > 90
    assert drop_mismatched_pairs(raw, (HEIGHT, WIDTH)) is raw


def test_few_pairs_are_not_thinned_out(tetra):
    """剔除后不足八对时保持原解 / Left alone when fewer than eight pairs would be kept."""
    raw = _solve(tetra, _spots(1, pairs=MIN_KEPT_PAIRS))
    assert raw["Matches"] == MIN_KEPT_PAIRS
    assert drop_mismatched_pairs(raw, (HEIGHT, WIDTH)) is raw
    one_more = _solve(tetra, _spots(1, pairs=MIN_KEPT_PAIRS + 1))
    assert one_more["Matches"] == MIN_KEPT_PAIRS + 1
    kept = drop_mismatched_pairs(one_more, (HEIGHT, WIDTH))
    assert (kept["Matches"], kept["mismatched_pairs"]) == (MIN_KEPT_PAIRS, 1)


def test_a_solution_without_a_distortion_gets_none(tetra):
    """未求畸变的求解器也能剔除 / A solver that fits no distortion is served as well."""
    raw = {**_solve(tetra, _spots(1)), "distortion": None}
    kept = drop_mismatched_pairs(raw, (HEIGHT, WIDTH))
    assert kept["distortion"] is None
    assert kept["mismatched_pairs"] == 1 and kept["RMSE"] < 20
    assert _pointing_error_arcsec(kept["RA"], kept["Dec"]) < 5


@pytest.mark.parametrize(
    "change",
    [
        {"matched_centroids": None},
        {"matched_stars": []},
        {"matched_stars": [[1.0, 2.0, 3.0]]},
        {"FOV": None},
        {"matched_centroids": [["x", "y"]] * 38},
    ],
)
def test_what_cannot_be_checked_is_passed_on(tetra, change):
    raw = {**_solve(tetra, _spots(1)), **change}
    assert drop_mismatched_pairs(raw, (HEIGHT, WIDTH)) is raw
