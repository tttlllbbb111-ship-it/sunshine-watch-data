"""PDF -> raw text. Uses poppler's pdftotext if installed, else pypdf if installed, else returns None."""
import shutil, subprocess
from pathlib import Path


def pdf_text(path: Path, timeout=600):
    exe = shutil.which("pdftotext")
    if exe:
        try:
            r = subprocess.run([exe, "-layout", "-enc", "UTF-8", str(path), "-"], capture_output=True, timeout=timeout)
            if r.returncode == 0:
                return r.stdout.decode("utf-8", "replace")
        except subprocess.TimeoutExpired:
            return None
    try:
        from pypdf import PdfReader
        rd = PdfReader(str(path))
        return "\f".join((p.extract_text() or "") for p in rd.pages)
    except Exception:
        return None


def page_count(text: str | None):
    return None if text is None else text.count("\f") + (0 if text.endswith("\f") else 1)
