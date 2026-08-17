#!/usr/bin/env python3
"""
Anime-Loads.org Episode-Monitor mit Watchlist.

Ablauf, wie gedacht:
  1. `add` - Anime(s) per Name eintragen. Bei mehreren Treffern (Staffeln,
     Filme, Namensvarianten) fragt das Tool nach, ebenso nach Sprache/Release.
  2. Der ausgewaehlte Stand wird als Startpunkt gemerkt (Watchlist).
  3. `check-all` - laeuft taeglich (n8n/cron) und meldet neue Episoden.

Kein Download, kein CNL - nur lesen.

    python monitor.py add "attack on titan" "frieren"
    python monitor.py add --file animes.txt
    python monitor.py list
    python monitor.py check-all --only-new
    python monitor.py remove shingeki-no-kyojin

JSON geht nach stdout, Logs nach stderr.
Exit-Codes: 0 = ok, 1 = Fehler, 2 = Seite nicht lesbar, 3 = Auswahl noetig.
"""

import argparse
import contextlib
import json
import os
import re
import sys
import time
from dataclasses import dataclass, asdict, field
from datetime import datetime, timezone
from typing import Dict, List, Optional
from urllib.parse import urljoin, quote_plus

from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

BASE_URL = os.getenv("BASE_URL", "https://www.anime-loads.org")
STATE_PATH = os.getenv("STATE_PATH", "/app/output/monitor_state.json")
WATCHLIST_PATH = os.getenv("WATCHLIST_PATH", "/app/output/watchlist.json")
PAGE_TIMEOUT = int(os.getenv("PAGE_TIMEOUT", "120000"))
FETCH_ATTEMPTS = int(os.getenv("FETCH_ATTEMPTS", "3"))
RETRY_DELAY = float(os.getenv("RETRY_DELAY", "3"))
REQUEST_DELAY = float(os.getenv("REQUEST_DELAY", "2"))
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


def log(msg: str):
    print(msg, file=sys.stderr)


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


# ---------------------------------------------------------------- Datenmodell


@dataclass
class Release:
    index: int
    label: str                      # "Release 1: 720p"
    group: Optional[str]            # "Chinurarete Subs"
    resolution: Optional[str]       # "1280x720"
    languages: List[str] = field(default_factory=list)   # ["jp"] = Tonspur
    subtitles: List[str] = field(default_factory=list)   # ["de"]
    modified: Optional[str] = None  # "20.05.2023 17:47"
    episode_count: int = 0
    latest_episode: Optional[str] = None
    latest_title: Optional[str] = None


@dataclass
class SearchHit:
    slug: str
    title: str
    url: str
    kind: Optional[str] = None        # "Anime Serie" / "Anime Film"
    year: Optional[str] = None
    episodes: Optional[str] = None    # "25/25" = verfuegbar/gesamt
    status: Optional[str] = None      # "Abgeschlossen" / "Laufend"
    languages: List[str] = field(default_factory=list)
    subtitles: List[str] = field(default_factory=list)


# ------------------------------------------------------------------- Fetching


CHROMIUM_ARGS = [
    "--no-sandbox",
    "--disable-setuid-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
]


class Browser:
    """Ein Chromium fuer mehrere Seitenaufrufe.

    Die Seite steht hinter DDoS-Guard. Beim ersten Aufruf setzt der ein Cookie;
    behaelt man den Browser offen, gehen alle weiteren Seiten ohne neue Pruefung
    durch - der taegliche Lauf ueber 10 Anime braucht so einen Browser-Start
    statt zehn.
    """

    def __init__(self):
        self._pw = None
        self._browser = None
        self._ctx = None

    def start(self):
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(headless=True, args=CHROMIUM_ARGS)
        self._ctx = self._browser.new_context(
            user_agent=USER_AGENT, viewport={"width": 1920, "height": 1080}
        )

    def stop(self):
        for closable in (self._ctx, self._browser):
            if closable:
                with contextlib.suppress(Exception):
                    closable.close()
        if self._pw:
            with contextlib.suppress(Exception):
                self._pw.stop()
        self._pw = self._browser = self._ctx = None

    def restart(self):
        """Nach einem Fehlversuch: frische Cookies, frischer Browser."""
        self.stop()
        self.start()

    def get(self, url: str) -> str:
        if self._ctx is None:
            self.start()

        page = self._ctx.new_page()
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT)

            html = ""
            for _ in range(30):
                try:
                    html = page.content()
                except Exception:
                    html = ""
                if html and "DDoS-Guard" not in html and "data-ddg-origin" not in html:
                    break
                page.wait_for_timeout(1000)

            page.wait_for_timeout(1000)
            try:
                return page.content()
            except Exception:
                return html
        finally:
            with contextlib.suppress(Exception):
                page.close()

    def __enter__(self):
        return self        # start() passiert beim ersten get()

    def __exit__(self, *exc):
        self.stop()


