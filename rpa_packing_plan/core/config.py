from __future__ import annotations
import os
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
# When this folder sits inside the Streamlit app's folder, the shared .env one level up supplies the Nexus login
# (NEXUS_USER_3 / NEXUS_PASS_3 are used below). It never overrides real environment variables (Streamlit secrets);
# a .env in THIS folder still wins over everything, as before.
load_dotenv(ROOT.parent / ".env", override=False)
load_dotenv(ROOT / ".env", override=True)


def _get(*names: str, default: str = "") -> str:
    """First non-empty env var from the given names (strips spaces/quotes)."""
    for n in names:
        v = os.getenv(n)
        if v and v.strip():
            return v.strip().strip('"').strip("'")
    return default


def _bool(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "y"}


@dataclass(frozen=True)
class Settings:
    url: str
    username: str
    password: str
    access_code: str
    po_number: str
    plan_number: str
    pkg_code: str
    net_weight: str
    gross_weight: str
    headless: bool
    timeout_ms: int
    retries: int
    session_file: Path
    logs_dir: Path
    shots_dir: Path
    only_pos: str = ""  # carton jobs: tick only these POs on the Item Packing page
    cartons_file: str = ""  # invoice flow: JSON list of cartons [{no, pos, pkg, nw, gw, qty}]

    @classmethod
    def load(cls) -> "Settings":
        s = cls(
            url=os.getenv("NEXUS_URL", "https://network.infornexus.com/en/trade/PackingManifest.jsp"),
            username=_get("NEXUS_USER_3", "NEXUS_USERNAME", "RPA_USERNAME"),   # account 3 of the Streamlit app
            password=_get("NEXUS_PASS_3", "NEXUS_PASSWORD", "RPA_PASSWORD"),
            access_code=_get("NEXUS_ACCESS_CODE_3", "NEXUS_ACCESS_CODE"),
            po_number=_get("PO_NUMBER"),
            plan_number=_get("PLAN_NUMBER"),
            pkg_code=_get("PKG_CODE"),
            net_weight=_get("NET_WEIGHT", default="0.2"),
            gross_weight=_get("GROSS_WEIGHT", default="0.8"),
            headless=_bool("HEADLESS", False),
            timeout_ms=int(float(os.getenv("TIMEOUT_SECONDS", "30")) * 1000),
            retries=int(os.getenv("RETRIES", "2")),
            session_file=ROOT / ".session" / "state.json",
            logs_dir=ROOT / "logs",
            shots_dir=ROOT / "screenshots",
        )
        for d in (s.session_file.parent, s.logs_dir, s.shots_dir):
            d.mkdir(parents=True, exist_ok=True)
        if not s.username or not s.password:
            raise SystemExit(f"Missing NEXUS_USER_3 / NEXUS_PASS_3 (or NEXUS_USERNAME / NEXUS_PASSWORD). Expected a .env file at: {ROOT / '.env'}")
        return s
