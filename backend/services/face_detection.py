"""Face detection abstractions.

Mirrors the pattern in `embedding_providers.py`: services depend on the
`FaceDetector` contract ("give me the faces in this image"), not on
`insightface`/`cv2` directly. A different detector (or a fake, for tests)
can be swapped in without touching `face_services.py`.

`FaceCropWriter` is kept separate from the detector itself — detecting a
face and persisting a padded crop to disk are two different
responsibilities (one is pure computation, the other is file I/O), so
splitting them keeps each class small and independently testable.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import List

from utils.exceptions import EmbeddingError


@dataclass(frozen=True)
class DetectedFace:
    """A single detected face: its location, embedding, and confidence."""

    bbox: tuple  # (x1, y1, x2, y2)
    embedding: List[float]
    det_score: float


class FaceDetector(ABC):
    """Anything that can find faces and their embeddings in an image."""

    @abstractmethod
    def detect(self, image) -> List[DetectedFace]:
        """`image` is a decoded image array (e.g. a numpy BGR array)."""
        raise NotImplementedError


class InsightFaceDetector(FaceDetector):
    """Detector backed by InsightFace's buffalo_l model (ArcFace embeddings)."""

    def __init__(
        self,
        model_name: str,
        providers: tuple,
        det_width: int,
        det_height: int,
        min_score: float,
    ):
        from insightface.app import FaceAnalysis

        self._min_score = min_score
        self._app = FaceAnalysis(name=model_name, providers=list(providers))
        self._app.prepare(ctx_id=0, det_size=(det_width, det_height))

    def detect(self, image) -> List[DetectedFace]:
        try:
            faces = self._app.get(image)
        except Exception as exc:
            raise EmbeddingError(f"insightface detection failed: {exc}") from exc

        return [
            DetectedFace(
                bbox=tuple(round(v, 1) for v in face.bbox.tolist()),
                embedding=face.embedding.tolist(),
                det_score=round(float(face.det_score), 4),
            )
            for face in faces
            if face.det_score >= self._min_score and face.embedding is not None
        ]


class FaceCropWriter:
    """Crops a padded face region out of an image and saves it as a JPEG."""

    def __init__(self, output_dir: Path, padding: float, jpeg_quality: int = 85):
        self._output_dir = output_dir
        self._padding = padding
        self._jpeg_quality = jpeg_quality

    def save(self, image, bbox: tuple, folder_name: str, source_filename: str,
              index: int) -> Path:
        import cv2

        crop = self._padded_crop(image, bbox)
        out_dir = self._output_dir / folder_name
        out_dir.mkdir(parents=True, exist_ok=True)
        stem = Path(source_filename).stem
        out_path = out_dir / f"{stem}_face{index}.jpg"

        cv2.imwrite(str(out_path), crop, [cv2.IMWRITE_JPEG_QUALITY, self._jpeg_quality])

        return out_path.resolve()

    def _padded_crop(self, image, bbox: tuple):
        height, width = image.shape[:2]
        x1, y1, x2, y2 = (int(v) for v in bbox)
        pad_x = int((x2 - x1) * self._padding)
        pad_y = int((y2 - y1) * self._padding)
        x1 = max(0, x1 - pad_x)
        y1 = max(0, y1 - pad_y)
        x2 = min(width, x2 + pad_x)
        y2 = min(height, y2 + pad_y)
        return image[y1:y2, x1:x2]


def read_image(path: Path):
    """Decode an image file into a BGR array, or None if it can't be read."""
    import cv2

    return cv2.imread(str(path))
