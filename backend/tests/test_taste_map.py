"""Taste map: embedding recommendations in a 3D space. TMDb is faked; the offline hashing
embedder stands in for MiniLM so the tests need no network or model download."""

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.routers import taste_map as tm
from app.services import embeddings, taste_space as ts
from app.services.disk_cache import DiskCache, get_disk_cache
from app.store import get_store

KEYWORD_IDS = {}


def kw(*names):
    return [{"id": KEYWORD_IDS.setdefault(n, 1000 + len(KEYWORD_IDS)), "name": n} for n in names]


# A tiny catalogue: an AI sci-fi cluster, a regency romance cluster and some horror.
CATALOG = {
    ("movie", 1): ("Robot Dawn", ["Science Fiction"], kw("artificial intelligence", "android", "robot uprising"),
                   "An android gains consciousness and questions its makers.", 8.0, 9000),
    ("movie", 2): ("Machine Mind", ["Science Fiction"], kw("artificial intelligence", "android", "consciousness"),
                   "A lonely engineer tests whether a robot can think.", 7.8, 6000),
    ("movie", 3): ("Silicon Soul", ["Science Fiction"], kw("artificial intelligence", "android", "robot girl"),
                   "An android girl escapes the lab that built her.", 7.2, 300),
    ("movie", 4): ("Android Uprising", ["Science Fiction", "Action"], kw("android", "robot uprising", "artificial intelligence"),
                   "Androids rise against the corporation that owns them.", 6.9, 2500),
    ("tv", 31): ("Robot Detectives", ["Sci-Fi & Fantasy"], kw("android", "artificial intelligence", "detective"),
                 "An android detective and a human partner solve crimes.", 7.5, 400),
    ("movie", 11): ("Regency Hearts", ["Romance", "Drama"], kw("regency era", "period drama", "ballroom"),
                    "A sharp-tongued daughter meets a proud gentleman at a ball.", 7.9, 7000),
    ("movie", 12): ("Country Manor Love", ["Romance", "Drama"], kw("regency era", "period drama", "country estate"),
                    "Two sisters fall in love on a country estate.", 7.6, 3000),
    ("movie", 13): ("Ballroom Letters", ["Romance"], kw("period drama", "ballroom", "love letter"),
                    "Secret love letters pass between dancers at a regency ball.", 7.1, 150),
    ("movie", 14): ("The Duke's Daughter", ["Romance", "Drama"], kw("regency era", "country estate", "arranged marriage"),
                    "A duke's daughter refuses an arranged marriage.", 7.0, 900),
    ("movie", 21): ("Haunted Cellar", ["Horror"], kw("haunted house", "ghost", "demon"),
                    "A family moves into a house haunted by a demon.", 6.5, 5000),
    ("movie", 22): ("Demon House", ["Horror"], kw("haunted house", "demon", "possession"),
                    "A demon possesses the youngest child in a haunted house.", 6.8, 4000),
    ("movie", 23): ("Ghost Manor", ["Horror"], kw("ghost", "haunted house", "seance"),
                    "A seance wakes a ghost in an old haunted manor.", 6.6, 1200),
}
RECOMMENDATIONS = {1: [3, 4, 22], 2: [3, 4], 11: [13, 14, 23], 12: [13, 14], 21: [22, 23], 3: [4, 1, 2]}


