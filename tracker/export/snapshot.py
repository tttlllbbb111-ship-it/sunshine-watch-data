"""Export a compact, app-ready snapshot (JSON shards) from civic.db for the Florida Watch app.

Facts only: vote, member, date, $ amount, source link. No labels / flags / scores.
Layout (one shard set per jurisdiction, so adding a county or city is just another entry in index.json):
  index.json                      jurisdictions + counts + generated_at + schema version
  <jur>.votes.json                members, meetings, votes (with per-member positions) and proof links
  <jur>.budget.json               OpenGov budget entries (+ prior-year pairing) and budget-book figures
Only rows with status 'confirmed' are exported (unconfirmed / needs_review rows stay in the DB).
"""
import argparse, glob, gzip, json, os, re, sqlite3, datetime

SCHEMA = 1
# Same person printed with two spellings in different sources (seed page vs. minutes). Maps duplicate member id -> canonical id by name_key.
ALIASES = {'stevestroberger': 'stevenstroberger', 'mikekohler': 'michaelkohler'}
POS = {'yes': 'y', 'no': 'n', 'abstain': 'a', 'absent': 'x'}


def _conn(db):
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    return c


def _jurisdictions(c):
    names = {'escambia': ('Escambia County', 'county'), 'pensacola': ('City of Pensacola', 'city')}
    out = []
    for r in c.execute("select distinct jurisdiction from bodies order by 1"):
        j = r[0]
        n, k = names.get(j, (j.title(), 'other'))
        out.append({'id': j, 'name': n, 'kind': k})
    return out


def _trim(s, n):
    if not s:
        return None
    s = re.sub(r'\s+', ' ', s).strip()
    return s if len(s) <= n else s[:n - 1].rstrip() + '…'


class Interner:
    def __init__(self):
        self.items, self.ix = [], {}

    def __call__(self, v):
        if v is None:
            return None
        if v not in self.ix:
            self.ix[v] = len(self.items)
            self.items.append(v)
        return self.ix[v]


