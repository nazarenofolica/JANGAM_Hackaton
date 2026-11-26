# models — unsupervised terrain classes

`terrain_classes.json` groups every cell of the routing grid into **terrain types**, using only the HiRISE
DEM and mosaic. It is a **descriptive map layer**: it does not score traversability and does not touch the
route. The slope-only route engine is unchanged.

```bash
python scripts/train_terrain_classes.py configs/packages/gale_radar.yaml   # refit (needs scikit-learn)
python scripts/build_package.py configs/packages/gale_radar.yaml           # rebuild with the layer
```

Turn it off in [`configs/packages/gale_radar.yaml`](../configs/packages/gale_radar.yaml)
(`terrain_classes.enabled: false`); the viewer then hides the layer and its legend rows.

## Why unsupervised

An earlier attempt fitted a *supervised* model to predict where Curiosity drove, and used it to penalise the
routing cost. It was dropped. The label — "a rover drove here" — is a weak and confounded target: Curiosity
went where the **science** was, and ground it never visited is not proven bad. Spatial-CV AUC came out at
0.564, and gradient boosting on the same features scored identically, so the ceiling was the framing, not
the algorithm.

This model asks nothing of the data. It is given **no labels** and **never sees the traverse**, which is
exactly what makes the traverse usable afterwards as independent evidence.

## Method

| | |
|---|---|
| Grid | 740 × 1302 cells of 4 m |
| Descriptors | slope, roughness, curvature, brightness, brightness σ, slope σ, **ripple energy**, **ripple anisotropy** |
| Model | k-means on standardised descriptors |
| k | **5**, chosen automatically |
| Display | 9-cell majority filter (speckle removal only; the checks below use the raw labels) |

The last two descriptors are the ones that earn their keep. The team had already found that **HiRISE
brightness alone does not separate sand from rock** at Bagnold Dunes. What a dune field actually has is
*periodic, directional* texture, so a Gabor filter bank (2 wavelengths × 6 orientations, on the 2 m mosaic)
measures that directly: `ripple_energy` is how strong the strongest oriented pattern is, `ripple_anisotropy`
is how much that one direction stands out from the rest.

**Choosing k honestly.** The silhouette curve is flat — 0.158 to 0.169 across k = 3…8 — so the best k wins by
noise. The script takes the **smallest k within 1 % of the best** instead: same quality, fewer classes to read
on a legend, and no pretending the data supports a distinction it does not. That gives k = 5.

## Results

| id | reading | area | near dune stops | near rock stops | rover |
|---|---|---|---|---|---|
| 0 | bright + smooth | 36 % | 20.3 % | 32.5 % | **1.20×** |
| 1 | dark + featureless | 28 % | 22.9 % | 16.1 % | **0.64×** |
| 2 | patterned + mottled | 22 % | **47.1 %** | 22.9 % | 1.09× |
| 3 | rough + steep | 10 % | 7.1 % | 19.1 % | 1.13× |
| 4 | concave + broken | 3 % | 2.6 % | 9.4 % | 0.88× |

**Check A — known places.** Class 2 ("patterned") covers 22 % of the area but **47 % of the ground around the
three Bagnold Dunes stops: 2.1× enriched**. The Gabor descriptors found the dune fields without ever being
told that dunes exist. Neither the stops nor their names were used to fit anything.

**Check B — the rover.** Curiosity crossed class 0 at **1.20×** its area share and class 1 at **0.64×** — a
near-2× spread between the ground it favoured and the ground it avoided. Because the traverse was never an
input, this is independent evidence about which ground a rover found workable, and it is free of the
circularity that sank the supervised attempt.

## Limits, as declared in the viewer

- **The class names are ours, not the model's.** "patterned + mottled" is our reading of a centroid's
  descriptor profile. The model only says "these cells form a family". It is not a geological identification,
  and class 2 is *not* labelled "sand" anywhere.
- **Silhouette 0.168 is low.** The ground at Gale is closer to a continuum than to sharply separated types,
  so the boundaries between classes are soft and the partition is one of several defensible ones.
- **It describes, it does not score.** Nothing here claims a class is safe or unsafe to walk on, and nothing
  here reaches the route engine. The hard 20° limit remains the only traversability rule in the package.
- **The majority filter is cosmetic.** It changes how the layer looks, never what was fitted; both checks
  above are computed on the raw labels.

## Where it shows up

- A categorical layer on the radar and overview maps, with a legend toggle listing the five classes, their
  area share and their rover preference.
- A **Terrain type** readout in the TERRAIN card: the class the crew is currently standing on.

The raster stores a class **index**, so the viewer samples it with `NearestFilter` — interpolating between
class 1 and class 3 would read as class 2 and invent terrain that is not there.