@pytest.fixture
def tmdb(monkeypatch):
    calls = []

    async def fake(path, params=None):
        params = params or {}
        calls.append((path, params))
        parts = path.strip("/").split("/")
        if parts[0] == "discover":
            mt = parts[1]
            wanted = {int(x) for x in str(params.get("with_keywords", "")).split("|") if x}
            hits = [tid for (t, tid), v in CATALOG.items() if t == mt and wanted & {k["id"] for k in v[2]}]
            return {"results": [{"id": tid, "media_type": mt} for tid in hits], "total_results": len(hits) * 100}
        if len(parts) == 3 and parts[2] == "recommendations":
            return {"results": [{"id": i, "media_type": "movie"} for i in RECOMMENDATIONS.get(int(parts[1]), [])]}
        key = (parts[0], int(parts[1]))
        if key not in CATALOG:
            from fastapi import HTTPException
            raise HTTPException(status_code=404, detail="Not found on TMDb")
        title, genres, keywords, overview, avg, votes = CATALOG[key]
        name_field = "title" if key[0] == "movie" else "name"
        kw_field = "keywords" if key[0] == "movie" else "results"
        return {name_field: title, "genres": [{"id": i, "name": g} for i, g in enumerate(genres)],
                "keywords": {kw_field: keywords}, "overview": overview, "vote_average": avg, "vote_count": votes,
                "poster_path": f"/p{key[1]}.jpg", "release_date": "2020-01-01"}

    monkeypatch.setattr(tm, "tmdb_get", fake)
    return calls


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "auth_mode", "local")
    monkeypatch.setattr(settings, "local_db_path", str(tmp_path / "test.db"))
    monkeypatch.setattr(settings, "embedding_model", "hashing")
    monkeypatch.setattr(settings, "taste_cache_path", str(tmp_path / "taste.db"))
    for clear in (get_store.cache_clear, get_disk_cache.cache_clear, embeddings.reset_embedder,
                  tm._responses.clear, tm._profiles.clear, tm._inflight.clear, tm._centres.clear):
        clear()
    yield TestClient(app)
    get_store.cache_clear()
    get_disk_cache.cache_clear()
    embeddings.reset_embedder()


def signup(client):
    r = client.post("/api/auth/signup", json={"email": "map@example.com", "password": "secret123", "display_name": "M"})
    return {"Authorization": f"Bearer {r.json()['token']}"}


def build_profile(client, h):
    for mt, tid, title in (("movie", 1, "Robot Dawn"), ("movie", 2, "Machine Mind"), ("movie", 11, "Regency Hearts")):
        client.put(f"/api/me/lists/favorite/{mt}/{tid}", json={"title": title}, headers=h)
    client.put("/api/reviews/movie/12", json={"rating": 5, "text": "loved it, beautiful"}, headers=h)
    client.put("/api/reviews/movie/21", json={"rating": 1, "text": "boring and awful"}, headers=h)


# ---------------------------------------------------------------------------
# Endpoint
# ---------------------------------------------------------------------------

def test_needs_auth_and_activity(client, tmdb):
    assert client.get("/api/recommendations/taste-map").status_code == 401
    assert client.get("/api/recommendations/taste-map", headers=signup(client)).status_code == 404


def test_profile_map(client, tmdb):
    h = signup(client)
    build_profile(client, h)
    data = client.get("/api/recommendations/taste-map", headers=h).json()

    assert data["mode"] == "profile" and data["model"] == "hashing"
    # Two separate tastes become two pockets, the bigger one first.
    assert len(data["pockets"]) == 2
    assert sum(p["share"] for p in data["pockets"]) == pytest.approx(1, abs=0.01)
    labels = " ".join(p["label"] for p in data["pockets"])
    assert "regency era" in labels and ("android" in labels or "artificial intelligence" in labels)

    keys = [r["key"] for r in data["results"]]
    assert set(keys) >= {"movie:3", "movie:13"}  # one pick from each pocket
    assert not {"movie:1", "movie:2", "movie:11", "movie:12", "movie:21"} & set(keys)  # already seen
    assert "movie:22" not in keys  # sits right next to the horror film the user hated
    assert len({r["pocket"] for r in data["results"]}) == 2
    tv = next(r for r in data["results"] if r["media_type"] == "tv")  # movies and TV share one space
    assert tv["name"] == "Robot Detectives" and "first_air_date" in tv

    for r in data["results"]:
        assert 0 <= r["match"] <= 100 and r["band"] in ts.BANDS
        assert r["because"]["key"] in {"movie:1", "movie:2", "movie:11", "movie:12"}
        assert 1 <= len(r["tags"]) <= 3

    kinds = {p["kind"] for p in data["points"]}
    assert kinds == {"liked", "disliked", "pool"}
    assert all(-1 <= p[a] <= 1 for p in data["points"] for a in "xyz")
    assert len(data["axes"]) == 3
    assert set(data["mix"]["target"]) == set(ts.BANDS)


