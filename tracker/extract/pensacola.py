"""Pensacola City Council minutes ('The motion passed by the following vote: / Yes: N names / No: M names')."""
import re
from datetime import date

from .common import Vote, lines_with_offsets, norm, surname

METHOD = "rule_pensacola_v1"
PRE = re.compile(r"^[ \t]*(The [^\n]{0,80}?by the following vote:)[ \t]*$", re.M)
YES = re.compile(r"^\s*Yes:\s*(\d+)\s*(.*)$")
NO = re.compile(r"^\s*No:\s*(\d+|None)\s*(.*)$")
PAGE_NOISE = re.compile(r"^\s*(City of Pensacola\b.*|.*Page \d+\s*$|City Council\b.*Minutes.*|Council Agenda\b.*|\s*\d{1,2}/\d{1,2}/\d{2,4}.*)$", re.I)


LABEL_LINE = re.compile(r"^\s*(?:(?:Council|Board|Agency|CRA)\s+)?Members\b\s*(Present|Absent)?\s*:?\s*(.*)$")


def _namey(body: str) -> bool:
    body = re.sub(r"\([^)]*(?:\)|$)", "", body)
    body = re.sub(r"^[^()]*\)", "", body)  # tail of a parenthetical that began on the previous line
    parts = [" ".join(p.split()) for p in re.split(r",|\band\b", body) if p.strip()]
    return bool(parts) and all(p.lower() == "none" or re.match(r"^[A-Z][\w.'-]*(\s+[A-Z][\w.'-]*)*$", p) for p in parts)


def parse_header(text: str):
    """Two-column roll-call block: 'Council Members <names> / Present: <names> / Council Members <names> / Absent:'.
    The first label line starts the Present list, the second the Absent list; ends at 'Also Present' or a blank line."""
    head = text[:6000]
    lines = list(lines_with_offsets(head))
    labels = 0
    abs_explicit = False
    state, cur = None, {"present": [], "absent": []}
    start = end = None
    for off, line in lines:
        m = LABEL_LINE.match(line)
        if m and (m.group(1) or not m.group(2) or labels == 1 or re.match(r"^\s*\w+ Members\s{2,}", line)) \
                and re.match(r"^\s*(?:(?:Council|Board|Agency|CRA)\s+)?Members\s+(?:Present|Absent|[A-Z])", line):
            labels += 1
            if labels > 2:
                break
            state = "present" if labels == 1 else "absent"
            if start is None:
                start = off
            rest = m.group(2) or ""
            if m.group(1):
                state = "present" if m.group(1) == "Present" else "absent"
                abs_explicit = abs_explicit or state == "absent"
            cur[state].append(rest)
            end = off + len(line)
            continue
        if state is None:
            continue
        if not line.strip():
            continue  # blank lines may separate the Present and Absent paragraphs
        mm = re.match(r"^\s*(Present\s*:|Absent\s*:)?\s*(.*)$", line)
        body = mm.group(2)
        if mm.group(1) and mm.group(1).startswith("Absent") and abs_explicit:
            break  # a second 'Absent:' line lists non-members (e.g. the Mayor)
        joined = " ".join(cur[state])
        in_paren = joined.count("(") > joined.count(")") or body.startswith("(")
        if re.match(r"^\s*Also\b", line) or (body.isupper() and len(body) > 5) or not (in_paren or _namey(body)):
            if labels >= 2:
                break
            continue
        cur[state].append(body)
        end = off + len(line)
    if labels < 2 or start is None:
        return None

    def names(parts):
        s = " ".join(" ".join(p.split()) for p in parts if p.strip())
        s = re.sub(r"\([^)]*\)", "", s)
        s = re.sub(r"\([^)]*$", "", s)
        out = []
        for t in re.split(r",|\band\b", s):
            t = " ".join(t.split())
            if t and t.lower() != "none" and re.match(r"^[A-Z][\w.'-]*(\s+[A-Z][\w.'-]*)+$", t):
                out.append(t)
        return out
    return {"present": [(n, None) for n in names(cur["present"])], "absent": [(n, None) for n in names(cur["absent"])],
            "span": (start, end)}


def _names(s):
    s = re.sub(r"\([^)]*\)", "", s)
    out = [" ".join(t.split()).rstrip(".") for t in re.split(r",", s) if t.strip() and t.strip().lower() != "none"]
    return [n for n in out if n]


def _noise_lines(lines):
    """Indices of page furniture: the 'City of Pensacola  Page N' footer and the running header after each form feed."""
    noise = set()
    in_header = False
    for i, (_, l) in enumerate(lines):
        if "\f" in l:
            in_header = True
        if in_header:
            if not l.strip().strip("\f"):
                in_header = False
            else:
                noise.add(i)
        if re.search(r"Page \d+\s*$", l):
            noise.add(i)
    return noise


