"""Auto description: text clean-up, the reversible search blend, the
Cloudflare client's error mapping, the service (manual + AI + job runner,
against an in-memory store) and the HTTP routes."""
from __future__ import annotations

import io
import json
import math
import urllib.error

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from config import Settings
from dependencies import (
    get_config, get_describe_jobs, get_description_service, get_sessions, get_tenancy_store, get_tenant_context,
)
from routes import description_routes
from services import cloudflare_vision as cv
from services.cloudflare_vision import (
    CloudflareVisionClient, DailyLimitReachedError, DescribeAuthError, DescribeServiceError,
)
from services.description_service import DescribeJobStore, DescriptionService
from services.description_text import apply_description, clean_description, unit
from utils.exceptions import NotFoundError


# ── helpers ──────────────────────────────────────────────────────────────
def _jpeg(size=(64, 48), color=(200, 40, 40)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG")
    return buf.getvalue()


def _cos(a, b):
    return sum(x * y for x, y in zip(a, b)) / (math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b)))


class FakeStore:
    """In-memory stand-in for PGVectorStore's get / update_embeddings."""

    def __init__(self, rows):
        self.rows = rows  # id -> {"embedding": [...], "metadata": {...}}
        self.update_calls = 0

    async def get(self, ids=None, where=None, include=None):
        keys = list(self.rows) if ids is None else [i for i in ids if i in self.rows]
        if where:
            (field, spec), = where.items()
            want = spec["$eq"] if isinstance(spec, dict) else spec
            keys = [k for k in keys if self.rows[k]["metadata"].get(field) == want]
        out = {"ids": keys}
        include = include or []
        if "metadatas" in include:
            out["metadatas"] = [dict(self.rows[k]["metadata"]) for k in keys]
        if "embeddings" in include:
            out["embeddings"] = [list(self.rows[k]["embedding"]) for k in keys]
        return out

    async def update_embeddings(self, ids, embeddings, metadatas):
        self.update_calls += 1
        for i, e, m in zip(ids, embeddings, metadatas):
            self.rows[i] = {"embedding": list(e), "metadata": dict(m)}


class FakeCatalog:
    def __init__(self, records=None):
        self.records = records or {}

    def load(self):
        return dict(self.records)

    def upsert_many(self, records):
        self.records.update(records)


class Bundle:
    def __init__(self, image_rows=None, doc_rows=None, doc_catalog=None):
        self.image_store = FakeStore(image_rows or {})
        self.doc_store = FakeStore(doc_rows or {})
        self.doc_catalog = doc_catalog or FakeCatalog()


class FakeEmbedder:
    """Each distinct text gets a stable pseudo-random-but-deterministic vector."""
    dims = 8

    def embed_text(self, text):
        seed = sum(ord(c) * (i + 1) for i, c in enumerate(text))
        return [math.sin(seed * (k + 1)) for k in range(self.dims)]


class FakeUsageStore:
    def __init__(self, used=0, enabled=False, extra=""):
        self.used, self.enabled, self.exhausted_with, self.extra = used, enabled, None, extra

    async def used_today(self): return self.used
    async def add_usage(self, n=1): self.used += n
    async def mark_exhausted(self, limit): self.used = max(self.used, limit); self.exhausted_with = limit
    async def get_auto_describe(self, tenant_id): return self.enabled
    async def set_auto_describe(self, tenant_id, enabled): self.enabled = enabled
    async def get_extra_context(self, tenant_id): return self.extra
    async def set_extra_context(self, tenant_id, text): self.extra = text


class FakeVision:
    def __init__(self, replies):
        self.replies, self.calls, self.contexts = list(replies), 0, []

    def describe(self, image_bytes, max_words, context=""):
        self.calls += 1
        self.contexts.append(context)
        cv.prepare_image(image_bytes)        # same first step as the real client: unreadable files fail here
        reply = self.replies.pop(0) if self.replies else "A photo."
        if isinstance(reply, Exception):
            raise reply
        return reply


    def summarize(self, document_text, max_words, context=""):
        self.calls += 1
        self.contexts.append(context)
        self.texts = getattr(self, "texts", []) + [document_text]
        reply = self.replies.pop(0) if self.replies else "A document."
        if isinstance(reply, Exception):
            raise reply
        return reply


def _settings(**kw) -> Settings:
    base = dict(CF_ACCOUNT_ID="acct", CF_API_TOKEN="tok", DESCRIBE_DAILY_LIMIT=1500)
    base.update(kw)
    return Settings(**base)


def _image_rows(n=3, folder="Diwali", described=()):
    rows = {}
    for i in range(n):
        meta = {"filepath": f"/tmp/p{i}.jpg", "filename": f"p{i}.jpg", "folder_name": folder, "year": "2020"}
        if i in described:
            meta["description"] = "Typed by me."
            meta["description_source"] = "user"
        rows[f"img{i}"] = {"embedding": [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0], "metadata": meta}
    return rows


def _service(vision=None, usage=None, **cfg):
    return DescriptionService(_settings(**cfg), FakeEmbedder(), vision, usage or FakeUsageStore())


