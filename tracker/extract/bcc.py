"""Escambia BCC-style minutes (Motion / Made by / Seconded by / Disposition blocks). Pure rules, no AI."""
import re
from datetime import date

from .common import Vote, lines_with_offsets, norm, page_of, surname

METHOD = "rule_bcc_v1"
LABEL = re.compile(r"^\s*(Speaker\(s\)|Speakers?|Note|For Information|Motion|Made by|Seconded by|Disposition)\s*:", re.I)
FOOTER = re.compile(r"^\s*(Page \d+ of \d+|MINUTES\b|REPORT OF\b)", re.I)
COMM = re.compile(r"Commissioner\s+(?P<name>[A-Z][^,\n]*?)(?:,\s*(?:Vice\s+)?Chair(?:man|woman|person)?[^,\n]*)?,\s*District\s+(?P<d>\d)")


# ---------------------------------------------------------------- header / roster
def parse_header(text: str):
    """Return {'present': [(full, district)], 'absent': [...], 'span': (s, e)} or None."""
    head = text[:6000]
    m = re.search(r"^Present:", head, re.M)
    if not m:
        return None
    end_m = re.search(r"^(Location|Minutes prepared by|Report prepared by)\s*:", head[m.start():], re.M)
    e = m.start() + (end_m.start() if end_m else 1500)
    block = head[m.start():e]
    present, absent = [], []
    cur = present
    for line in block.split("\n"):
        if re.match(r"^\s*Absent:", line):
            cur = absent
        for cm in COMM.finditer(line):
            cur.append((" ".join(cm.group("name").split()), cm.group("d")))
    return {"present": present, "absent": absent, "span": (m.start(), e)}


def build_rosters(headers: dict):
    """headers: {doc_key: (date, header)} -> function roster(date) -> {district: full_name}.
    For each district take the name printed in the nearest-in-time header (Present or Absent list)."""
    seen = []  # (date, district, name)
    for d, h in headers.values():
        if not h:
            continue
        for name, dist in h["present"] + h["absent"]:
            seen.append((d, dist, name))

    def roster(d: date):
        out = {}
        for dist in "12345":
            cands = [(abs((x - d).days), x, n) for x, ds, n in seen if ds == dist]
            if cands:
                out[dist] = min(cands)[2]
        return out
    return roster


# ---------------------------------------------------------------- disposition grammar
RESULT = re.compile(r"^(Carried|Carries|Failed|Fails|Passed|Approved|Adopted|Denied)\b", re.I)
TALLY = re.compile(r"^(?P<res>\w+)\s+(?:(?P<un>unanimously)|(?P<y>\d+)\s*-\s*(?P<n>\d+))\s*(?P<rest>.*)$", re.I)
NAMES = r"(?P<names>[A-Z][\w'-]+(?:\s*(?:,\s*(?:and\s+)?|\s+and\s+)(?:Commissioner\s+)?[A-Z][\w'-]+)*)"
PRED = [
    ("no", "voted_no", r'voting\s*"?\s*no\s*[,"]*'),
    ("abstain", "abstaining", r"abstaining"),
    ("absent", "absent", r"absent"),
    ("absent", "temporarily_out", r"temporarily\s+out\s+of\s+(?:the\s+)?Board(?:\s+Chambers)?"),
    ("absent", "left_meeting", r"having\s+left\s+(?:the\s+meeting)?"),
    ("absent", "left_meeting", r"left\s+the\s+meeting"),
    ("absent", "not_yet_in_attendance", r"not\s+yet\s+in\s+attendance"),
    ("absent", "out_of_chambers", r"out\s+of\s+(?:the\s+)?Board(?:\s+Chambers)?"),
]
CLAUSE = re.compile(r"Commissioners?\s+" + NAMES + r"\s+(?P<pred>" + "|".join(f"(?P<p{i}>{p[2]})" for i, p in enumerate(PRED)) + ")")
FILLER = re.compile(r"(and\s+)?filing\s+Form\s+\w+\s*,?\s*(Memorandum(?:\s+(?:of|and))?\s+Voting\s+Conflict(?:\s+for\s+[\w ,]*?Officers)?)?", re.I)