def export_votes(c, jur):
    members = {}  # canonical member id -> dict
    canon = {}
    for m in c.execute("select id,full_name,name_key from members where jurisdiction=?", (jur,)):
        canon[m['id']] = m['id']
    keyid = {m['name_key']: m['id'] for m in c.execute("select id,name_key from members where jurisdiction=?", (jur,))}
    for dup, tgt in ALIASES.items():
        if dup in keyid and tgt in keyid:
            canon[keyid[dup]] = keyid[tgt]
    mrow = {m['id']: m for m in c.execute("select * from members where jurisdiction=?", (jur,))}
    terms = {}
    for t in c.execute("select * from member_terms where jurisdiction=? and basis='seed_research'", (jur,)):
        terms.setdefault(canon.get(t['member_id'], t['member_id']), []).append(t)

    meetings, mix = [], {}

    def meeting_ix(mid):
        if mid not in mix:
            r = c.execute("select m.meeting_date,b.name body,m.title,m.portal_url from meetings m join bodies b on b.id=m.body_id where m.id=?", (mid,)).fetchone()
            mix[mid] = len(meetings)
            meetings.append([r['meeting_date'], r['body'], _trim(r['title'], 120), r['portal_url']])
        return mix[mid]

    used = set()
    votes = []
    matched = set()
    ev_rows = c.execute("select * from extracted_votes where jurisdiction=? and status='confirmed' order by meeting_id, document_id, seq", (jur,)).fetchall()
    emv = {}
    for r in c.execute("""select e.* from extracted_member_votes e join extracted_votes v on v.id=e.extracted_vote_id
                          where v.jurisdiction=? and v.status='confirmed'""", (jur,)):
        emv.setdefault(r['extracted_vote_id'], []).append(r)
    for e in ev_rows:
        if e['structured_vote_id']:
            matched.add(e['structured_vote_id'])
        pos = []
        for r in emv.get(e['id'], []):
            if r['member_id'] is None:
                continue
            mid = canon.get(r['member_id'], r['member_id'])
            used.add(mid)
            pos.append([mid, POS.get(r['position'], 'o')])
        link2 = None
        if e['structured_vote_id']:
            link2 = c.execute("select a.portal_url from votes v join agenda_items a on a.id=v.agenda_item_id where v.id=?", (e['structured_vote_id'],)).fetchone()[0]
        votes.append({'m': meeting_ix(e['meeting_id']), 's': 'minutes', 't': _trim(e['item_text'], 260),
                      'mo': _trim(e['motion_text'], 300), 'by': e['moved_by_raw'], 'sc': e['seconded_by_raw'],
                      'r': e['result_raw'], 'ds': _trim(e['disposition_raw'], 160), 'y': e['stated_yes'], 'n': e['stated_no'],
                      'p': e['page'], 'u': e['source_url'], 'u2': link2, 'pos': pos})
    for v in c.execute("""select v.*, a.title atitle, a.item_number, a.portal_url aurl, a.file_number
                          from votes v join agenda_items a on a.id=v.agenda_item_id join meetings m on m.id=v.meeting_id
                          where m.jurisdiction=? order by v.meeting_id, a.sort_order, v.seq""", (jur,)):
        if v['id'] in matched:
            continue
        pos = []
        for r in c.execute("select member_id,position,position_raw from member_votes where vote_id=?", (v['id'],)):
            if r['member_id'] is None:
                continue
            mid = canon.get(r['member_id'], r['member_id'])
            used.add(mid)
            pos.append([mid, POS.get(r['position'], 'o')])
        if not pos and not (v['yes_count'] or v['no_count']):
            continue  # placeholder record with no tally and no member positions: nothing to show
        rr = v['result_raw']
        if rr and rr.startswith('passFail='):  # CivicClerk numeric code: 1 = pass; 0 / -1 carry no stated result
            rr = 'Pass' if rr == 'passFail=1' else None
        votes.append({'m': meeting_ix(v['meeting_id']), 's': 'record', 't': _trim((v['item_number'] + ' ' if v['item_number'] else '') + (v['atitle'] or ''), 260),
                      'mo': _trim(v['motion_text'], 300), 'by': v['moved_by'], 'sc': v['seconded_by'], 'r': rr, 'ds': None,
                      'y': v['yes_count'], 'n': v['no_count'], 'p': None, 'u': v['aurl'] or meetings[mix[v['meeting_id']]][3],
                      'u2': None, 'pos': pos})
    # members list: those who voted + those with a seeded term page
    ids = sorted(set(used) | set(terms))
    ids = [i for i in ids if i == canon.get(i, i) and i in mrow]
    mout, mmap = [], {}
    for i in ids:
        t = terms.get(i, [])
        t = sorted(t, key=lambda x: (x['term_end'] or '9999'))
        mmap[i] = len(mout)
        mout.append({'name': mrow[i]['full_name'], 'district': (t[-1]['district'] if t else None),
                     'role': (t[-1]['role'] if t else None), 'end': (t[-1]['term_end'] if t else None), 'src': (t[-1]['source_url'] if t else None)})
    for v in votes:
        v['pos'] = [[mmap[a], b] for a, b in v['pos'] if a in mmap]
        v['d'] = meetings[v['m']][0]
        for k in [k for k, x in v.items() if x is None or x == []]:
            if k not in ('pos',):
                del v[k]
    # newest first
    votes.sort(key=lambda v: v['d'] or '', reverse=True)
    return {'members': mout, 'meetings': meetings, 'votes': votes}


def _pg(url):
    m = re.search(r'#page=(\d+)', url or '')
    return int(m.group(1)) if m else None


def _parent_map(jur):
    """node id -> parent node id, from the saved OpenGov 'select' responses (subamounts = {parent: {child: amounts}})."""
    pm = {}
    sub = {'escambia': 'escambiacountyfl', 'pensacola': 'pensacolafl'}.get(jur)
    base = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), 'data', 'raw', 'opengov')
    for f in glob.glob(os.path.join(base, '%s_select_*.json.gz' % sub)):
        with gzip.open(f, 'rt') as fh:
            r = json.load(fh)
        for parent, kids in (r.get('subamounts') or {}).items():
            for kid in kids:
                pm.setdefault(kid, parent)
    return pm