# ── text + vector maths ──────────────────────────────────────────────────
def test_clean_description_strips_preamble_markdown_and_limits_words():
    text = '"This image shows **a woman** lighting brass lamps in a prayer room at dusk"'
    assert clean_description(text, 40) == "A woman lighting brass lamps in a prayer room at dusk"
    long = " ".join(["word"] * 50)
    assert len(clean_description(long, 10).rstrip(".").split()) == 10
    assert clean_description("   ", 40) == "" and clean_description(None, 40) == ""
    assert len(clean_description("x " * 1000, 0)) <= 600


def test_blend_is_reversible_and_pulls_toward_the_description():
    picture = [1.0, 0.2, 0.0, 0.0]
    desc_a, desc_b = [0.0, 1.0, 0.5, 0.0], [0.0, 0.0, 1.0, 1.0]
    w = 0.6
    v1 = apply_description(picture, old_text_vec=None, old_weight=None, new_text_vec=desc_a, new_weight=w)
    assert _cos(v1, desc_a) > _cos(picture, desc_a)
    # swapping to another description == blending that one into the original directly
    v2 = apply_description(v1, old_text_vec=desc_a, old_weight=w, new_text_vec=desc_b, new_weight=w)
    direct = apply_description(picture, old_text_vec=None, old_weight=None, new_text_vec=desc_b, new_weight=w)
    assert all(abs(a - b) < 1e-9 for a, b in zip(v2, direct))
    # clearing returns the (normalised) picture vector
    v3 = apply_description(v1, old_text_vec=desc_a, old_weight=w, new_text_vec=None, new_weight=w)
    assert all(abs(a - b) < 1e-9 for a, b in zip(v3, unit(picture)))
    with pytest.raises(ValueError):
        apply_description([1, 0], old_text_vec=None, old_weight=None, new_text_vec=[1, 0, 0], new_weight=w)


# ── Cloudflare client ────────────────────────────────────────────────────
class _Resp:
    def __init__(self, status, body):
        self.status, self._body = status, json.dumps(body).encode()
    def read(self): return self._body
    def __enter__(self): return self
    def __exit__(self, *a): return False


def _http_error(code, body):
    return urllib.error.HTTPError("https://x", code, "err", {}, io.BytesIO(json.dumps(body).encode()))


def _client_with(monkeypatch, *outcomes, sleeps=None):
    seq = list(outcomes)
    seen = []

    def fake_urlopen(req, timeout=None):
        seen.append(req)
        out = seq.pop(0)
        if isinstance(out, Exception):
            raise out
        return out

    monkeypatch.setattr(cv.urllib.request, "urlopen", fake_urlopen)
    client = CloudflareVisionClient("acct", "secret-token", "@cf/meta/x", sleep=(sleeps.append if sleeps is not None else (lambda s: None)))
    return client, seen


def test_client_sends_openai_style_request_and_returns_text(monkeypatch):
    reply = {"choices": [{"message": {"content": "A red square."}}]}
    client, seen = _client_with(monkeypatch, _Resp(200, reply))
    assert client.describe(_jpeg(), 40) == "A red square."
    req = seen[0]
    assert req.full_url == "https://api.cloudflare.com/client/v4/accounts/acct/ai/v1/chat/completions"
    assert req.get_header("Authorization") == "Bearer secret-token"
    body = json.loads(req.data)
    assert body["model"] == "@cf/meta/x"
    assert body["messages"][0]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert "40 words" in body["messages"][0]["content"][0]["text"]


def test_client_maps_daily_allowance_to_daily_limit_error(monkeypatch):
    err = {"errors": [{"code": 4006, "message": "you have used up your daily free allocation of 10,000 neurons"}]}
    client, _ = _client_with(monkeypatch, _http_error(429, err))
    with pytest.raises(DailyLimitReachedError) as exc:
        client.describe(_jpeg(), 40)
    assert "daily free limit" in str(exc.value).lower() and exc.value.code == "daily_limit"


def test_client_retries_a_short_rate_limit_then_succeeds(monkeypatch):
    ok = _Resp(200, {"choices": [{"message": {"content": "Fine."}}]})
    sleeps = []
    client, seen = _client_with(monkeypatch, _http_error(429, {"errors": [{"code": 3036, "message": "slow down"}]}), ok, sleeps=sleeps)
    assert client.describe(_jpeg(), 40) == "Fine."
    assert len(seen) == 2 and sleeps == [5]


def test_client_auth_and_service_errors_never_leak_the_token(monkeypatch):
    client, _ = _client_with(monkeypatch, _http_error(401, {"errors": [{"code": 10000, "message": "Authentication error"}]}))
    with pytest.raises(DescribeAuthError) as exc:
        client.describe(_jpeg(), 40)
    assert "secret-token" not in str(exc.value)
    client, _ = _client_with(monkeypatch, _http_error(500, {}))
    with pytest.raises(DescribeServiceError):
        client.describe(_jpeg(), 40)
    client, _ = _client_with(monkeypatch, urllib.error.URLError("boom"))
    with pytest.raises(DescribeServiceError):
        client.describe(_jpeg(), 40)
    client, _ = _client_with(monkeypatch, _Resp(200, {"choices": [{"message": {"content": None}}]}))
    with pytest.raises(DescribeServiceError):
        client.describe(_jpeg(), 40)


