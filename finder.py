"""Find new shows with the Movie of the Night API.

The free plan has a monthly limit, so searches are saved for a week, and a show
that's already saved is only fetched again once its copy is a month old.
"""

import json
import re
import urllib.error
import urllib.parse
import urllib.request

import catalog
import start

API = "https://api.movieofthenight.com/v4"
KEEP_SEARCH = "-7 days"
KEEP_SHOW = "-30 days"

SCHEMA = """
CREATE TABLE IF NOT EXISTS searches (
    query       TEXT NOT NULL,
    kind        TEXT NOT NULL,              -- series; movie later
    results     TEXT NOT NULL,              -- JSON, only what the page needs
    at          TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (query, kind)
);
"""


class FindError(Exception):
    """Something to tell the person who's searching."""


def ask(db, path, **query):
    """One API request. Remembers how much of the month's quota is gone."""
    url = f"{API}{path}?{urllib.parse.urlencode({'country': 'us', **query})}"
    request = urllib.request.Request(
        url, headers={"X-API-Key": start.KEY, "User-Agent": "tv/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=30) as reply:
            data = json.load(reply)
            headers = reply.headers
    except urllib.error.HTTPError as error:
        if error.code == 429:
            raise FindError("This month's lookups are used up, or came too fast.")
        if error.code in (401, 403):
            raise FindError("The lookup service refused the API key in config.json.")
        if error.code == 404:
            raise FindError("The lookup service doesn't have that show.")
        raise FindError(f"The lookup service had a problem (HTTP {error.code}).")
    except (OSError, ValueError):
        raise FindError("Can't reach the lookup service. Try again in a minute.")
    used, limit = headers.get("X-Quota-Used"), headers.get("X-Quota-Granted")
    if used and limit and used.isdigit() and limit.isdigit():
        catalog.save_setting(db, "quota", {"used": int(used), "limit": int(limit),
                                           "resets": headers.get("X-Quota-Reset")})
    return data


def trim(item):
    options = item.get("streamingOptions", {}).get("us", [])
    return {
        "id": item["imdbId"], "title": item["title"],
        "year": item.get("firstAirYear") or item.get("releaseYear"),
        "overview": item.get("overview") or "",
        "poster": item.get("imageSet", {}).get("verticalPoster", {}).get("w240"),
        "services": sorted({o["service"]["id"] for o in options
                            if o["type"] in ("subscription", "free")}),
    }


def search(db, text, kind="series"):
    """Shows matching a title, the ones you can play first."""
    query = " ".join(text.lower().split())
    db.executescript(SCHEMA)
    row = db.execute("SELECT results FROM searches WHERE query = ? AND kind = ? "
                     "AND at > datetime('now', ?)", (query, kind, KEEP_SEARCH)).fetchone()
    if row:
        results = json.loads(row["results"])
    else:
        found = ask(db, "/shows/search/title", title=query, show_type=kind,
                    series_granularity="show")
        results = [trim(item) for item in found if item.get("imdbId")]
        with db:
            db.execute("DELETE FROM searches WHERE at <= datetime('now', ?)", (KEEP_SEARCH,))
            db.execute("INSERT OR REPLACE INTO searches (query, kind, results) "
                       "VALUES (?, ?, ?)", (query, kind, json.dumps(results)))
    mine = catalog.my_services(db)  # now, so a change of services needs no new search
    favorites = {r["imdb_id"] for r in db.execute("SELECT imdb_id FROM shows WHERE favorite")}
    for r in results:
        has = [s for s in r.pop("services") if s in mine and s in start.ROKU_APP]
        r["service"] = min(has, default=None, key=lambda s: catalog.PREFERRED.index(s)
                           if s in catalog.PREFERRED else len(catalog.PREFERRED))
        r["favorite"] = r["id"] in favorites
    return sorted(results, key=lambda r: r["service"] is None)


def load(db, imdb_id):
    """Save a show's episodes, so it can be browsed and played. Adds it to no list."""
    if not re.fullmatch(r"tt\d+", imdb_id):
        raise FindError("Which show?")
    saved = db.execute("SELECT *, updated_at > datetime('now', ?) AS fresh "
                       "FROM shows WHERE imdb_id = ?", (KEEP_SHOW, imdb_id)).fetchone()
    if saved and saved["fresh"]:
        return
    try:
        show = ask(db, f"/shows/{imdb_id}", series_granularity="episode")
        catalog.save_show(db, show, favorite=False)
    except (FindError, ValueError) as error:
        if saved:
            return  # an old copy beats none
        raise error if isinstance(error, FindError) else FindError(
            "There are no episodes listed for that show.")
    catalog.fix(db, show["id"])
