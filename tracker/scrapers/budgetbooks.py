"""Budget-book PDFs linked from myescambia.com/our-services/budget: record every link, download + extract text for
books whose fiscal year >= min_fy. Re-download only when the server's size/ETag/Last-Modified changed."""
import html as htmlmod, logging, re
from pathlib import Path
from urllib.parse import urljoin, urlparse, unquote

from .. import config, pdf
from ..db import upsert
from ..util import now_iso, sha256_bytes

log = logging.getLogger("tracker.budgetbooks")
LINK = re.compile(r'href="([^"]+?\.pdf[^"]*)"', re.I)


def classify(url: str):
    """Return (fiscal_year_end or None, status). Parsed from the file name only; ambiguous names get None."""
    name = unquote(urlparse(url).path.rsplit("/", 1)[-1]).lower()
    fy = None
    m = re.search(r"(?:fy)?[-_ ]?(20\d\d)[-_](20\d\d)", name)
    if m:
        fy = int(m.group(2))
    else:
        m = re.search(r"(?:fy)?[-_ ]?(\d\d)[-_](\d\d)(?!\d)", name)
        if m and int(m.group(2)) == int(m.group(1)) + 1:
            fy = 2000 + int(m.group(2))
        else:
            m = re.search(r"fy[-_]?(\d\d)(?!\d)", name)
            if m:
                fy = 2000 + int(m.group(1))  # single-year "fyNN" names: treated as the ending year; best-effort
    if "community-partner" in name or "outside-agency" in name or "community_partner" in name:
        status = "community_partners"
    elif "adopted" in name:
        status = "adopted"
    elif "proposed" in name:
        status = "proposed"
    elif "final" in name and "budget" in name:
        status = "adopted"
    else:
        status = "other"
    return fy, status


def run(con, http, run_, opts, data_dir: Path):
    min_fy = opts.get("budget_min_fy", 2024)
    page = http.get(config.BUDGET_PAGE)
    if page.status_code != 200:
        run_.error("budget page", f"HTTP {page.status_code}")
        return
    seen = {}
    for href in LINK.findall(page.text):
        u = urljoin(config.BUDGET_PAGE, htmlmod.unescape(href))
        key = urlparse(u).path
        seen.setdefault(key, u)  # keep first (Status=Master variants share a path)
    run_.count("budget_page_pdf_links", len(seen))
    ts = now_iso()
    for key, u in seen.items():
        fy, status = classify(u)
        name = unquote(key.rsplit("/", 1)[-1])
        existing = con.execute("SELECT id, local_path, size_bytes, content_hash FROM documents WHERE source_system='myescambia' "
                               "AND jurisdiction='escambia' AND source_key=?", (key,)).fetchone()
        vals = {"doc_type": "budget_book", "title": name, "url": u, "portal_url": config.BUDGET_PAGE, "fiscal_year": fy,
                "doc_status": status, "retrieved_at": ts, "content_hash": sha256_bytes(u.encode())}
        wanted = fy is not None and fy >= min_fy and "msbu" not in name
        if wanted:
            try:
                head = http.request("HEAD", u, allow_redirects=True)
                size = int(head.headers.get("Content-Length") or 0)
                changed = (existing is None or not existing["local_path"] or
                           (size and existing["size_bytes"] and size != existing["size_bytes"]))
                if changed:
                    rel = f"files/budget/escambia/{re.sub(r'[^A-Za-z0-9._-]', '_', name)}"
                    sha, n, mime = http.download(u, data_dir / rel, max_bytes=opts.get("max_budget_mb", 250) * 1_000_000)
                    text = pdf.pdf_text(data_dir / rel)
                    vals.update(local_path=rel, sha256=sha, size_bytes=n, mime_type=mime, content_hash=sha,
                                extracted_text=text, text_extracted_at=ts if text is not None else None,
                                page_count=pdf.page_count(text))
                    run_.count("budget_books_downloaded")
            except Exception as e:
                run_.error(f"budget book {u}", e)
        _, st = upsert(con, "documents", {"source_system": "myescambia", "jurisdiction": "escambia", "source_key": key}, vals)
        run_.count(f"budget_docs_{st}")
        con.commit()


