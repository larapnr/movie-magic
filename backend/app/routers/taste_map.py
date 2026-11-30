"""Taste map: recommendations from text embeddings of each title's tags, placed in a 3D space.

GET /api/recommendations/taste-map               picks spread over the user's taste pockets
GET /api/recommendations/taste-map?seed=movie:603  picks near one title (a star clicked on the map)

Every title is described by its TMDb keywords, genres and plot. Each of those is embedded
on its own (services/embeddings.py) and blended into one vector per title. The math lives in
services/taste_space.py; this file loads the user's history and gathers candidates from TMDb.
Movies and TV share one space.
"""

import asyncio
import logging
from datetime import datetime, timezone

import numpy as np
from cachetools import TTLCache
from fastapi import APIRouter, Depends, HTTPException
from starlette.concurrency import run_in_threadpool

from ..auth import current_user
from ..services import taste_reference, taste_space as ts
from ..services.disk_cache import get_disk_cache
from ..services.embeddings import embed_texts
from ..services.tmdb import tmdb_get
from ..store import get_store
from .recommendations import LIST_WEIGHT, review_weight

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/recommendations", tags=["recommendations"])

RESULTS = 24  # picks in the profile view
SEED_RESULTS = 18  # picks around a clicked star
PROFILE_LIMIT = 40  # most strongly felt titles from the user's history
POOL_PER_POCKET = 32
SEED_POOL = 48
CARD_MAX_AGE = 5 * 24 * 3600  # refresh TMDb keywords/votes after 5 days
KEYWORD_DF_MAX_AGE = 120 * 24 * 3600
KEYWORD_SHORTLIST = 8  # keywords per group checked for how specific they are
TMDB_TITLES = 1_200_000  # rough size of TMDb's movie + TV catalogue, for keyword specificity
MAX_KEYWORDS = 20
TMDB_CONCURRENCY = 12  # parallel TMDb calls per request
# TMDb keywords that describe production, not taste.
META_KEYWORDS = {
    "duringcreditsstinger", "aftercreditsstinger", "woman director", "based on novel or book",
    "based on comic", "sequel", "prequel", "remake", "3d", "imax", "live action remake",
}

_responses: TTLCache = TTLCache(maxsize=256, ttl=1800)
# The seed-independent half of a map (user's titles, pockets, candidate pool), reused when a star is clicked.
_profiles: TTLCache = TTLCache(maxsize=64, ttl=1800)
_inflight: dict = {}


# ---------------------------------------------------------------------------
# TMDb title cards
# ---------------------------------------------------------------------------

def _clean(name: str) -> str:
    return " ".join((name or "").split()).lower()


async def _card(media_type: str, tmdb_id: int, sem: asyncio.Semaphore) -> dict | None:
    """Keywords, genres, plot and votes for one title, cached on disk for a few days."""
    key = f"card:{media_type}:{tmdb_id}"
    cache = get_disk_cache()
    hit = cache.get_doc(key, CARD_MAX_AGE)
    if hit is not None:
        return hit
    async with sem:
        try:
            d = await tmdb_get(f"/{media_type}/{tmdb_id}", {"append_to_response": "keywords"})
        except HTTPException:
            return None
    raw = (d.get("keywords") or {}).get("keywords") or (d.get("keywords") or {}).get("results") or []
    keywords, names = [], set()
    for k in raw:
        name = _clean(k.get("name"))
        if name and name not in META_KEYWORDS and name not in names:
            names.add(name)
            keywords.append({"id": k.get("id"), "name": name})
    card = {
        "key": f"{media_type}:{tmdb_id}",
        "id": int(tmdb_id),
        "media_type": media_type,
        "title": d.get("title") or d.get("name") or "Untitled",
        "poster_path": d.get("poster_path"),
        "date": d.get("release_date") or d.get("first_air_date") or "",
        "genres": [_clean(g["name"]) for g in d.get("genres", []) if g.get("name")],
        "keywords": keywords[:MAX_KEYWORDS],
        "overview": (d.get("overview") or "").strip(),
        "vote_average": float(d.get("vote_average") or 0),
        "vote_count": int(d.get("vote_count") or 0),
    }
    cache.put_doc(key, card)
    return card


async def _cards(keys: list[tuple[str, int]], sem: asyncio.Semaphore) -> dict[str, dict]:
    got = await asyncio.gather(*(_card(mt, tid, sem) for mt, tid in keys))
    return {c["key"]: c for c in got if c}


