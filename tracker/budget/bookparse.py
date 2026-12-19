"""Deterministic parser for Escambia County budget-book tables (pdftotext -layout text already in documents.extracted_text).
No AI. Every figure keeps document id, page, verbatim line and offsets; sums are re-checked against the printed totals."""
import re
from decimal import Decimal

TABLE_KINDS = ("budget_summary", "sources_uses", "appropriations_by_fund", "cost_summary", "narrative_total")
NUM = re.compile(r"^\(?\$?\(?-?\d[\d,]*(?:\.\d+)?\)?%?$")
ROW = re.compile(r"^(?P<name>\S.*?\S|\S)\s{2,}(?P<rest>[\$\(\-\d].*)$")
FYTOK = re.compile(r"(?:FY\s*)?(\d{4})\s*/\s*(\d{2,4})|FY\s*(\d{4})\b")
STAGES = ("Adopted", "Proposed", "Actual", "Approved", "Estimated", "Requested", "Amended")
STAGE_RX = re.compile(r"\b(" + "|".join(STAGES) + r")\b", re.I)
INLINE = re.compile(r"((?:FY\s*)?\d{4}\s*/\s*\d{2,4})\s*[-\u2013]\s*(" + "|".join(STAGES) + r")", re.I)
TOTAL_ROW = re.compile(r"^(sub-?total|total(s)?\b|total all funds|total county budget)", re.I)


def cents(tok: str) -> int:
    neg = tok.startswith("(") or tok.startswith("-") or "(" in tok
    d = Decimal(re.sub(r"[^\d.]", "", tok) or "0")
    v = int((d * 100).to_integral_value())
    return -v if neg else v


def fy_end(a, b, c=None):
    if c:
        return int(c)
    return int(b) if len(b) == 4 else int(a[:2] + b)


def split_row(line):
    m = ROW.match(line)
    if not m:
        return None
    toks = m.group("rest").split()
    if not toks or not all(NUM.match(t) for t in toks):
        return None
    # positions of each numeric token (for column alignment)
    spans, pos = [], m.start("rest")
    for t in toks:
        i = line.index(t, pos)
        spans.append((i, i + len(t)))
        pos = i + len(t)
    return m.group("name").strip(), toks, spans


def page_offsets(text):
    offs, o = [], 0
    for p in text.split("\f"):
        offs.append(o)
        o += len(p) + 1
    return offs


def lines_of(page_text, base):
    pos = 0
    for ln in page_text.split("\n"):
        yield base + pos, ln
        pos += len(ln) + 1


def entity_of(name):
    e = re.sub(r"\s*-\s*Fund\s+\d+\s*$", "", name.strip()).strip().rstrip(":").strip()
    m = re.search(r"Fund\s+(\d+)\s*$", name)
    return e, (m.group(1) if m else None)


def header_columns(header_lines, centers, bound_default=None):
    """header_lines: [(text)] above the first data row. centers: x-centres of the data columns.
    Returns [dict(fy, stage, measure, label)] one per column."""
    fys, stages, measures = [], [], []
    inline = {}
    for ln in header_lines:
        for m in INLINE.finditer(ln):
            mm = FYTOK.search(m.group(1))
            inline[fy_end(mm.group(1) or "", mm.group(2) or "", mm.group(3))] = m.group(2).capitalize()
        for m in FYTOK.finditer(ln):
            fys.append(((m.start() + m.end()) / 2, fy_end(m.group(1) or "", m.group(2) or "", m.group(3)), m.group(0)))
        for m in re.finditer(r"Appropriations|Revenues", ln):
            measures.append(((m.start() + m.end()) / 2, m.group(0).lower()))
        for m in STAGE_RX.finditer(ln):
            if INLINE.search(ln) and any(m.start() >= i.start(2) and m.end() <= i.end(2) for i in INLINE.finditer(ln)):
                continue  # bound to its FY token, not a positional stage word
            stages.append(((m.start() + m.end()) / 2, m.group(1).capitalize()))
    cols = []
    if not fys:
        return None
    nm = len(measures)
    for i, c in enumerate(centers):
        fx, fy, lab = min(fys, key=lambda t: abs(t[0] - c))
        if fy in inline:
            st = inline[fy]
        elif stages:
            st = min(stages, key=lambda t: abs(t[0] - c))[1]
        else:
            st = bound_default
        meas = measures[i - (len(centers) - nm)][1] if nm and i >= len(centers) - nm else "total"
        cols.append({"fy": fy, "stage": (st or "").lower() or None, "measure": meas, "label": f"{lab}" + (f" {st}" if st else "")})
    return cols