# Waehrend eines Laufs offener Browser; ohne den startet jeder Aufruf einen eigenen.
_open_browser: Optional[Browser] = None


@contextlib.contextmanager
def browser_session():
    """Alle Seitenaufrufe im Block teilen sich einen Browser.

    Startet absichtlich noch keinen: wer nie eine Seite holt (Tests, leere
    Watchlist), soll auch keinen Chromium hochfahren.
    """
    global _open_browser
    if _open_browser is not None:      # schon einer offen (verschachtelter Aufruf)
        yield _open_browser
        return
    browser = Browser()
    _open_browser = browser
    try:
        yield browser
    finally:
        _open_browser = None
        browser.stop()


def fetch_html(url: str) -> str:
    """Seite holen - im offenen Browser, sonst mit einem eigenen."""
    if _open_browser is not None:
        return _open_browser.get(url)
    with Browser() as browser:
        return browser.get(url)


def fetch_html_retry(url: str, expect: str = "downloads_episodes_", attempts: int = None) -> str:
    """fetch_html mit Wiederholung; gibt "" zurueck statt zu werfen.

    Alle Versuche teilen sich einen Browser: der erste Aufruf bekommt oft nur
    die DDoS-Guard-Pruefung, danach sitzt das Cookie und der zweite Versuch
    liefert die Seite. Ein Neustart des Browsers wuerde dieses Cookie
    wegwerfen - deshalb passiert der erst, wenn auch der zweite Versuch nichts
    bringt.
    """
    attempts = max(1, attempts or FETCH_ATTEMPTS)
    last = ""

    with browser_session():
        for attempt in range(1, attempts + 1):
            try:
                html = fetch_html(url)
                if html and expect in html:
                    return html
                last = html or ""
                log(f"Versuch {attempt}/{attempts}: Seite unbrauchbar (DDoS-Guard?)")
            except Exception as exc:  # noqa: BLE001 - Netzfehler nicht durchschlagen lassen
                log(f"Versuch {attempt}/{attempts} fehlgeschlagen: {exc}")

            if attempt < attempts:
                time.sleep(RETRY_DELAY)
                if attempt >= 2 and _open_browser is not None:
                    with contextlib.suppress(Exception):
                        _open_browser.restart()

    return last


# -------------------------------------------------------------------- Parsing

_FLAG_RE = re.compile(r"flag-([a-z]{2})")
# Die Seite benutzt jp/gb, gaengige ISO-Codes sind ja/en - beides erlauben.
_LANG_ALIASES = {"ja": "jp", "jpn": "jp", "jap": "jp", "en": "gb", "eng": "gb", "ger": "de", "deu": "de"}


def normalize_language(lang: str) -> str:
    lang = lang.strip().lower()
    return _LANG_ALIASES.get(lang, lang)


def _flags(cell) -> List[str]:
    if not cell:
        return []
    out = []
    for i in cell.select("i.flag"):
        m = _FLAG_RE.search(" ".join(i.get("class", [])))
        if m and m.group(1) not in out:
            out.append(m.group(1))
    return out


def _split_flags(cell) -> Dict[str, List[str]]:
    """Zeile 'Ton-Flags | Untertitel-Flags' aufteilen (Trenner: cc-Icon)."""
    langs: List[str] = []
    subs: List[str] = []
    if not cell:
        return {"languages": langs, "subtitles": subs}

    bucket = langs
    for icon in cell.select("i"):
        classes = " ".join(icon.get("class", []))
        if "fa-closed-captioning" in classes:
            bucket = subs
            continue
        m = _FLAG_RE.search(classes)
        if m and m.group(1) not in bucket:
            bucket.append(m.group(1))
    return {"languages": langs, "subtitles": subs}


def parse_search(html: str) -> List[SearchHit]:
    """Trefferliste der Suchseite. Doppelte Slugs (verschachtelte Rows) fliegen raus."""
    soup = BeautifulSoup(html, "html.parser")
    hits: Dict[str, SearchHit] = {}

    for link in soup.select('h4.title-list a[href*="/media/"]'):
        href = link.get("href", "")
        slug = href.split("/media/")[-1].split("?")[0].strip("/")
        if not slug or slug in hits:
            continue

        block = link.find_parent("div", class_="col-sm-7") or link.parent
        labels = [l.get_text(" ", strip=True) for l in block.select(".label-group .label")]
        kind = next((l for l in labels if "Anime" in l or "Film" in l or "Serie" in l), None)
        year = next((l for l in labels if re.fullmatch(r"(19|20)\d{2}", l)), None)
        episodes = next((l for l in labels if re.fullmatch(r"\d+\s*/\s*\d+", l)), None)

        panel = link.find_parent("div", class_="panel")
        status_elem = panel.select_one(".list-status .label") if panel else None

        flag_row = None
        for div in block.select("div"):
            if div.select_one("i.fa-volume-up") and div.select_one("i.flag"):
                flag_row = div
                break
        split = _split_flags(flag_row)

        hits[slug] = SearchHit(
            slug=slug,
            title=link.get_text(strip=True),
            url=urljoin(BASE_URL, href),
            kind=kind,
            year=year,
            episodes=episodes.replace(" ", "") if episodes else None,
            status=status_elem.get_text(strip=True) if status_elem else None,
            languages=split["languages"],
            subtitles=split["subtitles"],
        )

    return list(hits.values())