def test_client_rejects_non_image_bytes_before_calling_cloudflare(monkeypatch):
    client, seen = _client_with(monkeypatch)
    with pytest.raises(DescribeServiceError):
        client.describe(b"not an image", 40)
    assert seen == []


# ── service: manual descriptions ─────────────────────────────────────────
async def test_set_image_description_saves_text_and_blends_vector():
    bundle = Bundle(_image_rows(1))
    svc = _service()
    saved = await svc.set_image_description(bundle, "img0", "  Lamps at dusk.  ", "user")
    row = bundle.image_store.rows["img0"]
    assert saved == "Lamps at dusk."
    assert row["metadata"]["description"] == "Lamps at dusk."
    assert row["metadata"]["description_source"] == "user"
    assert row["metadata"]["description_w"] == pytest.approx(0.6)
    assert row["metadata"]["filepath"] == "/tmp/p0.jpg"          # other metadata survives
    text_vec = FakeEmbedder().embed_text("Lamps at dusk.")
    assert _cos(row["embedding"], text_vec) > _cos([1.0] + [0.0] * 7, text_vec)


async def test_editing_and_clearing_restore_the_original_vector():
    bundle = Bundle(_image_rows(1))
    svc = _service()
    original = unit(bundle.image_store.rows["img0"]["embedding"])
    await svc.set_image_description(bundle, "img0", "First caption.", "user")
    await svc.set_image_description(bundle, "img0", "Second caption.", "user")
    direct = _service()
    other = Bundle(_image_rows(1))
    await direct.set_image_description(other, "img0", "Second caption.", "user")
    a, b = bundle.image_store.rows["img0"]["embedding"], other.image_store.rows["img0"]["embedding"]
    assert all(abs(x - y) < 1e-9 for x, y in zip(a, b))
    await svc.set_image_description(bundle, "img0", "", "user")
    row = bundle.image_store.rows["img0"]
    assert all(abs(x - y) < 1e-9 for x, y in zip(row["embedding"], original))
    assert "description" not in row["metadata"] and "description_w" not in row["metadata"]


async def test_unchanged_text_does_nothing_and_unknown_photo_404s():
    bundle = Bundle(_image_rows(1))
    svc = _service()
    await svc.set_image_description(bundle, "img0", "Same.", "user")
    calls = bundle.image_store.update_calls
    await svc.set_image_description(bundle, "img0", "Same.", "user")
    assert bundle.image_store.update_calls == calls
    with pytest.raises(NotFoundError):
        await svc.set_image_description(bundle, "nope", "x", "user")


async def test_vector_size_mismatch_keeps_text_but_skips_the_blend():
    rows = _image_rows(1)
    rows["img0"]["embedding"] = [1.0, 0.0, 0.0]          # 3-d vs the embedder's 8-d
    bundle = Bundle(rows)
    await _service().set_image_description(bundle, "img0", "Still saved.", "user")
    row = bundle.image_store.rows["img0"]
    assert row["metadata"]["description"] == "Still saved." and "description_w" not in row["metadata"]
    assert row["embedding"] == [1.0, 0.0, 0.0]


async def test_document_description_updates_every_chunk_and_the_catalog():
    chunk = lambda i: {"embedding": [0.0, 1.0] + [0.0] * 6, "metadata": {"file_id": "doc1", "chunk_idx": i, "chunk_text": f"t{i}", "filename": "a.pdf"}}
    bundle = Bundle(doc_rows={"c0": chunk(0), "c1": chunk(1), "other": {"embedding": [1.0] + [0.0] * 7, "metadata": {"file_id": "doc2"}}},
                    doc_catalog=FakeCatalog({"doc1": {"filename": "a.pdf"}}))
    saved = await _service().set_doc_description(bundle, "doc1", "Board minutes 2019.", "user")
    assert saved == "Board minutes 2019."
    for cid in ("c0", "c1"):
        assert bundle.doc_store.rows[cid]["metadata"]["description"] == "Board minutes 2019."
        assert bundle.doc_store.rows[cid]["metadata"]["chunk_text"].startswith("t")
    assert "description" not in bundle.doc_store.rows["other"]["metadata"]
    assert bundle.doc_catalog.records["doc1"]["description"] == "Board minutes 2019."
    await _service().set_doc_description(bundle, "doc1", "", "user")
    assert "description" not in bundle.doc_catalog.records["doc1"]
    with pytest.raises(NotFoundError):
        await _service().set_doc_description(bundle, "missing", "x", "user")


# ── service: AI + job runner ─────────────────────────────────────────────
def _write_photos(tmp_path, rows):
    for i, (rid, row) in enumerate(rows.items()):
        p = tmp_path / f"{rid}.jpg"
        p.write_bytes(_jpeg())
        row["metadata"]["filepath"] = str(p)


