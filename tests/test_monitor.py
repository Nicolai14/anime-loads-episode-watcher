#!/usr/bin/env python3
"""
Tests fuer monitor.py - ohne Netz, ohne pytest.

    python tests/test_monitor.py

Die Fixtures unten sind auf die Struktur von anime-loads.org nachgebaut:
Release-Tabs (a[href="#download_N"]), Metadaten-Tabelle je Tab und die
Episodenliste (div#downloads_episodes_N mit a.list-group-item[data-loop]).
Wenn die Seite ihr Markup aendert, brechen genau diese Tests - dann ist der
Parser dran.
"""

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import monitor  # noqa: E402


# --------------------------------------------------------------- Fixtures

def _release_tab(idx, label, dub_flags, sub_flags):
    dub = " ".join(f'<i class="flag flag-{f}"></i>' for f in dub_flags)
    sub = " ".join(f'<i class="flag flag-{f}"></i>' for f in sub_flags)
    return (
        f'<li><a href="#download_{idx}" data-toggle="pill" role="tab" aria-controls="download_{idx}">'
        f'<i class="fas fa-fw fa-cloud-download-alt"></i> {label}<br/>'
        f'<i class="fas fa-fw fa-volume-up"></i> {dub} | '
        f'<i class="fas fa-fw fa-closed-captioning"></i> {sub}</a></li>'
    )


def _release_pane(idx, group, resolution, dub_flags, sub_flags, modified, episodes):
    dub = " ".join(f'<i class="flag flag-{f}"></i>' for f in dub_flags)
    sub = " ".join(f'<i class="flag flag-{f}"></i>' for f in sub_flags)
    items = [
        f'<a class="list-group-item" data-loop="cnl" href="#downloads_episodes_{idx}_cnl">'
        f"<span><strong>Click'n'Load alle Folgen!</strong></span></a>"
    ]
    for i, (num, title) in enumerate(episodes):
        items.append(
            f'<a class="list-group-item" data-loop="{i}" href="#downloads_episodes_{idx}_{i}">'
            f"<span><strong>{num}</strong> Episode {num}: {title}</span></a>"
        )
    return (
        f'<div class="tab-pane" id="download_{idx}">'
        '<table class="table"><tbody>'
        f'<tr><th>Release Gruppe</th><td><a href="#">{group}</a></td></tr>'
        f"<tr><th>Auflösung</th><td>{resolution}</td></tr>"
        f'<tr><th>Sprache</th><td>{dub}</td></tr>'
        f'<tr><th>Untertitel</th><td>{sub}</td></tr>'
        f'<tr><th>Letzte Änderung</th><td class="modified">{modified}</td></tr>'
        "</tbody></table>"
        f'<div class="list-group" id="downloads_episodes_{idx}">' + "".join(items) + "</div>"
        "</div>"
    )


EPISODES_JP = [("01", "Anfang"), ("02", "Mitte"), ("03", "Ende")]
EPISODES_DE = [("01", "Anfang"), ("02", "Mitte")]

ANIME_HTML = (
    "<html><body><h1>Testanime</h1>"
    '<ul class="nav nav-pills">'
    + _release_tab(1, "Release 1: 1080p", ["jp"], ["de"])
    + _release_tab(2, "Release 2: 720p", ["jp", "de"], ["de"])
    + "</ul>"
    '<div class="tab-content">'
    + _release_pane(1, "SubGruppe", "1920x1080", ["jp"], ["de"], "01.02.2026 10:00", EPISODES_JP)
    + _release_pane(2, "DubGruppe", "1280x720", ["jp", "de"], ["de"], "20.01.2026 09:00", EPISODES_DE)
    + "</div></body></html>"
)