def _release_meta(pane) -> Dict:
    """Tabelle oberhalb der Episodenliste auslesen."""
    meta: Dict = {"group": None, "resolution": None, "languages": [], "subtitles": [], "modified": None}
    if not pane:
        return meta

    for row in pane.select("table.table tr"):
        th, td = row.find("th"), row.find("td")
        if not th or not td:
            continue
        key = th.get_text(" ", strip=True).lower()
        if "gruppe" in key:
            meta["group"] = td.get_text(" ", strip=True) or None
        elif "auflösung" in key or "auflosung" in key:
            meta["resolution"] = td.get_text(" ", strip=True) or None
        elif "sprache" in key:
            meta["languages"] = _flags(td)
        elif "untertitel" in key:
            meta["subtitles"] = _flags(td)
        elif "änderung" in key or "anderung" in key:
            meta["modified"] = td.get_text(" ", strip=True) or None

    if not meta["modified"]:
        mod = pane.select_one("td.modified")
        if mod:
            meta["modified"] = mod.get_text(" ", strip=True) or None
    return meta


def _episode_number(link) -> Optional[str]:
    """Die fette Nummer vor dem Episodentitel, z.B. '26'."""
    strong = link.find("strong")
    if strong:
        num = strong.get_text(strip=True)
        if re.fullmatch(r"\d+(\.\d+)?", num):
            return num
    m = re.search(r"Episode\s*(\d+(?:\.\d+)?)", link.get_text(" ", strip=True), re.I)
    return m.group(1) if m else None


def _episode_title(link) -> Optional[str]:
    span = link.find("span")
    if not span:
        return None
    text = span.get_text(" ", strip=True)
    strong = span.find("strong")
    if strong:
        text = text[len(strong.get_text(strip=True)):].strip()
    return text or None


def _sort_key(num: Optional[str]) -> float:
    try:
        return float(num)
    except (TypeError, ValueError):
        return -1.0


def parse_releases(html: str) -> List[Release]:
    soup = BeautifulSoup(html, "html.parser")
    releases: List[Release] = []

    for container in soup.find_all("div", id=re.compile(r"^downloads_episodes_(\d+)$")):
        idx = int(re.search(r"(\d+)$", container["id"]).group(1))
        pane = soup.find("div", id=f"download_{idx}")
        tab = soup.select_one(f'a[href="#download_{idx}"]')
        label = tab.get_text(" ", strip=True).split("|")[0].strip() if tab else f"Release {idx}"

        episodes = []
        for link in container.select("a.list-group-item[data-loop]"):
            if link.get("data-loop") == "cnl":     # "Click'n'Load alle Folgen"
                continue
            num = _episode_number(link)
            if num:
                episodes.append((num, _episode_title(link)))

        meta = _release_meta(pane)
        latest = max(episodes, key=lambda e: _sort_key(e[0])) if episodes else (None, None)

        releases.append(
            Release(
                index=idx,
                label=label,
                group=meta["group"],
                resolution=meta["resolution"],
                languages=meta["languages"],
                subtitles=meta["subtitles"],
                modified=meta["modified"],
                episode_count=len(episodes),
                latest_episode=latest[0],
                latest_title=latest[1],
            )
        )

    return releases


def parse_title(html: str) -> Optional[str]:
    soup = BeautifulSoup(html, "html.parser")
    h1 = soup.find("h1")
    if h1 and h1.get_text(strip=True):
        return h1.get_text(strip=True)
    if soup.title:
        return soup.title.get_text(strip=True).split("(")[0].strip()
    return None


# --------------------------------------------------------------------- Suche


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def search(query: str) -> List[SearchHit]:
    log(f"Suche: {query}")
    html = fetch_html_retry(f"{BASE_URL}/search?q={quote_plus(query)}", expect="/media/")
    if not html:
        return []
    hits = parse_search(html)
    log(f"{len(hits)} Treffer")
    return hits


def exact_match(query: str, hits: List[SearchHit]) -> Optional[SearchHit]:
    """Genau ein Treffer, dessen Titel dem Suchbegriff entspricht -> keine Rueckfrage."""
    q = _norm(query)
    same = [h for h in hits if _norm(h.title) == q]
    return same[0] if len(same) == 1 else None


