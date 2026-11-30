"""Math for the Taste map. Pure numpy, no I/O, so it is easy to test.

Pipeline (the router feeds it):
1. title_vector()  - one unit vector per title from its keyword, genre and plot embeddings.
2. find_pockets()  - group the titles a user likes into 1-5 "taste pockets" with Ward
                     clustering, summarised by a medoid (the PinnerSage recipe, sized down).
3. score()         - how close each candidate is to each pocket (a weighted soft-max over the
                     pocket's titles), minus a push away from titles the user disliked.
4. select()        - fill the list pocket by pocket (slots in proportion to how much the user
                     likes each pocket), skip near-duplicates (MMR) and keep the mix of popular,
                     mid and niche titles close to the user's own history (calibration).
5. project_3d()    - PCA to three axes for the map, plus the tags at each end of each axis.
"""

from __future__ import annotations

import math
from collections import Counter

import numpy as np

# How a title's vector is built. Keywords are the most specific signal, the plot adds context,
# genres are broad so they count least. Weights are renormalised over the parts a title has.
W_KEYWORDS, W_PLOT, W_GENRES = 0.5, 0.3, 0.2

# Two clusters stop merging when their centroids are less similar than this (cosine on
# centred vectors). Tuned on real TMDb data: with MiniLM, two sci-fi films score ~0.25-0.45,
# sci-fi vs. romance ~0.0.
POCKET_MIN_COS = {"all-MiniLM-L6-v2": 0.3, "hashing": 0.15}
MAX_POCKETS = 5

TAU = 0.05  # soft-max temperature: lower = closer to "nearest liked title only"
# Candidates scoring below this (after repulsion) are not recommended at all, even when the
# list has room: near zero means unrelated, below zero means closer to a dislike than a like.
MIN_SCORE = {"all-MiniLM-L6-v2": 0.05, "hashing": 0.02}
REPEL = 1.5  # how hard a candidate is pushed down when it is closer to a dislike than to any like
MMR_LAMBDA = 0.85  # relevance vs. novelty when picking the next title
CALIBRATION = 0.06  # pull toward the target popular/mid/niche mix
UNIFORM_MIX = 0.3  # share of the target mix that is spread evenly, so every band shows up

# Popularity bands by TMDb vote count. TV titles get far fewer votes than films.
BANDS = ("popular", "mid", "niche")
BAND_LIMITS = {"movie": (4000, 400), "tv": (1200, 120)}


def unit(v: np.ndarray) -> np.ndarray:
    v = np.asarray(v, dtype=np.float32)
    return v / max(float(np.linalg.norm(v)), 1e-9)


def unit_rows(m: np.ndarray) -> np.ndarray:
    m = np.asarray(m, dtype=np.float32)
    return m / np.clip(np.linalg.norm(m, axis=1, keepdims=True), 1e-9, None)


def title_vector(keyword_vecs: np.ndarray, genre_vecs: np.ndarray, plot_vec: np.ndarray | None, dim: int,
                 centres: dict[str, np.ndarray]) -> np.ndarray:
    """Blend of the title's keyword, plot and genre embeddings.

    Keyword and genre means are centred on a fixed reference mean first (see taste_reference.py);
    without that, every pair of films looks 0.6-0.8 similar.
    """
    parts = []
    if len(keyword_vecs):
        parts.append((W_KEYWORDS, unit(keyword_vecs.mean(axis=0) - centres["keywords"])))
    if plot_vec is not None:
        parts.append((W_PLOT, unit(plot_vec)))
    if len(genre_vecs):
        parts.append((W_GENRES, unit(genre_vecs.mean(axis=0) - centres["genres"])))
    if not parts:
        return np.zeros(dim, dtype=np.float32)
    total = sum(w for w, _ in parts)
    return unit(sum(w / total * v for w, v in parts))


# ---------------------------------------------------------------------------
# Taste pockets
# ---------------------------------------------------------------------------