def parse_disposition(d: str):
    """-> dict(ok, res, unanimous, y, n, named=[(surname, pos, detail)], reason)"""
    s = norm(d)
    if re.match(r"^no action taken\.?$", s, re.I):
        return {"ok": False, "reason": "no_action_taken", "no_vote": True}
    t = TALLY.match(s)
    if not t or not RESULT.match(s):
        return {"ok": False, "reason": "disposition_grammar_not_recognised"}
    rest = t.group("rest").strip()
    named, used = [], []
    for m in CLAUSE.finditer(rest):
        pi = next(i for i in range(len(PRED)) if m.group(f"p{i}"))
        pos, detail, _ = PRED[pi]
        for nm in re.split(r"\s*(?:,|\band\b)\s*", m.group("names")):
            nm = re.sub(r"^Commissioner\s+", "", nm.strip())
            if nm:
                named.append((nm, pos, detail))
        used.append(m.span())
    resid, last = [], 0
    for a, b in used:
        resid.append(rest[last:a])
        last = b
    resid.append(rest[last:])
    resid = FILLER.sub(" ", " ".join(resid))
    resid = re.sub(r"\b(with|and)\b|[,.;\"]", " ", resid, flags=re.I).strip()
    if resid:
        return {"ok": False, "reason": f"unrecognised_text_in_disposition: {resid[:80]}"}
    return {"ok": True, "res": t.group("res"), "unanimous": bool(t.group("un")),
            "y": int(t.group("y")) if t.group("y") else None, "n": int(t.group("n")) if t.group("n") else None,
            "named": named}


# ---------------------------------------------------------------- block scanner
def scan_motions(text: str):
    """Yield dicts for every 'Motion:' block: offsets, verbatim quote, fields, disposition text."""
    lines = list(lines_with_offsets(text))
    i, seq = 0, 0
    last_end = 0
    while i < len(lines):
        off, line = lines[i]
        m = re.match(r"^(\s*)Motion:\s*(.*)$", line)
        if not m:
            i += 1
            continue
        start = off + len(m.group(1))
        indent = len(m.group(1))
        motion = [m.group(2)]
        j = i + 1
        made = sec = disp = None
        # motion text may wrap until 'Made by:'
        while j < len(lines) and j <= i + 25 and not re.match(r"^\s*Made by:", lines[j][1]):
            if re.match(r"^\s*(Disposition|Seconded by|Motion)\s*:", lines[j][1]):
                break
            if lines[j][1].strip():
                motion.append(lines[j][1].strip())
            j += 1
        end = off + len(line)
        if j < len(lines) and re.match(r"^\s*Made by:\s*(.*)", lines[j][1]):
            made = re.match(r"^\s*Made by:\s*(.*)", lines[j][1]).group(1).strip()
            end = lines[j][0] + len(lines[j][1])
            j += 1
            if j < len(lines) and re.match(r"^\s*Seconded by:\s*(.*)", lines[j][1]):
                sec = re.match(r"^\s*Seconded by:\s*(.*)", lines[j][1]).group(1).strip()
                end = lines[j][0] + len(lines[j][1])
                j += 1
            if j < len(lines) and re.match(r"^\s*Disposition:\s*(.*)", lines[j][1]):
                dm = re.match(r"^(\s*)Disposition:\s*(.*)", lines[j][1])
                parts = [dm.group(2).strip()]
                end = lines[j][0] + len(lines[j][1])
                j += 1
                n_cont = 0
                while j < len(lines) and n_cont < 3:
                    l = lines[j][1]
                    if not l.strip() or LABEL.match(l) or FOOTER.match(l):
                        break
                    parts.append(l.strip())
                    end = lines[j][0] + len(l)
                    j += 1
                    n_cont += 1
                disp = " ".join(p for p in parts if p)
        # item label = text since the end of the previous block (verbatim span)
        item_s, item_e = last_end, start
        yield {"seq": seq, "start": start, "end": end, "motion": " ".join(motion).strip(), "made": made, "sec": sec,
               "disp": disp, "item_span": (item_s, item_e)}
        seq += 1
        last_end = end
        i = max(j, i + 1)


def item_label_of(text: str, span):
    """Verbatim passage that introduces the motion: from the last numbered item heading ('6. Recommendation: ...')
    inside the passage since the previous block, else the whole passage. Returns (label, (start, end))."""
    seg = text[span[0]:span[1]]
    starts = [m.start() for m in re.finditer(r"^[ \t]*\d+(?:\.\d+)*\.[ \t]+\S", seg, re.M)]
    off = span[0] + (starts[-1] if starts else 0)
    seg = text[off:span[1]]
    seg = re.sub(r"Page \d+ of \d+\s*\n\s*MINUTES\s*[–-][^\n]*\n", "\n", seg)
    seg = re.sub(r"\n\s*(REGULAR BCC AGENDA|REPORT OF THE [A-Z ]+)\s*[–-]\s*Continued\s*\n", "\n", seg)
    return (norm(seg)[:500] or None), (off, span[1])


