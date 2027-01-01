"""Shows on roku.com, for the ones Movie of the Night can't play.

The search behind roku.com/whats-on needs no key. It says which services have a show,
with a play ID for the show and one for each season, but doesn't list episodes. So this
can start a random episode of a show, but can't say or choose which.

It isn't documented and could change or go away. Then search does without it.
"""

import json
import random
import re
import urllib.error
import urllib.parse
import urllib.request

import catalog
import repair
import start

SITE = "https://www.roku.com/api/v1/sow"
KEEP = "-1 day"
# The Roku Channel's IDs here are for whole shows, and we haven't seen those play.
SERVICE = {app: name for name, app in start.ROKU_APP.items() if name != "roku"}
# How each says a play ID costs nothing extra: a search, then a show and its seasons.
INCLUDED = ("Subscription", "Free")
NO_EXTRA_COST = ("Requires subscription", "Free")

SCHEMA = """
CREATE TABLE IF NOT EXISTS roku_shows (
    id          TEXT PRIMARY KEY,
    links       TEXT NOT NULL,              -- JSON, see links()
    at          TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS roku_plays (
    id          INTEGER PRIMARY KEY,
    content_id  TEXT NOT NULL,
    at          TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    user_id     INTEGER
);
"""


def fetch(path, timeout, **query):
    """The answer's main part, or None if there isn't a good one."""
    url = f"{SITE}{path}?{urllib.parse.urlencode(query)}"
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "tv/1.0"})
        with urllib.request.urlopen(request, timeout=timeout) as reply:
            return json.load(reply)["view"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def search(text):
    """[{id, title, offers}] for matching series, best first, or None if it's down."""
    found = fetch("/search", 8, query=text)
    if found is None:
        return None
    shows = []
    try:
        for item in found:
            show = item["content"]
            if show["meta"]["mediaType"] != "series":
                continue
            # As in viewOptions=2285|||Subscription|N|Y;13|||Purchase||Y
            data = show.get("trackerOverrides", {}).get("item_server_data", "")
            options = [o.split("|") for o in data.partition("viewOptions=")[2].split(";")]
            shows.append({"id": show["meta"]["id"], "title": show["title"], "offers": sorted(
                {SERVICE[o[0]] for o in options
                 if len(o) > 3 and o[0] in SERVICE and o[3] in INCLUDED})})
    except (KeyError, TypeError, AttributeError):
        return None
    return shows


def attach(results, shows, query):
    """Note Roku's ID and services on the results they belong to, and add the ones only
    Roku has by that name: The Great British Baking Show is Bake Off everywhere else.

    Its years are unreliable, so a title goes to the best match with that title only.
    Otherwise every old show called Friends would play the famous one.
    """
    best = {}
    for show in shows:
        best.setdefault(repair.plain(show["title"]), show)
    for r in results:
        show = best.pop(repair.plain(r["title"]), None)
        r["roku"] = {"id": show["id"], "offers": show["offers"]} if show else None
    have, wanted = {repair.plain(r["title"]) for r in results}, set(repair.plain(query).split())
    extra = {}
    for show in shows:
        title = repair.plain(show["title"])
        if show["offers"] and title not in have and wanted <= set(title.split()):
            extra.setdefault(title, show)
    results += [{
        "id": f"roku:{show['id']}", "title": show["title"], "year": None, "overview": "",
        "poster": None, "offers": [], "airs": "",
        "on": [catalog.NAMES.get(s, s) for s in sorted(show["offers"], key=catalog.service_rank)],
        "roku": {"id": show["id"], "offers": show["offers"]},
    } for show in sorted(extra.values(), key=lambda s: len(s["title"]))[:5]]


def links(db, roku_id):
    """{title, show: {service: play ID}, seasons: {number: {service: play ID}}} or None."""
    if not re.fullmatch(r"[0-9a-f]{32}", roku_id):
        return None
    db.executescript(SCHEMA)
    row = db.execute("SELECT links, at > datetime('now', ?) AS fresh FROM roku_shows "
                     "WHERE id = ?", (KEEP, roku_id)).fetchone()
    if row and row["fresh"]:
        return json.loads(row["links"])
    view = fetch(f"/content/v1/roku/{roku_id}", 30, document="series")

    def playable(item):
        found = {}
        for o in item.get("viewOptions") or []:
            if (o.get("channelId") in SERVICE and o.get("playId")
                    and o.get("priceDisplay") in NO_EXTRA_COST):
                found.setdefault(SERVICE[o["channelId"]], o["playId"])
        return found

    try:
        data = {"title": view["title"], "show": playable(view),
                "seasons": {str(int(s["seasonNumber"])): playable(s)
                            for s in view.get("seasons") or []}}
    except (KeyError, TypeError, ValueError, AttributeError):
        return json.loads(row["links"]) if row else None  # an old copy beats none
    with db:
        db.execute("INSERT OR REPLACE INTO roku_shows (id, links) VALUES (?, ?)",
                   (roku_id, json.dumps(data)))
    return data


def choices(db, roku_id):
    """(title, {service: [play IDs]}) on your services, best first. Raises LookupError.

    Season numbers are left out because they're wrong: Roku says which season each ID
    is from, but the services' own pages disagree nearly every time.
    """
    data = links(db, roku_id)
    if data is None:
        raise LookupError("Roku's site isn't answering. Try again in a minute.")
    mine, found = catalog.my_services(db), {}
    for options in [data["show"], *data["seasons"].values()]:
        for service, content_id in options.items():
            if service in mine and content_id not in found.setdefault(service, []):
                found[service].append(content_id)
    if not found:
        raise LookupError("It isn't on your services after all.")
    return data["title"], {s: found[s] for s in sorted(found, key=catalog.service_rank)}


def surprise(db, found, service=None):
    """A random (service, play ID) you haven't had, or else the one from longest ago."""
    options = [(s, i) for s in found if service in (None, s) for i in found[s]]
    if not options:
        raise LookupError("It isn't on that service.")
    last = {r["content_id"]: r["n"] for r in db.execute(
        "SELECT content_id, max(id) AS n FROM roku_plays WHERE user_id = ? "
        "GROUP BY content_id", (db.user,))}
    fresh = [o for o in options if o[1] not in last]
    return random.choice(fresh) if fresh else min(options, key=lambda o: last[o[1]])


def log(db, content_id):
    with db:
        db.execute("INSERT INTO roku_plays (content_id, user_id) VALUES (?, ?)",
                   (content_id, db.user))
