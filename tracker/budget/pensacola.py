"""Deterministic parser for City of Pensacola approved-budget-book tables (pdftotext -layout text, or OCR layout text on picture pages).
No AI. Every figure keeps document id, page, the verbatim line and offsets. A figure is 'confirmed' only when the book's own
arithmetic re-adds exactly (detail rows -> sub-totals -> totals; fund-type columns -> TOTAL column); otherwise it is kept as
'unconfirmed' with the reason."""
import re

from .bookparse import page_offsets

STAGE_WORDS = [(re.compile(r"ACTUAL", re.I), "actual"), (re.compile(r"BEGIN(?:NING)?\s*(?:BGT|BUDGET)|BEG\.?\s*(?:BGT|BUDGET)", re.I), "beginning_budget"),
               (re.compile(r"APPROVED", re.I), "approved"), (re.compile(r"PROJECTED", re.I), "projected"),
               (re.compile(r"ADOPTED", re.I), "adopted"), (re.compile(r"ESTIMATED", re.I), "estimated"), (re.compile(r"PROPOSED", re.I), "proposed")]
STAGE_RX = re.compile("|".join(f"(?:{r.pattern})" for r, _ in STAGE_WORDS), re.I)
FYTOK = re.compile(r"FY\s*(20\d\d)", re.I)
NUMRX = re.compile(r"^\(?-?\$?\(?-?[\d,]+(?:\.\d+)?\)?$")
FUND_TYPES = ["general_fund", "special_revenue_funds", "debt_service_funds", "capital_projects_funds", "enterprise_funds",
              "internal_service_funds", "total"]
TITLE = re.compile(r"CITY OF PENSACOLA(?:,\s*FLORIDA)?\s+(?P<fund>.+?)\s+(?:APPROVED|PROPOSED|ADOPTED)\s+(?P<kind>REVENUES?(?: BY SOURCE, TYPE AND DETAIL)?|EXPENDITURES|EXPENSES)\b", re.S)
LOGO = re.compile(r"(?:THE\s+)?CITY OF\s+PENSACOLA\s+WHERE\s*FLORIDA\s+BEGINS|WHERE\s*FLORIDA\s+BEGINS|Fund Budget", re.I)
ROUND_TOL = 300     # cents; book rounding tolerated when a block has >= 3 detail rows, recorded in notes


def stage_of(word):
    for rx, st in STAGE_WORDS:
        if rx.fullmatch(word.strip()) or rx.match(word.strip()):
            return st
    return word.lower()


_THOU = re.compile(r"^(\(?-?\$?\(?-?)(\d{1,3}(?:[.,]+\d{3})+)(\)?)$")


def fix_thousands(tok):
    """OCR reads the thousands comma as '.' (412.836, 40.000, 91.,200). A dollar figure never has three decimals, so these are thousands."""
    m = _THOU.match(tok.strip())
    if m:
        return m.group(1) + re.sub(r"[.,]+", ",", m.group(2)) + m.group(3)
    return tok


def cents(tok):
    t = fix_thousands(tok.strip())
    if t in ("-", "$-", "--"):
        return 0
    neg = "(" in t or t.startswith("-") or t.startswith("$-")
    d = re.sub(r"[^\d.]", "", t) or "0"
    whole, _, frac = d.partition(".")
    v = int(whole or 0) * 100 + (int((frac + "00")[:2]) if frac else 0)
    return -v if neg else v


def isnum(t):
    return t == "-" or bool(NUMRX.match(t)) or bool(_THOU.match(t))


def prow(line, ncols):
    """name + exactly ncols numeric tokens at the end of the line (standalone '$' ignored), or None."""
    toks = [t for t in line.split() if t != "$"]
    if len(toks) < ncols + 1 and not (ncols == len(toks) and False):
        return None
    tail = toks[-ncols:]
    if not all(isnum(t) for t in tail):
        return None
    name = " ".join(toks[:-ncols]).strip()
    return (name, tail) if name else None


def _toks(line):
    return [(m.group(0), m.start(), m.end()) for m in re.finditer(r"\S+", line) if m.group(0) != "$"]