def _search_hit(slug, title, kind, year, episodes, status, dub_flags, sub_flags):
    dub = " ".join(f'<i class="flag flag-{f}"></i>' for f in dub_flags)
    sub = " ".join(f'<i class="flag flag-{f}"></i>' for f in sub_flags)
    url = f"https://www.anime-loads.org/media/{slug}"
    return (
        '<div class="row"><div class="panel panel-default"><div class="panel-body">'
        f'<div class="list-status" data-id="1"><a class="label label-success">{status}</a></div>'
        '<div class="row"><div class="col-sm-5"><div class="cover-wrap">'
        f'<a class="cover-img" href="{url}"><img alt="cover"/></a></div></div>'
        '<div class="col-sm-7">'
        f'<h4 class="title-list"><strong><a href="{url}">{title}</a></strong></h4>'
        '<div class="label-group">'
        f'<a class="label label-gold" href="/anime-series">{kind}</a>'
        f'<a class="label label-gold" href="/year/{year}">{year}</a>'
        f'<span class="label label-gold">{episodes}</span>'
        "</div>"
        f'<div class="mt10 mb10"><i class="fas fa-fw fa-volume-up"></i> {dub} | '
        f'<i class="fas fa-fw fa-closed-captioning"></i> {sub}</div>'
        "</div></div></div></div></div>"
    )


SEARCH_HTML = (
    "<html><body>"
    + _search_hit("testanime", "Testanime", "Anime Serie", "2026", "3/12", "Laufend", ["jp"], ["de"])
    + _search_hit("testanime-season-2", "Testanime: Staffel 2", "Anime Serie", "2027", "1/12",
                  "Laufend", ["jp", "de"], ["de"])
    + "</body></html>"
)


def mock_pages(anime_html=ANIME_HTML, search_html=SEARCH_HTML):
    monitor.fetch_html = lambda url: search_html if "/search" in url else anime_html


def mock_failure():
    def boom(url):
        raise RuntimeError("net::ERR_CONNECTION_RESET")
    monitor.fetch_html = boom


def tmp_path(name):
    return os.path.join(tempfile.mkdtemp(), name)


# ------------------------------------------------------------------ Tests

def test_parse_releases():
    mock_pages()
    rels = monitor.parse_releases(ANIME_HTML)
    assert monitor.parse_title(ANIME_HTML) == "Testanime"
    assert len(rels) == 2, rels

    first = rels[0]
    assert first.index == 1
    assert first.label == "Release 1: 1080p"
    assert first.group == "SubGruppe"
    assert first.resolution == "1920x1080"
    assert first.languages == ["jp"]
    assert first.subtitles == ["de"]
    assert first.modified == "01.02.2026 10:00"
    # Der "Click'n'Load alle Folgen"-Eintrag ist keine Episode
    assert first.episode_count == 3
    assert first.latest_episode == "03"
    assert first.latest_title == "Episode 03: Ende"

    assert rels[1].languages == ["jp", "de"]
    assert rels[1].episode_count == 2


def test_language_filter():
    mock_pages()
    # ohne Filter gewinnt das Release mit der hoechsten Episode
    assert monitor.inspect_anime("testanime")["release"]["index"] == 1
    # deutsche Tonspur gibt es nur in Release 2
    de = monitor.inspect_anime("testanime", language="de")
    assert de["release"]["index"] == 2
    assert de["latest_episode"] == "02"
    # ja ist ein Alias fuer das jp-Flag der Seite
    assert monitor.inspect_anime("testanime", language="ja")["ok"] is True
    # nichts passt -> sauberer Fehler mit Alternativen
    none = monitor.inspect_anime("testanime", language="fr")
    assert none["ok"] is False
    assert none["error"] == "no_matching_release"
    assert len(none["available_releases"]) == 2
    # einzelnes Release
    assert monitor.inspect_anime("testanime", release=2)["release"]["index"] == 2


