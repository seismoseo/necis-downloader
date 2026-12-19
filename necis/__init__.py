"""
necis — KMA NECIS (KS) and KIGAM Quake (KG) waveform downloader.

Public API
----------
NECISConfig               configuration (credentials, paths)
NECISBrowser              authenticated Playwright browser session
Dataselect, fetch_day, fetch_days  continuous waveforms through NECIS's download API (since 2026-12-10)
request_day, run_continuous      the continuous request page NECIS removed on 2026-12-10 (no longer works)
fetch_ready_downloads     poll history API and stream-download prepared zips
run_fetch                 convenience runner for fetch step
process_continuous_downloads  extract zips and organize into YYYY/STA/ tree
organize_continuous       organize extracted miniSEED files into date tree
organize_events_kma           extract + organize event ZIPs into kma_waveforms layout
organize_old_event_by_channel  same but routes a+v by channel band (old-format events)
extract_zips              unzip downloaded archives
load_catalog              read event catalog CSV (Jangsung or KMA format)
download_event            download waveforms for a single event
run_events                batch event waveform download
KigamConfig, KigamClient  KIGAM Quake FDSN access (KG network)
run_kigam_continuous      KG continuous day files for a date range
run_kigam_events          KG event waveforms for a catalog
"""

from .config import NECISConfig
from .browser import NECISBrowser
from .continuous import request_day, run_continuous
from .dataselect import Dataselect, fetch_day, fetch_days
from .fetch_downloads import fetch_ready_downloads, run_fetch
from .utils import (process_continuous_downloads, organize_continuous,
                    organize_events_kma, organize_old_event_by_channel, extract_zips)
from .events import load_catalog, filter_catalog, download_event, run_events
from .kigam import KigamConfig, KigamClient, run_kigam_continuous, run_kigam_events

__version__ = "1.2.0"

__all__ = [
    "NECISConfig",
    "NECISBrowser",
    "Dataselect",
    "fetch_day",
    "fetch_days",
    "request_day",
    "run_continuous",
    "fetch_ready_downloads",
    "run_fetch",
    "process_continuous_downloads",
    "organize_continuous",
    "organize_events_kma",
    "organize_old_event_by_channel",
    "extract_zips",
    "load_catalog",
    "download_event",
    "filter_catalog",
    "run_events",
    "KigamConfig",
    "KigamClient",
    "run_kigam_continuous",
    "run_kigam_events",
]