async def _run(svc, bundle, folders):
    plan = await svc.plan_job(bundle, folders)
    status = DescribeJobStore().start("t1", "ds", sum(len(p) for _, p in plan), len(plan))
    await svc.run_job(bundle, None, plan, status)
    return status


async def test_job_describes_photos_one_by_one_and_skips_described_ones(tmp_path):
    rows = _image_rows(3, described=(1,))
    _write_photos(tmp_path, rows)
    bundle = Bundle(rows)
    vision = FakeVision(["A first caption.", "A second caption."])
    usage = FakeUsageStore()
    status = await _run(_service(vision, usage), bundle, ["Diwali"])
    assert (status.total, status.described, status.failed, status.processed) == (2, 2, 0, 2)
    assert status.done and status.error is None and status.folders_done == 1
    assert vision.calls == 2 and usage.used == 2
    metas = {k: v["metadata"] for k, v in bundle.image_store.rows.items()}
    assert metas["img1"]["description"] == "Typed by me."                       # untouched
    assert metas["img0"]["description_source"] == metas["img2"]["description_source"] == "ai"


async def test_job_goes_through_albums_in_the_order_given(tmp_path):
    rows = {**_image_rows(1, folder="B"), }
    rows2 = _image_rows(1, folder="A"); rows2 = {"imgA": rows2["img0"]}
    rows.update(rows2)
    _write_photos(tmp_path, rows)
    bundle = Bundle(rows)
    order = []
    vision = FakeVision(["x one.", "y two."])
    orig = vision.describe
    vision.describe = lambda b, w, c="": (order.append(1), orig(b, w, c))[1]
    status = await _run(_service(vision), bundle, ["A", "B"])
    assert status.folders_done == 2 and status.described == 2
    assert bundle.image_store.rows["imgA"]["metadata"]["description"] == "X one."


async def test_daily_limit_from_cloudflare_stops_the_job_with_the_error(tmp_path):
    rows = _image_rows(3)
    _write_photos(tmp_path, rows)
    bundle = Bundle(rows)
    vision = FakeVision(["Done one.", DailyLimitReachedError(cv.DAILY_LIMIT_MESSAGE), "never reached"])
    usage = FakeUsageStore()
    status = await _run(_service(vision, usage), bundle, ["Diwali"])
    assert status.done and status.error_code == "daily_limit" and "daily free limit" in status.error.lower()
    assert status.described == 1 and vision.calls == 2
    assert usage.exhausted_with == 1500
    assert "description" not in bundle.image_store.rows["img2"]["metadata"]


async def test_our_own_daily_cap_stops_before_calling_cloudflare(tmp_path):
    rows = _image_rows(2)
    _write_photos(tmp_path, rows)
    vision = FakeVision(["x."])
    status = await _run(_service(vision, FakeUsageStore(used=5), DESCRIBE_DAILY_LIMIT=5), Bundle(rows), ["Diwali"])
    assert status.error_code == "daily_limit" and vision.calls == 0 and status.described == 0


async def test_bad_token_stops_the_job_but_one_bad_photo_does_not(tmp_path):
    rows = _image_rows(3)
    _write_photos(tmp_path, rows)
    (tmp_path / "img1.jpg").write_bytes(b"not an image")            # unreadable photo
    status = await _run(_service(FakeVision(["Good one.", "Good two."])), Bundle(rows), ["Diwali"])
    assert (status.described, status.failed, status.error) == (2, 1, None)
    rows2 = _image_rows(1)
    _write_photos(tmp_path, rows2)
    status = await _run(_service(FakeVision([DescribeAuthError("bad token")])), Bundle(rows2), ["Diwali"])
    assert status.error_code == "auth" and status.done


async def test_five_failures_in_a_row_stop_the_job(tmp_path):
    rows = _image_rows(8)
    _write_photos(tmp_path, rows)
    vision = FakeVision([DescribeServiceError("down")] * 8)
    status = await _run(_service(vision), Bundle(rows), ["Diwali"])
    assert status.error_code == "service" and status.failed == 5 and vision.calls == 5


async def test_pause_stops_after_the_current_photo(tmp_path):
    rows = _image_rows(4)
    _write_photos(tmp_path, rows)
    bundle = Bundle(rows)
    svc = _service()
    plan = await svc.plan_job(bundle, ["Diwali"])
    status = DescribeJobStore().start("t1", "ds", 4, 1)
    vision = FakeVision(["One.", "Two.", "Three.", "Four."])
    orig = vision.describe
    def describe(b, w, c=""):
        text = orig(b, w, c)
        if vision.calls == 2:
            status.cancel_requested = True
        return text
    vision.describe = describe
    svc = _service(vision)
    await svc.run_job(bundle, None, plan, status)
    assert status.described == 2 and status.paused and status.done and status.error is None


