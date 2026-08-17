#!/usr/bin/env python3
"""
HTTP-Wrapper um monitor.py - fuer n8n (HTTP-Request-Node) und den Telegram-Bot.

    uvicorn api:app --host 0.0.0.0 --port 8099

Der taegliche Lauf ist ein einziger Request:
    GET /check-all?only_new=true

Aufnehmen laeuft in zwei Schritten, damit die Rueckfrage ("welche Staffel?")
auch im Chat funktioniert:
    GET  /search?q=attack+on+titan      -> Kandidaten mit slug/Jahr/Staffel
    POST /watchlist {"slug": "..."}     -> aufnehmen, aktueller Stand gilt als bekannt

Optionaler Schutz: MONITOR_TOKEN setzen, dann muss jeder Request
"X-Monitor-Token: <token>" mitschicken.
"""

import asyncio
import os
from dataclasses import asdict
from typing import List, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from pydantic import BaseModel, Field

import monitor

STATE_PATH = os.getenv("STATE_PATH", monitor.STATE_PATH)
WATCHLIST_PATH = os.getenv("WATCHLIST_PATH", monitor.WATCHLIST_PATH)
MONITOR_TOKEN = os.getenv("MONITOR_TOKEN", "")
# Playwright ist sync und startet einen Browser -> nur ein Check zur Zeit.
_lock = asyncio.Lock()

app = FastAPI(title="Anime-Loads Episode-Monitor", version="2.0")


def require_token(x_monitor_token: Optional[str] = Header(default=None)):
    if MONITOR_TOKEN and x_monitor_token != MONITOR_TOKEN:
        raise HTTPException(status_code=401, detail="ungueltiger oder fehlender X-Monitor-Token")


async def _blocking(fn, **kwargs):
    """Playwright blockiert -> Threadpool, und immer nur einer."""
    async with _lock:
        return await asyncio.to_thread(fn, **kwargs)


class AddItem(BaseModel):
    slug: Optional[str] = Field(default=None, description="bevorzugt - aus /search")
    query: Optional[str] = Field(default=None, description="Alternative: Suchbegriff, muss eindeutig sein")
    title: Optional[str] = None
    language: Optional[str] = Field(default=None, description="Tonspur: de, ja/jp, en")
    release: Optional[int] = None
    baseline: str = Field(default="current", description="current = jetziger Stand gilt als bekannt, none = alles melden")


class AddBatch(BaseModel):
    items: List[AddItem] = Field(default_factory=list)


@app.get("/health")
def health():
    items = monitor.load_watchlist(WATCHLIST_PATH)
    return {"ok": True, "base_url": monitor.BASE_URL, "watched": len(items),
            "watchlist_path": WATCHLIST_PATH, "state_path": STATE_PATH}


# ------------------------------------------------------------------ Suchen


@app.get("/search", dependencies=[Depends(require_token)])
async def search_endpoint(q: str = Query(min_length=2, description="Anime-Name")):
    hits = await _blocking(monitor.search, query=q)
    exact = monitor.exact_match(q, hits)
    return {
        "ok": True,
        "query": q,
        "count": len(hits),
        # eindeutig -> n8n/Bot kann direkt aufnehmen, sonst nachfragen
        "unambiguous": asdict(exact) if exact else None,
        "candidates": [asdict(h) for h in hits],
    }


@app.get("/releases", dependencies=[Depends(require_token)])
async def releases_endpoint(slug: str):
    """Releases eines Anime - fuer die Rueckfrage 'welche Sprache/Gruppe?'."""
    info = await _blocking(monitor.inspect_anime, slug=slug)
    if not info.get("ok"):
        return info
    return {"ok": True, "slug": slug, "title": info["title"],
            "latest_episode": info["latest_episode"], "releases": info["all_releases"]}


# --------------------------------------------------------------- Watchlist


@app.get("/watchlist", dependencies=[Depends(require_token)])
def get_watchlist():
    items = monitor.load_watchlist(WATCHLIST_PATH)
    return {"ok": True, "count": len(items), "items": items}


