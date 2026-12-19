"""STEP 2 - describers: the only code that knows about a model."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Optional

from .config import DEFAULT_PROMPT
from .polish import parse_words
from .errors import ConfigError, DescribeError
from .localnet import urlopen
from .logger import L
from .smart import split_command


_THINK_BLOCK = re.compile(r"<think(?:ing)?>.*?</think(?:ing)?>", re.S | re.I)


def clean_description(text: str) -> str:
    # reasoning models sometimes put their thoughts inline: drop them, and a dangling unclosed block too
    text = _THINK_BLOCK.sub(" ", text or "")
    text = re.sub(r"<think(?:ing)?>.*\Z", " ", text, flags=re.S | re.I)
    text = " ".join(text.split())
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


def compose_prompt(context: str, prompt: str, hint: str = "") -> str:
    """The user's background/rules/glossary first, then the actual task. Sent as ordinary
    message text (not a 'system' message) because not every model's chat template has one.
    The context comes first and is identical for every image, so servers that cache the
    start of the prompt (llama-server does) only pay for a long context once."""
    # `hint` is a fact about THIS image only (who face recognition found in it). It goes LAST: small models
    # weigh the end of the prompt most, so it beats a context rule such as "never guess names", and the long
    # shared start of the prompt stays identical from image to image
    task = f"{prompt}\n\n{hint}" if hint else prompt
    if not context:
        return task
    return (f"BACKGROUND AND RULES (follow the rules):\n{context}\n\n"
            "The background is knowledge for YOU, it is not part of the picture. Never copy it into the description, "
            "never say that any of it is written or visible in the image, and never state a relationship, habit or "
            "fact from it (who is a couple, who likes what) unless the picture itself shows it. "
            "Mention written words only when a sign or caption in the image clearly shows them, and quote them "
            "exactly.\n\n"
            f"TASK:\n{task}")


class Describer:
    name = "base"
    context = ""   # set per folder by the runner; see --context-file
    event = ""     # set per folder by the runner: where / what occasion (settings.toml: event = ...). The picture model
                   # never sees it; brief.weave_event() puts it into the finished text afterwards

    @property
    def label(self) -> str:  # shown in the log banner
        return self.name

    def describe(self, image: Path, hint: str = "") -> str:
        raise NotImplementedError

    def rewrite(self, prompt: str) -> str:
        """A plain text-in, text-out edit (no image). Only the model-server backends support it."""
        raise DescribeError(f"{self.name} cannot rewrite text")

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

    def describe(self, image: Path, hint: str = "") -> str:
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

    def describe(self, image: Path, hint: str = "") -> str:
        cmd = [p.replace("{image}", str(image)) for p in split_command(self.template)]
        # your program may read the context, and who face recognition found, from these
        env = {**os.environ, "DESCRIBE_CONTEXT": self.context, "DESCRIBE_HINT": hint}
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=self.timeout, env=env,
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

    def __init__(self, url: str, model: str, prompt: str, timeout: int, max_side: int, retries: int = 2,
                 temperature: float = 0.2, thinking: bool = False):
        self.url = url.rstrip("/")
        self.model = model
        self.temperature = temperature
        self.thinking = thinking
        self.prompt = prompt
        self.timeout = timeout
        self.max_side = max_side
        self.retries = retries

    @property
    def label(self) -> str:
        return f"{self.name}:{self.model}"

    def preflight(self) -> None:
        try:
            with urlopen(f"{self.url}/api/tags", timeout=10) as resp:
                names = [m.get("name", "") for m in json.load(resp).get("models", [])]
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise DescribeError(f"cannot reach Ollama at {self.url} ({exc}) - is it running?  (ollama serve)")
        if self.model not in names and not (":" not in self.model and f"{self.model}:latest" in names):
            have = ", ".join(names) or "none"
            raise DescribeError(f"Ollama has no model '{self.model}' (installed: {have}) - run: ollama pull {self.model}")

    def describe(self, image: Path, hint: str = "") -> str:
        data = prepare_image_bytes(image, self.max_side)
        payload = {
            "model": self.model,
            "prompt": compose_prompt(self.context, self.prompt, hint),
            "images": [base64.b64encode(data).decode("ascii")],
            "stream": False,
            "options": {"temperature": self.temperature},
        }
        if not self.thinking:
            payload["think"] = False      # reasoning models: answer directly (Ollama 0.9+; others ignore it)
        return self._generate(payload)

    def rewrite(self, prompt: str) -> str:
        payload = {"model": self.model, "prompt": prompt, "stream": False, "options": {"temperature": 0}}
        if not self.thinking:
            payload["think"] = False
        return self._generate(payload)

    def _generate(self, payload: dict) -> str:
        req = urllib.request.Request(
            f"{self.url}/api/generate",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        last: Optional[Exception] = None
        for attempt in range(1, self.retries + 2):
            try:
                with urlopen(req, timeout=self.timeout) as resp:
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


def sniff_mime(data: bytes) -> str:
    """Image type from the first bytes (the data URL must say what it carries)."""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:3] == b"GIF":
        return "image/gif"
    return "image/jpeg"


def unreachable(url: str, exc: Exception) -> str:
    """One honest sentence for 'the call never got an answer' - which is not always 'the server is off'."""
    reason = getattr(exc, "reason", exc)
    text = f"{type(reason).__name__}: {reason}"
    low = text.lower()
    if "certificate" in low or "ssl" in low:
        hint = ("the secure connection failed (an antivirus/VPN/company proxy that inspects HTTPS is the usual cause; "
                "installing `pip install certifi` or `pip install pip-system-certs` often fixes it)")
    elif "proxy" in low or "407" in low or "tunnel" in low:
        hint = "the proxy refused the connection - check your proxy / VPN settings"
    elif "getaddrinfo" in low or "name or service" in low or "11001" in low:
        hint = "the address could not be found - check api_url and your internet connection"
    elif "timed out" in low:
        hint = "no answer in time"
    elif urllib.parse.urlsplit(url).hostname in ("127.0.0.1", "localhost", "::1"):
        hint = "nothing is listening there - is llama-server running, on this port?"
    else:
        hint = "check api_url and your internet connection"
    return f"cannot reach the model server at {url} - {hint} [{text}]"


def adapt_payload(payload: dict, code: int, detail: str, done: set) -> str:
    """A strict server (OpenAI) answers 400 when it dislikes one field. Fix the payload in place; return what changed ('' if nothing)."""
    low = detail.lower()
    if "chat_template_kwargs" in low and "chat_template_kwargs" in payload and "chat_template_kwargs" not in done:
        done.add("chat_template_kwargs")
        del payload["chat_template_kwargs"]
        return "chat_template_kwargs"
    if "max_tokens" in low and "max_tokens" in payload and "max_tokens" not in done:     # newer models want max_completion_tokens
        done.add("max_tokens")
        payload["max_completion_tokens"] = payload.pop("max_tokens")
        return "max_tokens"
    if "temperature" in low and "temperature" in payload and "temperature" not in done:   # some models only allow the default
        done.add("temperature")
        del payload["temperature"]
        return "temperature"
    return ""


class OpenAIDescriber(Describer):
    """Any server that speaks the OpenAI chat API with image input: llama.cpp's
    `llama-server` (started with a vision model + its --mmproj file), LM Studio, vLLM ..."""
    name = "llama-server"      # "openai" is only the name of the protocol it speaks; nothing is sent to OpenAI

    def __init__(self, api_url: str, model: str, prompt: str, timeout: int, max_side: int,
                 api_key: str = "", retries: int = 2, temperature: float = 0.2, thinking: bool = False):
        self.temperature = temperature
        self.thinking = thinking
        self.api_url = api_url.rstrip("/")
        self.model_given = bool(model)
        self.model = model or "default"      # replaced in preflight() by the server's own model name
        self.prompt = prompt
        self.timeout = timeout
        self.max_side = max_side
        self.retries = retries
        self.headers = {"Content-Type": "application/json", "User-Agent": "describe-rename-tool/1.0"}
        api_key = (api_key or "").strip()
        self.hosted = urllib.parse.urlsplit(self.api_url).hostname == "api.openai.com"
        self.api_key = api_key
        if api_key:
            self.headers["Authorization"] = f"Bearer {api_key}"

    @property
    def label(self) -> str:
        return self.model.split("/")[-1]       # e.g. MiniCPM-V-4.6-gguf:Q4_K_M

    def server_models(self) -> list:
        """Model ids the server offers (GET /models); [] if it does not say."""
        req = urllib.request.Request(f"{self.api_url}/models", headers=self.headers)
        with urlopen(req, timeout=10) as resp:
            body = json.load(resp)
        items = body.get("data") or body.get("models") or []
        return [str(m.get("id") or m.get("model") or m.get("name")) for m in items if isinstance(m, dict)]

    def preflight(self) -> None:
        try:
            models = self.server_models()
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code in (401, 403) and self.hosted and not self.api_key:
                raise DescribeError("api_url is api.openai.com but no key was found - put DESCRIBE_API_KEY=sk-... in a file named .env next "
                                    "to describe_rename.py (see .env.example), or api_key = \"sk-...\" in settings.toml")
            if exc.code == 401:
                raise DescribeError(f"the server at {self.api_url} rejected the API key (HTTP 401) - check api_key in settings.toml")
            return  # the server answered; some do not offer /models, and that is fine
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise DescribeError(unreachable(self.api_url, exc))
        except ValueError:
            return  # answered, but not JSON - nothing to learn from it
        # No model named in settings: use the one the server offers (some servers reject unknown names,
        # llama-server in single-model mode does not care). Several offered: take the first, and say how to choose.
        if not self.model_given and models:
            self.model = models[0]
            if len(models) > 1:
                L.log(f"server offers {len(models)} models, using {self.model!r} - set model = \"...\" in settings.toml to choose",
                      also_print=False)
        elif self.model_given and models and self.model not in models:
            raise DescribeError(f"model {self.model!r} is not on the server. It offers: {', '.join(models[:8])}")

    def describe(self, image: Path, hint: str = "") -> str:
        data = prepare_image_bytes(image, self.max_side)
        url = f"data:{sniff_mime(data)};base64,{base64.b64encode(data).decode('ascii')}"
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": compose_prompt(self.context, self.prompt, hint)},
                {"type": "image_url", "image_url": {"url": url}},
            ]}],
            "temperature": self.temperature,
            "max_tokens": 400,
            "stream": False,
        }
        if not self.thinking and not self.hosted:
            # llama-server (--jinja) passes this to the chat template: reasoning models skip the thinking phase.
            # OpenAI itself refuses unknown fields (HTTP 400), so it is not sent there.
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        return self._chat(payload)

    def rewrite(self, prompt: str) -> str:
        payload = {"model": self.model, "messages": [{"role": "user", "content": prompt}],
                   "temperature": 0, "max_tokens": 400, "stream": False}
        if not self.thinking and not self.hosted:
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        return self._chat(payload)

    def _chat(self, payload: dict) -> str:
        last: Optional[Exception] = None
        adapted = set()
        attempt = 0
        while attempt <= self.retries:
            attempt += 1
            req = urllib.request.Request(f"{self.api_url}/chat/completions", data=json.dumps(payload).encode("utf-8"),
                                         headers=self.headers)
            try:
                with urlopen(req, timeout=self.timeout) as resp:
                    body = json.load(resp)
                message = body["choices"][0]["message"]
                text = clean_description(message.get("content") or "")
                if not text:
                    if message.get("reasoning_content") or body["choices"][0].get("finish_reason") == "length":
                        raise DescribeError("the model only 'thought' and gave no answer - start llama-server with "
                                            "--reasoning-budget 0 (or use a non-thinking model)")
                    raise DescribeError("model returned an empty description")
                return text
            except urllib.error.HTTPError as exc:  # 4xx/5xx - retrying will not help, unless the server only dislikes a field
                detail = exc.read().decode("utf-8", "replace")[:300]
                exc.close()
                fix = adapt_payload(payload, exc.code, detail, adapted) if exc.code == 400 else None
                if fix:
                    L.log(f"model server did not accept '{fix}' - retrying without it", also_print=False)
                    attempt -= 1                     # fixing the request is not a failed try
                    continue
                if exc.code == 401:
                    raise DescribeError(f"the server rejected the API key (HTTP 401) - check api_key in settings.toml. {detail[:120]}")
                if exc.code == 429 and "quota" in detail.lower():
                    raise DescribeError(f"model server HTTP 429: no credit/quota left on this account. {detail[:160]}")
                raise DescribeError(f"model server HTTP {exc.code}: {detail}")
            except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError, KeyError, IndexError) as exc:
                last = exc
            except DescribeError as exc:
                last = exc
            if attempt <= self.retries:
                time.sleep(2 * attempt)
        raise DescribeError(f"model server failed after {self.retries + 1} tries: {last}")


def build_describer(args) -> Describer:
    if args.describer == "mock":
        return MockDescriber()
    if args.describer == "command":
        if not args.command:
            raise ConfigError("describer is 'command' but no command is set (--command, or command = \"...\" in settings.toml)")
        return CommandDescriber(args.command, args.timeout)
    prompt = DEFAULT_PROMPT
    if args.prompt_file:
        prompt = Path(args.prompt_file).read_text(encoding="utf-8").strip()
    elif args.prompt:
        prompt = args.prompt
    if parse_words(getattr(args, "skip_places", "")):
        prompt += ("\n\nDo not describe the room, the place or the setting (the place is already known)"
                   ". Describe only the people, what they do, what they wear and hold, and "
                   "readable text or notable objects.")
    if args.describer == "openai":
        return OpenAIDescriber(args.api_url, args.model, prompt, args.timeout, args.max_side,
                               args.api_key or os.environ.get("DESCRIBE_API_KEY", ""),
                               temperature=args.temperature, thinking=args.thinking)
    return OllamaDescriber(args.ollama_url, args.model or "llava", prompt, args.timeout, args.max_side,
                           temperature=args.temperature, thinking=args.thinking)
