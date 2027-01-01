"""Find new shows.

Movie of the Night knows where a show streams and how to start it, but it's missing
some shows. TVmaze knows nearly every show but not where to watch, and Roku's site can
start many of the missing ones (see rokuweb.py). A search asks all three, so a show
without links still turns up.

Movie of the Night's free plan has a monthly limit, so searches are saved for a week, and a show
that's already saved is only fetched again once its copy is a month old.
"""

import json
import re
import threading
import urllib.error
import urllib.parse
import urllib.request

import catalog
import readers
import repair
import rokuweb
import start

API = "https://api.movieofthenight.com/v4"
KEEP_SEARCH = "-7 days"
KEEP_SHOW = "-30 days"
KEEP_LISTS = "-20 hours"  # so a daily show has today's episode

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


def tvmaze(text):
    """TVmaze's matches, best first, or None if it can't be reached."""
    url = f"{repair.API}/search/shows?{urllib.parse.urlencode({'q': text})}"
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "tv/1.0"})
        with urllib.request.urlopen(request, timeout=8) as reply:
            shows = [match["show"] for match in json.load(reply)]
        return [{
            "id": s["externals"]["imdb"] or f"tvmaze:{s['id']}", "title": s["name"],
            "year": int(s["premiered"][:4]) if s["premiered"] else None,
            "overview": repair.clean(s["summary"]),
            "poster": (s["image"] or {}).get("medium"), "offers": [], "on": [],
            "airs": ("Aired on " if s["status"] == "Ended" else "Airs on ") + channel["name"]
                    if (channel := s["network"] or s["webChannel"]) else "",
        } for s in shows]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def merge(results, others, query):
    """Put the best TVmaze matches in order with ours, adding the shows we lack."""
    rank = {o["id"]: n for n, o in enumerate(others)}
    airs = {o["id"]: o["airs"] for o in others}
    for r in results:
        r["airs"] = airs.get(r["id"], "")
    have = {r["id"] for r in results} | {(repair.plain(r["title"]), r["year"]) for r in results}
    wanted = set(repair.plain(query).split())
    extra = [o for o in others if o["id"] not in have
             and (repair.plain(o["title"]), o["year"]) not in have
             and wanted <= set(repair.plain(o["title"]).split())]
    return sorted(results + extra[:5], key=lambda r: rank.get(r["id"], len(others)))


def carriers(options):
    """Names of everything a show streams on, whether or not we can play it.

    A channel only sold inside other apps says so: HBO Max through Hulu.
    """
    ours = {name.casefold(): name for name in catalog.NAMES.values()}

    def name(source):
        text = catalog.NAMES.get(source["id"]) or source.get("name") or source["id"]
        text = text.removesuffix(" Premium Plus")  # Peacock's name inside Prime
        return ours.get(text.casefold(), text)

    direct = {name(o["service"]): None for kind in ("subscription", "free")
              for o in options if o["type"] == kind}
    inside = {}
    for o in options:
        if o["type"] == "addon" and o.get("addon") and name(o["addon"]) not in direct:
            inside.setdefault(name(o["addon"]), {})[name(o["service"])] = None
    together = {}  # channels sold in the same apps
    for channel, apps in inside.items():
        together.setdefault(tuple(sorted(apps)), []).append(channel)
    names = [*direct, *(f"{' and '.join(channels)} through {' or '.join(apps)}"
                        for apps, channels in together.items())]
    return names or (["buy"] if options else [])


def trim(item):
    options = item.get("streamingOptions", {}).get("us", [])
    return {
        "id": item["imdbId"], "title": item["title"],
        "year": item.get("firstAirYear") or item.get("releaseYear"),
        "overview": item.get("overview") or "",
        "poster": item.get("imageSet", {}).get("verticalPoster", {}).get("w240"),
        "offers": sorted({catalog.offer({
            "service": o["service"]["id"], "type": o["type"],
            "addon": (o.get("addon") or {}).get("id")}) for o in options} - {None}),
        "on": carriers(options),
    }


