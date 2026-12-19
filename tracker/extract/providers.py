"""Pluggable LLM providers for the *fallback* extractor. Free/local only. Never xAI/Grok, never a paid API.

Providers only turn a prompt into text; all trust decisions are made by llm.py's validator."""
import json, os, re, threading, time, urllib.error, urllib.request

FORBIDDEN = re.compile(r"grok|xai|x\.ai", re.I)


class ProviderUnavailable(Exception):
    pass


def _guard(*names):
    for n in names:
        if n and FORBIDDEN.search(str(n)):
            raise ValueError(f"provider/model/endpoint '{n}' is not allowed in this pipeline")


class LLMProvider:
    name = "base"
    model = None

    def available(self) -> bool:
        return False

    def complete(self, prompt: str) -> str:
        raise NotImplementedError


class RateLimiter:
    def __init__(self, per_minute: float):
        self.gap = 60.0 / per_minute if per_minute else 0
        self.last = 0.0
        self.lock = threading.Lock()

    def wait(self):
        with self.lock:
            d = self.last + self.gap - time.monotonic()
            if d > 0:
                time.sleep(d)
            self.last = time.monotonic()


class GeminiProvider(LLMProvider):
    """Google Gemini REST API, free tier. Needs GEMINI_API_KEY. Default 8 requests/min (free-tier safe)."""
    name = "gemini"

    def __init__(self, api_key=None, model=None, per_minute=8, timeout=60):
        self.key = api_key or os.environ.get("GEMINI_API_KEY")
        self.model = model or os.environ.get("GEMINI_MODEL", "gemini-2.0-flash")
        _guard(self.model)
        self.rl, self.timeout = RateLimiter(per_minute), timeout

    def available(self):
        return bool(self.key)

    def complete(self, prompt):
        if not self.key:
            raise ProviderUnavailable("GEMINI_API_KEY not set")
        self.rl.wait()
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent"
        body = json.dumps({"contents": [{"parts": [{"text": prompt}]}],
                           "generationConfig": {"temperature": 0, "responseMimeType": "application/json"}}).encode()
        req = urllib.request.Request(url, body, {"Content-Type": "application/json", "x-goog-api-key": self.key})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                j = json.load(r)
        except urllib.error.HTTPError as e:
            raise ProviderUnavailable(f"gemini HTTP {e.code}") from e
        return j["candidates"][0]["content"]["parts"][0]["text"]


class OllamaProvider(LLMProvider):
    """Local Ollama (zero cost). OLLAMA_HOST (default http://localhost:11434), OLLAMA_MODEL (default llama3.1:8b)."""
    name = "ollama"

    def __init__(self, host=None, model=None, timeout=300):
        self.host = (host or os.environ.get("OLLAMA_HOST", "http://localhost:11434")).rstrip("/")
        self.model = model or os.environ.get("OLLAMA_MODEL", "llama3.1:8b")
        _guard(self.host, self.model)
        self.timeout = timeout

    def available(self):
        try:
            with urllib.request.urlopen(self.host + "/api/tags", timeout=2) as r:
                names = [m["name"] for m in json.load(r).get("models", [])]
            return any(n == self.model or n.split(":")[0] == self.model.split(":")[0] for n in names)
        except Exception:
            return False

    def complete(self, prompt):
        body = json.dumps({"model": self.model, "prompt": prompt, "stream": False, "format": "json",
                           "options": {"temperature": 0}}).encode()
        req = urllib.request.Request(self.host + "/api/generate", body, {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.load(r)["response"]
        except Exception as e:
            raise ProviderUnavailable(f"ollama: {e}") from e


class MockProvider(LLMProvider):
    """For tests: returns canned responses (str or callable(prompt)->str)."""
    name = "mock"
    model = "mock-1"

    def __init__(self, responses):
        self.responses = responses if isinstance(responses, list) else [responses]
        self.calls = []

    def available(self):
        return True

    def complete(self, prompt):
        self.calls.append(prompt)
        r = self.responses[min(len(self.calls) - 1, len(self.responses) - 1)]
        return r(prompt) if callable(r) else r


def get_provider(choice: str):
    """choice: none | gemini | ollama | auto. Returns a provider or None (=> passages stay 'needs_review')."""
    if choice in (None, "", "none"):
        return None
    _guard(choice)
    if choice == "gemini":
        p = GeminiProvider()
        return p if p.available() else None
    if choice == "ollama":
        p = OllamaProvider()
        return p if p.available() else None
    if choice == "auto":
        for P in (GeminiProvider, OllamaProvider):
            p = P()
            if p.available():
                return p
        return None
    raise ValueError(f"unknown provider {choice}")