def export_budget(c, jur):
    src = Interner()
    yoy = {}
    for y in c.execute("select * from budget_yoy where jurisdiction=? and basis='opengov'", (jur,)):
        yoy[y['current_ref']] = y
    pmap = _parent_map(jur)
    rows, where, pend = [], {}, []
    for e in c.execute("""select * from budget_entries where jurisdiction=? order by fiscal_year, stage, account_type, tree, node_level, path, id""", (jur,)):
        y = yoy.get('budget_entries:%d' % e['id'])
        # row layout: [fy, stage, acct, tree, level, path, cents, srcIdx, priorFy, priorCents, priorSrcIdx, ownId, parentId]
        r = [e['fiscal_year'], e['stage'], e['account_type'][0], e['tree'], e['node_level'], e['path'], e['amount_cents'], src(e['source_url'])]
        r += [y['prior_fiscal_year'], y['prior_amount_cents'], src(y['prior_url'])] if y else [None, None, None]
        m = re.match(r'dataset:(\S+) node:(\S+)', e['source_ref'])
        ds, nid = (m.group(1), m.group(2)) if m else (None, None)
        own = len(rows)
        r.append(own)
        r.append(None)
        if nid:
            where[(e['fiscal_year'], e['stage'], e['account_type'], e['tree'], ds, nid)] = own
            pend.append((own, (e['fiscal_year'], e['stage'], e['account_type'], e['tree'], ds), nid))
        rows.append(r)
    for own, k, nid in pend:
        pn = pmap.get(nid)
        if pn is None:
            continue
        pid = where.get(k + (pn,))
        rows[own][12] = pid if pid is not None else -1   # -1: the source says the parent exists but it is not a loaded line (treat as top level)
    docs, dix = [], {}
    figs = []
    byfig = {}
    for y in c.execute("select * from budget_yoy where jurisdiction=? and basis='budget_book'", (jur,)):
        if y['current_ref'].startswith('budget_book_figures:'):
            byfig[int(y['current_ref'].split(':')[1])] = y
    for f in c.execute("""select f.*, d.title dtitle, d.fiscal_year dfy, d.doc_status, d.url durl, d.page_count
                          from budget_book_figures f join documents d on d.id=f.document_id
                          where f.jurisdiction=? and f.status='confirmed' order by f.document_id, f.page, f.id""", (jur,)):
        if f['document_id'] not in dix:
            dix[f['document_id']] = len(docs)
            docs.append([f['dtitle'], f['dfy'], f['doc_status'], f['durl'], f['page_count']])
        name = f['row_name']
        if f['entity'] and f['entity'] != f['row_name']:
            name = f['entity'] + ' / ' + f['row_name']
        r = [dix[f['document_id']], f['page'], f['table_kind'], name, f['fiscal_year'], f['stage'], f['amount_cents'], f['column_header']]
        y = byfig.get(f['id'])
        if y:
            r += [y['prior_fiscal_year'], y['prior_amount_cents']]
        figs.append(r)
    return {'sources': src.items, 'entries': rows, 'docs': docs, 'figures': figs}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--db', default='data/civic.db')
    ap.add_argument('--out', required=True)
    a = ap.parse_args(argv)
    os.makedirs(a.out, exist_ok=True)
    c = _conn(a.db)
    idx = {'schema': SCHEMA, 'generated_at': datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'), 'jurisdictions': []}
    for j in _jurisdictions(c):
        v = export_votes(c, j['id'])
        b = export_budget(c, j['id'])
        for name, obj in (('votes', v), ('budget', b)):
            with open(os.path.join(a.out, '%s.%s.json' % (j['id'], name)), 'w') as fh:
                json.dump(obj, fh, separators=(',', ':'), ensure_ascii=False)
        j['counts'] = {'members': len(v['members']), 'meetings': len(v['meetings']), 'votes': len(v['votes']),
                       'entries': len(b['entries']), 'figures': len(b['figures'])}
        dates = [x['d'] for x in v['votes'] if x.get('d')]
        j['vote_range'] = [min(dates), max(dates)] if dates else None
        j['budget_years'] = sorted({r[0] for r in b['entries']} | {r[4] for r in b['figures']})
        idx['jurisdictions'].append(j)
    with open(os.path.join(a.out, 'index.json'), 'w') as fh:
        json.dump(idx, fh, indent=1)
    # Metro needs static require() paths, so write the registry the app imports (one line per jurisdiction).
    lines = ["// GENERATED by tracker/export/snapshot.py - do not edit.", "/* eslint-disable */",
             "export const SHARDS: Record<string, { votes: () => any; budget: () => any }> = {"]
    for j in idx['jurisdictions']:
        lines.append("  %s: { votes: () => require('./snapshot/%s.votes.json'), budget: () => require('./snapshot/%s.budget.json') }," % (json.dumps(j['id']), j['id'], j['id']))
    lines += ["};", "export const INDEX: any = require('./snapshot/index.json');", ""]
    with open(os.path.join(a.out, 'registry.ts'), 'w') as fh:
        fh.write("\n".join(lines))
    print(json.dumps({j['id']: j['counts'] for j in idx['jurisdictions']}))


if __name__ == '__main__':
    main()
