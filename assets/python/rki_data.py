"""Download and cache the RKI SARS-CoV-2 case data.

The RKI publishes all reported cases as one large (~400 MB), unsorted CSV. It is
the only source that still works: the ArcGIS fallbacks in the old
``covid19_data_retrieval`` package now require a token.

The raw file is cached locally and revalidated with a conditional request, and
only the columns the update scripts use are parsed. This keeps a full update in
the range of seconds instead of minutes.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from tempfile import gettempdir

import pandas as pd
import requests

LOG = logging.getLogger(__name__)

URL = (
    "https://github.com/robert-koch-institut/SARS-CoV-2-Infektionen_in_Deutschland"
    "/raw/main/Aktuell_Deutschland_SarsCov2_Infektionen.csv"
)

CACHE_DIR = Path(os.environ.get("RKI_CACHE_DIR", Path(gettempdir()) / "rki_data"))
CACHE_FILE = CACHE_DIR / "Aktuell_Deutschland_SarsCov2_Infektionen.csv"
META_FILE = CACHE_DIR / "rki_meta.json"

# Without this both scripts in a workflow run would each revalidate the download
# and could end up on different snapshots.
CHECK_INTERVAL = 15 * 60

_USECOLS = ["IdLandkreis", "Altersgruppe", "Meldedatum", "AnzahlFall"]
_DTYPES = {"IdLandkreis": "int32", "AnzahlFall": "int32"}


def _read_meta() -> dict:
    try:
        return json.loads(META_FILE.read_text())
    except (OSError, ValueError):
        return {}


def _write_meta(meta: dict) -> None:
    META_FILE.write_text(json.dumps(meta))


def _download(force: bool) -> None:
    """Make sure CACHE_FILE holds an up-to-date copy of the RKI CSV."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    meta = _read_meta()

    if not force and CACHE_FILE.exists():
        age = time.time() - meta.get("checked_at", 0)
        if age < CHECK_INTERVAL:
            LOG.info("Using cached RKI CSV (checked %d s ago)", age)
            return

    headers = {}
    if not force and CACHE_FILE.exists():
        if meta.get("etag"):
            headers["If-None-Match"] = meta["etag"]
        if meta.get("last_modified"):
            headers["If-Modified-Since"] = meta["last_modified"]

    started = time.perf_counter()
    with requests.get(
        URL, headers=headers, stream=True, timeout=(30, 300)
    ) as response:
        if response.status_code == 304:
            LOG.info("RKI CSV unchanged, reusing cached copy")
            meta["checked_at"] = time.time()
            _write_meta(meta)
            return
        response.raise_for_status()

        expected = int(response.headers.get("Content-Length", 0))
        compressed = response.headers.get("Content-Encoding") not in (None, "identity")
        part = CACHE_DIR / f"{CACHE_FILE.name}.part"
        size = 0
        with part.open("wb") as handle:
            for chunk in response.iter_content(chunk_size=8 << 20):
                handle.write(chunk)
                size += len(chunk)
        if expected and not compressed and size != expected:
            part.unlink(missing_ok=True)
            raise OSError(f"truncated download: got {size} of {expected} bytes")
        part.replace(CACHE_FILE)

        _write_meta(
            {
                "etag": response.headers.get("ETag"),
                "last_modified": response.headers.get("Last-Modified"),
                "checked_at": time.time(),
            }
        )

    LOG.info(
        "Downloaded RKI CSV (%.0f MB) in %.1f s",
        size / 1e6,
        time.perf_counter() - started,
    )


def load_rki_data(force_download: bool = False) -> pd.DataFrame:
    """Return the RKI cases as a frame with date, region, age group and cases.

    Columns are ``date`` (datetime), ``IdLandkreis`` (int), ``Altersgruppe``
    and ``confirmed``, matching what the old package returned.
    """
    _download(force_download)

    started = time.perf_counter()
    data = pd.read_csv(
        CACHE_FILE,
        usecols=_USECOLS,
        dtype=_DTYPES,
        parse_dates=["Meldedatum"],
    )
    data = data.rename(columns={"Meldedatum": "date", "AnzahlFall": "confirmed"})
    LOG.info("Parsed %d RKI rows in %.1f s", len(data), time.perf_counter() - started)
    return data