async def _results(path: str, params: dict | None, sem: asyncio.Semaphore) -> list[dict]:
    async with sem:
        try:
            return (await tmdb_get(path, params)).get("results", [])
        except HTTPException:
            return []


async def _candidate_keys(anchors: list[dict], keyword_ids: list[int], sem: asyncio.Semaphore) -> list[tuple[str, int]]:
    """Titles near some anchors: TMDb "more like this" plus discover by keyword.

    Discover sorted by rating reaches acclaimed niche titles; sorted by popularity it reaches
    the mainstream ones. Lists are interleaved so no single source dominates.
    """
    jobs, types = [], []
    for a in anchors[:2]:
        jobs.append(_results(f"/{a['media_type']}/{a['id']}/recommendations", None, sem))
        types.append(a["media_type"])
    if keyword_ids:
        kw = "|".join(str(k) for k in keyword_ids)
        for mt, min_votes in (("movie", 40), ("tv", 20)):
            jobs.append(_results(f"/discover/{mt}", {"with_keywords": kw, "sort_by": "vote_average.desc",
                                                     "vote_count.gte": min_votes}, sem))
            types.append(mt)
            jobs.append(_results(f"/discover/{mt}", {"with_keywords": kw, "sort_by": "popularity.desc",
                                                     "vote_count.gte": min_votes}, sem))
            types.append(mt)
    lists = await asyncio.gather(*jobs)
    keys, used = [], set()
    for i in range(max((len(x) for x in lists), default=0)):
        for items, mt in zip(lists, types):
            if i < len(items):
                item = items[i]
                key = (item.get("media_type") or mt, int(item["id"]))
                if key[0] in ("movie", "tv") and key not in used:
                    used.add(key)
                    keys.append(key)
    return keys


# ---------------------------------------------------------------------------
# Vectors
# ---------------------------------------------------------------------------

_centres: dict[str, dict[str, np.ndarray]] = {}


def _reference_centres() -> dict[str, np.ndarray]:
    """Mean embedding of the fixed reference keywords and genres, per model (cached)."""
    kw, model = embed_texts(taste_reference.KEYWORDS)
    if model not in _centres:
        genres, _ = embed_texts(taste_reference.GENRES)
        _centres[model] = {"keywords": kw.mean(axis=0), "genres": genres.mean(axis=0)}
    return _centres[model]


def _tag_vecs(names: list[str], lookup: dict, centres: dict) -> np.ndarray:
    """Centred, unit-length tag vectors, comparable with title vectors."""
    return ts.unit_rows(np.array([lookup[n] for n in names]) - centres["keywords"])


def _vectorize(cards: list[dict]) -> tuple[np.ndarray, str, dict[str, np.ndarray]]:
    """One vector per card, plus the model name and a text -> vector lookup for tags."""
    centres = _reference_centres()
    texts = []
    for c in cards:
        texts += [k["name"] for k in c["keywords"]] + c["genres"]
        if c["overview"]:
            texts.append(c["overview"])
    unique = list(dict.fromkeys(texts))
    vecs, model = embed_texts(unique)
    dim = vecs.shape[1]
    lookup = dict(zip(unique, vecs))
    rows = []
    for c in cards:
        kw = np.array([lookup[k["name"]] for k in c["keywords"]], dtype=np.float32).reshape(-1, dim)
        genres = np.array([lookup[g] for g in c["genres"]], dtype=np.float32).reshape(-1, dim)
        rows.append(ts.title_vector(kw, genres, lookup.get(c["overview"]) if c["overview"] else None, dim, centres))
    return (np.stack(rows) if rows else np.zeros((0, dim), dtype=np.float32)), model, lookup


async def _keyword_titles(keyword_id: int, sem: asyncio.Semaphore) -> int:
    """How many TMDb titles carry a keyword (cached for months). Few titles = a specific tag."""
    key = f"kwdf:{keyword_id}"
    cache = get_disk_cache()
    hit = cache.get_doc(key, KEYWORD_DF_MAX_AGE)
    if hit is not None:
        return hit["titles"]

    async def count(mt: str) -> int:
        async with sem:
            return int((await tmdb_get(f"/discover/{mt}", {"with_keywords": keyword_id})).get("total_results") or 0)

    try:
        total = sum(await asyncio.gather(count("movie"), count("tv")))
    except HTTPException:
        return 1000  # unknown: treat as averagely common, and don't cache
    cache.put_doc(key, {"titles": total})
    return total