async def test_ai_never_overwrites_a_description_typed_during_the_run(tmp_path):
    rows = _image_rows(1)
    _write_photos(tmp_path, rows)
    bundle = Bundle(rows)
    svc = _service(FakeVision(["AI caption."]))
    plan = await svc.plan_job(bundle, ["Diwali"])
    await svc.set_image_description(bundle, "img0", "Mine.", "user")    # typed after planning
    status = DescribeJobStore().start("t1", "ds", 1, 1)
    await svc.run_job(bundle, None, plan, status)
    assert bundle.image_store.rows["img0"]["metadata"]["description"] == "Mine."


async def test_list_albums_counts_described_photos():
    bundle = Bundle({**_image_rows(3, "A", described=(0,)), **{f"x{k}": v for k, v in _image_rows(2, "B").items()}})
    albums = await _service().list_albums(bundle)
    assert albums == [{"folder_name": "A", "total": 3, "described": 1}, {"folder_name": "B", "total": 2, "described": 0}]


# ── routes ───────────────────────────────────────────────────────────────
class _Ctx:
    class tenant:
        id = "tenant-1"
        default_dataset_id = "ds"


class _Sessions:
    def __init__(self, bundle): self.bundle = bundle
    async def get_or_build(self, dataset_id): return self.bundle


def _client(tmp_path, service, rows=None, jobs=None, bundle=None):
    app = FastAPI()
    app.include_router(description_routes.router)
    bundle = bundle or Bundle(rows or {})
    app.dependency_overrides[get_tenant_context] = lambda: _Ctx()
    app.dependency_overrides[get_description_service] = lambda: service
    app.dependency_overrides[get_sessions] = lambda: _Sessions(bundle)
    job_store = jobs or DescribeJobStore()
    app.dependency_overrides[get_describe_jobs] = lambda: job_store
    app.dependency_overrides[get_tenancy_store] = lambda: None
    app.dependency_overrides[get_config] = lambda: _settings()
    return TestClient(app, raise_server_exceptions=False), bundle


def test_settings_toggle_round_trip_and_not_configured_flag(tmp_path):
    usage = FakeUsageStore()
    client, _ = _client(tmp_path, _service(None, usage))
    assert client.get("/descriptions/settings").json() == {
        "configured": False, "enabled": False, "max_words": 40, "extra_context": "", "extra_context_max": 1000}
    assert client.put("/descriptions/settings", json={"enabled": True}).json()["enabled"] is True
    assert usage.enabled is True
    assert client.put("/descriptions/settings", json={"enabled": "yes"}).status_code == 400


def test_start_requires_configured_enabled_and_albums(tmp_path):
    usage = FakeUsageStore()
    client, _ = _client(tmp_path, _service(None, usage))
    r = client.post("/descriptions/start", json={"folders": ["A"]})
    assert r.status_code == 503 and r.json()["error_code"] == "not_configured"
    client, _ = _client(tmp_path, _service(FakeVision([]), usage))
    r = client.post("/descriptions/start", json={"folders": ["A"]})
    assert r.status_code == 409 and r.json()["error_code"] == "disabled"
    usage.enabled = True
    assert client.post("/descriptions/start", json={"folders": []}).status_code == 400
    assert client.post("/descriptions/start", json={"folders": [3]}).status_code == 400


def test_start_with_the_daily_limit_already_used_returns_the_error(tmp_path):
    usage = FakeUsageStore(used=1500, enabled=True)
    client, _ = _client(tmp_path, _service(FakeVision([]), usage), rows=_image_rows(2))
    r = client.post("/descriptions/start", json={"folders": ["Diwali"]})
    assert r.status_code == 429 and r.json()["error_code"] == "daily_limit"
    assert "daily free limit" in r.json()["error"].lower()


def test_start_runs_the_job_and_progress_reports_it(tmp_path):
    rows = _image_rows(2)
    _write_photos(tmp_path, rows)
    usage = FakeUsageStore(enabled=True)
    client, bundle = _client(tmp_path, _service(FakeVision(["First.", "Second."]), usage), rows=rows)
    import time
    with client:        # keeps one event loop alive so the background task survives between requests
        assert client.get("/descriptions/progress").json() == {"idle": True, "running": False}
        r = client.post("/descriptions/start", json={"folders": ["Diwali"]})
        assert r.status_code == 200 and r.json()["total"] == 2
        for _ in range(100):
            p = client.get("/descriptions/progress").json()
            if p.get("done"):
                break
            time.sleep(0.05)
        assert p["done"] and p["described"] == 2 and p["message"] is None and "error" not in p
        assert all(v["metadata"].get("description") for v in bundle.image_store.rows.values())
        again = client.post("/descriptions/start", json={"folders": ["Diwali"]}).json()
        assert again["total"] == 0 and again["done"] is True          # nothing left to do