def search(db, text, kind="series"):
    """Shows matching a title: that exact title first, then ones you can play, and among
    those the ones with every word."""
    query = " ".join(text.lower().split())
    db.executescript(SCHEMA)
    row = db.execute("SELECT results FROM searches WHERE query = ? AND kind = ? "
                     "AND at > datetime('now', ?)", (query, kind, KEEP_SEARCH)).fetchone()
    saved = json.loads(row["results"]) if row else None
    results = saved["shows"] if isinstance(saved, dict) else None  # an older version saved a list
    if results is None:
        others, shows = [], []
        asking = [threading.Thread(target=lambda: others.append(tvmaze(query))),
                  threading.Thread(target=lambda: shows.append(rokuweb.search(query)))]
        for thread in asking:
            thread.start()
        found = ask(db, "/shows/search/title", title=query, show_type=kind,
                    series_granularity="show")
        for thread in asking:
            thread.join()
        results = merge([trim(item) for item in found if item.get("imdbId")],
                        others[0] or [], query)
        rokuweb.attach(results, shows[0] or [], query)
        with db:
            db.execute("DELETE FROM searches WHERE at <= datetime('now', ?)", (KEEP_SEARCH,))
            db.execute("INSERT OR REPLACE INTO searches (query, kind, results, at) "
                       "VALUES (?, ?, ?, datetime('now', ?))",
                       (query, kind, json.dumps({"shows": results}),  # half an answer keeps for a day
                        "-6 days" if None in (others[0], shows[0]) else "0 days"))
    mine = catalog.my_services(db)  # now, so a change of services needs no new search
    favorites = {r["imdb_id"] for r in db.execute(
        "SELECT s.imdb_id FROM shows s JOIN favorites f ON f.show_id = s.id "
        "WHERE f.user_id = ?", (db.user,))}
    for r in results:
        r["service"] = min((s for s in r.pop("offers") if s in mine), default=None,
                           key=catalog.service_rank)
        r["favorite"] = r["id"] in favorites
        roku = r.pop("roku")
        r["loose"] = None  # Roku's ID, if that's the only way to play it
        if roku and not r["service"]:
            r["service"] = min((s for s in roku["offers"] if s in mine), default=None,
                               key=catalog.service_rank)
            r["loose"] = roku["id"] if r["service"] else None
        # Loose shows play at random, unless a service's own page may list the episodes.
        r["random"] = bool(r["loose"]) and not (
            {*roku["offers"]} & {*mine} & {*readers.READERS} and r["id"].startswith("tt"))
    wanted = set(repair.plain(query).split())
    return sorted(results, key=lambda r: (
        repair.plain(r["title"]) != repair.plain(query), r["service"] is None,
        not wanted <= set(repair.plain(r["title"]).split())))


def load(db, imdb_id):
    """Save a show's episodes, so it can be browsed and played. Adds it to no list."""
    if not re.fullmatch(r"tt\d+", imdb_id):
        raise FindError("Which show?")
    saved = db.execute("SELECT *, updated_at > datetime('now', ?) AS fresh "
                       "FROM shows WHERE imdb_id = ?", (KEEP_SHOW, imdb_id)).fetchone()
    if saved and (saved["fresh"] or saved["id"].startswith("read:")):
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


def read(db, imdb_id, roku_id):
    """Save a loose show's episodes from the services' own pages, if any have a reader.

    Returns {service: how many links Roku has} if none did, so it can still be played at
    random, or None if the episodes are saved. Raises LookupError.
    """
    sid = f"read:{imdb_id}"
    if db.execute("SELECT 1 FROM shows WHERE id = ? AND updated_at > datetime('now', ?)",
                  (sid, KEEP_LISTS)).fetchone():
        return None
    title, found = rokuweb.choices(db, roku_id)
    if re.fullmatch(r"tt\d+", imdb_id):
        lists = readers.lists(title, found)
        if lists:
            save_lists(db, imdb_id, title, lists)
        if lists or db.execute("SELECT 1 FROM shows WHERE id = ?", (sid,)).fetchone():
            return None
    return {service: len(ids) for service, ids in found.items()}


def save_lists(db, imdb_id, title, lists):
    catalog.save_lists(db, imdb_id, title, {
        service: (url, episodes, readers.READERS[service][2])
        for service, (url, episodes) in lists.items()})
    catalog.fix(db, f"read:{imdb_id}")


def refresh(db):
    """Read again the lists of shows in anyone's menu that haven't been tried for a while."""
    due = db.execute("SELECT r.*, s.imdb_id, s.title FROM readings r JOIN shows s "
                     "ON s.id = r.show_id WHERE r.show_id IN (SELECT show_id FROM favorites) "
                     "AND r.at <= datetime('now', ?)",
                     (KEEP_LISTS,)).fetchall()
    for r in due:
        with db:
            db.execute("UPDATE readings SET at = CURRENT_TIMESTAMP "
                       "WHERE show_id = ? AND service = ?", (r["show_id"], r["service"]))
        if r["service"] not in readers.READERS:
            continue
        episodes = readers.READERS[r["service"]][1](r["url"])
        if episodes:
            save_lists(db, r["imdb_id"], r["title"], {r["service"]: (r["url"], episodes)})
        else:
            print(f"{r['title']}: couldn't read {r['url']}, so its episodes there are as before")