async def _best_keywords(cards: list[dict], weights: list[float], centre: np.ndarray, lookup: dict,
                         sem: asyncio.Semaphore, k: int = 4) -> list[dict]:
    """The keywords that best describe a group of titles (TF-IDF style).

    A keyword ranks high when the group's titles share it (weighted), when its embedding sits
    close to the group's centre, and when few TMDb titles carry it. Generic tags such as
    "family relationships" lose to specific ones such as "victorian england".
    """
    total = sum(weights) or 1.0
    share: dict[int, float] = {}
    names: dict[int, str] = {}
    for c, w in zip(cards, weights):
        for kw in c["keywords"]:
            if kw["id"] is None:
                continue
            share[kw["id"]] = share.get(kw["id"], 0) + w / total
            names[kw["id"]] = kw["name"]
    if not share:
        return []
    ids = list(share)
    close = _tag_vecs([names[i] for i in ids], lookup, _reference_centres()) @ centre
    first = sorted(range(len(ids)), key=lambda j: share[ids[j]] + 0.5 * float(close[j]), reverse=True)[:KEYWORD_SHORTLIST]
    counts = await asyncio.gather(*(_keyword_titles(ids[j], sem) for j in first))

    def rank(j: int, titles: int) -> float:
        specific = float(np.clip(np.log10(TMDB_TITLES / max(titles, 1)) / np.log10(TMDB_TITLES / 5), 0.2, 1.0))
        if titles < 8:  # too rare to find anything with
            specific *= 0.5
        return (share[ids[j]] + 0.5 * float(close[j])) * specific

    best = sorted(zip(first, counts), key=lambda jc: rank(*jc), reverse=True)[:k]
    return [{"id": ids[j], "name": names[ids[j]]} for j, _ in best]


# ---------------------------------------------------------------------------
# User history
# ---------------------------------------------------------------------------

def _recency(when) -> float:
    """Older activity counts a little less (half weight after a year, never below 0.4)."""
    if isinstance(when, str):
        try:
            when = datetime.fromisoformat(when)
        except ValueError:
            return 1.0
    if not isinstance(when, datetime):
        return 1.0
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    days = max(0.0, (datetime.now(timezone.utc) - when).total_seconds() / 86400)
    return max(0.4, 0.5 ** (days / 365))


def _history(uid: str) -> dict[tuple[str, int], float]:
    """How much the user likes (+) or dislikes (-) each title they touched: lists, stars, review words."""
    store = get_store()
    weights: dict[tuple[str, int], float] = {}
    for item in store.saved_items(uid):
        key = (item["media_type"], int(item["tmdb_id"]))
        weights[key] = weights.get(key, 0.0) + LIST_WEIGHT.get(item["list"], 1.0) * _recency(item.get("added_at"))
    for r in store.reviews_by_user(uid):
        key = (r["media_type"], int(r["tmdb_id"]))
        weights[key] = weights.get(key, 0.0) + review_weight(r["rating"], r.get("text", "")) * _recency(r.get("updated_at"))
    return weights


def _parse_seed(seed: str) -> tuple[str, int]:
    media_type, _, tid = seed.partition(":")
    if media_type not in ("movie", "tv") or not tid.isdigit():
        raise HTTPException(status_code=422, detail="seed must look like movie:603 or tv:1399")
    return media_type, int(tid)


# ---------------------------------------------------------------------------
# Endpoint
# ---------------------------------------------------------------------------

def warm() -> None:
    """Load the embedding model and the reference vectors before the first request needs them."""
    try:
        _reference_centres()
    except Exception:  # noqa: BLE001 - warming is best effort; the first request retries
        log.exception("Taste map warm-up failed")


async def _shared(store: TTLCache, key, make):
    """make() once per key: finished results come from store, and concurrent callers share one run."""
    if key in store:
        return store[key]
    task = _inflight.get(key)
    if task is None:
        async def run():
            try:
                value = await make()
                store[key] = value
                return value
            finally:
                _inflight.pop(key, None)

        task = asyncio.ensure_future(run())
        _inflight[key] = task
    return await asyncio.shield(task)


@router.get("/taste-map")
async def taste_map(seed: str | None = None, quick: bool = False, user: dict = Depends(current_user)):
    """quick=true with a seed answers from titles already on the map (no new TMDb lookups or
    embeddings), so a clicked star responds at once; the full request then adds titles around it."""
    seed_key = _parse_seed(seed) if seed else None
    quick = quick and seed_key is not None
    history = _history(user["uid"])
    profile_key = ("profile", user["uid"], tuple(sorted((k, round(w, 2)) for k, w in history.items())))
    return await _shared(_responses, ("response", seed_key, quick) + profile_key[1:],
                         lambda: _build(history, seed_key, profile_key, quick))