def test_seed_keeps_map_and_recommends_near_star(client, tmdb):
    h = signup(client)
    build_profile(client, h)
    base = client.get("/api/recommendations/taste-map", headers=h).json()
    positions = {p["key"]: (p["x"], p["y"], p["z"]) for p in base["points"]}

    data = client.get("/api/recommendations/taste-map", params={"seed": "movie:3"}, headers=h).json()
    assert data["mode"] == "seed" and data["seed"]["title"] == "Silicon Soul"
    keys = [r["key"] for r in data["results"]]
    assert "movie:3" not in keys and keys[0] in {"movie:4", "tv:31"}
    assert all(r["because"]["key"] == "movie:3" for r in data["results"])
    for p in data["points"]:  # stars from the profile view stay where they were
        if p["key"] in positions:
            assert (p["x"], p["y"], p["z"]) == positions[p["key"]]

    assert client.get("/api/recommendations/taste-map", params={"seed": "nope"}, headers=h).status_code == 422
    assert client.get("/api/recommendations/taste-map", params={"seed": "movie:999"}, headers=h).status_code == 404


def test_quick_seed_answers_from_the_map_without_new_lookups(client, tmdb):
    h = signup(client)
    build_profile(client, h)
    base = client.get("/api/recommendations/taste-map", headers=h).json()
    on_map = {p["key"] for p in base["points"]}
    tmdb.clear()

    data = client.get("/api/recommendations/taste-map", params={"seed": "movie:3", "quick": "true"}, headers=h).json()
    assert data["mode"] == "seed" and data["seed"]["key"] == "movie:3"
    assert data["results"] and {r["key"] for r in data["results"]} <= on_map
    assert not any(path.startswith("/discover") or path.endswith("/recommendations") for path, _ in tmdb)

    full = client.get("/api/recommendations/taste-map", params={"seed": "movie:3"}, headers=h).json()
    assert full["mode"] == "seed" and any(path.endswith("/recommendations") for path, _ in tmdb)


def test_cards_and_vectors_are_cached(client, tmdb):
    h = signup(client)
    build_profile(client, h)
    client.get("/api/recommendations/taste-map", headers=h)
    detail_calls = sum(1 for path, _ in tmdb if path.count("/") == 2 and not path.startswith("/discover"))
    tm._responses.clear()
    tmdb.clear()
    client.get("/api/recommendations/taste-map", headers=h)
    assert detail_calls > 0
    assert not any(path.count("/") == 2 and not path.startswith("/discover") for path, _ in tmdb)


# ---------------------------------------------------------------------------
# Building blocks
# ---------------------------------------------------------------------------

def test_hashing_embedder():
    e = embeddings.HashingEmbedder()
    v = e.embed(["time travel", "time loop", "regency ballroom"])
    assert np.allclose(np.linalg.norm(v, axis=1), 1, atol=1e-5)
    assert v[0] @ v[1] > v[0] @ v[2]
    assert np.array_equal(v, e.embed(["time travel", "time loop", "regency ballroom"]))


def test_disk_cache_survives_restart(tmp_path):
    path = str(tmp_path / "c.db")
    DiskCache(path).put_vectors({"a": np.ones(4, dtype=np.float32)})
    DiskCache(path).put_doc("card", {"title": "X"})
    fresh = DiskCache(path)
    assert np.array_equal(fresh.get_vectors(["a"])["a"], np.ones(4))
    assert fresh.get_doc("card", max_age=60) == {"title": "X"}
    assert fresh.get_doc("card", max_age=-1) is None