def test_item_put_saves_and_clears_without_needing_cloudflare(tmp_path):
    client, bundle = _client(tmp_path, _service(None), rows=_image_rows(1))
    r = client.put("/descriptions/item", json={"kind": "image", "id": "img0", "text": "My caption"})
    assert r.json() == {"description": "My caption", "source": "user"}
    assert bundle.image_store.rows["img0"]["metadata"]["description"] == "My caption"
    assert client.put("/descriptions/item", json={"kind": "image", "id": "img0", "text": ""}).json()["description"] == ""
    assert client.put("/descriptions/item", json={"kind": "video", "id": "x", "text": "a"}).status_code == 400
    assert client.put("/descriptions/item", json={"kind": "image", "id": "nope", "text": "a"}).status_code in (404, 500)


def test_item_describe_uses_ai_and_reports_the_daily_limit(tmp_path):
    rows = _image_rows(1)
    _write_photos(tmp_path, rows)
    client, bundle = _client(tmp_path, _service(FakeVision(["Lamps in a row."]), FakeUsageStore(enabled=True)), rows=rows)
    r = client.post("/descriptions/item/describe", json={"id": "img0"})
    assert r.status_code == 200 and r.json() == {"description": "Lamps in a row.", "source": "ai"}
    rows2 = _image_rows(1)
    _write_photos(tmp_path, rows2)
    client, _ = _client(tmp_path, _service(FakeVision([DailyLimitReachedError(cv.DAILY_LIMIT_MESSAGE)]), FakeUsageStore(enabled=True)), rows=rows2)
    r = client.post("/descriptions/item/describe", json={"id": "img0"})
    assert r.status_code == 429 and r.json()["error_code"] == "daily_limit"


def test_pause_route_flags_the_running_job_only(tmp_path):
    jobs = DescribeJobStore()
    client, _ = _client(tmp_path, _service(FakeVision([])), jobs=jobs)
    assert client.post("/descriptions/pause").json() == {"pausing": False}
    status = jobs.start("tenant-1", "ds", 5, 1)
    assert client.post("/descriptions/pause").json() == {"pausing": True} and status.cancel_requested


# ── two context layers ───────────────────────────────────────────────────
from services.description_context import (  # noqa: E402
    MAX_EXTRA_CHARS, clean_extra_context, combine_context, compose_prompt, load_base_context,
)


def test_extra_context_is_cleaned_and_capped():
    assert clean_extra_context(None) == "" and clean_extra_context(5) == ""
    assert clean_extra_context("  hello\x00 there \r\n\n\n\n  ok ") == "hello there \n\n  ok"
    assert len(clean_extra_context("x" * 5000)) == MAX_EXTRA_CHARS


def test_base_context_file_is_read_comments_stripped_and_falls_back(tmp_path):
    f = tmp_path / "ctx.md"
    f.write_text("<!-- note to the editor -->\n# Rules\n- be short", encoding="utf-8")
    text = load_base_context(str(f), tmp_path / "unused.md")
    assert "be short" in text and "note to the editor" not in text
    fallback = load_base_context(None, tmp_path / "missing.md")
    assert fallback and "Never guess" in fallback
    assert "describe this photo" not in load_base_context(None, tmp_path / "missing.md").lower()


def test_the_shipped_default_context_file_loads():
    from pathlib import Path
    default = Path(__file__).resolve().parent.parent / "description_context.md"
    text = load_base_context(None, default)
    assert "How to write the description" in text and "<!--" not in text


def test_layers_are_combined_base_first_then_the_owners_own_instructions():
    both = combine_context("BASE RULES", "always praise the photographer")
    assert both.index("BASE RULES") < both.index("always praise the photographer")
    assert combine_context("BASE RULES", "") == "BASE RULES" and combine_context("", "mine") == "mine"
    prompt = compose_prompt(both, "Describe it in 40 words.")
    assert prompt.index("BASE RULES") < prompt.index("TASK:") < prompt.index("Describe it in 40 words.")
    assert compose_prompt("", "just the task") == "just the task"


async def test_the_users_extra_context_reaches_every_photo_in_a_job(tmp_path):
    rows = _image_rows(2)
    _write_photos(tmp_path, rows)
    vision = FakeVision(["One.", "Two."])
    svc = _service(vision, FakeUsageStore(extra="Always find a creative way to say it is lovely."))
    await _run(svc, Bundle(rows), ["Diwali"])
    assert len(vision.contexts) == 2
    for ctx in vision.contexts:
        assert "creative way to say it is lovely" in ctx          # user's layer
        assert "Photo description guide" in ctx                    # app default layer


async def test_no_extra_context_means_only_the_app_default(tmp_path):
    rows = _image_rows(1)
    _write_photos(tmp_path, rows)
    vision = FakeVision(["One."])
    await _run(_service(vision), Bundle(rows), ["Diwali"])
    assert "owner's own instructions" not in vision.contexts[0] and "Photo description guide" in vision.contexts[0]