# ------------------------------------------------------------------ City of Pensacola (CivicPlus Archive Center, AMID=36)
ARCHIVE_ITEM = re.compile(r'<a[^>]+href="[^"]*Archive\.aspx\?ADID=(\d+)"[^>]*>(.*?)</a>', re.S | re.I)


def classify_pensacola(title: str):
    m = re.search(r"FY\s*(20\d\d)", title)
    fy = int(m.group(1)) if m else None
    low = title.lower()
    if "in brief" in low:
        return fy, "in_brief"
    if "approved budget" in low:
        return fy, "approved"
    return fy, "other"


def _store_pdf(con, http, run_, opts, data_dir, *, key, url, title, portal, fy, status, jurisdiction, system, subdir, ts, doc_type="budget_book"):
    existing = con.execute("SELECT id, local_path, size_bytes FROM documents WHERE source_system=? AND jurisdiction=? AND source_key=?",
                           (system, jurisdiction, key)).fetchone()
    vals = {"doc_type": doc_type, "title": title, "url": url, "portal_url": portal, "fiscal_year": fy, "doc_status": status,
            "retrieved_at": ts, "content_hash": sha256_bytes(url.encode())}
    changed = existing is None or not existing["local_path"]
    if not changed:
        try:  # cheap re-check: only re-download when the server reports a different size
            size = int(http.request("HEAD", url, allow_redirects=True).headers.get("Content-Length") or 0)
            changed = bool(size and existing["size_bytes"] and size != existing["size_bytes"])
        except Exception:
            pass
    if changed:
        try:
            safe = re.sub(r"[^A-Za-z0-9._-]", "_", key)
            rel = f"files/budget/{subdir}/{safe}.pdf"
            sha, n, mime = http.download(url, data_dir / rel, max_bytes=opts.get("max_budget_mb", 250) * 1_000_000)
            text = pdf.pdf_text(data_dir / rel)
            vals.update(local_path=rel, sha256=sha, size_bytes=n, mime_type=mime, content_hash=sha, extracted_text=text,
                        text_extracted_at=ts if text is not None else None, page_count=pdf.page_count(text))
            run_.count("pensacola_budget_pdfs_downloaded")
        except Exception as e:
            run_.error(f"pensacola budget pdf {url}", e)
    _, st = upsert(con, "documents", {"source_system": system, "jurisdiction": jurisdiction, "source_key": key}, vals)
    run_.count(f"pensacola_budget_docs_{st}")
    con.commit()


def run_pensacola(con, http, run_, opts, data_dir: Path):
    """Approved budget books + Budgets-in-Brief (FY >= budget_min_fy) from the city's Archive Center, plus the Annual Revenue
    Statements by Fund PDF. Every document keeps its source URL and sha256."""
    min_fy = opts.get("budget_min_fy", 2024)
    page = http.get(config.PENSACOLA_BUDGET_ARCHIVE)
    if page.status_code != 200:
        run_.error("pensacola budget archive", f"HTTP {page.status_code}")
        return
    ts = now_iso()
    items = {}
    for adid, inner in ARCHIVE_ITEM.findall(page.text):
        title = " ".join(re.sub(r"<[^>]+>", " ", htmlmod.unescape(inner)).split())
        items.setdefault(adid, title)
    run_.count("pensacola_archive_items", len(items))
    for adid, title in items.items():
        fy, status = classify_pensacola(title)
        if fy is None or fy < min_fy or status == "other":
            continue
        _store_pdf(con, http, run_, opts, data_dir, key=f"ADID:{adid}", url=config.PENSACOLA_VIEWFILE.format(adid=adid), title=title,
                   portal=config.PENSACOLA_BUDGET_ARCHIVE, fy=fy, status=status, jurisdiction="pensacola", system="cityofpensacola",
                   subdir="pensacola", ts=ts)
    _store_pdf(con, http, run_, opts, data_dir, key="DocumentCenter:7284", url=config.PENSACOLA_REVENUE_STATEMENT,
               title="Annual Revenue Statements by Fund", portal="https://www.cityofpensacola.com/128/Financial-Services", fy=None,
               status="revenue_statement", jurisdiction="pensacola", system="cityofpensacola", subdir="pensacola", ts=ts)
