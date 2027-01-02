"""Saved photo rotation: pure helpers, the store update, the route, and that
hits carry the value."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dependencies import get_sessions, get_tenant_context
from routes import tenant_storage_routes
from services.hit_helpers import image_hits_from_ids, image_hits_from_query_result
from services.photo_rotation import rotate_photos, saved_rotation, turned
from utils.exceptions import NotFoundError, ValidationError



class FakeStore:
    def __init__(self, rows):
        self.rows = rows            # id -> metadata
        self.updates = 0

    async def get(self, ids=None, include=None, where=None):
        keep = [i for i in (ids or self.rows) if i in self.rows]
        return {"ids": keep, "metadatas": [dict(self.rows[i]) for i in keep]}

    async def update(self, ids, metadatas):
        self.updates += 1
        for i, m in zip(ids, metadatas):
            self.rows[i] = m


def test_saved_rotation_is_always_a_quarter_turn():
    assert saved_rotation({}) == 0 and saved_rotation(None) == 0
    assert saved_rotation({"rotation": 90}) == 90 and saved_rotation({"rotation": "270"}) == 270
    assert saved_rotation({"rotation": 450}) == 90
    assert saved_rotation({"rotation": 45}) == 0 and saved_rotation({"rotation": "x"}) == 0


def test_turning_wraps_around():
    assert turned(0, 90) == 90 and turned(270, 90) == 0
    assert turned(0, -90) == 270 and turned(90, -90) == 0
    assert turned(90, 180) == 270 and turned(33, 90) == 90


async def test_rotate_photos_saves_each_one_and_skips_unknown_ids():
    store = FakeStore({"a": {"filename": "a.jpg"}, "b": {"rotation": 270}})
    result = await rotate_photos(store, ["a", "b", "ghost", "a"], 90)
    assert result == {"a": 90, "b": 0}
    assert store.rows["a"] == {"filename": "a.jpg", "rotation": 90}      # other metadata kept
    assert store.updates == 1


async def test_rotate_photos_rejects_bad_input_and_all_unknown():
    store = FakeStore({"a": {}})
    for bad in (45, 0, 360, "90", None, True):
        with pytest.raises(ValidationError):
            await rotate_photos(store, ["a"], bad)
    with pytest.raises(ValidationError):
        await rotate_photos(store, [], 90)
    with pytest.raises(ValidationError):
        await rotate_photos(store, [3, None, " "], 90)
    with pytest.raises(ValidationError):
        await rotate_photos(store, [f"p{i}" for i in range(501)], 90)
    with pytest.raises(NotFoundError):
        await rotate_photos(store, ["ghost"], 90)


def test_hits_carry_the_saved_rotation():
    got = {"ids": ["a", "b"], "metadatas": [{"rotation": 90, "filepath": "x"}, {"filepath": "y"}]}
    hits = image_hits_from_ids(got, "ds")
    assert [h.rotation for h in hits] == [90, 0]
    assert hits[0].to_dict()["rotation"] == 90
    q = {"ids": [["a"]], "distances": [[0.1]], "metadatas": [[{"rotation": 180, "filepath": "x"}]]}
    assert image_hits_from_query_result(q, 0.5, "ds")[0].rotation == 180


class _Ctx:
    class tenant:
        id = "t1"
        default_dataset_id = "ds"


class _Bundle:
    def __init__(self, store): self.image_store = store


class _Sessions:
    def __init__(self, store): self.bundle = _Bundle(store)
    async def get_or_build(self, dataset_id): return self.bundle


def _client(store):
    app = FastAPI()
    app.include_router(tenant_storage_routes.router)
    app.dependency_overrides[get_tenant_context] = lambda: _Ctx()
    app.dependency_overrides[get_sessions] = lambda: _Sessions(store)
    return TestClient(app)


def test_rotate_route_turns_photos_and_reports_the_new_values():
    store = FakeStore({"a": {}, "b": {"rotation": 90}})
    c = _client(store)
    r = c.post("/tenant-storage/images/rotate", json={"ids": ["a", "b"], "degrees": -90})
    assert r.status_code == 200 and r.json() == {"rotations": {"a": 270, "b": 0}}
    assert c.post("/tenant-storage/images/rotate", json={"ids": ["a"], "degrees": 7}).status_code == 400
    assert c.post("/tenant-storage/images/rotate", json={"degrees": 90}).status_code == 400
    assert c.post("/tenant-storage/images/rotate", json={"ids": ["nope"], "degrees": 90}).status_code == 404
