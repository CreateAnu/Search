"""A page of thumbnails must not use more memory than the server has."""
import asyncio
import base64
import io
import json
from types import SimpleNamespace

import pytest
from PIL import Image

from controllers import media_controller
from services import media_service as media_module
from services.media_service import MediaService, _ThumbCache
from utils.exceptions import NotFoundError


def _photo(size, fmt="JPEG"):
    buf = io.BytesIO()
    Image.new("RGB", size, (90, 140, 200)).save(buf, format=fmt)
    return buf.getvalue()


class CountingDrive:
    def __init__(self, data):
        self.data, self.downloads = data, 0

    def download_bytes(self, file_id):
        self.downloads += 1
        return self.data


def _decoded(data_url):
    return Image.open(io.BytesIO(base64.b64decode(data_url.split(",", 1)[1])))


# ── smaller decode ────────────────────────────────────────────────────────

def test_a_big_jpeg_still_gives_a_correct_thumbnail():
    svc = MediaService(120, 400, drive_storage=CountingDrive(_photo((2400, 1600))))
    img = _decoded(svc.get_thumbnail("drive://a"))
    assert max(img.size) == 120 and img.size == (120, 80)


def test_small_jpeg_and_png_are_not_upscaled_or_broken():
    for fmt in ("JPEG", "PNG"):
        svc = MediaService(120, 400, drive_storage=CountingDrive(_photo((60, 40), fmt)))
        assert _decoded(svc.get_thumbnail("drive://a")).size == (60, 40)


def test_full_image_keeps_its_size_cap_and_shape():
    svc = MediaService(120, 400, drive_storage=CountingDrive(_photo((2400, 1600))))
    out = svc.get_full_image("drive://a")
    assert (out["width"], out["height"]) == (400, 266)


# ── thumbnail cache ───────────────────────────────────────────────────────

def test_a_repeat_thumbnail_needs_no_second_download():
    drive = CountingDrive(_photo((800, 600)))
    svc = MediaService(120, 400, drive_storage=drive)
    first = svc.get_thumbnail("drive://a")
    assert svc.peek_thumbnail("drive://a") == first
    assert svc.get_thumbnail("drive://a") == first and drive.downloads == 1
    assert svc.peek_thumbnail("drive://other") is None


def test_cache_is_bounded_and_drops_the_oldest_first():
    cache = _ThumbCache(max_bytes=1000)
    for i in range(10):
        cache.put(i, "x" * 200)
    assert cache.get(0) is None and cache.get(9) == "x" * 200
    assert cache._bytes <= 1000


def test_cache_skips_a_single_huge_entry_and_can_be_switched_off():
    cache = _ThumbCache(max_bytes=1000)
    cache.put("big", "x" * 600)
    assert cache.get("big") is None
    off = _ThumbCache(max_bytes=0)
    off.put("a", "x")
    assert off.get("a") is None


def test_cache_entries_expire(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(media_module.time, "monotonic", lambda: now[0])
    cache = _ThumbCache(max_bytes=1000, ttl_s=60)
    cache.put("a", "x")
    now[0] += 59
    assert cache.get("a") == "x"
    now[0] += 120
    assert cache.get("a") is None and cache._bytes == 0


# ── limit on simultaneous work ────────────────────────────────────────────

class SlowMedia:
    def __init__(self):
        self.running = self.peak = 0

    def peek_thumbnail(self, filepath):
        return None

    def get_thumbnail(self, filepath, drive_override=None):
        import time
        self.running += 1
        self.peak = max(self.peak, self.running)
        time.sleep(0.03)
        self.running -= 1
        return f"data:{filepath}"


async def test_a_burst_of_thumbnails_runs_only_a_few_at_a_time():
    media_controller._gates.clear()
    media = SlowMedia()
    config = SimpleNamespace(image_concurrency=3)

    async def one(i):
        return await media_controller.get_thumbnail(
            media, {"filepath": f"/p/{i}.jpg"}, tenant_context=None, registry=None,
            config=config, tenancy_store=None,
        )

    results = await asyncio.gather(*(one(i) for i in range(20)))
    assert len(results) == 20 and all(r["data"].startswith("data:") for r in results)
    assert 1 <= media.peak <= 3
    media_controller._gates.clear()


# ── the cache never replaces the access check ─────────────────────────────

async def test_a_cached_thumbnail_is_not_served_to_someone_who_may_not_see_it(tmp_path):
    (tmp_path / "images.json").write_text(json.dumps({"A/1.jpg": {"filepath": "drive://mine"}}))
    (tmp_path / "docs.json").write_text(json.dumps({}))
    registry = SimpleNamespace(get_context=lambda _id: SimpleNamespace(
        image_catalog_file=tmp_path / "images.json", doc_catalog_file=tmp_path / "docs.json"))
    tenant = SimpleNamespace(tenant=SimpleNamespace(default_dataset_id="ds"))

    class Cached:
        def peek_thumbnail(self, filepath):
            return "data:cached-secret"

    with pytest.raises(NotFoundError):
        await media_controller.get_thumbnail(
            Cached(), {"filepath": "drive://someone-elses"}, tenant_context=tenant, registry=registry,
            config=SimpleNamespace(image_concurrency=3), tenancy_store=None,
        )
    ok = await media_controller.get_thumbnail(
        Cached(), {"filepath": "drive://mine"}, tenant_context=tenant, registry=registry,
        config=SimpleNamespace(image_concurrency=3), tenancy_store=None,
    )
    assert ok == {"data": "data:cached-secret"}