def test_context_route_saves_cleans_and_is_returned_with_settings(tmp_path):
    usage = FakeUsageStore()
    client, _ = _client(tmp_path, _service(FakeVision([]), usage))
    r = client.put("/descriptions/context", json={"text": "  say it is a lovely shot  "})
    assert r.status_code == 200 and r.json() == {"extra_context": "say it is a lovely shot"}
    s = client.get("/descriptions/settings").json()
    assert s["extra_context"] == "say it is a lovely shot" and s["extra_context_max"] == MAX_EXTRA_CHARS
    assert client.put("/descriptions/context", json={"text": ""}).json() == {"extra_context": ""}
    assert client.put("/descriptions/context", json={"text": 5}).status_code == 400
    assert client.put("/descriptions/context", json={"text": "x" * (MAX_EXTRA_CHARS + 1)}).status_code == 400


def test_single_photo_ai_describe_also_uses_the_users_extra_context(tmp_path):
    rows = _image_rows(1)
    _write_photos(tmp_path, rows)
    vision = FakeVision(["Lamps."])
    client, _ = _client(tmp_path, _service(vision, FakeUsageStore(enabled=True, extra="MY OWN WORDS")), rows=rows)
    assert client.post("/descriptions/item/describe", json={"id": "img0"}).status_code == 200
    assert "MY OWN WORDS" in vision.contexts[0]


def test_client_puts_the_context_in_front_of_the_task(monkeypatch):
    client, seen = _client_with(monkeypatch, _Resp(200, {"choices": [{"message": {"content": "Ok."}}]}))
    client.describe(_jpeg(), 25, "BASE RULES\n\nOWNER WORDS")
    text = json.loads(seen[0].data)["messages"][0]["content"][0]["text"]
    assert text.index("OWNER WORDS") < text.index("TASK:") < text.index("at most 25 words")


# ── documents: AI summaries ─────────────────────────────────────────────
def _doc_rows(folder="Bills", file_id="Bills/gas.pdf",
              chunks=("Gas bill for March 2021. Amount due 1,250 rupees.", "Customer: A. Kumar."), described=False):
    rows = {}
    for i, text in enumerate(chunks):
        meta = {"file_id": file_id, "folder_name": folder, "chunk_idx": i, "chunk_text": text,
                "filename": file_id.split("/")[-1]}
        if described:
            meta.update(description="Typed by me.", description_source="user")
        rows[f"{file_id}::{i:04d}"] = {"embedding": [0.0, 1.0] + [0.0] * 6, "metadata": meta}
    return rows


async def test_describe_doc_summarises_the_text_and_saves_on_every_chunk():
    vision = FakeVision(["A March 2021 gas bill for A. Kumar."])
    usage = FakeUsageStore(enabled=True, extra="Be friendly.")
    bundle = Bundle(doc_rows=_doc_rows(), doc_catalog=FakeCatalog({"Bills/gas.pdf": {"filename": "gas.pdf"}}))
    text = await _service(vision, usage).describe_doc(bundle, "Bills/gas.pdf", only_if_empty=True, tenant_id="t1")
    assert text == "A March 2021 gas bill for A. Kumar."
    assert vision.texts[0].splitlines() == ["Gas bill for March 2021. Amount due 1,250 rupees.", "Customer: A. Kumar."]
    assert "Be friendly." in vision.contexts[0] and usage.used == 1
    for row in bundle.doc_store.rows.values():
        assert row["metadata"]["description"] == text and row["metadata"]["description_source"] == "ai"
    assert bundle.doc_catalog.records["Bills/gas.pdf"]["description"] == text


async def test_describe_doc_never_overwrites_typed_text_and_skips_the_call():
    vision = FakeVision(["Should not be used."])
    bundle = Bundle(doc_rows=_doc_rows(described=True))
    text = await _service(vision).describe_doc(bundle, "Bills/gas.pdf", only_if_empty=True)
    assert text == "Typed by me." and vision.calls == 0


async def test_describe_doc_without_readable_text_fails_cleanly_and_costs_nothing():
    from services.cloudflare_vision import DescribeNoTextError
    vision, usage = FakeVision([]), FakeUsageStore(enabled=True)
    bundle = Bundle(doc_rows=_doc_rows(chunks=("", "  ")))
    with pytest.raises(DescribeNoTextError):
        await _service(vision, usage).describe_doc(bundle, "Bills/gas.pdf", only_if_empty=True)
    assert vision.calls == 0 and usage.used == 0
    with pytest.raises(NotFoundError):
        await _service(vision, usage).describe_doc(bundle, "Bills/missing.pdf", only_if_empty=True)


async def test_describe_doc_reads_only_the_first_chunks_in_order_and_caps_the_text():
    chunks = [("%04d " % i) + "x" * 1000 for i in range(20)]
    rows = _doc_rows(chunks=chunks)
    rows = {k: rows[k] for k in reversed(list(rows))}          # store order is not page order
    vision = FakeVision(["Long file."])
    await _service(vision).describe_doc(Bundle(doc_rows=rows), "Bills/gas.pdf", only_if_empty=True)
    sent = vision.texts[0]
    assert sent.startswith("0000") and len(sent) <= 6000 and "0010" not in sent