def scan_votes(text: str):
    lines = list(lines_with_offsets(text))
    noise = _noise_lines(lines)
    idx = {off: k for k, (off, _) in enumerate(lines)}
    seq = 0
    last_end = 0
    for pm in PRE.finditer(text):
        k = idx.get(text.rfind("\n", 0, pm.start()) + 1) if True else None
        k = next((i for i, (o, l) in enumerate(lines) if o <= pm.start() < o + len(l) + 1), None)
        if k is None:
            continue
        j = k + 1
        res = {"y": None, "n": None, "yn": [], "nn": [], "end": lines[k][0] + len(lines[k][1]), "ok": True}
        lists = {}
        for key, rx in (("y", YES), ("n", NO)):
            while j < len(lines) and (not lines[j][1].strip() or j in noise):
                j += 1
            if j >= len(lines):
                res["ok"] = False
                break
            m = rx.match(lines[j][1])
            if not m:
                res["ok"] = False
                break
            cnt = 0 if m.group(1) == "None" else int(m.group(1))
            raw = m.group(2).strip()
            end = lines[j][0] + len(lines[j][1])
            j += 1
            # a name list may wrap (even mid-name, even across a page break): join physical lines, then split on commas
            while j < len(lines):
                names = _names(raw)
                complete = len(names) >= cnt and not raw.rstrip().endswith(",") and (not names or len(names[-1].split()) >= 2)
                if complete:
                    break
                l = lines[j][1]
                if not l.strip() or j in noise:
                    j += 1
                    continue
                if YES.match(l) or NO.match(l) or re.match(r"^\s*[A-Z][a-z]+:", l):
                    break
                raw += " " + l.strip()
                end = lines[j][0] + len(l)
                j += 1
            names = _names(raw)
            lists[key] = (cnt, names)
            res["end"] = end
        if not res["ok"]:
            yield {"seq": seq, "start": pm.start(1), "end": res["end"], "pre": pm.group(1), "lists": None,
                   "item_span": (last_end, pm.start())}
        else:
            yield {"seq": seq, "start": pm.start(1), "end": res["end"], "pre": pm.group(1), "lists": lists,
                   "item_span": (last_end, pm.start())}
        last_end = res["end"]
        seq += 1


FILE_NO = re.compile(r"^\s*\d+\.\s+(\d{2}-\d+)\s+(.*)$", re.M)


def item_label_for(text: str, pos: int):
    best = None
    for m in FILE_NO.finditer(text, 0, pos):
        best = m
    if not best:
        return None
    lab = norm(text[best.start():min(best.start() + 400, pos)])
    return lab[:400]


def motion_fields(text: str, start: int):
    seg = text[max(0, start - 1200):start]
    seg = re.sub(r"\s+", " ", seg)
    ms = list(re.finditer(r"A (?:substitute )?motion (?:to [^.]*?)?was made by (?P<by>[^.]+?)\s+and seconded by (?P<sec>[^.]+?)\.", seg))
    if not ms:
        return None, None, None
    m = ms[-1]
    strip = lambda s: re.sub(r"^(?:(?:Council|Board)\s+)?(?:Member|President|Vice[- ]President|Vice[- ]Chairperson|Chairperson|Executive)\s+", "", s.strip())
    return m.group(0), strip(m.group("by")), strip(m.group("sec"))


def build_votes(text: str, header, doc_date: date = None):
    out = []
    roster = {}
    if header:
        for n, _ in header["present"] + header["absent"]:
            roster[surname(n)] = n
    present = {surname(n) for n, _ in header["present"]} if header else set()
    for b in scan_votes(text):
        v = Vote(seq=b["seq"], char_start=b["start"], char_end=b["end"], quote=text[b["start"]:b["end"]], method=METHOD)
        v.item_span = b["item_span"]
        v.item_label = item_label_for(text, b["start"])
        v.motion_text, v.moved_by, v.seconded_by = motion_fields(text, b["start"])
        pre = b["pre"].lower()
        v.result_raw = "failed" if " failed" in pre else ("passed" if " passed" in pre else None)
        v.disposition = norm(b["pre"])
        if b["lists"] is None:
            v.status, v.reasons = "needs_review", ["vote_list_not_in_expected_Yes/No_layout"]
            out.append(v)
            continue
        (yc, yn), (nc, nn) = b["lists"]["y"], b["lists"]["n"]
        v.stated_yes, v.stated_no = yc, nc
        v.named_counts = (len(yn), len(nn))
        if not header:
            v.status, v.reasons = "needs_review", ["no Council Members header found"]
            out.append(v)
            continue
        seen = set()
        v.named_unknown = []
        for pos, names in (("yes", yn), ("no", nn)):
            for n in names:
                s = surname(n)
                if s not in roster:
                    v.named_unknown.append(n)
                    continue
                seen.add(s)
                v.members.append({"name_raw": n, "full_name": roster[s], "district": None, "position": pos,
                                  "basis": "named_in_vote_list", "detail": None, "span": (b["start"], b["end"])})
        for s, full in roster.items():
            if s in seen:
                continue
            hdr_abs = s not in present
            v.members.append({"name_raw": full, "full_name": full, "district": None,
                              "position": "absent" if hdr_abs else "unaccounted",
                              "basis": "not_in_present_header" if hdr_abs else "not_in_vote_list",
                              "detail": None, "span": header["span"] if hdr_abs else (b["start"], b["end"])})
        out.append(v)
    return out


def validate(v: Vote, text: str):
    if v.status == "needs_review":
        return
    reasons = []
    if text[v.char_start:v.char_end] != v.quote:
        reasons.append("quote_not_verbatim_at_offsets")
    if v.named_unknown:
        reasons.append("name_not_seated_for_meeting_date: " + ",".join(v.named_unknown))
    if v.named_counts != (v.stated_yes, v.stated_no):
        reasons.append(f"named_count_{v.named_counts[0]}-{v.named_counts[1]}_vs_stated_{v.stated_yes}-{v.stated_no}")
    if len(v.members) != 7:
        reasons.append(f"roster_size_{len(v.members)}_expected_7")
    cnt = {k: sum(1 for m in v.members if m["position"] == k) for k in ("yes", "no", "abstain", "absent", "unaccounted")}
    if cnt["unaccounted"]:
        reasons.append("seated_member_not_in_yes_no_or_absent_lists")
    if sum(cnt.values()) != len(v.members):
        reasons.append("position_counts_do_not_add_up")
    v.status = "unconfirmed" if reasons else "confirmed"
    v.reasons = reasons
