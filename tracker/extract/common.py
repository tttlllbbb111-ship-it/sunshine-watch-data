import re
from dataclasses import dataclass, field

QUOTES = str.maketrans({"\u201c": '"', "\u201d": '"', "\u2018": "'", "\u2019": "'", "\u2013": "-", "\u2014": "-"})


def norm(s: str) -> str:
    """Whitespace/quote-normalised form used only for *comparison*; stored quotes are always verbatim."""
    return re.sub(r"\s+", " ", (s or "").translate(QUOTES)).strip()


def page_of(text: str, pos: int) -> int:
    return text.count("\f", 0, pos) + 1


def lines_with_offsets(text: str):
    pos = 0
    for line in text.split("\n"):
        yield pos, line
        pos += len(line) + 1


def surname(full: str) -> str:
    toks = [t for t in re.split(r"\s+", full.strip()) if t and t.lower().strip(".") not in ("jr", "sr", "ii", "iii")]
    return toks[-1] if toks else full


@dataclass
class Vote:
    """Parser output, before validation/storage."""
    seq: int
    char_start: int
    char_end: int
    quote: str
    item_label: str | None = None
    item_span: tuple | None = None
    motion_text: str | None = None
    moved_by: str | None = None
    seconded_by: str | None = None
    disposition: str | None = None
    result_raw: str | None = None
    stated_yes: int | None = None
    stated_no: int | None = None
    unanimous: bool = False
    # each: dict(name_raw, full_name, district, position, basis, detail, span(start,end))
    members: list = field(default_factory=list)
    status: str = "pending"
    reasons: list = field(default_factory=list)
    method: str = "rule_bcc_v1"
    model: str | None = None