def _cluster(center, n, rng, spread=0.15):
    return ts.unit_rows(center + spread * rng.standard_normal((n, len(center))))


def test_find_pockets_splits_distinct_tastes():
    rng = np.random.default_rng(0)
    a, b = np.eye(16)[0], np.eye(16)[1]
    vecs = np.vstack([_cluster(a, 4, rng), _cluster(b, 3, rng)])
    weights = np.array([3, 3, 1, 1, 4, 1, 1], dtype=np.float32)
    pockets = ts.find_pockets(vecs, weights, min_cos=0.5)
    assert sorted(map(sorted, pockets)) == [[0, 1, 2, 3], [4, 5, 6]]
    one = ts.find_pockets(_cluster(a, 5, rng), np.ones(5), min_cos=0.5)
    assert len(one) == 1


def test_soft_max_sim_prefers_loved_titles():
    members = np.eye(4)[:2]
    cand = ts.unit_rows(np.array([[1, 0.2, 0, 0], [0.2, 1, 0, 0]], dtype=np.float32))
    even = ts.soft_max_sim(cand, members, np.array([1.0, 1.0]))
    assert even[0] == pytest.approx(even[1], abs=1e-5)
    loved_first = ts.soft_max_sim(cand, members, np.array([5.0, 1.0]))
    assert loved_first[0] > loved_first[1]


def test_repulsion_pushes_down_titles_near_dislikes():
    like = np.eye(4)[:1]
    dislike = np.eye(4)[1:2]
    cands = ts.unit_rows(np.array([[1, 0.1, 0, 0], [0.6, 1, 0, 0]], dtype=np.float32))
    final, _, closeness = ts.score(cands, [(like, np.ones(1))], dislike, np.ones(1))
    assert final[1] < closeness[1] and final[0] == pytest.approx(closeness[0])


def test_allocation_and_calibrated_selection():
    assert ts.allocate([6, 3, 1], 10) == [6, 3, 1]
    assert sum(ts.allocate([10, 0.1], 5)) == 5 and min(ts.allocate([10, 0.1], 5)) == 1
    mix = ts.target_mix(["popular", "popular", "niche"], [1, 1, 1])
    assert mix["popular"] > mix["niche"] > mix["mid"] > 0
    assert sum(mix.values()) == pytest.approx(1)

    rng = np.random.default_rng(1)
    vecs = ts.unit_rows(rng.standard_normal((12, 8)))
    cands = [{"score": 0.5 - i * 0.01, "pocket": i % 2, "band": "popular" if i < 8 else "niche", "quality": 0}
             for i in range(12)]
    picked = ts.select(cands, vecs, [1.0, 1.0], {"popular": 0.5, "mid": 0.0, "niche": 0.5}, 6)
    assert len(picked) == 6
    assert sum(cands[i]["pocket"] == 0 for i in picked) == 3  # equal pockets share slots equally
    assert any(cands[i]["band"] == "niche" for i in picked)  # calibration reaches the niche titles


def test_projection_is_stable_and_bounded():
    rng = np.random.default_rng(2)
    vecs = ts.unit_rows(rng.standard_normal((30, 16)))
    p1, p2 = ts.Projection(vecs), ts.Projection(vecs.copy())
    assert np.allclose(p1(vecs), p2(vecs))
    assert p1(vecs).shape == (30, 3) and np.abs(p1(vecs)).max() <= 1
    extra = ts.unit_rows(rng.standard_normal((5, 16)))
    assert p1(extra).shape == (5, 3)
    axes = p1.axis_tags(["a", "b", "c", "d", "e", "f"], ts.unit_rows(rng.standard_normal((6, 16))))
    assert len(axes) == 3 and all(ax["neg"] != ax["pos"] for ax in axes)