def _median(xs):
    xs = sorted(xs)
    return xs[len(xs) // 2]


def is_heading(s):
    s = s.strip()
    letters = [ch for ch in s if ch.isalpha()]
    if len(letters) < 5 or any(ch.isdigit() for ch in s.replace("(In", "")) and not s.startswith(("PROPERTY", "VALUE")):
        return False
    return s.endswith(":") or sum(ch.isupper() for ch in letters) / len(letters) > 0.8


def table_rows(lines, min_nums=2):
    """lines: [(offset, text)] -> (header_lines, rows). Rows keep the section heading seen before them."""
    header, rows, section, seen = [], [], None, False
    for off, ln in lines:
        sr = split_row(ln)
        if sr and len(sr[1]) >= min_nums:
            seen = True
            rows.append({"name": sr[0], "toks": sr[1], "spans": sr[2], "off": off, "line": ln, "section": section})
        elif not seen:
            if ln.strip():
                header.append(ln)
        elif is_heading(ln):
            section = " ".join(ln.split())
    return header, rows


def mk(doc, page, kind, row, col, tok, ncol_idx, section=None, **kw):
    return {"document_id": doc["id"], "page": page, "table_kind": kind, "section": section if section is not None else row.get("section"),
            "row_name": row["name"], "entity": entity_of(row["name"])[0], "fund_no": kw.pop("fund_no", None) or entity_of(row["name"])[1],
            "fiscal_year": col["fy"], "stage": col["stage"], "measure": col["measure"], "column_header": col["label"],
            "amount_cents": cents(tok), "fte": kw.get("fte"), "printed_pct": kw.get("pct"),
            "is_total_row": 1 if TOTAL_ROW.match(row["name"].strip()) else 0,
            "char_start": row["off"], "char_end": row["off"] + len(row["line"]), "snippet": row["line"],
            "reasons": [], "_tok": tok, "_idx": ncol_idx}


def _columns(header, rows, ncols, bound_default=None):
    header = [h for h in header if not re.search(r"BUDGET SUMMARY|COUNTY OF ESCAMBIA|BUDGET APPROPRIATIONS", h)]
    full = [r for r in rows if len(r["toks"]) == ncols or len(r["toks"]) == ncols + 1]
    centers = []
    for i in range(ncols):
        xs = []
        for r in full:
            sp = r["spans"][i + (len(r["toks"]) - ncols)]
            xs.append((sp[0] + sp[1]) / 2)
        centers.append(_median(xs))
    return header_columns(header, centers, bound_default)


def _check_sums(figs, groups, reasons_key="reasons"):
    """groups: list of (member predicate, total predicate, label). Marks every member+total of a failing group per column."""
    for member, total, label in groups:
        cols = {}
        for f in figs:
            cols.setdefault((f["fiscal_year"], f["stage"], f["measure"], f["column_header"]), []).append(f)
        for key, fs in cols.items():
            mem = [f for f in fs if member(f)]
            tot = [f for f in fs if total(f)]
            if not tot:
                for f in mem:
                    f[reasons_key].append(f"no_printed_total_to_verify:{label}")
                continue
            for t in tot[:1]:
                diff = sum(f["amount_cents"] for f in mem) - t["amount_cents"]
                if diff and abs(diff) <= 1000 and len(mem) >= 10:  # <= $10 over >= 10 rows: the book's own rounding
                    for f in mem + [t]:
                        f.setdefault("notes", []).append(f"rows_sum_differs_from_printed_total_by_{diff}_cents:{label}")
                elif diff:
                    msg = f"sum_mismatch:{label}: rows sum {sum(f['amount_cents'] for f in mem)} vs printed total {t['amount_cents']}"
                    for f in mem + [t]:
                        f[reasons_key].append(msg)


def parse_summary(doc, page, text_page, base, kind):
    lines = list(lines_of(text_page, base))
    header, rows = table_rows(lines, 3)
    rows = [r for r in rows if r["section"] and not re.match(r"PROPERTY TAX|VALUE OF ONE MILL", r["section"])
            or (r["section"] is None and False)]
    if not rows:
        return []
    ncols = _median([len(r["toks"]) for r in rows])
    rows = [r for r in rows if len(r["toks"]) == ncols]
    cols = _columns(header, rows, ncols)
    figs = []
    for r in rows:
        for i, tok in enumerate(r["toks"]):
            figs.append(mk(doc, page, kind, r, cols[i], tok, i))
    # printed-total checks per section
    for sec in sorted({f["section"] for f in figs}):
        sf = [f for f in figs if f["section"] == sec]
        _check_sums(sf, [(lambda f: not f["is_total_row"], lambda f: f["is_total_row"], sec)])
    if kind == "sources_uses":
        # sources = beginning balance + revenue rows; uses = expense rows (each section has its own TOTAL line)
        pass
    return figs


def parse_sources_uses(doc, page, text_page, base):
    """Two sections; each ends with its own TOTAL line. Revenue sub-heading shares the BUDGET SOURCES total."""
    lines = list(lines_of(text_page, base))
    header, rows = table_rows(lines, 3)
    if not rows:
        return []
    ncols = _median([len(r["toks"]) for r in rows])
    rows = [r for r in rows if len(r["toks"]) == ncols]
    cols = _columns(header, rows, ncols)
    # section = BUDGET SOURCES until TOTAL SOURCES, then BUDGET USES
    cur = "BUDGET SOURCES"
    figs = []
    for r in rows:
        name_u = r["name"].upper()
        sec = cur
        if name_u.startswith("TOTAL SOURCES"):
            cur = "BUDGET USES"
        for i, tok in enumerate(r["toks"]):
            figs.append(mk(doc, page, "sources_uses", r, cols[i], tok, i, section=sec))
    for sec in ("BUDGET SOURCES", "BUDGET USES"):
        sf = [f for f in figs if f["section"] == sec]
        _check_sums(sf, [(lambda f: not f["is_total_row"], lambda f: f["is_total_row"], sec)])
    return figs


def parse_funds(doc, pages, start, offs):
    """Appropriations by fund: may continue over following pages; ends at the 'Total All Funds' row."""
    figs, header, cols, rows_all = [], None, None, []
    for pn in range(start, min(start + 4, len(pages))):
        lines = list(lines_of(pages[pn], offs[pn]))
        h, rows = table_rows(lines, 4)
        if pn == start:
            header = h
        if not rows:
            if pn == start:
                return []
            break
        for r in rows:
            r["page"] = pn + 1
        rows_all += rows
        if any(re.match(r"total all funds", r["name"], re.I) for r in rows):
            break
    if not rows_all:
        return []
    ncols_full = _median([len(r["toks"]) for r in rows_all])
    data = [r for r in rows_all if len(r["toks"]) == ncols_full]
    # fund number column present when the first token is a 3-digit integer without commas
    has_no = all(re.fullmatch(r"\d{3}", r["toks"][0]) for r in data if not TOTAL_ROW.match(r["name"]))
    ncols = ncols_full - (1 if has_no else 0)
    cols = _columns(header, [dict(r, toks=r["toks"], spans=r["spans"]) for r in data], ncols)
    for r in rows_all:
        tot = bool(TOTAL_ROW.match(r["name"]))
        toks, no = r["toks"], None
        if len(toks) == ncols_full and has_no:
            no, toks = toks[0], toks[1:]
        elif len(toks) != ncols:
            continue
        for i, tok in enumerate(toks):
            f = mk(doc, r["page"], "appropriations_by_fund", r, cols[i], tok, i, section="BUDGET APPROPRIATIONS BY FUND", fund_no=no)
            f["_tok"] = tok
            figs.append(f)
    _check_sums(figs, [(lambda f: not f["is_total_row"], lambda f: f["is_total_row"], "all funds")])
    return figs


def parse_cost_summary(doc, page, text_page, base):
    m = re.search(r"FY\s*(\d{4})", text_page)
    if not m:
        return []
    fy = int(m.group(1))
    col = {"fy": fy, "stage": "adopted", "measure": "total", "label": f"FY{fy} Adopted Budget"}
    section, figs = None, []
    for off, ln in lines_of(text_page, base):
        sr = split_row(ln)
        s = ln.strip()
        if sr and len(sr[1]) in (1, 3, 2):
            name, toks = sr[0], sr[1]
            if not re.fullmatch(r"[\d,]+\.\d{2}", toks[0]):
                continue
            row = {"name": name, "off": off, "line": ln, "section": section}
            fte = pct = None
            if len(toks) == 3:
                pct = float(toks[1].rstrip("%"))
                fte = float(toks[2].replace(",", ""))
            figs.append(mk(doc, page, "cost_summary", row, col, toks[0], 0, fte=fte, pct=pct))
        elif s.startswith("Constitutional Officers"):
            section = "Constitutional Officers & Other Boards/Agencies"
        elif s == "Departments":
            section = "Departments"
    secs = ["Constitutional Officers & Other Boards/Agencies", "Departments"]
    for sec in secs:
        sf = [f for f in figs if f["section"] == sec]
        sub = [f for f in sf if f["is_total_row"]]
        mem = [f for f in sf if not f["is_total_row"]]
        if not sub:
            for f in mem:
                f["reasons"].append("no_printed_total_to_verify:SUB-TOTAL " + sec)
        else:
            diff = sum(f["amount_cents"] for f in mem) - sub[0]["amount_cents"]
            if diff and abs(diff) <= 1000 and len(mem) >= 10:
                for f in mem + sub:
                    f.setdefault("notes", []).append(f"rows_sum_differs_from_printed_total_by_{diff}_cents:SUB-TOTAL {sec}")
            elif diff:
                for f in mem + sub:
                    f["reasons"].append(f"sum_mismatch:SUB-TOTAL {sec}: rows sum {sum(f['amount_cents'] for f in mem)} vs printed {sub[0]['amount_cents']}")
    grand = [f for f in figs if re.match(r"total county budget", f["row_name"], re.I)]
    subs = [f for f in figs if re.match(r"sub-?total", f["row_name"], re.I)]
    if not grand or sum(f["amount_cents"] for f in subs) != grand[0]["amount_cents"]:
        for f in subs + grand:
            f["reasons"].append("sum_mismatch_or_missing:TOTAL COUNTY BUDGET")
    for f in grand:
        f["is_total_row"] = 1
    return figs


NARR = re.compile(
    r"Budget\s+Summary:\s*The\s+total\s+budget\s+for\s+(?P<ent>(?:(?!Budget\s+Summary|\$).){1,120}?)\s+(?P<verb>increased|decreased)(?:\s+slightly)?\s+from\s+\$?(?P<a>[\d,]+)\s*in\s+"
    r"FY\s*(?P<fa>\d{4})\s*[-/]\s*(?P<fa2>\d{2,4})\s+to\s+\$?(?P<b>[\d,]+)\s*in\s+FY\s*(?P<fb>\d{4})\s*[-/]\s*(?P<fb2>\d{2,4}),?\s+"
    r"reflecting\s+an?\s+(?P<chg>increase|decrease)\s+of\s+\$?(?P<d>[\d,]+)\s+or\s+approximately\s+(?P<p>[\d.]+)%", re.S)
NARR_NEW = re.compile(
    r"Budget\s+Summary:\s*The\s+total\s+budget\s+for\s+(?P<ent>(?:(?!Budget\s+Summary|\$).){1,120}?)\s+in\s+FY\s*(?P<fb>\d{4})\s*[-/]\s*(?P<fb2>\d{2,4})\s+is\s+\$(?P<b>[\d,]+)\.", re.S)


def parse_narratives(doc, text, offs, doc_status):
    figs, n_all = [], len(re.findall(r"Budget\s+Summary:\s*The\s+total\s+budget\s+for", text))
    n_unchanged = len(re.findall(r"Budget\s+Summary:\s*The\s+total\s+budget\s+for\s+(?:(?!increased|decreased|\$).){3,90}?\s+remained\s+unchanged", text, re.S))
    n_sent = 0

    def add(m, amount, fy, stage, lab, reasons, pct, notes=()):
        ent, fund_no = entity_of(" ".join(m.group("ent").split()))
        figs.append({"document_id": doc["id"], "page": bisect_page(offs, m.start()), "table_kind": "narrative_total", "section": None,
                     "row_name": " ".join(m.group("ent").split()), "entity": ent, "fund_no": fund_no, "fiscal_year": fy,
                     "stage": stage, "measure": "total", "column_header": lab, "amount_cents": amount * 100, "fte": None,
                     "printed_pct": pct, "is_total_row": 0, "char_start": m.start(), "char_end": m.end(),
                     "snippet": m.group(0), "reasons": list(reasons), "notes": list(notes), "_tok": f"{amount:,}", "_idx": 0})

    for m in NARR.finditer(text):
        n_sent += 1
        a, b, d = (int(m.group(k).replace(",", "")) for k in ("a", "b", "d"))
        fa, fb = fy_end(m.group("fa"), m.group("fa2")), fy_end(m.group("fb"), m.group("fb2"))
        sign = 1 if m.group("chg") == "increase" else -1
        reasons = []
        if b - a != sign * d:
            reasons.append(f"change_not_equal_to_difference: {b}-{a} vs {sign * d}")
        if m.group("verb") != m.group("chg") + "d":
            reasons.append("verb_mismatch")
        dec = len(m.group("p").split(".")[1]) if "." in m.group("p") else 0
        if a and abs(d / a * 100 - float(m.group("p"))) > 1.0001 * 10 ** -dec:
            reasons.append("printed_percent_not_equal_to_change_over_prior")
        if fb != fa + 1:
            reasons.append("fiscal_years_not_consecutive")
        notes = ["dollar_sign_missing_in_printed_amount"] if (not re.search(r"from\s+\$", m.group(0)) or not re.search(r"\bto\s+\$", m.group(0))) else []
        pct = float(m.group("p"))
        add(m, a, fa, "prior_year_as_stated", f"FY {fa - 1}-{str(fa)[2:]} as stated", reasons, pct, notes)
        add(m, b, fb, doc_status, f"FY {fb - 1}-{str(fb)[2:]} {doc_status}", reasons, pct, notes)
    for m in NARR_NEW.finditer(text):
        n_sent += 1
        fb = fy_end(m.group("fb"), m.group("fb2"))
        add(m, int(m.group("b").replace(",", "")), fb, doc_status, f"FY {fb - 1}-{str(fb)[2:]} {doc_status}", [], None)
    return figs, n_all, n_unchanged, n_sent


def bisect_page(offs, pos):
    import bisect
    return bisect.bisect_right(offs, pos)


def parse_document(doc, text, doc_status):
    """-> (figures, stats). doc: dict(id,...)."""
    pages = text.split("\f")
    offs = page_offsets(text)
    figs, found = [], {k: 0 for k in TABLE_KINDS}
    for i, pg in enumerate(pages):
        head = " ".join(pg[:500].split())
        if re.search(r"COUNTY OF ESCAMBIA FY \d{4}/\d{2} BUDGET SUMMARY - SOURCES AND USES", head):
            figs += parse_sources_uses(doc, i + 1, pg, offs[i]); found["sources_uses"] += 1
        elif re.search(r"COUNTY OF ESCAMBIA FY \d{4}/\d{2} BUDGET SUMMARY\b", head):
            figs += parse_summary(doc, i + 1, pg, offs[i], "budget_summary"); found["budget_summary"] += 1
        elif re.search(r"COUNTY OF ESCAMBIA BUDGET APPROPRIATIONS BY FUND", head):
            figs += parse_funds(doc, pages, i, offs); found["appropriations_by_fund"] += 1
        elif "Constitutional Officers & Other Boards/Agencies" in pg and re.search(r"Cost\s+Summary", pg[:400]):
            figs += parse_cost_summary(doc, i + 1, pg, offs[i]); found["cost_summary"] += 1
    nf, n_all, n_unch, n_sent = parse_narratives(doc, text, offs, doc_status)
    figs += nf
    found["narrative_total"] = n_sent
    # universal checks: verbatim slice and the amount token present in the snippet
    for f in figs:
        if text[f["char_start"]:f["char_end"]] != f["snippet"]:
            f["reasons"].append("snippet_not_verbatim_at_offsets")
        tok = f.pop("_tok")
        f.pop("_idx", None)
        digits = re.sub(r"[^\d]", "", tok.split(".")[0])
        if digits not in re.sub(r"[^\d.]", "", f["snippet"].replace(",", "")).replace(".", " ").split() and digits not in re.sub(r"[^\d]+", " ", f["snippet"]).split() and tok not in f["snippet"]:
            f["reasons"].append("amount_token_not_in_snippet")
        f["status"] = "unconfirmed" if f["reasons"] else "confirmed"
    stats = {"pages": len(pages), "tables_found": found, "narrative_sentences": n_all, "narrative_unchanged_no_amount": n_unch,
             "narrative_unparsed": n_all - n_sent - n_unch}
    return figs, stats