# ----------------------------------------------------------- Anime anschauen


def inspect_anime(
    slug: str, language: Optional[str] = None, release: Optional[int] = None
) -> Dict:
    """Seite lesen und die neuste Episode bestimmen. Ohne State, ohne Watchlist."""
    url = f"{BASE_URL}/media/{slug}"
    log(f"Lade: {url}")
    html = fetch_html_retry(url)

    if not html or "downloads_episodes_" not in html:
        return {
            "ok": False,
            "error": "page_unreadable",
            "message": "Seite konnte nicht geladen werden (DDoS-Guard oder Slug falsch)",
            "slug": slug,
            "url": url,
        }

    all_releases = parse_releases(html)
    anime_title = parse_title(html) or slug

    releases = all_releases
    if release is not None:
        releases = [r for r in releases if r.index == release]
    if language:
        lang = normalize_language(language)
        releases = [r for r in releases if lang in r.languages]

    if not releases:
        return {
            "ok": False,
            "error": "no_matching_release",
            "message": "Kein Release passt zum Filter",
            "slug": slug,
            "title": anime_title,
            "url": url,
            "filter": {"language": language, "release": release},
            "available_releases": [asdict(r) for r in all_releases],
        }

    best = max(releases, key=lambda r: (_sort_key(r.latest_episode), r.episode_count))

    return {
        "ok": True,
        "slug": slug,
        "title": anime_title,
        "url": url,
        "checked_at": now_iso(),
        "latest_episode": best.latest_episode,
        "latest_episode_title": best.latest_title,
        "episode_count": best.episode_count,
        "release": {
            "index": best.index,
            "label": best.label,
            "group": best.group,
            "resolution": best.resolution,
            "languages": best.languages,
            "subtitles": best.subtitles,
            "modified": best.modified,
        },
        "release_count": len(all_releases),
        "filter": {"language": language, "release": release},
        "releases": [asdict(r) for r in releases],
        "all_releases": [asdict(r) for r in all_releases],
    }


# ----------------------------------------------------------------- Dateien


