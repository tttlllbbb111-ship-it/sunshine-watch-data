"""OCR for budget-book pages whose tables are embedded as pictures (the City of Pensacola FY2027 book pastes spreadsheet screenshots).
Deterministic local engine (RapidOCR / ONNX), no network, no LLM. The OCR words are laid out as fixed-width text (x position -> column)
so the same table parsers that read pdftotext -layout can read it. Output is cached in document_ocr_pages. Figures read from
OCR text are marked text_source='ocr' and are only 'confirmed' when the printed totals re-add exactly."""
import hashlib, re, shutil, subprocess, tempfile
from pathlib import Path

from ..util import now_iso

DPI = 200
CHARS = 210           # characters across the page width in the reconstructed layout
_engine = None


def available() -> bool:
    try:
        import rapidocr_onnxruntime  # noqa: F401
        return bool(shutil.which("pdftoppm"))
    except Exception:
        return False


def _eng():
    global _engine
    if _engine is None:
        from rapidocr_onnxruntime import RapidOCR
        _engine = RapidOCR()
    return _engine


NUMTOK = re.compile(r"^[\$\(\-]*\d[\d,\.]*\)?%?$")


def layout_text(boxes, width):
    """boxes: [(x0, y0, x1, y1, text)] -> fixed-width text, one line per visual row."""
    if not boxes:
        return ""
    cw = width / CHARS
    hs = sorted(b[3] - b[1] for b in boxes)
    tol = 0.55 * hs[len(hs) // 2]
    rows = []
    for b in sorted(boxes, key=lambda b: (b[1] + b[3]) / 2):
        yc = (b[1] + b[3]) / 2
        if rows and abs(rows[-1]["y"] - yc) <= tol:
            rows[-1]["b"].append(b)
            rows[-1]["y"] = (rows[-1]["y"] * (len(rows[-1]["b"]) - 1) + yc) / len(rows[-1]["b"])
        else:
            rows.append({"y": yc, "b": [b], "h": b[3] - b[1]})
    # a label-only row directly above/below a number-only row is one printed row split by the OCR
    merged = []
    for r in rows:
        txt = " ".join(b[4] for b in r["b"])
        has_num = any(NUMTOK.match(b[4].replace(" ", "")) for b in r["b"])
        has_lab = any(re.search(r"[A-Za-z]{3}", b[4]) for b in r["b"])
        r["num_only"], r["lab_only"] = has_num and not has_lab, has_lab and not has_num
        if merged and abs(merged[-1]["y"] - r["y"]) < 1.3 * r["h"] and (
                (merged[-1]["lab_only"] and r["num_only"]) or (merged[-1]["num_only"] and r["lab_only"])):
            merged[-1]["b"] += r["b"]
            merged[-1]["lab_only"] = merged[-1]["num_only"] = False
        else:
            merged.append(r)
    out = []
    for r in merged:
        line = ""
        for b in sorted(r["b"], key=lambda b: b[0]):
            t = b[4].strip()
            if NUMTOK.match(t.replace(" ", "")):
                t = t.replace(" ", "")
                pos = int(b[2] / cw) - len(t)       # numbers are right-aligned
            else:
                pos = int(b[0] / cw)
            pos = max(pos, len(line) + (1 if line else 0))
            line += " " * (pos - len(line)) + t
        out.append(line.rstrip())
    return "\n".join(out)


def ocr_png(path: Path) -> str:
    from PIL import Image
    w = Image.open(path).size[0]
    res, _ = _eng()(str(path))
    boxes = [(min(p[0] for p in bx), min(p[1] for p in bx), max(p[0] for p in bx), max(p[1] for p in bx), tx) for bx, tx, _c in (res or [])]
    return layout_text(boxes, w)


def picture_pages(pdf_path: Path):
    """1-based pages that carry a raster picture (pdfimages -list); small logos are ignored by the caller via the text test."""
    exe = shutil.which("pdfimages")
    out = subprocess.run([exe, "-list", str(pdf_path)], capture_output=True, text=True).stdout.splitlines()[2:]
    pages = set()
    for ln in out:
        p = ln.split()
        if len(p) > 4 and p[0].isdigit() and p[2] == "image" and int(p[3]) > 400:
            pages.add(int(p[0]))
    return pages


def ensure_ocr(con, doc, data_dir: Path, run_=None):
    """OCR every picture-carrying page of a document that has (almost) no text layer; cached by (document, page, pdf sha256)."""
    cnt = (lambda k, n=1: run_.count(k, n)) if run_ else (lambda *_: None)
    pages = (doc["extracted_text"] or "").split("\f")
    want = [i + 1 for i, p in enumerate(pages) if i > 0 and len(p.split()) < 25]
    if not want:
        return
    have = {r[0] for r in con.execute("SELECT page FROM document_ocr_pages WHERE document_id=? AND pdf_sha256=?", (doc["id"], doc["sha256"]))}
    todo = [p for p in want if p not in have]
    if not todo:
        return
    if not available():
        cnt("ocr_pages_skipped_engine_missing", len(todo))
        return
    path = data_dir / doc["local_path"]
    pics = picture_pages(path)
    with tempfile.TemporaryDirectory() as td:
        for p in todo:
            if p not in pics:
                con.execute("INSERT OR REPLACE INTO document_ocr_pages(document_id,page,pdf_sha256,engine,text,ocr_at) VALUES (?,?,?,?,?,?)",
                            (doc["id"], p, doc["sha256"], "none", "", now_iso()))
                continue
            png = Path(td) / "p"
            subprocess.run(["pdftoppm", "-r", str(DPI), "-f", str(p), "-l", str(p), "-singlefile", "-png", str(path), str(png)],
                           capture_output=True)
            text = ocr_png(png.with_suffix(".png"))
            con.execute("INSERT OR REPLACE INTO document_ocr_pages(document_id,page,pdf_sha256,engine,text,ocr_at) VALUES (?,?,?,?,?,?)",
                        (doc["id"], p, doc["sha256"], "rapidocr-onnxruntime", text, now_iso()))
            cnt("ocr_pages_done")
        con.commit()


def virtual_pages(con, doc):
    """(pages, ocr_page_numbers): the pdftotext pages with OCR text substituted on pages that have no text layer."""
    pages = (doc["extracted_text"] or "").split("\f")
    ocr = set()
    for r in con.execute("SELECT page, text FROM document_ocr_pages WHERE document_id=? AND pdf_sha256=? AND engine!='none' AND text!=''",
                         (doc["id"], doc["sha256"])):
        if r["page"] - 1 < len(pages):
            pages[r["page"] - 1] = r["text"]
            ocr.add(r["page"])
    return pages, ocr