def _year(card: dict) -> str:
    return (card.get("date") or "")[:4]


def _explain(card: dict, anchor: dict, anchor_vec: np.ndarray, pocket_tags: set[str], lookup: dict) -> list[str]:
    """Up to three of the title's own tags: ones it shares with the anchor/pocket first, then the closest."""
    names = [k["name"] for k in card["keywords"]]
    anchor_names = {k["name"] for k in anchor["keywords"]} if anchor else set()
    shared = [n for n in names if n in anchor_names or n in pocket_tags]
    rest = [n for n in names if n not in shared]
    if rest and len(shared) < 3:
        close = _tag_vecs(rest, lookup, _reference_centres()) @ anchor_vec
        rest = [rest[j] for j in np.argsort(-close)]
    return (shared + rest)[:3]


async def _profile(history: dict[tuple[str, int], float]) -> dict:
    """Everything that doesn't depend on a clicked star: the user's titles, taste pockets and candidate pool."""
    sem = asyncio.Semaphore(TMDB_CONCURRENCY)
    strongest = sorted(((k, w) for k, w in history.items() if w), key=lambda kw: -abs(kw[1]))[:PROFILE_LIMIT]
    profile_cards = await _cards([k for k, _ in strongest], sem)
    liked = [(profile_cards[f"{mt}:{tid}"], w) for (mt, tid), w in strongest if w > 0 and f"{mt}:{tid}" in profile_cards]
    disliked = [(profile_cards[f"{mt}:{tid}"], -w) for (mt, tid), w in strongest if w < 0 and f"{mt}:{tid}" in profile_cards]
    seen = {f"{mt}:{tid}" for mt, tid in history}

    # 1. Embed the user's titles.
    own = [c for c, _ in liked] + [c for c, _ in disliked]
    own_vecs, model, lookup = await run_in_threadpool(_vectorize, own)
    like_vecs = own_vecs[:len(liked)]
    like_w = np.array([w for _, w in liked], dtype=np.float32)
    dis_vecs = own_vecs[len(liked):]
    dis_w = np.array([w for _, w in disliked], dtype=np.float32)

    # 2. Taste pockets, each described by its most telling keywords.
    groups = ts.find_pockets(like_vecs, like_w, ts.POCKET_MIN_COS.get(model, 0.5))
    described = await asyncio.gather(*(
        _best_keywords([liked[i][0] for i in m], list(like_w[m]), ts.unit(like_vecs[m].T @ like_w[m]), lookup, sem)
        for m in groups
    ))
    pockets = []
    for members, keywords in zip(groups, described):
        cards = [liked[i][0] for i in members]
        mw = like_w[members]
        tags = [k["name"] for k in keywords] or ts.top_tags([c["genres"] for c in cards], list(mw), 2)
        pockets.append({
            "members": members,
            "medoid": members[ts.medoid(like_vecs[members], mw)],
            "tags": tags,
            "importance": float(mw.sum()),
            "keyword_ids": [k["id"] for k in keywords[:3]],
        })

    # 3. Candidates around each pocket: the map's base layer. It must not depend on a seed,
    #    or the map would shift on every click.
    found = await asyncio.gather(*(
        _candidate_keys([liked[p["medoid"]][0]] + [liked[i][0] for i in p["members"] if i != p["medoid"]][:1],
                        p["keyword_ids"], sem)
        for p in pockets
    ))
    pool_keys = []
    for keys in found:
        added = 0
        for mt, tid in keys:
            k = f"{mt}:{tid}"
            if added < POOL_PER_POCKET and k not in seen and k not in pool_keys:
                pool_keys.append(k)
                added += 1
    pool_cards = await _cards([(k.split(":")[0], int(k.split(":")[1])) for k in pool_keys], sem)
    pool = [pool_cards[k] for k in pool_keys if k in pool_cards]
    pool_vecs, model, pool_lookup = await run_in_threadpool(_vectorize, pool)
    lookup.update(pool_lookup)
    return {
        "liked": liked, "disliked": disliked, "seen": seen, "model": model, "lookup": lookup,
        "like_vecs": like_vecs, "like_w": like_w, "dis_vecs": dis_vecs, "dis_w": dis_w,
        "pockets": pockets, "pool_keys": pool_keys, "pool": pool, "pool_vecs": pool_vecs,
    }


