"""Unsupervised terrain classes: group the ground into types, without telling the model anything.

This does NOT predict traversability and is not fitted to Curiosity's traverse. It partitions every
cell of the routing grid into k statistically distinct terrain types using descriptors computed from
the HiRISE DEM and mosaic alone. The rover's track is never an input -- which is what makes it usable
afterwards as an INDEPENDENT check (see `scripts/train_terrain_classes.py`): if the rover clearly
favoured some classes over others, that is evidence, not circular reasoning.

The class names are OUR reading of each cluster's descriptor profile, not an output of the model and
not a geological identification. The model only says "these cells form a family".

Descriptors (per cell of the 4 m routing grid):
  slope_deg, roughness_m, curvature          shape of the ground, from the DEM
  brightness, brightness_std                 how the ground looks from orbit, from the HiRISE mosaic
  slope_std                                  how variable the steepness is nearby
  ripple_energy, ripple_anisotropy           periodic, directional texture -- what a dune field has and
                                             a rock slab does not. Brightness alone does not separate
                                             sand from rock here (tested by the team on Bagnold Dunes),
                                             so periodicity is measured explicitly.

Fitted centroids are stored as plain JSON, so building the package needs only numpy and scipy.
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
from scipy.ndimage import gaussian_filter, uniform_filter
from scipy.signal import fftconvolve

FEATURES = ["slope_deg", "roughness_m", "curvature", "brightness", "brightness_std", "slope_std",
            "ripple_energy", "ripple_anisotropy"]

SCHEMA_VERSION = 1

# Gabor bank, in pixels of the 2 m mosaic. Ripple trains at Gale are tens of metres across, so two
# wavelengths around 8 m and 16 m; below ~4 m the 2 m mosaic cannot resolve a periodic pattern at all.
GABOR_WAVELENGTHS_PX = (4.0, 8.0)
GABOR_ORIENTATIONS = 6


def _local_std(a: np.ndarray, size: int) -> np.ndarray:
    """Standard deviation in a size x size window (mean of squares minus square of mean)."""
    a = a.astype(np.float64)
    m = uniform_filter(a, size, mode="nearest")
    m2 = uniform_filter(a * a, size, mode="nearest")
    return np.sqrt(np.maximum(m2 - m * m, 0.0)).astype(np.float32)


def _gabor_kernel(wavelength: float, theta: float, gamma: float = 0.6):
    """Quadrature Gabor pair (even, odd) tuned to `wavelength` px along direction `theta`."""
    sigma = 0.56 * wavelength
    half = int(np.ceil(2.5 * sigma))
    y, x = np.mgrid[-half:half + 1, -half:half + 1].astype(np.float64)
    xr = x * np.cos(theta) + y * np.sin(theta)
    yr = -x * np.sin(theta) + y * np.cos(theta)
    env = np.exp(-(xr ** 2 + (gamma * yr) ** 2) / (2 * sigma ** 2))
    even = env * np.cos(2 * np.pi * xr / wavelength)
    odd = env * np.sin(2 * np.pi * xr / wavelength)
    return even - even.mean(), odd - odd.mean()      # zero-mean: ignore flat brightness


def ripple_texture(brightness2m: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """(energy, anisotropy) of periodic texture, on the same grid as the input.

    `energy` is how strong the strongest oriented ripple response is; `anisotropy` is how much that
    direction stands out from the others (1 = one dominant direction, 0 = the same in every direction).
    A dune field is strong and directional; a rough rock field is strong but not directional.
    """
    a = brightness2m.astype(np.float64)
    a = a - gaussian_filter(a, 8.0)                  # drop regional brightness, keep local pattern
    responses = []
    for lam in GABOR_WAVELENGTHS_PX:
        for i in range(GABOR_ORIENTATIONS):
            even, odd = _gabor_kernel(lam, np.pi * i / GABOR_ORIENTATIONS)
            re = fftconvolve(a, even, mode="same")
            im = fftconvolve(a, odd, mode="same")
            responses.append(gaussian_filter(np.hypot(re, im), 2.0))
    r = np.stack(responses)
    hi = r.max(axis=0)
    mean = r.mean(axis=0)
    energy = hi.astype(np.float32)
    anisotropy = np.where(hi > 1e-6, 1.0 - mean / np.maximum(hi, 1e-6), 0.0).astype(np.float32)
    return energy, anisotropy


def feature_stack(elev: np.ndarray, slope: np.ndarray, brightness: np.ndarray,
                  ripple_energy: np.ndarray, ripple_anisotropy: np.ndarray,
                  window: int = 5) -> np.ndarray:
    """(F, H, W) float32 descriptor stack on the routing grid, in the order of `FEATURES`."""
    shapes = {a.shape for a in (elev, slope, brightness, ripple_energy, ripple_anisotropy)}
    if len(shapes) != 1:
        raise ValueError(f"inputs must share one shape, got {shapes}")
    z = elev.astype(np.float64)
    smooth = gaussian_filter(z, 1.0)
    curvature = (np.gradient(np.gradient(smooth, axis=0), axis=0)
                 + np.gradient(np.gradient(smooth, axis=1), axis=1)).astype(np.float32)
    return np.stack([
        slope.astype(np.float32),
        _local_std(elev, window),
        curvature,
        brightness.astype(np.float32),
        _local_std(brightness, window),
        _local_std(slope, window),
        ripple_energy.astype(np.float32),
        ripple_anisotropy.astype(np.float32),
    ]).astype(np.float32)


def assign(model: dict, feats: np.ndarray) -> np.ndarray:
    """(H, W) uint8 class index per cell: nearest centroid in standardised space. numpy only."""
    if model["features"] != FEATURES:
        raise ValueError(f"model was fitted on {model['features']}, this build computes {FEATURES}")
    mean = np.asarray(model["mean"], dtype=np.float64)[:, None, None]
    scale = np.asarray(model["scale"], dtype=np.float64)[:, None, None]
    x = (feats - mean) / scale                                   # (F, H, W)
    centroids = np.asarray(model["centroids"], dtype=np.float64)  # (k, F)
    best = None, None
    for i, c in enumerate(centroids):
        d = ((x - c[:, None, None]) ** 2).sum(axis=0)
        best = (d, np.full(d.shape, i, dtype=np.uint8)) if best[0] is None else (
            np.minimum(best[0], d), np.where(d < best[0], i, best[1]).astype(np.uint8))
    return best[1]


def smooth_classes(labels: np.ndarray, k: int, size: int = 5) -> np.ndarray:
    """Majority (modal) filter: replace each cell by the commonest class in a size x size window.

    k-means labels every cell independently, so a continuum of ground comes out as salt-and-pepper
    speckle that no one can read on a map. The modal filter is the standard cleanup for a classified
    raster: it removes isolated cells while keeping boundaries where a class genuinely dominates. It
    changes how the layer LOOKS, never what the model fitted -- the checks in the training script are
    computed on the raw labels.
    """
    if size <= 1:
        return labels
    votes = np.stack([uniform_filter((labels == i).astype(np.float32), size, mode="nearest")
                      for i in range(k)])
    return votes.argmax(axis=0).astype(np.uint8)


def describe(centroid: np.ndarray, names: list[str], terms: int = 2) -> str:
    """Short human reading of a standardised centroid: the descriptors that stand out, high or low.

    This is a label we write from the numbers, never a geological identification by the model.
    `terms` is raised by the caller when two classes would otherwise read the same.
    """
    words = {"slope_deg": ("steep", "flat"), "roughness_m": ("rough", "smooth"),
             "curvature": ("convex", "concave"), "brightness": ("bright", "dark"),
             "brightness_std": ("mottled", "even"), "slope_std": ("broken", "uniform"),
             "ripple_energy": ("patterned", "featureless"),
             "ripple_anisotropy": ("directional", "non-directional")}
    order = np.argsort(-np.abs(centroid))
    picked = [words[names[i]][0 if centroid[i] > 0 else 1] for i in order[:terms] if abs(centroid[i]) > 0.2]
    return " + ".join(picked) if picked else "average ground"


def load_model(path: str | Path) -> dict:
    model = json.loads(Path(path).read_text(encoding="utf-8"))
    missing = {"features", "mean", "scale", "centroids", "classes"} - set(model)
    if missing:
        raise ValueError(f"{path}: model is missing {sorted(missing)}")
    return model


def save_model(path: str | Path, *, mean, scale, centroids, classes: list[dict],
               metrics: dict, notes: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "schema_version": SCHEMA_VERSION,
        "model": "k-means on standardised terrain descriptors (unsupervised)",
        "target": "none - this model is not fitted to any label, and never sees Curiosity's traverse",
        "features": FEATURES,
        "mean": [float(v) for v in mean],
        "scale": [float(v) for v in scale],
        "centroids": [[float(v) for v in c] for c in centroids],
        "classes": classes,
        "metrics": metrics,
        "notes": notes,
    }, indent=1, ensure_ascii=False), encoding="utf-8")