# ---------------------------------------------------------------- assemble + validate
def build_votes(text: str, header, roster_map: dict, doc_date: date):
    """roster_map: {district: full_name}. Returns list[Vote] (status set by validate)."""
    out = []
    present = {}  # surname -> (full, district)
    absent_hdr = set()
    if header:
        for n, d in header["present"]:
            present[surname(n)] = (n, d)
        for n, d in header["absent"]:
            absent_hdr.add(surname(n))
    roster = {surname(n): (n, d) for d, n in roster_map.items()}
    hspan = header["span"] if header else None
    for b in scan_motions(text):
        v = Vote(seq=b["seq"], char_start=b["start"], char_end=b["end"], quote=text[b["start"]:b["end"]],
                 motion_text=b["motion"], moved_by=b["made"], seconded_by=b["sec"], disposition=b["disp"],
                 method=METHOD)
        v.item_label, v.item_span = item_label_of(text, b["item_span"])
        if b["made"] is None and re.match(r"^no action taken\.?$", norm(b["motion"]), re.I):
            continue  # 'Motion: No action taken' records that no motion was made
        if b["disp"] is None:
            v.status, v.reasons = "needs_review", ["motion_block_incomplete: no Disposition found after Made by/Seconded by"]
            out.append(v)
            continue
        v.result_raw = (b["disp"].split() or [""])[0]
        p = parse_disposition(b["disp"])
        if p.get("no_vote"):
            continue  # 'No action taken' is not a vote
        if not p["ok"]:
            v.status, v.reasons = "needs_review", [p["reason"]]
            out.append(v)
            continue
        v.unanimous, v.stated_yes, v.stated_no = p["unanimous"], p["y"], p["n"]
        if not header:
            v.status, v.reasons = "needs_review", ["no Present: header found in minutes"]
            out.append(v)
            continue
        named = {}
        for nm, pos, detail in p["named"]:
            named[nm] = (pos, detail)
        dspan = (b["start"], b["end"])
        for sname, (full, dist) in roster.items():
            if sname in named:
                pos, detail = named[sname]
                basis, support = "named_in_disposition", dspan
            elif sname not in present:
                pos, detail, basis, support = "absent", "not_in_present_header", "not_in_present_header", hspan
            else:
                pos, detail = "yes", None
                basis = "present_header_unanimous" if v.unanimous else "present_header_remainder"
                support = dspan
            v.members.append({"name_raw": sname if basis == "named_in_disposition" else full, "full_name": full,
                              "district": dist, "position": pos, "basis": basis, "detail": detail, "span": support})
        v.named_unknown = [nm for nm in named if nm not in roster]
        v.named_not_present_voters = [nm for nm, (pos, _) in named.items() if pos in ("no", "abstain") and nm not in present]
        out.append(v)
    return out


def validate(v: Vote, text: str, roster_size_expected=5):
    """Fill v.status / v.reasons. Never guesses: any failed check => 'unconfirmed'."""
    if v.status == "needs_review":
        return
    reasons = []
    if text[v.char_start:v.char_end] != v.quote:
        reasons.append("quote_not_verbatim_at_offsets")
    if len(v.members) != roster_size_expected:
        reasons.append(f"roster_size_{len(v.members)}_expected_{roster_size_expected}")
    if getattr(v, "named_unknown", None):
        reasons.append("name_not_seated_for_meeting_date: " + ",".join(v.named_unknown))
    if getattr(v, "named_not_present_voters", None):
        reasons.append("voting_member_not_in_present_header: " + ",".join(v.named_not_present_voters))
    cnt = {k: sum(1 for m in v.members if m["position"] == k) for k in ("yes", "no", "abstain", "absent")}
    if sum(cnt.values()) != len(v.members):
        reasons.append("position_counts_do_not_add_up")
    if v.unanimous:
        if cnt["no"] or cnt["abstain"]:
            reasons.append("unanimous_but_dissent_or_abstention_named")
        if cnt["yes"] == 0:
            reasons.append("unanimous_with_zero_yes")
    else:
        if cnt["yes"] != v.stated_yes or cnt["no"] != v.stated_no:
            reasons.append(f"tally_mismatch: derived yes={cnt['yes']} no={cnt['no']} vs stated {v.stated_yes}-{v.stated_no}")
    v.status = "unconfirmed" if reasons else "confirmed"
    v.reasons = reasons