def _load_json(path: str, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def _save_json(path: str, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def load_state(path: str = None) -> Dict:
    return _load_json(path or STATE_PATH, {})


def save_state(state: Dict, path: str = None):
    _save_json(path or STATE_PATH, state)


def load_watchlist(path: str = None) -> List[Dict]:
    data = _load_json(path or WATCHLIST_PATH, [])
    return data.get("items", []) if isinstance(data, dict) else data


def save_watchlist(items: List[Dict], path: str = None):
    _save_json(path or WATCHLIST_PATH, items)


def entry_key(slug: str, language: Optional[str] = None, release: Optional[int] = None) -> str:
    if not language and release is None:
        return slug
    return f"{slug}|{language or ''}|{release if release is not None else ''}"


def find_entry(items: List[Dict], needle: str) -> Optional[Dict]:
    for it in items:
        if needle in (it.get("id"), it.get("slug")) or _norm(needle) == _norm(it.get("title", "")):
            return it
    return None


# --------------------------------------------------- Einzel-Check (ad hoc)


def check(
    slug: Optional[str] = None,
    query: Optional[str] = None,
    language: Optional[str] = None,
    release: Optional[int] = None,
    update_state: bool = True,
    state_path: str = None,
) -> Dict:
    """Einmal nachschauen, Vergleich gegen monitor_state.json (ohne Watchlist)."""
    state_path = state_path or STATE_PATH
    title_hint = None

    if not slug:
        if not query:
            raise ValueError("slug oder query wird gebraucht")
        hits = search(query)
        if not hits:
            return {"ok": False, "error": "no_search_result",
                    "message": f"Keine Treffer fuer '{query}'", "query": query}
        pick = exact_match(query, hits) or hits[0]
        slug, title_hint = pick.slug, pick.title
        if len(hits) > 1:
            log(f"Mehrere Treffer, nehme '{pick.title}' - fuer eine Auswahl 'add' benutzen")

    result = inspect_anime(slug, language=language, release=release)
    if not result.get("ok"):
        return result
    if title_hint and result["title"] == slug:
        result["title"] = title_hint

    key = entry_key(slug, language, release)
    state = load_state(state_path)
    prev = state.get(key)
    _apply_diff(result, prev.get("latest_episode") if prev else None,
                prev.get("modified") if prev else None, first=prev is None)
    if prev:
        result["last_checked_at"] = prev.get("checked_at")

    if update_state:
        state[key] = {
            "title": result["title"],
            "latest_episode": result["latest_episode"],
            "episode_count": result["episode_count"],
            "release_index": result["release"]["index"],
            "modified": result["release"]["modified"],
            "checked_at": result["checked_at"],
        }
        save_state(state, state_path)

    return result


def _apply_diff(result: Dict, prev_episode: Optional[str], prev_modified: Optional[str], first: bool):
    """is_new / message in ein inspect_anime-Ergebnis schreiben."""
    latest = result["latest_episode"]
    title = result["title"]

    if first:
        result.update({
            "is_new": False,
            "first_check": True,
            "previous_episode": None,
            "message": f"{title}: erster Check, aktuell Episode {latest}",
        })
        return

    newer = _sort_key(latest) > _sort_key(prev_episode)
    result.update({
        "is_new": newer,
        "first_check": False,
        "previous_episode": prev_episode,
        "release_modified_changed": bool(
            result["release"]["modified"] and prev_modified
            and result["release"]["modified"] != prev_modified
        ),
        "message": (
            f"Neue Episode: {title} - Episode {latest}"
            + (f" ({result['latest_episode_title']})" if result.get("latest_episode_title") else "")
            + f"\nVorher: Episode {prev_episode}\n{result['url']}"
            if newer
            else f"{title}: nichts Neues, weiter Episode {latest}"
        ),
    })


# ------------------------------------------------------- Watchlist-Betrieb


def add_entry(
    slug: str,
    title: str = None,
    language: Optional[str] = None,
    release: Optional[int] = None,
    watchlist_path: str = None,
    baseline: str = "current",
) -> Dict:
    """Anime in die Watchlist aufnehmen und den aktuellen Stand als Startpunkt merken.

    baseline="current" -> die jetzt vorhandene Episode gilt als bekannt
    baseline="none"    -> beim ersten check-all wird alles als neu gemeldet
    """
    path = watchlist_path or WATCHLIST_PATH
    items = load_watchlist(path)
    key = entry_key(slug, language, release)

    if any(it.get("id") == key for it in items):
        return {"ok": False, "error": "already_watched", "message": f"'{key}' ist schon in der Watchlist", "id": key}

    info = inspect_anime(slug, language=language, release=release)
    if not info.get("ok"):
        return info

    entry = {
        "id": key,
        "slug": slug,
        "title": title or info["title"],
        "url": info["url"],
        "language": language,
        "release": release,
        "enabled": True,
        "added_at": now_iso(),
        "baseline_episode": info["latest_episode"] if baseline == "current" else None,
        "last_episode": info["latest_episode"] if baseline == "current" else None,
        "last_episode_title": info["latest_episode_title"] if baseline == "current" else None,
        "episode_count": info["episode_count"],
        "release_index": info["release"]["index"],
        "release_label": info["release"]["label"],
        "modified": info["release"]["modified"],
        "last_checked_at": info["checked_at"],
        "notified_at": None,
    }
    items.append(entry)
    save_watchlist(items, path)

    return {"ok": True, "added": entry,
            "message": f"'{entry['title']}' aufgenommen, Stand: Episode {entry['last_episode']}"}


def remove_entry(needle: str, watchlist_path: str = None) -> Dict:
    path = watchlist_path or WATCHLIST_PATH
    items = load_watchlist(path)
    entry = find_entry(items, needle)
    if not entry:
        return {"ok": False, "error": "not_found", "message": f"'{needle}' nicht in der Watchlist"}
    items = [it for it in items if it is not entry]
    save_watchlist(items, path)
    return {"ok": True, "removed": entry["id"], "message": f"'{entry['title']}' entfernt"}


def _check_entry(entry: Dict, update: bool = True) -> Dict:
    """Einen Watchlist-Eintrag pruefen; aktualisiert `entry` in place."""
    info = inspect_anime(entry["slug"], language=entry.get("language"), release=entry.get("release"))
    info["id"] = entry["id"]

    if not info.get("ok"):
        info["title"] = entry.get("title") or info.get("title")
        log(f"! {entry['title']}: {info.get('message')}")
        return info

    # Der Titel aus der Watchlist ist der, den du ausgewaehlt hast
    # ("Attack on Titan: Staffel 3"), die Seiten-H1 ist oft nur die Serie.
    if entry.get("title"):
        info["title"] = entry["title"]

    _apply_diff(info, entry.get("last_episode"), entry.get("modified"),
                first=entry.get("last_episode") is None)

    if update:
        entry["last_episode"] = info["latest_episode"]
        entry["last_episode_title"] = info["latest_episode_title"]
        entry["episode_count"] = info["episode_count"]
        entry["release_index"] = info["release"]["index"]
        entry["release_label"] = info["release"]["label"]
        entry["modified"] = info["release"]["modified"]
        entry["last_checked_at"] = info["checked_at"]
        if info["is_new"]:
            entry["notified_at"] = info["checked_at"]

    log(("* " if info["is_new"] else "  ") + info["message"].split("\n")[0])
    return info


def check_watchlist(
    only_new: bool = False,
    watchlist_path: str = None,
    update: bool = True,
    only_id: Optional[str] = None,
) -> Dict:
    """Der taegliche Lauf: jeden Eintrag pruefen und neue Episoden melden."""
    path = watchlist_path or WATCHLIST_PATH
    items = load_watchlist(path)
    if not items:
        return {"ok": True, "checked": 0, "new": 0, "results": [], "new_episodes": [],
                "message": "Watchlist ist leer - erst 'add' benutzen"}

    todo = [
        entry for entry in items
        if entry.get("enabled", True)
        and not (only_id and entry.get("id") != only_id and entry.get("slug") != only_id)
    ]

    results = []
    # Ein Browser fuer den ganzen Lauf: der DDoS-Guard-Cookie bleibt erhalten.
    with browser_session():
        for position, entry in enumerate(todo):
            if position:
                time.sleep(REQUEST_DELAY)      # nicht im Sekundentakt auf die Seite
            results.append(_check_entry(entry, update=update))

    if update:
        save_watchlist(items, path)

    failures = [r for r in results if not r.get("ok")]
    new_ones = [r for r in results if r.get("is_new")]
    out = {
        "ok": True,
        "checked_at": now_iso(),
        "checked": len([r for r in results]),
        "new": len(new_ones),
        "failed": len(failures),
        "new_episodes": [
            {
                "id": r["id"], "title": r["title"], "episode": r["latest_episode"],
                "episode_title": r.get("latest_episode_title"), "previous_episode": r.get("previous_episode"),
                "release": r["release"]["label"], "group": r["release"]["group"],
                "url": r["url"], "text": r["message"],
            }
            for r in new_ones
        ],
        "results": new_ones if only_new else results,
    }
    out["message"] = (
        "Neue Episoden: " + ", ".join(f"{n['title']} Ep {n['episode']}" for n in out["new_episodes"])
        if new_ones else f"Nichts Neues ({out['checked']} geprueft)"
    )
    return out


# ------------------------------------------------------------- Interaktiv


class NoInput(Exception):
    """stdin ist zu - niemand kann antworten (n8n, cron, docker ohne -it)."""


def _ask(prompt: str, default: str = None) -> str:
    """Frage stellen. Ohne Eingabemoeglichkeit -> NoInput statt Endlosschleife."""
    try:
        answer = input(prompt).strip()
    except (EOFError, KeyboardInterrupt) as exc:
        if default is not None:
            return default
        raise NoInput() from exc
    return answer or (default or "")


def _fmt_hit(i: int, h: SearchHit) -> str:
    bits = [b for b in (h.kind, h.year, h.episodes, h.status) if b]
    langs = "/".join(h.languages) if h.languages else "?"
    subs = "/".join(h.subtitles) if h.subtitles else "-"
    return f"  {i:>2}) {h.title[:48]:<48} {' | '.join(bits):<42} Ton {langs}, Sub {subs}"


def _fmt_release(r: Dict) -> str:
    langs = "/".join(r["languages"]) or "?"
    subs = "/".join(r["subtitles"]) or "-"
    grp = (r["group"] or "?")[:28]
    return (f"  {r['index']:>2}) {r['label']:<20} {grp:<28} Ton {langs:<6} Sub {subs:<6} "
            f"{r['episode_count']:>3} Episoden, neuste {r['latest_episode']}")


def interactive_add(query: str, watchlist_path: str = None, assume_yes: bool = False,
                    language: Optional[str] = None, release: Optional[int] = None) -> Dict:
    """Ein Anime per Namen aufnehmen, mit Rueckfragen wenn nicht eindeutig."""
    # Suche, Release-Liste und Baseline teilen sich einen Browser
    with browser_session():
        return _interactive_add(query, watchlist_path, assume_yes, language, release)


def _interactive_add(query: str, watchlist_path: str, assume_yes: bool,
                     language: Optional[str], release: Optional[int]) -> Dict:
    hits = search(query)
    if not hits:
        print(f"Keine Treffer fuer '{query}'")
        return {"ok": False, "error": "no_search_result", "query": query}

    pick = exact_match(query, hits) if len(hits) > 1 else hits[0]

    def ambiguous() -> Dict:
        print(f"'{query}' ist nicht eindeutig ({len(hits)} Treffer) - bitte mit --slug aufnehmen:")
        for i, h in enumerate(hits, 1):
            print(_fmt_hit(i, h) + f"   [{h.slug}]")
        return {"ok": False, "error": "ambiguous", "query": query,
                "candidates": [asdict(h) for h in hits]}

    if pick is None:
        if assume_yes:
            return ambiguous()

        print(f"\n'{query}' ist nicht eindeutig - welchen meinst du?")
        for i, h in enumerate(hits, 1):
            print(_fmt_hit(i, h))
        while pick is None:
            try:
                answer = _ask(f"\nAuswahl [1-{len(hits)}, s = ueberspringen]: ")
            except NoInput:
                print()
                return ambiguous()
            if answer.lower() in ("s", "skip", "q"):
                return {"ok": False, "error": "skipped", "query": query}
            if answer.isdigit() and 1 <= int(answer) <= len(hits):
                pick = hits[int(answer) - 1]
            else:
                print("Bitte eine Nummer aus der Liste.")
    else:
        print(f"Eindeutig: {pick.title} ({pick.slug})")

    # Frueh abbrechen, bevor wir mit Release-Fragen Zeit verschwenden
    existing = [it for it in load_watchlist(watchlist_path) if it.get("slug") == pick.slug]
    if existing:
        msg = f"'{pick.title}' ist schon in der Watchlist ({existing[0]['id']}, Stand Episode {existing[0].get('last_episode')})"
        print(f"✗ {msg}")
        return {"ok": False, "error": "already_watched", "message": msg, "id": existing[0]["id"]}

    # Release / Sprache - Default ist "alle Releases", also ist ein Abbruch hier harmlos
    if release is None and language is None and not assume_yes:
        info = inspect_anime(pick.slug)
        if not info.get("ok"):
            print(f"Konnte '{pick.title}' nicht laden: {info.get('message')}")
            return info

        rels = info["all_releases"]
        print(f"\n{pick.title}: {len(rels)} Release(s)")
        for r in rels:
            print(_fmt_release(r))
        print("\n   0) alle Releases beobachten - meldet, sobald irgendwo eine neue Episode liegt (empfohlen)")
        print("   d) nur deutsche Tonspur")
        print("   j) nur japanische Tonspur (Sub)")

        while True:
            try:
                answer = _ask("\nAuswahl [0]: ", "0").lower()
            except NoInput:
                answer = "0"
            if answer == "0":
                break
            if answer == "d":
                language = "de"
                break
            if answer == "j":
                language = "jp"
                break
            if answer.isdigit() and any(r["index"] == int(answer) for r in rels):
                release = int(answer)
                break
            print("Bitte 0, d, j oder eine Release-Nummer.")

    result = add_entry(pick.slug, title=pick.title, language=language, release=release,
                       watchlist_path=watchlist_path)
    print(("✓ " if result.get("ok") else "✗ ") + result.get("message", ""))
    return result


# ----------------------------------------------------------------- CLI


def _emit(data, pretty: bool):
    print(json.dumps(data, indent=2 if pretty else None, ensure_ascii=False))


def cmd_add(args) -> int:
    names: List[str] = list(args.names or [])
    if args.file:
        with open(args.file, "r", encoding="utf-8") as f:
            names += [line.strip() for line in f if line.strip() and not line.startswith("#")]

    if args.slug:
        res = add_entry(args.slug, language=args.language, release=args.release,
                        watchlist_path=args.watchlist_path)
        print(("✓ " if res.get("ok") else "✗ ") + res.get("message", ""))
        return 0 if res.get("ok") else 1

    if not names:
        try:
            names = [_ask("Anime-Name: ")]
        except NoInput:
            names = []
        if not names or not names[0]:
            print("Kein Anime angegeben. Beispiel:  python monitor.py add \"attack on titan\"")
            return 1

    results = []
    with browser_session():          # ein Browser fuer alle Namen
        for i, name in enumerate(names, 1):
            if len(names) > 1:
                print(f"\n--- [{i}/{len(names)}] {name}")
            results.append(interactive_add(name, watchlist_path=args.watchlist_path,
                                           assume_yes=args.yes, language=args.language,
                                           release=args.release))

    ok = sum(1 for r in results if r.get("ok"))
    print(f"\n{ok}/{len(results)} aufgenommen. Watchlist: {args.watchlist_path}")
    if args.json:
        _emit({"ok": True, "added": ok, "results": results}, args.pretty)
    return 0 if ok else 3


def cmd_list(args) -> int:
    items = load_watchlist(args.watchlist_path)
    if args.json:
        _emit(items, args.pretty)
        return 0
    if not items:
        print("Watchlist ist leer. Aufnehmen mit:  python monitor.py add \"anime name\"")
        return 0
    print(f"{len(items)} Eintrag/Eintraege in {args.watchlist_path}:\n")
    for it in items:
        flt = []
        if it.get("language"):
            flt.append(f"Ton {it['language']}")
        if it.get("release") is not None:
            flt.append(f"Release {it['release']}")
        print(f"  {it['title'][:44]:<44} Ep {str(it.get('last_episode')):<5} "
              f"{'/'.join(flt) or 'alle Releases':<18} {it['id']}")
        print(f"      zuletzt geprueft: {it.get('last_checked_at') or '-'}")
    return 0


def cmd_remove(args) -> int:
    rc = 0
    for needle in args.names:
        res = remove_entry(needle, watchlist_path=args.watchlist_path)
        print(("✓ " if res.get("ok") else "✗ ") + res.get("message", ""))
        rc = rc or (0 if res.get("ok") else 1)
    return rc


def cmd_search(args) -> int:
    hits = search(args.query)
    if args.json:
        _emit([asdict(h) for h in hits], args.pretty)
        return 0
    if not hits:
        print("Keine Treffer")
        return 1
    for i, h in enumerate(hits, 1):
        print(_fmt_hit(i, h))
        print(f"      slug: {h.slug}")
    return 0


def cmd_check(args) -> int:
    slug = args.slug or os.getenv("ANIME_SLUG")
    query = args.query or os.getenv("ANIME_QUERY")
    if not slug and not query:
        print("--slug oder --query wird gebraucht", file=sys.stderr)
        return 1
    try:
        result = check(slug=slug, query=query, language=args.language, release=args.release,
                       update_state=not args.no_state, state_path=args.state_path)
    except Exception as exc:  # noqa: BLE001
        _emit({"ok": False, "error": "exception", "message": str(exc)}, args.pretty)
        return 1

    if args.only_new and not result.get("is_new"):
        return 0
    result.pop("all_releases", None)
    _emit(result, args.pretty)
    log(result.get("message", ""))
    return 0 if result.get("ok") else 2


def cmd_check_all(args) -> int:
    try:
        result = check_watchlist(only_new=args.only_new, watchlist_path=args.watchlist_path,
                                 update=not args.no_state, only_id=args.id)
    except Exception as exc:  # noqa: BLE001
        _emit({"ok": False, "error": "exception", "message": str(exc)}, args.pretty)
        return 1

    if args.only_new and not result["new"]:
        return 0
    for r in result.get("results", []):
        r.pop("all_releases", None)
        r.pop("releases", None)
    _emit(result, args.pretty)
    log(result["message"])
    return 0


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--watchlist-path", default=WATCHLIST_PATH, help=f"Default {WATCHLIST_PATH}")
    common.add_argument("--pretty", action="store_true", help="JSON eingerueckt")
    common.add_argument("--json", action="store_true", help="Ausgabe als JSON")

    ap = argparse.ArgumentParser(description="Anime-Loads Episode-Monitor mit Watchlist")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("add", parents=[common], help="Anime(s) in die Watchlist aufnehmen")
    p.add_argument("names", nargs="*", help="ein oder mehrere Anime-Namen")
    p.add_argument("--file", help="Textdatei, ein Name pro Zeile")
    p.add_argument("--slug", help="direkt per Slug aufnehmen, ohne Suche")
    p.add_argument("--language", help="Tonspur-Filter: de, ja/jp, en")
    p.add_argument("--release", type=int, help="nur dieses Release")
    p.add_argument("--yes", action="store_true", help="nicht fragen (bricht bei Mehrdeutigkeit ab)")
    p.set_defaults(func=cmd_add)

    p = sub.add_parser("list", parents=[common], help="Watchlist anzeigen")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("remove", parents=[common], help="Eintrag entfernen (id, slug oder Titel)")
    p.add_argument("names", nargs="+")
    p.set_defaults(func=cmd_remove)

    p = sub.add_parser("search", parents=[common], help="nur suchen, nichts aendern")
    p.add_argument("query")
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("check-all", parents=[common], help="taeglicher Lauf ueber die Watchlist")
    p.add_argument("--only-new", action="store_true", help="nur ausgeben wenn es Neues gibt")
    p.add_argument("--no-state", action="store_true", help="Watchlist nicht aktualisieren")
    p.add_argument("--id", help="nur diesen Eintrag pruefen")
    # Kein set_defaults(json=True): argparse teilt die Action-Objekte mit den
    # anderen Subparsern (parents=), das wuerde ueberall JSON erzwingen.
    p.set_defaults(func=cmd_check_all)

    p = sub.add_parser("check", parents=[common], help="einzelnen Anime pruefen (ohne Watchlist)")
    p.add_argument("--slug")
    p.add_argument("--query")
    p.add_argument("--language")
    p.add_argument("--release", type=int)
    p.add_argument("--state-path", default=STATE_PATH)
    p.add_argument("--no-state", action="store_true")
    p.add_argument("--only-new", action="store_true")
    p.set_defaults(func=cmd_check)

    return ap


def main(argv: List[str] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # Rueckwaerts-kompatibel: "monitor.py --slug x" = "monitor.py check --slug x"
    if argv and argv[0].startswith("--") and argv[0] not in ("--help", "-h", "--version"):
        argv.insert(0, "check")

    ap = build_parser()
    args = ap.parse_args(argv)
    if not getattr(args, "func", None):
        ap.print_help()
        return 1
    return args.func(args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nAbgebrochen", file=sys.stderr)
        sys.exit(130)