@app.post("/watchlist", dependencies=[Depends(require_token)])
async def post_watchlist(item: AddItem):
    slug, title = item.slug, item.title

    if not slug:
        if not item.query:
            raise HTTPException(status_code=400, detail="slug oder query wird gebraucht")
        hits = await _blocking(monitor.search, query=item.query)
        if not hits:
            return {"ok": False, "error": "no_search_result", "query": item.query,
                    "message": f"Keine Treffer fuer '{item.query}'"}
        exact = monitor.exact_match(item.query, hits)
        if not exact and len(hits) > 1:
            # Genau hier fragt der Bot / n8n nach
            return {"ok": False, "error": "ambiguous", "query": item.query,
                    "message": f"'{item.query}' ist nicht eindeutig - bitte slug mitschicken",
                    "candidates": [asdict(h) for h in hits]}
        pick = exact or hits[0]
        slug, title = pick.slug, pick.title

    return await _blocking(
        monitor.add_entry, slug=slug, title=title, language=item.language,
        release=item.release, watchlist_path=WATCHLIST_PATH, baseline=item.baseline,
    )


@app.post("/watchlist/batch", dependencies=[Depends(require_token)])
async def post_watchlist_batch(batch: AddBatch):
    """Mehrere auf einmal. Mehrdeutige kommen als 'needs_choice' zurueck."""
    if not batch.items:
        raise HTTPException(status_code=400, detail="items ist leer")

    added, needs_choice, failed = [], [], []
    for item in batch.items:
        try:
            res = await post_watchlist(item)
        except HTTPException as exc:
            failed.append({"ok": False, "error": "bad_item", "message": exc.detail})
            continue
        except Exception as exc:  # noqa: BLE001
            failed.append({"ok": False, "error": "exception", "message": str(exc)})
            continue

        if res.get("ok"):
            added.append(res["added"])
        elif res.get("error") == "ambiguous":
            needs_choice.append(res)
        else:
            failed.append(res)

    return {"ok": True, "added": added, "needs_choice": needs_choice, "failed": failed,
            "message": f"{len(added)} aufgenommen, {len(needs_choice)} brauchen eine Auswahl, {len(failed)} Fehler"}


@app.delete("/watchlist", dependencies=[Depends(require_token)])
def delete_watchlist(id: str = Query(description="id, slug oder Titel")):
    return monitor.remove_entry(id, watchlist_path=WATCHLIST_PATH)


# ------------------------------------------------------------------ Checks


@app.get("/check-all", dependencies=[Depends(require_token)])
async def check_all(
    only_new: bool = Query(default=False, description="nur neue Episoden zurueckgeben"),
    update: bool = Query(default=True, description="false = Stand nicht fortschreiben (Testlauf)"),
    id: Optional[str] = Query(default=None, description="nur diesen Eintrag pruefen"),
):
    """Der taegliche Lauf. Ein Request, alle beobachteten Animes."""
    try:
        result = await _blocking(monitor.check_watchlist, only_new=only_new,
                                 watchlist_path=WATCHLIST_PATH, update=update, only_id=id)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "exception", "message": str(exc)}
    for r in result.get("results", []):
        r.pop("all_releases", None)
        r.pop("releases", None)
    return result


@app.get("/check", dependencies=[Depends(require_token)])
async def check_one(
    slug: Optional[str] = Query(default=None),
    query: Optional[str] = Query(default=None),
    language: Optional[str] = Query(default=None),
    release: Optional[int] = Query(default=None),
    update_state: bool = Query(default=True),
):
    """Einzelabfrage ohne Watchlist (eigener State in monitor_state.json)."""
    if not slug and not query:
        raise HTTPException(status_code=400, detail="slug oder query wird gebraucht")
    try:
        result = await _blocking(monitor.check, slug=slug, query=query, language=language,
                                 release=release, update_state=update_state, state_path=STATE_PATH)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "exception", "message": str(exc), "slug": slug, "query": query}
    result.pop("all_releases", None)
    return result


@app.get("/state", dependencies=[Depends(require_token)])
def get_state():
    return monitor.load_state(STATE_PATH)


@app.delete("/state", dependencies=[Depends(require_token)])
def clear_state(slug: Optional[str] = Query(default=None, description="leer = alles vergessen")):
    state = monitor.load_state(STATE_PATH)
    if slug is None:
        removed = list(state.keys())
        state = {}
    else:
        removed = [k for k in state if k == slug or k.startswith(f"{slug}|")]
        for k in removed:
            state.pop(k)
    monitor.save_state(state, STATE_PATH)
    return {"removed": removed}