async def _build(history: dict[tuple[str, int], float], seed_key: tuple[str, int] | None, profile_key: tuple,
                 quick: bool = False) -> dict:
    profile = await _shared(_profiles, profile_key, lambda: _profile(history))
    if not profile["liked"] and not seed_key:
        raise HTTPException(status_code=404, detail="Save or rate a few titles you like to build your taste map")
    sem = asyncio.Semaphore(TMDB_CONCURRENCY)

    seed_card = seed_vec = None
    seed_lookup: dict = {}
    if seed_key:
        seed_card = await _card(*seed_key, sem)
        if seed_card is None:
            raise HTTPException(status_code=404, detail="That title isn't on TMDb")
        seed_vecs, seed_model, seed_lookup = await run_in_threadpool(_vectorize, [seed_card])
        if seed_model != profile["model"]:  # the embedder changed (model came back after a fallback): rebuild
            _profiles.pop(profile_key, None)
            profile = await _shared(_profiles, profile_key, lambda: _profile(history))
            seed_vecs, seed_model, seed_lookup = await run_in_threadpool(_vectorize, [seed_card])
        seed_vec = seed_vecs[0]

    liked, disliked, pockets = profile["liked"], profile["disliked"], profile["pockets"]
    like_vecs, like_w, dis_vecs, dis_w = profile["like_vecs"], profile["like_w"], profile["dis_vecs"], profile["dis_w"]
    model, pool_keys = profile["model"], profile["pool_keys"]
    lookup = {**profile["lookup"], **seed_lookup}
    own_vecs = np.vstack([like_vecs, dis_vecs] + ([seed_vec[None, :]] if seed_card else []))

    # Candidates around the seed, on top of the pocket pool (skipped in quick mode).
    seed_pool_keys = []
    if seed_card and not quick:
        seed_ids = [k["id"] for k in await _best_keywords([seed_card], [1.0], seed_vec, lookup, sem, k=3)]
        skip = profile["seen"] | {seed_card["key"]} | set(pool_keys)
        for mt, tid in await _candidate_keys([seed_card], seed_ids, sem):
            k = f"{mt}:{tid}"
            if len(seed_pool_keys) < SEED_POOL and k not in skip and k not in seed_pool_keys:
                seed_pool_keys.append(k)
    seed_cards = await _cards([(k.split(":")[0], int(k.split(":")[1])) for k in seed_pool_keys], sem)
    seed_cands = [seed_cards[k] for k in seed_pool_keys if k in seed_cards]
    seed_cand_vecs, _, seed_cand_lookup = await run_in_threadpool(_vectorize, seed_cands)
    lookup.update(seed_cand_lookup)
    cands = profile["pool"] + seed_cands
    cand_vecs = np.vstack([profile["pool_vecs"], seed_cand_vecs])
    base_keys = set(pool_keys)
    in_base = np.array([c["key"] in base_keys for c in cands], dtype=bool)

    # 4. Score and pick.
    if pockets and len(cands):
        pair = [(like_vecs[p["members"]], like_w[p["members"]]) for p in pockets]
        final, pocket_of, closeness = ts.score(cand_vecs, pair, dis_vecs, dis_w)
    else:
        final, pocket_of, closeness = np.zeros(len(cands)), np.zeros(len(cands), dtype=int), np.zeros(len(cands))
    mix = ts.target_mix([ts.band(c["media_type"], c["vote_count"]) for c, _ in liked], [w for _, w in liked])

    if seed_card:
        seed_final, _, seed_close = ts.score(cand_vecs, [(seed_vec[None, :], np.ones(1, dtype=np.float32))],
                                             dis_vecs, dis_w) if len(cands) else (final, None, closeness)
        rank_score, rank_close, rank_pocket = seed_final, seed_close, np.zeros(len(cands), dtype=int)
        importance, n_results = [1.0], SEED_RESULTS
    else:
        rank_score, rank_close, rank_pocket = final, closeness, pocket_of
        importance, n_results = [p["importance"] for p in pockets], RESULTS

    seed_key_str = seed_card["key"] if seed_card else None
    eligible = [i for i, c in enumerate(cands)
                if c["key"] != seed_key_str and c["vote_count"] >= 10
                and ts.bayes_rating(c["vote_average"], c["vote_count"]) >= 6.0
                and rank_score[i] >= ts.MIN_SCORE.get(model, 0.05)]
    pick_input = [{
        "score": float(rank_score[i]),
        "pocket": int(rank_pocket[i]),
        "band": ts.band(cands[i]["media_type"], cands[i]["vote_count"]),
        "quality": ts.quality(cands[i]["vote_average"], cands[i]["vote_count"]),
    } for i in eligible]
    chosen = [eligible[j] for j in ts.select(pick_input, cand_vecs[eligible], importance, mix, n_results)] if eligible else []

    results = []
    for i in chosen:
        c = cands[i]
        if seed_card:
            anchor, anchor_vec, pocket_tags = seed_card, seed_vec, set()
        else:
            p = pockets[int(pocket_of[i])]
            nearest = max(p["members"], key=lambda m: float(cand_vecs[i] @ like_vecs[m]))
            anchor, anchor_vec, pocket_tags = liked[nearest][0], like_vecs[nearest], set(p["tags"])
        movie = c["media_type"] == "movie"
        results.append({
            "key": c["key"],
            "id": c["id"],
            "media_type": c["media_type"],
            ("title" if movie else "name"): c["title"],
            ("release_date" if movie else "first_air_date"): c["date"],
            "poster_path": c["poster_path"],
            "vote_average": c["vote_average"],
            "vote_count": c["vote_count"],
            "match": ts.match_percent(float(rank_close[i]), model),
            "pocket": int(pocket_of[i]) if pockets else None,
            "band": ts.band(c["media_type"], c["vote_count"]),
            "because": {"key": anchor["key"], "title": anchor["title"]},
            "tags": _explain(c, anchor, anchor_vec, pocket_tags, lookup),
        })

    # 5. The map. PCA is fitted on the user's own titles and their pocket candidates only, so
    #    stars keep their places when a seed adds more titles around them.
    base = np.vstack([like_vecs, dis_vecs, cand_vecs[in_base]]) if len(own_vecs) else cand_vecs
    if len(base) < 2:
        base = np.vstack([own_vecs, cand_vecs])
    project = ts.Projection(base)

    points = []
    liked_pocket = {m: pi for pi, p in enumerate(pockets) for m in p["members"]}
    groups = [
        ([c for c, _ in liked], like_vecs, "liked", lambda j: liked_pocket.get(j)),
        ([c for c, _ in disliked], dis_vecs, "disliked", lambda j: None),
        (cands, cand_vecs, "pool", lambda j: int(pocket_of[j]) if pockets else None),
    ]
    if seed_card and seed_card["key"] not in {c["key"] for c, _ in liked + disliked} | {c["key"] for c in cands}:
        groups.append(([seed_card], seed_vec[None, :], "pool", lambda j: None))
    for cards, vecs, kind, pocket_fn in groups:
        if not len(cards):
            continue
        for j, (c, xyz) in enumerate(zip(cards, project(vecs))):
            points.append({
                "key": c["key"], "id": c["id"], "media_type": c["media_type"], "title": c["title"],
                "year": _year(c), "poster_path": c["poster_path"], "kind": kind, "pocket": pocket_fn(j),
                "x": round(float(xyz[0]), 4), "y": round(float(xyz[1]), 4), "z": round(float(xyz[2]), 4),
            })

    tag_count: dict[str, int] = {}
    for c in [c for c, _ in liked] + [c for c, _ in disliked] + [c for c, m in zip(cands, in_base) if m]:
        for k in c["keywords"]:
            tag_count[k["name"]] = tag_count.get(k["name"], 0) + 1
    common = [t for t, n in tag_count.items() if n >= 2] or list(tag_count)
    axes = project.axis_tags(common, _tag_vecs(common, lookup, _reference_centres())) if common \
        else project.axis_tags([], None)

    picked_bands = [r["band"] for r in results]
    return {
        "model": model,
        "mode": "seed" if seed_card else "profile",
        "seed": {"key": seed_card["key"], "title": seed_card["title"]} if seed_card else None,
        "pockets": [{
            "id": i,
            "label": " · ".join(p["tags"][:2]),
            "tags": p["tags"],
            "share": round(p["importance"] / sum(q["importance"] for q in pockets), 3),
            "medoid": liked[p["medoid"]][0]["key"],
        } for i, p in enumerate(pockets)],
        "results": results,
        "points": points,
        "axes": axes,
        "mix": {
            "target": {b: round(v, 3) for b, v in mix.items()},
            "results": {b: picked_bands.count(b) for b in ts.BANDS},
        },
    }