def test_search_and_disambiguation():
    mock_pages()
    hits = monitor.search("testanime")
    assert [h.slug for h in hits] == ["testanime", "testanime-season-2"]

    first = hits[0]
    assert first.title == "Testanime"
    assert first.kind == "Anime Serie"
    assert first.year == "2026"
    assert first.episodes == "3/12"
    assert first.status == "Laufend"
    assert first.languages == ["jp"]
    assert first.subtitles == ["de"]

    # exakter Titel -> keine Rueckfrage
    assert monitor.exact_match("testanime", hits).slug == "testanime"
    assert monitor.exact_match("Testanime: Staffel 2", hits).slug == "testanime-season-2"
    # unklar -> None, der Aufrufer muss fragen
    assert monitor.exact_match("test", hits) is None


def test_watchlist_roundtrip():
    mock_pages()
    wl = tmp_path("watchlist.json")

    added = monitor.add_entry("testanime", title="Testanime", watchlist_path=wl)
    assert added["ok"] is True
    assert added["added"]["last_episode"] == "03"

    # zweimal aufnehmen geht nicht
    again = monitor.add_entry("testanime", title="Testanime", watchlist_path=wl)
    assert again["error"] == "already_watched"

    # direkt nach dem Aufnehmen darf nichts gemeldet werden
    res = monitor.check_watchlist(watchlist_path=wl)
    assert (res["checked"], res["new"]) == (1, 0), res

    # Stand zuruecksetzen = neue Episode simulieren
    items = monitor.load_watchlist(wl)
    items[0]["last_episode"] = "02"
    monitor.save_watchlist(items, wl)

    res = monitor.check_watchlist(only_new=True, watchlist_path=wl)
    assert res["new"] == 1
    new = res["new_episodes"][0]
    assert (new["episode"], new["previous_episode"]) == ("03", "02")
    assert "Episode 03" in new["text"]
    assert new["url"].endswith("/media/testanime")

    # zweiter Lauf meldet nicht erneut
    assert monitor.check_watchlist(watchlist_path=wl)["new"] == 0

    # Titel aus der Watchlist gewinnt gegen die H1 der Seite
    items = monitor.load_watchlist(wl)
    items[0]["title"] = "Testanime (Staffel 1)"
    items[0]["last_episode"] = "01"
    monitor.save_watchlist(items, wl)
    res = monitor.check_watchlist(watchlist_path=wl)
    assert res["new_episodes"][0]["title"] == "Testanime (Staffel 1)"

    removed = monitor.remove_entry("testanime", watchlist_path=wl)
    assert removed["ok"] is True
    assert monitor.load_watchlist(wl) == []


def test_single_check_state():
    mock_pages()
    state = tmp_path("state.json")

    first = monitor.check(slug="testanime", state_path=state)
    assert (first["first_check"], first["is_new"]) == (True, False)
    assert first["latest_episode"] == "03"

    second = monitor.check(slug="testanime", state_path=state)
    assert (second["first_check"], second["is_new"]) == (False, False)
    assert second["previous_episode"] == "03"

    # Filter bekommt einen eigenen Schluessel
    monitor.check(slug="testanime", language="de", state_path=state)
    assert sorted(monitor.load_state(state)) == ["testanime", "testanime|de|"]


def test_fetch_failure_is_json():
    wl = tmp_path("watchlist.json")
    mock_pages()
    monitor.add_entry("testanime", title="Testanime", watchlist_path=wl)

    mock_failure()
    monitor.FETCH_ATTEMPTS = 1
    res = monitor.check_watchlist(watchlist_path=wl)
    assert res["failed"] == 1
    assert res["results"][0]["error"] == "page_unreadable"
    # Der gemerkte Stand darf durch einen Fehlversuch nicht verloren gehen
    assert monitor.load_watchlist(wl)[0]["last_episode"] == "03"

    single = monitor.check(slug="testanime", state_path=tmp_path("state.json"))
    assert single["ok"] is False and single["error"] == "page_unreadable"
    mock_pages()


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"  ok    {fn.__name__}")
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL  {fn.__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  ERROR {fn.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{len(tests) - failed}/{len(tests)} Tests ok")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
