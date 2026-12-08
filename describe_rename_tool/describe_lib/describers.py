"""STEP 2 - describers: the only code that knows about a model."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional

from .config import DEFAULT_PROMPT
from .errors import DescribeError
from .smart import split_command


def clean_description(text: str) -> str:
    text = " ".join((text or "").split())
    return text.strip().strip("\"'`").strip()


def fit_text(text: str, max_chars: int) -> str:
    """Trim to max_chars, preferably at the end of a sentence, else at a word."""
    text = " ".join((text or "").split())
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars]
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    if end >= max_chars // 2:
        return cut[: end + 1]
    return cut.rsplit(" ", 1)[0].rstrip(",;:") + "..."


def prepare_image_bytes(path: Path, max_side: int) -> bytes:
    """Downscale big photos before sending them to a model (needs Pillow; if it
    is not installed the original bytes are sent unchanged)."""
    try:
        from PIL import Image  # type: ignore
    except ImportError:
        return path.read_bytes()
    try:
        with Image.open(path) as img:
            img = img.convert("RGB")
            img.thumbnail((max_side, max_side))
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=88)
            return buf.getvalue()
    except Exception as exc:  # corrupt / unsupported image
        raise DescribeError(f"cannot read image: {str(exc).replace(str(path), path.name)}")


class Describer:
    name = "base"

    @property
    def label(self) -> str:  # shown in the log banner
        return self.name

    def describe(self, image: Path) -> str:
        raise NotImplementedError

    def preflight(self) -> None:
        """Check, once and before any image is touched, that the describer can work -
        so a stopped server or a typo'd model name is one clear error, not one error
        saved per image. Raise DescribeError if not."""


class MockDescriber(Describer):
    """Deterministic fake descriptions - lets you test the whole pipeline
    (including name collisions) without any model."""
    name = "mock"
    _SAMPLES = [
        "A golden retriever is playing in the snow near a wooden fence.",
        "Two children building a sandcastle on a sunny beach.",
        "The photo shows a plate of pasta with fresh basil on a rustic table.",
        "A mountain lake at sunrise with mist rising off the water.",
    ]

    def describe(self, image: Path) -> str:
        digest = int(hashlib.sha1(image.name.encode()).hexdigest(), 16)
        return self._SAMPLES[digest % len(self._SAMPLES)]


class CommandDescriber(Describer):
    """Runs any program. Use {image} where the image path should go."""
    name = "command"

    def __init__(self, template: str, timeout: int):
        if "{image}" not in template:
            raise SystemExit("--command must contain the {image} placeholder")
        self.template = template
        self.timeout = timeout

    def preflight(self) -> None:
        program = split_command(self.template)[0]
        if not shutil.which(program):
            raise DescribeError(f"describer program not found: '{program}' (check --command)")

    def describe(self, image: Path) -> str:
        cmd = [p.replace("{image}", str(image)) for p in split_command(self.template)]
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=self.timeout,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise DescribeError(f"describer command failed: {exc}")
        if proc.returncode != 0:
            raise DescribeError(f"describer exited {proc.returncode}: {proc.stderr.strip()[-300:]}")
        text = clean_description(proc.stdout)
        if not text:
            raise DescribeError("describer printed nothing")
        return text


class OllamaDescriber(Describer):
    name = "ollama"

    def __init__(self, url: str, model: str, prompt: str, timeout: int, max_side: int, retries: int = 2):
        self.url = url.rstrip("/")
        self.model = model
        self.prompt = prompt
        self.timeout = timeout
        self.max_side = max_side
        self.retries = retries

    @property
    def label(self) -> str:
        return f"{self.name}:{self.model}"

    def preflight(self) -> None:
        try:
            with urllib.request.urlopen(f"{self.url}/api/tags", timeout=10) as resp:
                names = [m.get("name", "") for m in json.load(resp).get("models", [])]
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise DescribeError(f"cannot reach Ollama at {self.url} ({exc}) - is it running?  (ollama serve)")
        if self.model not in names and not (":" not in self.model and f"{self.model}:latest" in names):
            have = ", ".join(names) or "none"
            raise DescribeError(f"Ollama has no model '{self.model}' (installed: {have}) - run: ollama pull {self.model}")

    def describe(self, image: Path) -> str:
        data = prepare_image_bytes(image, self.max_side)
        payload = {
            "model": self.model,
            "prompt": self.prompt,
            "images": [base64.b64encode(data).decode("ascii")],
            "stream": False,
            "options": {"temperature": 0.2},
        }
        req = urllib.request.Request(
            f"{self.url}/api/generate",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        last: Optional[Exception] = None
        for attempt in range(1, self.retries + 2):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    body = json.load(resp)
                text = clean_description(body.get("response", ""))
                if not text:
                    raise DescribeError("model returned an empty description")
                return text
            except urllib.error.HTTPError as exc:  # 4xx/5xx - retrying will not help
                detail = exc.read().decode("utf-8", "replace")[:200]
                raise DescribeError(f"Ollama HTTP {exc.code}: {detail}")
            except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError) as exc:
                last = exc
            except DescribeError as exc:
                last = exc
            if attempt <= self.retries:
                time.sleep(2 * attempt)
        raise DescribeError(f"Ollama failed after {self.retries + 1} tries: {last}")


def build_describer(args) -> Describer:
    if args.describer == "mock":
        return MockDescriber()
    if args.describer == "command":
        if not args.command:
            raise SystemExit("--describer command needs --command")
        return CommandDescriber(args.command, args.timeout)
    prompt = DEFAULT_PROMPT
    if args.prompt_file:
        prompt = Path(args.prompt_file).read_text(encoding="utf-8").strip()
    elif args.prompt:
        prompt = args.prompt
    return OllamaDescriber(args.ollama_url, args.model, prompt, args.timeout, args.max_side)
