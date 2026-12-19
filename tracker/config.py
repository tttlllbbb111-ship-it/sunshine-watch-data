"""Static configuration. No secrets, no AI providers."""
import os
from pathlib import Path

USER_AGENT = os.environ.get(
    "TRACKER_USER_AGENT",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Safari/537.36 CivicFactTracker/0.1",
)
MIN_DELAY = float(os.environ.get("TRACKER_MIN_DELAY", "0.5"))   # seconds between requests to one host
TIMEOUT = int(os.environ.get("TRACKER_TIMEOUT", "60"))
DEFAULT_BACKFILL_DAYS = 3 * 365

CIVICCLERK = {
    "escambia": {
        "host": "escambiacofl",
        "core_categories": ["Board of County Commissioners", "Budget Workshops",
                            "Committee of the Whole Workshop", "Community Redevelopment Agency"],
    },
    "pensacola": {
        "host": "pensacolafl",
        "core_categories": ["City Council", "City Council Agenda Conference", "City Council Special Meeting",
                            "City Council Workshop", "Community Redevelopment Agency",
                            "Community Redevelopment Agency Workshop", "Joint CRA Meeting"],
    },
}

LEGISTAR = {"client": "pensacola", "jurisdiction": "pensacola",
            "core_body_ids": [138, 181, 199, 213, 196],  # City Council, Agenda Conference, Workshop, Special, CRA
            "last_event": "2023-10-26"}

OPENGOV = {
    "escambia": {"subdomain": "escambiacountyfl"},
    # pensacola: city's portal uses the same platform; enabled as best-effort
    "pensacola": {"subdomain": "pensacolafl"},
}

BUDGET_PAGE = "https://myescambia.com/our-services/budget"


def data_dir() -> Path:
    return Path(os.environ.get("CIVIC_DATA_DIR", Path(__file__).resolve().parent.parent / "data"))

PENSACOLA_BUDGET_ARCHIVE = "https://www.cityofpensacola.com/Archive.aspx?AMID=36"
PENSACOLA_VIEWFILE = "https://www.cityofpensacola.com/ArchiveCenter/ViewFile/Item/{adid}"
PENSACOLA_REVENUE_STATEMENT = "https://www.cityofpensacola.com/DocumentCenter/View/7284"