def row_cells(line, ncols, centers, zone_start):
    """Position-aware row: numbers are assigned to the column whose printed centre (right edge) is nearest, so blank cells stay blank.
    -> (name, [cents|None]*ncols) or None. Numeric tokens left of zone_start are part of the name."""
    toks = _toks(line)
    vals = []
    while toks and isnum(toks[-1][0]) and toks[-1][2] >= zone_start and len(vals) < ncols:
        vals.insert(0, toks.pop())
    name = " ".join(t[0] for t in toks).strip()
    if not vals or not name:
        return None
    out = [None] * ncols
    for tok, s_, e_ in vals:
        j = min(range(ncols), key=lambda k: abs(e_ - centers[k]))
        if abs(e_ - centers[j]) > 7 or out[j] is not None:
            return None
        out[j] = cents(tok)
    return name, out


def page_centers(lines, ncols, hdr_ends=None, prev=None):
    """Right-edge x of each numeric column on one page, from the rows that have every column filled; else the previous page / header."""
    cols = [[] for _ in range(ncols)]
    for ln in lines:
        toks = _toks(ln)
        v = []
        while toks and isnum(toks[-1][0]) and len(v) < ncols:
            v.insert(0, toks.pop())
        if len(v) == ncols and toks:
            for j, (_, _, e_) in enumerate(v):
                cols[j].append(e_)
    if all(len(c) >= 2 for c in cols):
        return [sorted(c)[len(c) // 2] for c in cols]
    return prev or hdr_ends


def header_columns(lines):
    """-> [(fy, stage)] from the 'ACTUAL ACTUAL BEGIN BGT APPROVED ...' / 'FY 2023 FY 2024 ...' header lines, or None."""
    txt = "\n".join(lines)
    fys = [int(m.group(1)) for m in FYTOK.finditer(txt)]
    stages = [stage_of(m.group(0)) for m in STAGE_RX.finditer(txt)]
    if len(fys) >= 2 and len(fys) == len(stages):
        return list(zip(fys, stages))
    return None


def _fig(doc, page, kind, section, entity, row_name, fy, stage, measure, header, amt, tot, off, line, ocr):
    return {"document_id": doc["id"], "page": page, "table_kind": kind, "section": section, "row_name": row_name, "entity": entity,
            "fund_no": None, "fiscal_year": fy, "stage": stage, "measure": measure, "column_header": header, "amount_cents": amt, "fte": None,
            "printed_pct": None, "is_total_row": tot, "char_start": off, "char_end": off + len(line), "snippet": line, "reasons": [],
            "notes": [], "text_source": "ocr" if ocr else "pdf_text"}


def lines_with_offsets(page_text, base):
    pos = 0
    for ln in page_text.split("\n"):
        yield base + pos, ln
        pos += len(ln) + 1


def _tol_ok(got, want, n_detail):
    d = abs(got - want)
    return d == 0 or (d <= ROUND_TOL and n_detail >= 3)


class Engine:
    """Walks numeric rows in printed order and re-adds the book's own arithmetic, per column.
    detail rows accumulate; a lower-case 'Sub-Total' is checked and carried; an upper-case SUB-TOTAL / any TOTAL row is a checkpoint.
    Each row gets, per column, None (the checkpoint that closes its block re-adds) or a reason."""

    def __init__(self, ncols):
        self.n = ncols
        self.run = [0] * ncols
        self.det = []                      # rows in the open block: (row_ref, is_detail)
        self.acc = [0] * ncols
        self.prev = [0] * ncols
        self.bfb = [0] * ncols
        self.carry_bad = [None] * ncols     # failed lower-case Sub-Total inside the open block
        self.verdict = {}                  # id(row_ref) -> [reason|None]*n
        self.notes = {}                    # id(row_ref) -> [note]

    def _mark(self, rows, res, note):
        for r in rows:
            cur = self.verdict.setdefault(id(r), [None] * self.n)
            for i in range(self.n):
                if res[i] and not cur[i]:
                    cur[i] = res[i]
            if note:
                self.notes.setdefault(id(r), []).extend(note)

    def feed(self, ref, name, vals):
        if re.match(r"(?i)^beginning\s*fund\s*balance", name):
            self.bfb = list(vals)
            self.verdict[id(ref)] = [None] * self.n
            return
        upper = re.match(r"^SUB-?TOTAL", name)
        lower = re.match(r"(?i)^sub-?total", name) and not upper
        nd = sum(1 for _, d in self.det if d)
        if upper or lower:
            res, note, cum = [], [], [False] * self.n
            for i, v in enumerate(vals):
                if _tol_ok(v, self.run[i], nd):
                    res.append(None)
                    if v != self.run[i]:
                        note.append(f"rounding_{v - self.run[i]}_cents")
                elif upper and v == self.acc[i] + self.run[i]:
                    res.append(None); cum[i] = True; note.append("sub_total_includes_earlier_sub_totals")
                elif upper and v == self.prev[i] + self.run[i]:
                    res.append(None); cum[i] = True; note.append("sub_total_includes_preceding_total")
                else:
                    res.append(f"sub_total_mismatch: rows sum {self.run[i]} vs printed {v}")
            if upper:
                res = [r or (f"block_contains_failed_sub_total: {self.carry_bad[i]}" if self.carry_bad[i] else None) for i, r in enumerate(res)]
                self.carry_bad = [None] * self.n
            else:
                self.carry_bad = [r or c for r, c in zip(res, self.carry_bad)]
            self._mark([r for r, _ in self.det] + [ref], res, note)
            if lower:
                self.run = list(vals)
                self.det = [(ref, False)]
            else:
                self.acc = [v if cum[i] else a + v for i, (a, v) in enumerate(zip(self.acc, vals))]
                self.run = [0] * self.n
                self.det = []
        elif _is_total(name):
            res, note = [], []
            for i, v in enumerate(vals):
                base = self.run[i]
                cands = {base: 1, self.acc[i] + base: 1, self.acc[i] + base + self.bfb[i]: 1, self.prev[i] + self.acc[i] + base: 1,
                         self.prev[i] + self.bfb[i] + self.acc[i] + base: 1}
                if v in cands:
                    res.append(None)
                elif any(abs(c - v) <= ROUND_TOL for c in cands) and nd >= 3:
                    res.append(None); note.append("total_within_rounding")
                else:
                    res.append(f"total_mismatch: printed {v}, re-added candidates {sorted(cands)[:3]}")
            res = [r or (f"block_contains_failed_sub_total: {self.carry_bad[i]}" if self.carry_bad[i] else None) for i, r in enumerate(res)]
            self.carry_bad = [None] * self.n
            self._mark([r for r, _ in self.det] + [ref], res, note)
            self.prev = list(vals)
            self.acc = [0] * self.n
            self.run = [0] * self.n
            self.det = []
        else:
            self.run = [a + v for a, v in zip(self.run, vals)]
            self.det.append((ref, True))

    def finish(self):
        for r, d in self.det:
            if d:
                cur = self.verdict.setdefault(id(r), [None] * self.n)
                self.verdict[id(r)] = [c or "no_closing_total_to_re_add" for c in cur]


def _is_total(name):
    return bool(re.match(r"(?i)^total", name)) and not re.match(r"(?i)^total\s*(beginning|ending)\s*fund\s*balance", name)


STOP = re.compile(r"(?i)^(net\s*increase|beginning\s*appropriated|beginn?ing\s*unappropriated|total\s*beginning|total\s*ending)")


def _emit(doc, rows, cols, kind, ocr_pages, eng, store, section_of=None, measures=None):
    figs = []
    for row in rows:
        page, off, ln, name, vals, heading = row
        verdict = eng.verdict.get(id(row), [None] * len(cols))
        notes = eng.notes.get(id(row), [])
        is_tot = 1 if (_is_total(name) or re.match(r"^SUB-?TOTAL", name)) and _is_total(name) else (1 if _is_total(name) else 0)
        if not store(row):
            continue
        for ci, v in enumerate(vals):
            fy, st = cols[ci]
            if v is None:
                continue
            f = _fig(doc, page, kind, None, heading or name, name, fy, st, "total", f"FY {fy} {st}", v, is_tot, off, ln, page in ocr_pages)
            if verdict[ci]:
                f["reasons"].append(verdict[ci])
            f["notes"] += notes
            figs.append(f)
    return figs


def parse_fund_pages(doc, pages, offs, ocr_pages):
    groups = []
    for i, pg in enumerate(pages):
        head = LOGO.sub(" ", " ".join(pg[:900].split()))
        m = TITLE.search(head)
        if not m or m.start() > 90:
            continue
        fund = re.sub(r"\s+", " ", m.group("fund")).strip()
        kind = "fund_revenue" if m.group("kind").upper().startswith("REVENUE") else "fund_expenditure"
        if groups and groups[-1][0] == fund and groups[-1][1] == kind and groups[-1][2][-1] == i - 1:
            groups[-1][2].append(i)
        else:
            groups.append((fund, kind, [i]))
    figs, bad = [], 0
    for fund, kind, idxs in groups:
        lines = [(i, off, ln) for i in idxs for off, ln in lines_with_offsets(pages[i], offs[i])]
        cols, hdr, rows, heading, hdr_ends, centers = None, [], [], None, None, {}
        bypage = {}
        for i, off, ln in lines:
            bypage.setdefault(i, []).append(ln)
        prev_c = None
        for i, off, ln in lines:
            if cols is None:
                hdr.append(ln)
                if re.search(r"FY\s*20\d\d", ln) and len(FYTOK.findall(" ".join(hdr))) >= 4:
                    cols = header_columns(hdr[-4:]) or header_columns(hdr[-3:]) or header_columns(hdr[-2:])
                    if cols:
                        e = [m.end() for m in FYTOK.finditer(ln)]
                        hdr_ends = e if len(e) == len(cols) else None
                continue
            if re.search(r"FY\s*20\d\d\s+FY\s*20\d\d", ln):
                continue
            pr = prow(ln, len(cols))
            if pr:
                rows.append((i + 1, off, ln, pr[0], [cents(t) for t in pr[1]], heading))
                continue
            if i not in centers:
                centers[i] = page_centers(bypage[i], len(cols), hdr_ends, prev_c)
                prev_c = centers[i] or prev_c
            cen = centers[i]
            pc = None
            if cen and not HEADERISH.search(ln):
                pc = row_cells(ln, len(cols), cen, cen[0] - 14)
            if pc:
                rows.append((i + 1, off, ln, pc[0], pc[1], heading))
            elif ln.strip() and not re.search(r"\d|Approved Budget|FUND BUDGET|ACTUAL|APPROVED|PROJECTED|BEGIN", ln):
                heading = " ".join(ln.split())
        if not cols:
            bad += 1
            continue
        eng = Engine(len(cols))
        for r in rows:
            if STOP.match(r[3]):
                continue
            eng.feed(r, r[3], [v or 0 for v in r[4]])
        eng.finish()
        part = _emit(doc, rows, cols, kind, ocr_pages, eng, store=lambda r: bool(re.match(r"^(SUB-?TOTAL|TOTAL)", r[3])) or _is_total(r[3]))
        # Some FY27 expenditure pages carry the book's own heading "APPROVED REVENUE BY SOURCE, TYPE AND DETAIL". Rows after the
        # fund's "TOTAL REVENUES ..." line are expenditure rows, so file them as such (the heading text is left untouched in snippets).
        cut = min((r[1] for r in rows if re.match(r"(?i)^total revenues", r[3])), default=None) if kind == "fund_revenue" else None
        for f in part:
            f["section"] = fund
            if f["is_total_row"] and not f["row_name"].upper().startswith("SUB"):
                f["entity"] = fund
            if cut is not None and f["char_start"] > cut:
                f["table_kind"] = "fund_expenditure"
        figs += part
    return figs, {"fund_page_groups": len(groups), "fund_page_groups_header_unparsed": bad}


HEADERISH = re.compile(r"(?i)Approved Budget|FUND BUDGET|FISCAL YEAR|comparative amounts|\bFY\s*20\d\d|^\s*(ACTUAL|APPROVED|PROPOSED|PROJECTED|BEGIN|ESTIMATED)\b")
ACCT_FUND = re.compile(r"(?i)^\s*fund\s+(\d{2,3})\s*[-\u2013:]*\s*(.+?)\s*$")
ACCT_ROW = re.compile(r"^\s*(\d{5,6})\s*([A-Za-z(&].*)$")
ACCT_TOT = re.compile(r"(?i)^\s*(sub\s*-?\s*total|total)\b(.*)$")
ACCT_STAGE = {"actual": "actual", "budget": "beginning_budget", "recommended": "proposed", "approved": "approved"}
ACCT_HDR = re.compile(r"(?:FY\s*)?(20\d\d)")


def parse_account_pages(doc, pages, offs, ocr_pages):
    """FY27-style account-level department pages: 'Fund 112 - NAME' / '1120 DEPT' / 5 columns (FY24 actual, FY25 actual, FY26 budget,
    FY27 recommended, FY27 approved) / '511100 SALARIES  412,836 ...'. Blank cells stay blank (columns are assigned by x position).
    Every row is confirmed only if the page's own SUBTOTAL / TOTAL lines re-add (same Engine as the fund pages)."""
    YR = re.compile(r"(?<!\d)(20[23]\d)(?!\d)")
    groups, cur, pageinfo = [], None, {}
    for i, pg in enumerate(pages):
        lines = pg.split("\n")
        if sum(1 for ln in lines if ACCT_ROW.match(ln)) < 3:
            continue
        fund = dept = None
        hdr_i = None
        for k, ln in enumerate(lines[:90]):
            m = ACCT_FUND.match(ln)
            if m and not fund and len(YR.findall(ln)) < 2:
                fund = (str(int(m.group(1))).zfill(3), re.sub(r"\s+", " ", m.group(2)).upper())
                continue
            if len(YR.findall(ln)) == 5:
                hdr_i = k
                break
        if not fund or hdr_i is None:
            continue
        hl = lines[hdr_i]
        first_year = YR.search(hl).start()
        pre = re.sub(r"(?i)\b(actual|budget|recommended|approved|fy)\b", " ", hl[:first_year]).strip()
        if pre:
            dept = re.sub(r"\s+", " ", pre).upper()
        else:
            for ln in lines[max(0, hdr_i - 12):hdr_i]:
                if re.match(r"^\s*[0O]?\d{3,4}\b", ln) and not ACCT_ROW.match(ln) and not ACCT_FUND.match(ln):
                    dept = re.sub(r"\s+", " ", ln.strip()).upper()
        years = [int(x) for x in YR.findall(hl)]
        stage_text = " ".join(lines[hdr_i:hdr_i + 3]).lower()
        words = [w for w in re.findall(r"[a-z]+", stage_text) if w in ACCT_STAGE]
        stages = [ACCT_STAGE[w] for w in words[:5]] if len(words) >= 5 else ["actual", "actual", "beginning_budget", "proposed", "approved"]
        ends = [m2.end() for m2 in YR.finditer(hl)]
        code = re.match(r"[0O]?(\d{3,4})", dept or "")
        key = (fund[0], code.group(1) if code else dept)
        pageinfo[i] = (hdr_i, dept)
        if cur and cur[0] == key and cur[3][-1] == i - 1:
            cur[3].append(i)
        else:
            cur = (key, list(zip(years, stages)), ends, [i], fund)
            groups.append(cur)
    figs, n_rows = [], 0
    for (fkey, dcode), cols, ends, idxs, fund in groups:
        n = len(cols)
        rows, prev_c = [], None
        for i in idxs:
            pl = list(lines_with_offsets(pages[i], offs[i]))
            cen = page_centers([ln for _, ln in pl], n, ends, prev_c)
            prev_c = cen or prev_c
            hdr_i, dept = pageinfo[i]
            lineno = -1
            for off, ln in pl:
                lineno += 1
                if lineno <= hdr_i:
                    continue
                if not cen or re.search(r"Approved Budget", ln) or not ln.strip():
                    continue
                if re.search(r"(?i)^\s*(actual|account)", ln) and not ACCT_ROW.match(ln):
                    continue
                m = ACCT_ROW.match(ln)
                t = ACCT_TOT.match(ln)
                if not (m or t):
                    continue
                pc = row_cells(ln, n, cen, cen[0] - 14)
                if not pc:
                    continue
                name = pc[0]
                if t and not m:
                    name = re.sub(r"(?i)^sub\s*-?\s*total", "SUBTOTAL", name)
                    name = re.sub(r"(?i)^total", "TOTAL", name)
                    name = name[:9].upper() + name[9:] if name.startswith("SUBTOTAL") else name[:5].upper() + name[5:]
                rows.append((i + 1, off, ln, name, pc[1], dept))
        if not rows:
            continue
        eng = Engine(n)
        for r in rows:
            eng.feed(r, r[3], [v or 0 for v in r[4]])
        eng.finish()
        part = _emit(doc, rows, cols, "fund_expenditure", ocr_pages, eng, store=lambda r: True)
        label = f"Fund {fund[0]} - {fund[1]}"
        for f in part:
            f["section"] = label
            f["entity"] = dept or label
            f["is_total_row"] = 1 if _is_total(f["row_name"]) or f["row_name"].startswith("SUBTOTAL") else 0
        n_rows += len(rows)
        figs += part
    return figs, {"account_page_groups": len(groups), "account_rows": n_rows}


def parse_function_summary(doc, i, pg, off0, ocr_pages):
    lines = list(lines_with_offsets(pg, off0))
    hdr, cols = [], None
    for off, ln in lines:
        hdr.append(ln)
        if re.search(r"FY\s*20\d\d", ln):
            cols = header_columns(hdr[-3:]) or header_columns(hdr[-2:])
            if cols:
                break
    if not cols or len(cols) < 3:
        return None
    n, rows, section = len(cols), [], None
    seen_hdr = False
    for off, ln in lines:
        if not seen_hdr:
            seen_hdr = ln is not None and re.search(r"FY\s*20\d\d", ln) is not None
            continue
        pr = prow(ln, n)
        if pr:
            rows.append((i + 1, off, ln, pr[0], [cents(t) for t in pr[1]], section))
        elif re.match(r"^\s*(SOURCES OF FUNDS|USE OF FUNDS)", ln, re.I):
            section = " ".join(ln.split()).rstrip(":")
    kept = []
    for r in rows:
        if STOP.match(r[3]):
            break
        kept.append(r)
    eng = Engine(n)
    for r in kept:
        eng.feed(r, r[3], r[4])
    eng.finish()
    figs = _emit(doc, kept, cols, "summary_by_function", ocr_pages, eng, store=lambda r: True)
    for f in figs:
        f["section"] = f["entity"] if False else None
    # section = the 'SOURCES OF FUNDS' / 'USE OF FUNDS' heading each row sits under
    sec = {}
    for r in kept:
        sec[r[1]] = r[5]
    for f in figs:
        f["section"] = sec.get(f["char_start"])
        f["entity"] = f["row_name"]
    return figs


def _fund_type_header(lines):
    for off, ln in lines:
        toks = [(m.start(), m.end(), m.group(0)) for m in re.finditer(r"\S+", ln)]
        if toks and toks[-1][2].upper() == "TOTAL" and sum(1 for t in toks if t[2].upper() in ("FUND", "FUNDS")) >= 5:
            return [(a + b) / 2 for a, b, _ in toks]
    return None


def parse_fund_type_matrix(doc, i, pg, off0, ocr_pages, fy):
    """Budget summary by fund type: 6 fund-type columns + TOTAL. Column right edges are taken from the rows that print all seven
    cells; every other cell is assigned to the nearest column. Every row must satisfy sum(fund-type columns) == TOTAL column and every
    column must re-add down the page, otherwise the figures stay unconfirmed."""
    lines = list(lines_with_offsets(pg, off0))
    raw, section, started = [], None, False
    for off, ln in lines:
        if re.match(r"^\s*SOURCES OF FUNDS", ln):
            started = True
        if not started:
            continue
        m0 = re.search(r"\s{2,}(?=[\$\(\-\d])", ln)
        if m0 is None:
            if re.match(r"^\s*(SOURCES OF FUNDS|USE OF FUNDS)", ln, re.I):
                section = " ".join(ln.split()).rstrip(":")
            continue
        name = ln[:m0.start()].strip()
        cells = [(m0.start() + m.end(), m.group(0)) for m in re.finditer(r"\(?-?[\d,]*\d\)?", ln[m0.start():])]
        if name and cells and not re.search(r"\d", name[:1]):
            raw.append((off, ln, name, cells, section))
    full = [r for r in raw if len(r[3]) == 7]
    if len(full) < 3:
        return None
    edges = [sorted(r[3][k][0] for r in full)[len(full) // 2] for k in range(7)]
    rows = []
    for off, ln, name, cells, sec in raw:
        vals, ok = [None] * 7, True
        for end, t in cells:
            k = min(range(7), key=lambda j: abs(edges[j] - end))
            if vals[k] is not None:
                ok = False
            vals[k] = cents(t)
        if ok:
            rows.append((i + 1, off, ln, name, vals, sec))
    kept = []
    for r in rows:
        if STOP.match(r[3]):
            break
        kept.append(r)
    eng = Engine(7)
    for r in kept:
        eng.feed(r, r[3], [v or 0 for v in r[4]])
    eng.finish()
    figs = []
    for r in kept:
        page, off, ln, name, vals, sec = r
        verdict = eng.verdict.get(id(r), [None] * 7)
        row_sum_ok = sum(v or 0 for v in vals[:6]) == (vals[6] or 0)
        for ci, v in enumerate(vals):
            if v is None:
                continue
            f = _fig(doc, page, "summary_by_fund_type", sec, name, name, fy, "approved", FUND_TYPES[ci], f"FY {fy} approved - {FUND_TYPES[ci]}", v,
                     1 if _is_total(name) else 0, off, ln, page in ocr_pages)
            if verdict[ci]:
                f["reasons"].append(verdict[ci])
            if not row_sum_ok:
                f["reasons"].append("fund_type_columns_do_not_add_to_total_column")
            figs.append(f)
    return figs


PIE = re.compile(r"(?P<kind>SOURCES|USES) OF FUNDS\s+ALL FUNDS", re.I)


def parse_pie_table(doc, i, pg, off0, ocr_pages):
    """'Where the money comes from / goes' page: the amounts printed beside the pie chart (all funds, approved year)."""
    head = " ".join(pg[:900].split())
    m = re.search(r"FISCAL\s*YEAR\s*(20\d\d)\s*(?:FINANCIAL\s*)?(SOURCES|USES)\s*(?:OF\s*FUNDS)?\s*ALL\s*FUNDS", head, re.I)
    if not m:
        return None
    fy, kind = int(m.group(1)), "sources_of_funds" if m.group(2).upper() == "SOURCES" else "uses_of_funds"
    rows = []
    for off, ln in lines_with_offsets(pg, off0):
        mm = re.match(r"^\s*(?P<name>[A-Za-z][A-Za-z &/,\-\.\(\)']*?[A-Za-z\)])\s+\$?\s*(?P<amt>\(?[\d,]{4,}\)?)(?:\s|$)", ln)
        if mm and not re.match(r"(?i)^(FISCAL YEAR|FY)\b", mm.group("name")):
            rows.append((i + 1, off, ln[: mm.end()].rstrip(), mm.group("name").strip(), [cents(mm.group("amt"))], None))
    if len(rows) < 4:
        return None
    eng = Engine(1)
    for r in rows:
        if re.match(r"(?i)^sub-?total", r[3]):
            eng.feed(r, "SUB-TOTAL", r[4])
        else:
            eng.feed(r, r[3], r[4])
    eng.finish()
    figs = _emit(doc, rows, [(fy, "approved")], kind, ocr_pages, eng, store=lambda r: True)
    for f in figs:
        f["section"] = "ALL FUNDS"
        f["entity"] = f["row_name"]
    return figs


def parse_document(doc, pages, ocr_pages=frozenset()):
    """pages: virtual pages (text layer, or OCR layout text where a page has none). -> (figures, stats)"""
    text = "\f".join(pages)
    offs = page_offsets(text)
    fy = doc["fiscal_year"]
    figs, stats = [], {"pages": len(pages), "ocr_pages_used": len(ocr_pages), "function_summary": 0, "fund_type_matrix": 0, "pie_tables": 0}
    for i, pg in enumerate(pages):
        head = " ".join(pg[:1200].split())
        if "TOTAL FINANCIAL SOURCES" in pg and "TOTAL FINANCIAL USES" in pg:
            r = parse_fund_type_matrix(doc, i, pg, offs[i], ocr_pages, fy)
            if r is not None:
                figs += r; stats["fund_type_matrix"] += 1
                continue
            r = parse_function_summary(doc, i, pg, offs[i], ocr_pages)
            if r is not None:
                figs += r; stats["function_summary"] += 1
            continue
        r = parse_pie_table(doc, i, pg, offs[i], ocr_pages) if re.search(r"(SOURCES|USES)\s*(OF\s*FUNDS)?\s*ALL\s*FUNDS", head, re.I) else None
        if r is not None:
            figs += r; stats["pie_tables"] += 1
    ff, fs = parse_fund_pages(doc, pages, offs, ocr_pages)
    figs += ff
    stats.update(fs)
    af, ast = parse_account_pages(doc, pages, offs, ocr_pages)
    figs += af
    stats.update(ast)
    for f in figs:
        if text[f["char_start"]:f["char_end"]] != f["snippet"]:
            f["reasons"].append("snippet_not_verbatim_at_offsets")
        f["status"] = "unconfirmed" if f["reasons"] else "confirmed"
        f.pop("_tok", None)
    return figs, stats