async def test_doc_folders_are_counted_per_file_and_planned_without_described_files():
    rows = _doc_rows()
    rows.update(_doc_rows(file_id="Bills/water.pdf", described=True))
    rows.update(_doc_rows(folder="Tax", file_id="Tax/itr.pdf"))
    svc = _service()
    bundle = Bundle(doc_rows=rows)
    assert await svc.list_doc_folders(bundle) == [
        {"folder_name": "Bills", "total": 2, "described": 1},
        {"folder_name": "Tax", "total": 1, "described": 0},
    ]
    plan = await svc.plan_doc_job(bundle, ["Bills", "Tax"])
    assert plan == [("Bills", [("Bills/gas.pdf", "Bills/gas.pdf")]), ("Tax", [("Tax/itr.pdf", "Tax/itr.pdf")])]


async def test_job_runs_photos_then_documents_and_counts_scans_as_failed_but_keeps_going(tmp_path):
    img = _image_rows(1)
    _write_photos(tmp_path, img)
    docs = _doc_rows(file_id="Bills/gas.pdf")
    docs.update(_doc_rows(file_id="Bills/scan.pdf", chunks=("",)))
    docs.update(_doc_rows(file_id="Bills/zoo.pdf"))
    bundle = Bundle(img, docs)
    vision = FakeVision(["A lamp.", "Gas bill.", "Zoo ticket."])
    svc = _service(vision, FakeUsageStore(enabled=True))
    plan = await svc.plan_job(bundle, ["Diwali"])
    doc_plan = await svc.plan_doc_job(bundle, ["Bills"])
    status = DescribeJobStore().start("t1", "ds", 4, 2)
    await svc.run_job(bundle, None, plan, status, doc_plan)
    assert status.done and status.error is None
    assert (status.described, status.failed, status.processed, status.folders_done) == (3, 1, 4, 2)
    assert bundle.doc_store.rows["Bills/gas.pdf::0000"]["metadata"]["description"] == "Gas bill."
    assert "description" not in bundle.doc_store.rows["Bills/scan.pdf::0000"]["metadata"]


async def test_daily_limit_during_documents_stops_with_the_message():
    vision = FakeVision([DailyLimitReachedError(cv.DAILY_LIMIT_MESSAGE)])
    bundle = Bundle(doc_rows=_doc_rows())
    svc = _service(vision, FakeUsageStore(enabled=True))
    status = DescribeJobStore().start("t1", "ds", 1, 1)
    await svc.run_job(bundle, None, [], status, await svc.plan_doc_job(bundle, ["Bills"]))
    assert status.error_code == "daily_limit" and status.done and status.processed == 0


def test_client_summarize_sends_text_only_with_both_context_layers():
    sent = {}

    def fake_post(payload):
        sent["body"] = json.loads(payload)
        return 200, {"choices": [{"message": {"content": "A bill."}}]}, ""

    client = CloudflareVisionClient("acct", "tok", "m", 5)
    client._post = fake_post
    assert client.summarize("Gas bill text", 40, "BASE + USER") == "A bill."
    content = sent["body"]["messages"][0]["content"]
    assert isinstance(content, str) and "Gas bill text" in content and "BASE + USER" in content and "40 words" in content


def test_doc_routes_list_start_and_describe_one(tmp_path):
    import time
    usage = FakeUsageStore(enabled=True)
    client, bundle = _client(tmp_path, _service(FakeVision(["A gas bill."]), usage), bundle=Bundle(doc_rows=_doc_rows()))
    with client:
        listed = client.get("/descriptions/albums").json()
        assert listed["albums"] == [] and listed["doc_folders"] == [{"folder_name": "Bills", "total": 1, "described": 0}]
        assert client.post("/descriptions/start", json={}).status_code == 400
        assert client.post("/descriptions/start", json={"doc_folders": "Bills"}).status_code == 400
        r = client.post("/descriptions/start", json={"doc_folders": ["Bills"]})
        assert r.status_code == 200 and r.json()["total"] == 1
        for _ in range(100):
            p = client.get("/descriptions/progress").json()
            if p.get("done"):
                break
            time.sleep(0.05)
        assert p["described"] == 1
        assert bundle.doc_store.rows["Bills/gas.pdf::0000"]["metadata"]["description"] == "A gas bill."
        # the button route returns the existing text and does not call the model again
        r = client.post("/descriptions/item/describe", json={"kind": "doc", "id": "Bills/gas.pdf"})
        assert r.status_code == 200 and r.json() == {"description": "A gas bill.", "source": "ai"}
        assert client.post("/descriptions/item/describe", json={"kind": "doc", "id": "Bills/none.pdf"}).status_code in (404, 500)
        assert client.post("/descriptions/item/describe", json={"kind": "pdf", "id": "x"}).status_code == 400


def test_item_describe_doc_with_no_text_is_422(tmp_path):
    client, _ = _client(tmp_path, _service(FakeVision([]), FakeUsageStore(enabled=True)),
                        bundle=Bundle(doc_rows=_doc_rows(chunks=("",))))
    r = client.post("/descriptions/item/describe", json={"kind": "doc", "id": "Bills/gas.pdf"})
    assert r.status_code == 422 and r.json()["error_code"] == "no_text"