def find_pockets(vecs: np.ndarray, weights: np.ndarray, min_cos: float, max_pockets: int = MAX_POCKETS) -> list[list[int]]:
    """Weighted Ward clustering. Returns lists of row indexes, biggest pocket (by weight) first.

    Merging stops once the closest pair of clusters is less similar than min_cos, unless there
    are still more than max_pockets clusters.
    """
    n = len(vecs)
    if n == 0:
        return []
    clusters = [[i] for i in range(n)]
    mass = [float(weights[i]) for i in range(n)]
    cents = [vecs[i].astype(np.float64) for i in range(n)]
    while len(clusters) > 1:
        best, best_cost = None, math.inf
        for a in range(len(clusters)):
            for b in range(a + 1, len(clusters)):
                diff = cents[a] - cents[b]
                cost = mass[a] * mass[b] / (mass[a] + mass[b]) * float(diff @ diff)
                if cost < best_cost:
                    best, best_cost = (a, b), cost
        a, b = best
        cos = float(unit(cents[a]) @ unit(cents[b]))
        if len(clusters) <= max_pockets and cos < min_cos:
            break
        total = mass[a] + mass[b]
        cents[a] = (cents[a] * mass[a] + cents[b] * mass[b]) / total
        mass[a] = total
        clusters[a] += clusters[b]
        del clusters[b], cents[b], mass[b]
    order = sorted(range(len(clusters)), key=lambda i: -mass[i])
    return [sorted(clusters[i], key=lambda j: -weights[j]) for i in order]


def medoid(vecs: np.ndarray, weights: np.ndarray) -> int:
    """Index of the member most similar (weighted) to all the others: the pocket's most typical title."""
    return int(np.argmax((vecs @ vecs.T) @ weights))


def top_tags(tag_lists: list[list[str]], weights: list[float], k: int, exclude: set[str] = frozenset()) -> list[str]:
    counts: Counter = Counter()
    for tags, w in zip(tag_lists, weights):
        for t in set(tags) - exclude:
            counts[t] += w
    return [t for t, _ in counts.most_common(k)]


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------

def soft_max_sim(cands: np.ndarray, members: np.ndarray, weights: np.ndarray, tau: float = TAU) -> np.ndarray:
    """Weighted soft-max of cosine similarity to a set of titles.

    Close to the similarity of the nearest title, but a title the user loves counts more
    than one they merely watched. Returns one value per candidate, on the cosine scale.
    """
    if len(members) == 0:
        return np.full(len(cands), -1.0, dtype=np.float32)
    z = (cands @ members.T) / tau + np.log(weights)[None, :]
    peak = z.max(axis=1, keepdims=True)
    lse = peak[:, 0] + np.log(np.exp(z - peak).sum(axis=1))
    return (tau * (lse - math.log(float(weights.sum())))).astype(np.float32)


