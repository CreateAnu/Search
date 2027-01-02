"""GET /original — the full-quality copy the viewer fetches on zoom."""
import base64
import io

from PIL import Image

from services.media_service import MediaService


def _jpeg(size=(300, 200), exif_orientation=None, quality=90):
    img = Image.new("RGB", size, (200, 80, 40))
    buf = io.BytesIO()
    if exif_orientation:
        exif = img.getexif()
        exif[0x0112] = exif_orientation
        img.save(buf, format="JPEG", quality=quality, exif=exif.tobytes())
    else:
        img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def _service(tmp_path, data, suffix=".jpg", **kw):
    path = tmp_path / f"p{suffix}"
    path.write_bytes(data)
    return MediaService(thumb_max_px=64, full_image_max_px=100, **kw), str(path)


def _decode(result):
    head, b64 = result["data"].split(",", 1)
    return head, base64.b64decode(b64)


def test_plain_jpeg_is_returned_byte_for_byte(tmp_path):
    raw = _jpeg()
    svc, fp = _service(tmp_path, raw)
    out = svc.get_original_image(fp)
    head, body = _decode(out)
    assert head == "data:image/jpeg;base64" and body == raw and out["exact"] is True
    assert (out["width"], out["height"]) == (300, 200)


def test_original_is_sharper_than_the_full_preview(tmp_path):
    svc, fp = _service(tmp_path, _jpeg((1200, 800)))
    assert svc.get_full_image(fp)["width"] == 100
    assert svc.get_original_image(fp)["width"] == 1200


def test_png_and_webp_pass_through(tmp_path):
    for fmt, mime in (("PNG", "image/png"), ("WEBP", "image/webp")):
        buf = io.BytesIO()
        Image.new("RGB", (50, 40), (1, 2, 3)).save(buf, format=fmt)
        svc, fp = _service(tmp_path, buf.getvalue(), suffix="." + fmt.lower())
        head, body = _decode(svc.get_original_image(fp))
        assert head == f"data:{mime};base64" and body == buf.getvalue()


def test_exif_rotated_jpeg_is_reencoded_without_the_flag_so_it_matches_the_preview(tmp_path):
    svc, fp = _service(tmp_path, _jpeg(exif_orientation=6))
    out = svc.get_original_image(fp)
    _, body = _decode(out)
    assert out["exact"] is False
    assert Image.open(io.BytesIO(body)).getexif().get(0x0112) in (None, 1)


def test_oversized_file_is_capped_and_reencoded(tmp_path):
    raw = _jpeg((2000, 1000))
    svc, fp = _service(tmp_path, raw, original_max_bytes=10, original_max_px=800)
    out = svc.get_original_image(fp)
    assert out["exact"] is False and max(out["width"], out["height"]) == 800


def test_other_formats_are_converted_to_jpeg(tmp_path):
    buf = io.BytesIO()
    Image.new("RGB", (60, 30), (9, 9, 9)).save(buf, format="BMP")
    svc, fp = _service(tmp_path, buf.getvalue(), suffix=".bmp")
    head, _ = _decode(svc.get_original_image(fp))
    assert head == "data:image/jpeg;base64"
