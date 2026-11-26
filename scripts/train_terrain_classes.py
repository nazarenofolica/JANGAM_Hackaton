"""Fit unsupervised terrain classes, then check them against things the model never saw.

    python scripts/train_terrain_classes.py configs/packages/gale_radar.yaml

Reads only `data/raw/` (the DEM, the HiRISE mosaic and the JPL waypoints) and writes
`models/terrain_classes.json`. Nothing in `data/processed/` is touched; rebuild the package with
`scripts/build_package.py` to paint the classes on the map.

The model is unsupervised: it is given no labels and never sees Curiosity's traverse. That is what
makes the two checks below meaningful rather than circular.

  k sweep      silhouette score over k, so k is chosen rather than guessed.
  check A      Are the classes around the three Bagnold Dunes stops different from the classes around
               the ridge and butte stops? Known ground truth about real places, used only to read the
               clusters, never to fit them.
  check B      Which classes did Curiosity actually drive on? The traverse was not an input, so this
               is independent evidence about which ground a rover found workable.

scikit-learn is needed here, not to build the package: only centroids are stored.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import tifffile
import yaml
from PIL import Image
from sklearn.cluster import KMeans
from sklearn.metrics import silhouette_score

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from marswalk import stops as stops_mod, terrain, terrain_classes as tc  # noqa: E402
from marswalk.geo import Grid  # noqa: E402

SEED = 0
K_RANGE = range(3, 9)
SILHOUETTE_SAMPLE = 20000
STOP_RADIUS_M = 60.0      # cells this close to a stop describe that place
TRACK_M = 25.0            # cells this close to the traverse count as "the rover drove here"

# Muted enough to sit under the route, the hazard mask and the stop markers without competing.
PALETTE = ["#7E8CE0", "#D9B36B", "#6FBFA8", "#C38FD9", "#8FA3B8", "#B5739E", "#9FBF6F", "#D98F8F"]

DUNE_STOPS = ["Bagnold Dunes", "Bagnold Dunes South", "Bagnold Dunes West End"]
ROCK_STOPS = ["Vera Rubin Ridge", "Top of Vera Rubin Ridge", "Murray Buttes", "Marias Pass"]


def cells_near(grid, named, names, radius_m):
    """Boolean mask of routing cells within `radius_m` of any of the named waypoints."""
    rows, cols = np.mgrid[0:grid.height, 0:grid.width]
    x, y = grid.rowcol_to_xy(rows, cols)
    m = np.zeros(x.shape, dtype=bool)
    for n in names:
        if n not in named:
            continue
        sx, sy = grid.lonlat_to_xy(*named[n])
        m |= np.hypot(x - sx, y - sy) <= radius_m
    return m


def main(config_path: str) -> int:
    cfg = yaml.safe_load(Path(config_path).read_text(encoding="utf-8"))
    P = {k: ROOT / v for k, v in cfg["inputs"].items()}
    T = cfg["terrain"]
    tcc = cfg.get("terrain_classes") or {}

    print("terrain: loading DEM and HiRISE mosaic")
    meta = json.loads(P["dem_meta"].read_text(encoding="utf-8"))
    dem = tifffile.imread(P["dem"]).astype(np.float32)
    g2 = Grid.from_sidecar(meta)
    hir = np.array(Image.open(P["hirise"]).convert("L")).astype(np.float32)
    slope2 = terrain.slope_deg(dem, g2.px_x_m, g2.px_y_m, T["smoothing_sigma_px"])
    block = T["routing_block"]
    g4, elev4, slope4 = terrain.routing_grid(dem, slope2, g2, block)

    print("texture: Gabor bank on the 2 m mosaic (periodic, directional pattern)")
    energy2, aniso2 = tc.ripple_texture(hir)
    feats = tc.feature_stack(elev4, slope4,
                             terrain.aggregate(hir, block, "mean"),
                             terrain.aggregate(energy2, block, "mean"),
                             terrain.aggregate(aniso2, block, "mean"))
    H, W = elev4.shape
    X = feats.reshape(len(tc.FEATURES), -1).T.astype(np.float64)
    mu, sd = X.mean(0), X.std(0) + 1e-9
    Xs = (X - mu) / sd
    print(f"  {H * W} cells x {len(tc.FEATURES)} descriptors")

    rng = np.random.default_rng(SEED)
    sample = rng.choice(len(Xs), min(SILHOUETTE_SAMPLE, len(Xs)), replace=False)
    print(f"choosing k: silhouette on {len(sample)} sampled cells")
    scores = {}
    for k in K_RANGE:
        km = KMeans(n_clusters=k, n_init=4, random_state=SEED).fit(Xs)
        scores[k] = float(silhouette_score(Xs[sample], km.labels_[sample]))
        print(f"  k={k}: silhouette {scores[k]:.3f}")
    # The silhouette curve here is flat (no strongly separated natural classes), so the best k wins by
    # noise. Take the SMALLEST k within 1% of the best instead: same quality, fewer classes to read on
    # a legend, and no pretending the data supports a distinction it does not.
    best = max(scores.values())
    auto = min(a for a, b in scores.items() if b >= best * 0.99)
    k = int(tcc.get("k") or auto)
    print(f"  -> k = {k}" + ("  (fixed in the config)" if tcc.get("k")
                             else f"  (smallest k within 1% of the best silhouette {best:.3f})"))

    km = KMeans(n_clusters=k, n_init=10, random_state=SEED).fit(Xs)
    labels = km.labels_.reshape(H, W)
    order = np.argsort(-np.bincount(km.labels_, minlength=k))      # biggest class first, stable ids
    remap = np.zeros(k, dtype=np.uint8)
    for new, old in enumerate(order):
        remap[old] = new
    labels = remap[labels]
    centroids = km.cluster_centers_[order]

    named = stops_mod.load_named_waypoints(P["waypoints_named"])
    track = stops_mod.curiosity_track(P["waypoints_jpl"], g2, dem)

    # ---- check A: do the dune stops and the rock stops sit on different classes? ----
    print(f"\ncheck A: class mix within {STOP_RADIUS_M:.0f} m of known places (never used to fit)")
    dunes = cells_near(g4, named, DUNE_STOPS, STOP_RADIUS_M)
    rocks = cells_near(g4, named, ROCK_STOPS, STOP_RADIUS_M)
    overall = np.bincount(labels.ravel(), minlength=k) / labels.size
    share_d = np.bincount(labels[dunes], minlength=k) / max(dunes.sum(), 1)
    share_r = np.bincount(labels[rocks], minlength=k) / max(rocks.sum(), 1)

    # ---- check B: which classes did Curiosity actually drive on? ----
    print(f"check B: class mix within {TRACK_M:.0f} m of Curiosity's traverse (never used to fit)")
    from scipy.spatial import cKDTree
    xy = []
    pts = np.array([[p["x"], p["y"]] for p in track])
    for a, b in zip(pts[:-1], pts[1:]):
        L = float(np.hypot(*(b - a)))
        if L <= 200:
            xy.append(np.linspace(a, b, max(2, int(L / 2) + 1)))
    rows, cols = np.mgrid[0:H, 0:W]
    cx, cy = g4.rowcol_to_xy(rows, cols)
    d, _ = cKDTree(np.vstack(xy)).query(np.column_stack([cx.ravel(), cy.ravel()]))
    on_track = (d.reshape(H, W) <= TRACK_M)
    share_t = np.bincount(labels[on_track], minlength=k) / max(on_track.sum(), 1)

    readings = [tc.describe(c, tc.FEATURES) for c in centroids]
    for terms in (3, 4):                   # two classes must never read the same on the legend
        if len(set(readings)) == len(readings):
            break
        readings = [tc.describe(c, tc.FEATURES, terms) for c in centroids]

    classes = []
    print(f"\n{'id':>2} {'colour':8} {'area':>6} {'dunes':>7} {'rocks':>7} {'rover':>7}  reading")
    for i in range(k):
        pref = share_t[i] / overall[i] if overall[i] > 0 else 0.0
        reading = readings[i]
        classes.append({
            "id": i, "color": PALETTE[i % len(PALETTE)], "reading": reading,
            "area_share": round(float(overall[i]), 4),
            "share_near_dune_stops": round(float(share_d[i]), 4),
            "share_near_rock_stops": round(float(share_r[i]), 4),
            "share_on_curiosity_track": round(float(share_t[i]), 4),
            "rover_preference": round(float(pref), 3),
        })
        print(f"{i:>2} {PALETTE[i % len(PALETTE)]:8} {overall[i] * 100:5.1f}% "
              f"{share_d[i] * 100:6.1f}% {share_r[i] * 100:6.1f}% {pref:6.2f}x  {reading}")
    print("\n  'dunes'/'rocks' = share of the cells around those stops that fall in each class")
    print("  'rover' = how much more often the traverse crosses the class than its area share "
          "(1.00x = no preference)")

    out = ROOT / (tcc.get("model") or "models/terrain_classes.json")
    tc.save_model(out, mean=mu, scale=sd, centroids=centroids, classes=classes,
                  metrics={"k": k, "silhouette_by_k": {str(a): round(b, 4) for a, b in scores.items()},
                           "silhouette": round(scores[k], 4), "cells": int(labels.size),
                           "stop_radius_m": STOP_RADIUS_M, "track_m": TRACK_M,
                           "dune_stops": DUNE_STOPS, "rock_stops": ROCK_STOPS},
                  notes={"unsupervised": "k-means on terrain descriptors; no labels, and Curiosity's "
                                         "traverse is never an input",
                         "names": "the 'reading' of each class is written from its descriptor profile. "
                                  "It is our interpretation, not a geological identification",
                         "checks": "the dune/rock stops and the traverse are used only to read the "
                                   "clusters after fitting, never to fit them",
                         "scope": "this layer describes the ground; it does not score traversability "
                                  "and does not influence the route"})
    print(f"saved {out.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1] if len(sys.argv) > 1 else "configs/packages/gale_radar.yaml"))
