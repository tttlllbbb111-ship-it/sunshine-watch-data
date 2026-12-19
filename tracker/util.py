import gzip, hashlib, json, re, unicodedata
from datetime import datetime, timezone
from html import unescape


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def canon_json(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


VOLATILE_KEYS = {"currentDate", "pdfVersionFullPath", "pdfAVersionFullPath", "mediaStreamPath", "timeStamp", "modifiedDate"}


def scrub(obj):
    """Drop volatile fields (server clock, signed URLs) so content hashes only change when content changes."""
    if isinstance(obj, dict):
        return {k: scrub(v) for k, v in obj.items() if k not in VOLATILE_KEYS}
    if isinstance(obj, list):
        return [scrub(v) for v in obj]
    if isinstance(obj, str) and "sig=" in obj and obj.startswith("http"):
        return obj.split("?")[0]
    return obj


def content_hash(obj) -> str:
    return sha256_bytes(canon_json(scrub(obj)).encode("utf-8"))


def name_key(name: str) -> str:
    s = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z]", "", s.lower())


_TAG = re.compile(r"<[^>]+>")


def html_to_text(h: str | None) -> str | None:
    if not h:
        return None
    h = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>|</tr>", "\n", h)
    t = unescape(_TAG.sub("", h))
    t = re.sub(r"[ \t\xa0]+", " ", t)
    t = re.sub(r"\n\s*\n+", "\n", t).strip()
    return t or None


def local_date(s: str | None) -> str | None:
    """CivicClerk timestamps are local wall-clock values mislabelled with Z. Keep them as-is, no conversion."""
    if not s or s.startswith("1900"):
        return None
    return s.rstrip("Z")


def write_gz_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as f:
        f.write(canon_json(obj))