def score(cands: np.ndarray, pockets: list[tuple[np.ndarray, np.ndarray]],
          dis_vecs: np.ndarray, dis_weights: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Returns (score, pocket index, raw closeness) per candidate."""
    per_pocket = np.stack([soft_max_sim(cands, v, w) for v, w in pockets], axis=1)
    pocket = per_pocket.argmax(axis=1)
    like = per_pocket.max(axis=1)
    final = like.copy()
    if len(dis_vecs):
        dislike = soft_max_sim(cands, dis_vecs, dis_weights)
        final -= REPEL * np.clip(dislike - like, 0, None)
    return final, pocket, like


def band(media_type: str, vote_count: int) -> str:
    hi, lo = BAND_LIMITS.get(media_type, BAND_LIMITS["movie"])
    return "popular" if vote_count >= hi else "mid" if vote_count >= lo else "niche"


def bayes_rating(vote_average: float, vote_count: int, prior: float = 6.4, strength: int = 50) -> float:
    """TMDb average shrunk toward a prior, so 9.5 from 12 votes doesn't beat 8.4 from 20,000."""
    return (vote_count * vote_average + strength * prior) / (vote_count + strength)


def quality(vote_average: float, vote_count: int) -> float:
    return 0.08 * float(np.clip((bayes_rating(vote_average, vote_count) - 6.4) / 1.5, -1, 1))


def target_mix(bands: list[str], weights: list[float]) -> dict[str, float]:
    """The user's own popular/mid/niche mix, blended with an even split so every band shows up."""
    total = sum(weights)
    mix = {b: UNIFORM_MIX / len(BANDS) for b in BANDS}
    for b, w in zip(bands, weights):
        mix[b] += (1 - UNIFORM_MIX) * w / total if total else (1 - UNIFORM_MIX) / len(BANDS)
    if not total:
        mix = {b: 1 / len(BANDS) for b in BANDS}
    return mix


def allocate(importance: list[float], n: int) -> list[int]:
    """Slots per pocket in proportion to importance (largest remainder), at least one each."""
    if not importance:
        return []
    total = sum(importance) or 1.0
    raw = [n * w / total for w in importance]
    slots = [max(1, int(r)) for r in raw]
    by_remainder = sorted(range(len(raw)), key=lambda i: raw[i] - int(raw[i]), reverse=True)
    i = 0
    while sum(slots) < n:
        slots[by_remainder[i % len(slots)]] += 1
        i += 1
    return slots


def select(cands: list[dict], vecs: np.ndarray, importance: list[float], mix: dict[str, float], n: int) -> list[int]:
    """Greedy pick of n candidates. Each cand has 'score', 'pocket', 'band', 'quality'.

    Pockets take turns by how far they are below their share of slots. Within a pocket the
    next title maximises relevance minus redundancy (MMR) plus a nudge toward whichever
    popularity band is under-represented so far (calibration).
    """
    quotas = allocate(importance, n)
    remaining = set(range(len(cands)))
    chosen: list[int] = []
    per_pocket: Counter = Counter()
    per_band: Counter = Counter()
    open_pockets = {p for p in range(len(quotas)) if any(c["pocket"] == p for c in cands)}
    while len(chosen) < n and remaining and open_pockets:
        p = min(open_pockets, key=lambda q: (per_pocket[q] / quotas[q], -importance[q]))
        options = [i for i in remaining if cands[i]["pocket"] == p]
        if not options:
            open_pockets.discard(p)
            continue
        redundancy = (vecs[options] @ vecs[chosen].T).max(axis=1) if chosen else np.zeros(len(options))
        best, best_value = None, -math.inf
        for j, i in enumerate(options):
            c = cands[i]
            deficit = mix.get(c["band"], 0) * (len(chosen) + 1) - per_band[c["band"]]
            value = (MMR_LAMBDA * (c["score"] + c["quality"]) - (1 - MMR_LAMBDA) * float(redundancy[j])
                     + CALIBRATION * float(np.clip(deficit, -1, 1)))
            if value > best_value:
                best, best_value = i, value
        chosen.append(best)
        remaining.discard(best)
        per_pocket[p] += 1
        per_band[cands[best]["band"]] += 1
    return chosen


def match_percent(closeness: float, model: str) -> int:
    """Map closeness (centred cosine) onto 0-100 for display with a soft S-curve.

    With MiniLM, ~0.2 is "somewhat related" (50%), 0.4 a good match (~84%), 0.6+ near-identical.
    """
    mid = 0.2 if model != "hashing" else 0.15
    return int(round(100 / (1 + math.exp(-(closeness - mid) / 0.12))))


# ---------------------------------------------------------------------------
# 3D projection
# ---------------------------------------------------------------------------

class Projection:
    """PCA fitted on one set of vectors, able to place new vectors in the same space."""

    def __init__(self, fit_vecs: np.ndarray):
        self.mean = fit_vecs.mean(axis=0)
        centered = fit_vecs - self.mean
        if len(fit_vecs) >= 2:
            _, _, vt = np.linalg.svd(centered, full_matrices=False)
        else:
            vt = np.zeros((0, fit_vecs.shape[1]), dtype=np.float32)
        comps = list(vt[:3])
        while len(comps) < 3:  # tiny profiles: pad with unused axes
            comps.append(np.zeros(fit_vecs.shape[1], dtype=np.float32))
        self.comps = np.stack(comps)
        # SVD signs are arbitrary; fix them so the map looks the same on every visit.
        for i, c in enumerate(self.comps):
            if c[np.argmax(np.abs(c))] < 0:
                self.comps[i] = -c
        coords = centered @ self.comps.T
        # Robust per-axis scale so a single outlier doesn't squash everything into the middle.
        spread = np.percentile(np.abs(coords), 95, axis=0) if len(coords) else np.ones(3)
        self.scale = np.where(spread > 1e-6, spread, 1.0)

    def __call__(self, vecs: np.ndarray) -> np.ndarray:
        coords = ((vecs - self.mean) @ self.comps.T) / self.scale
        return np.clip(coords, -1.0, 1.0)

    def axis_tags(self, tag_names: list[str], tag_vecs: np.ndarray) -> list[dict]:
        """The tag at each end of each axis, e.g. {'neg': 'family', 'pos': 'slasher'}."""
        if not tag_names:
            return [{"neg": None, "pos": None} for _ in range(3)]
        proj = (tag_vecs - self.mean) @ self.comps.T
        axes, used = [], set()
        for a in range(3):
            if not np.any(self.comps[a]):
                axes.append({"neg": None, "pos": None})
                continue
            order = np.argsort(proj[:, a])
            neg = next((tag_names[i] for i in order if tag_names[i] not in used), None)
            pos = next((tag_names[i] for i in order[::-1] if tag_names[i] not in used and tag_names[i] != neg), None)
            used.update({neg, pos})
            axes.append({"neg": neg, "pos": pos})
        return axes
