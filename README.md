# anime-loads-episode-watcher

Watches anime-loads.org and tells you when a new episode is available. Built as
an HTTP endpoint for n8n, also works as a plain CLI. Read-only — no downloads,
no Click'n'Load.

How it works:

1. `add` — add an anime by name. If the name is ambiguous (seasons, movies,
   OADs) you get asked which one, then optionally which language or release.
2. The entry goes into `output/watchlist.json` and the current episode becomes
   the baseline, so the first run never fires a false alarm.
3. `check-all` runs daily and returns only what changed.

## Quick start

```bash
cp .env.example .env
docker compose up -d
curl localhost:8099/health
```

The first build takes a few minutes: Playwright ships a Chromium, which is
needed because the site sits behind DDoS-Guard.

## Adding an anime

```bash
docker compose run --rm -it --entrypoint python anime-monitor monitor.py add "frieren"
```

```
'frieren' ist nicht eindeutig - welchen meinst du?
   1) Frieren: Nach dem Ende der Reise - Staffel 2   Anime Serie | 2026 | 10/10 | Ton jp/de/en
   2) Frieren: Nach dem Ende der Reise               Anime Serie | 2023 | 28/28 | Ton jp/de
Auswahl [1-2, s = ueberspringen]: 2

Frieren: Nach dem Ende der Reise: 7 Release(s)
   1) Release 1: 720p    DK             Ton jp/de  Sub de/en   28 Episoden, neuste 28
   ...
   0) alle Releases beobachten (empfohlen)   d) nur deutsche Tonspur   j) nur japanisch
Auswahl [0]: d

✓ 'Frieren: Nach dem Ende der Reise' aufgenommen, Stand: Episode 28
```

Several at once (you get asked per anime), or skip the prompts entirely:

```bash
python monitor.py add "frieren" "one piece" "dan da dan"
python monitor.py add --file animes.txt
python monitor.py add --slug sousou-no-frieren --language de
```

## CLI

| Command | What it does |
|---|---|
| `add [names...]` | add, asks when the name is ambiguous |
| `add --slug X [--language de] [--release 5]` | add without prompts |
| `list` / `remove <id\|slug\|title>` | show / drop entries |
| `search "name"` | search only, changes nothing |
| `check-all [--only-new]` | the daily run, JSON on stdout |
| `check --slug X` | one-off check, separate from the watchlist |

`--only-new` prints nothing when nothing changed, which is what you want in
cron. JSON goes to stdout, logs to stderr. Exit codes: `0` ok, `1` error,
`2` page unreadable, `3` choice required.

## HTTP API

| Endpoint | What it does |
|---|---|
| `GET /health` | liveness + number of watched anime |
| `GET /check-all?only_new=true` | **the daily run** |
| `GET /check-all?update=false` | dry run, does not advance the baseline |
| `GET /search?q=frieren` | candidates with slug, year, season, status |
| `GET /releases?slug=...` | releases of one anime |
| `GET /watchlist` / `DELETE /watchlist?id=...` | list / remove |
| `POST /watchlist` `{"slug":"..."}` or `{"query":"..."}` | add |
| `POST /watchlist/batch` `{"items":[…]}` | add several |
| `GET /check?slug=...` | one-off check |

`POST /watchlist` with a `query` answers `{"error": "ambiguous", "candidates":
[...]}` when the name is not unique — send the chosen `slug` back. That is what
makes the same prompt work from a chat bot.

Set `MONITOR_TOKEN` and every request needs the header
`X-Monitor-Token: <token>`.

`check-all` returns:

```json
{
  "ok": true, "checked": 4, "new": 1, "failed": 0,
  "new_episodes": [
    {
      "id": "sousou-no-frieren|de|",
      "title": "Frieren: Nach dem Ende der Reise",
      "episode": "28",
      "episode_title": "Weil es peinlich wäre, wenn man sich wiedersähe",
      "previous_episode": "27",
      "release": "Release 1: 720p",
      "group": "DK",
      "url": "https://www.anime-loads.org/media/sousou-no-frieren",
      "text": "Neue Episode: … (ready-made notification text)"
    }
  ],
  "message": "Neue Episoden: Frieren Ep 28"
}
```

Only changes since the last run are reported, so checking twice a day does not
send a second message.

## n8n

Import `n8n/anime-monitor.workflow.json`:

**Schedule (daily) → HTTP Request `/check-all?only_new=true` → IF `new > 0` →
Split Out `new_episodes` → Telegram**

Pick your bot credential in the Telegram node and set `chatId`; the message text
is prefilled, or use `{{ $json.text }}`. Keep the HTTP timeout high (600s) — the
first page load takes ~5s, each further one ~2s.

URL is `http://anime-monitor:8099/…` when n8n runs in the same Docker network,
otherwise `http://host.docker.internal:8099/…` or the server IP.

Without n8n, cron works too:

```
0 8 * * * docker exec anime-monitor python monitor.py check-all --only-new
```

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `MONITOR_PORT` | `8099` | host port |
| `WATCHLIST_PATH` | `/app/output/watchlist.json` | watched anime + last state |
| `STATE_PATH` | `/app/output/monitor_state.json` | state of one-off `check` calls |
| `MONITOR_TOKEN` | – | if set, `X-Monitor-Token` is required |
| `PAGE_TIMEOUT` | `120000` | ms before a page load is given up |
| `FETCH_ATTEMPTS` | `3` | attempts per page (first one often only clears DDoS-Guard) |
| `RETRY_DELAY` | `3` | seconds between attempts |
| `REQUEST_DELAY` | `2` | seconds between two anime in one run |
| `BASE_URL` | `https://www.anime-loads.org` | in case the domain changes |

The slug is the part after `/media/` in the URL. Language flags on the site are
`jp`/`de`/`gb`; `ja` and `en` are accepted as aliases.

## Notes

An anime page has several release tabs (groups, resolutions, languages), each
with its own episode list. Without a filter the highest episode number across
all releases wins, so you hear about it as soon as *any* release moves ahead.
`--language de` counts only German-dubbed releases, `--release N` only one.
Each filter is its own watchlist entry (`slug|language|release`), so sub and dub
can be watched separately.

All page loads in one run share a single browser, which keeps the DDoS-Guard
cookie: the first page takes ~5s, every one after that ~2s. If the site cannot
be read, the service returns `{"ok": false, "error": "page_unreadable"}` instead
of crashing and leaves the stored state untouched. One check at a time —
Playwright is synchronous and the API serialises requests.

## Development

```bash
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
playwright install chromium

python tests/test_monitor.py     # parser + watchlist logic, no network
WATCHLIST_PATH=./output/watchlist.json python monitor.py add "frieren"
```

Tests run against hand-built fixtures, so they need no network and no browser.
If the site changes its markup, `test_parse_releases` and
`test_search_and_disambiguation` are the ones that break.
