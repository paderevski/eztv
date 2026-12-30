"""Local SQLite catalog of shows, episodes and streaming links.

    python catalog.py load office.json            # from a saved API response, no request
    python catalog.py add tt0386676               # from the API, one request (also refreshes)
    python catalog.py repair                      # fix bad titles, no API request
    python catalog.py shows
    python catalog.py search office christmas     # titles and descriptions
    python catalog.py links office 2 10           # every link for S2 E10
"""

import json
import re
import sqlite3
import sys
import uuid
from contextlib import closing
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import repair
from start import ROKU_APP, get_show

DB = Path(__file__).with_name("tv.db")

# Best first. The second line is free services with ads, in a fixed order so a
# show doesn't hop between them. Anything not listed comes after these.
PREFERRED = ["paramount", "peacock", "netflix", "hulu", "disney", "hbo", "prime", "apple",
             "tubi", "roku", "plutotv", "xumoplay", "pbs"]
# For messages. The page has its own list, SERVICES in index.html.
NAMES = {"paramount": "Paramount+", "peacock": "Peacock", "netflix": "Netflix", "hulu": "Hulu",
         "disney": "Disney+", "hbo": "HBO Max", "prime": "Prime Video", "apple": "Apple TV",
         "tubi": "Tubi", "roku": "The Roku Channel", "plutotv": "Pluto TV",
         "xumoplay": "Xumo Play", "pbs": "PBS", "discovery": "Discovery+",
         "britbox": "BritBox", "curiosity": "CuriosityStream"}
# Channels you can subscribe to inside Prime Video, played in its app.
ADDONS = ["prime:hbomaxus", "prime:cbsaacf", "prime:peacockus", "prime:discoveryplus",
          "prime:amcplus", "prime:epix", "prime:cinemax", "prime:foxonebroadcastus"]
# What you have, until you change it on the page (Find > Your services).
MY_SERVICES = [s for s in PREFERRED if s != "hbo"] + ["prime:hbomaxus"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS shows (
    id          TEXT PRIMARY KEY,           -- Movie of the Night ID
    imdb_id     TEXT UNIQUE,
    title       TEXT NOT NULL,
    first_year  INTEGER,
    overview    TEXT,
    updated_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS users (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,  -- never reused; phones remember it
    name        TEXT NOT NULL UNIQUE COLLATE NOCASE
);
CREATE TABLE IF NOT EXISTS favorites (      -- shows in someone's menu
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    show_id     TEXT NOT NULL REFERENCES shows(id) ON DELETE CASCADE,
    PRIMARY KEY (user_id, show_id)
);
CREATE TABLE IF NOT EXISTS settings (
    name        TEXT PRIMARY KEY,
    value       TEXT NOT NULL               -- JSON
);
CREATE TABLE IF NOT EXISTS episodes (
    show_id     TEXT NOT NULL REFERENCES shows(id),
    season      INTEGER NOT NULL,
    episode     INTEGER NOT NULL,           -- position in the API's list
    title       TEXT NOT NULL,
    overview    TEXT,
    air_year    INTEGER,
    PRIMARY KEY (show_id, season, episode)
);
CREATE TABLE IF NOT EXISTS readings (       -- pages a show's episodes came from, see readers.py
    show_id     TEXT NOT NULL REFERENCES shows(id),
    service     TEXT NOT NULL,
    url         TEXT NOT NULL,
    at          TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,  -- last try
    PRIMARY KEY (show_id, service)
);
CREATE TABLE IF NOT EXISTS links (
    show_id     TEXT NOT NULL,
    season      INTEGER NOT NULL,
    episode     INTEGER NOT NULL,
    position    INTEGER NOT NULL,           -- lowest is preferred, see link_rank
    service     TEXT NOT NULL,              -- key into ROKU_APP
    type        TEXT NOT NULL,              -- subscription, free, addon, buy, rent
    addon       TEXT,
    quality     TEXT,
    content_id  TEXT NOT NULL,              -- what the Roku launch command takes
    url         TEXT NOT NULL,
    PRIMARY KEY (show_id, season, episode, position),
    FOREIGN KEY (show_id, season, episode)
        REFERENCES episodes(show_id, season, episode) ON DELETE CASCADE
);
"""


class Catalog(sqlite3.Connection):
    user = None  # whose menu and history this is; connect() starts with the first user


def columns(db, table):
    return [c["name"] for c in db.execute(f"PRAGMA table_info({table})")]


def connect(path=DB):
    db = sqlite3.connect(path, factory=Catalog)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    if columns(db, "shows") and not columns(db, "users"):
        keep_copy(db, f"{path}.before-users")
        old = True
    else:
        old = "favorite" in columns(db, "shows")
    db.executescript(SCHEMA)
    if old or not db.execute("SELECT 1 FROM users").fetchone():
        add_first_user(db)
    db.user = db.execute("SELECT min(id) FROM users").fetchone()[0]
    return db


def keep_copy(db, path):
    if not Path(path).exists():
        with closing(sqlite3.connect(path)) as copy:
            db.backup(copy)


def add_first_user(db):
    """The first user gets the menu from before there were users."""
    db.execute("BEGIN IMMEDIATE")  # another process may be doing the same
    with db:
        if not db.execute("SELECT 1 FROM users").fetchone():
            db.execute("INSERT INTO users (name) VALUES ('Me')")
            if "favorite" not in columns(db, "shows"):  # older still: every show was in it
                db.execute("INSERT INTO favorites SELECT u.id, s.id FROM users u, shows s")
        if "favorite" in columns(db, "shows"):
            db.execute("INSERT OR IGNORE INTO favorites SELECT (SELECT min(id) FROM users), id "
                       "FROM shows WHERE favorite")
            db.execute("ALTER TABLE shows DROP COLUMN favorite")


def users(db):
    return [dict(r) for r in db.execute("SELECT id, name FROM users ORDER BY id")]


def save_user(db, name, user=None):
    """Add someone, or rename them. Returns their ID. Raises ValueError."""
    name = " ".join(name.split())
    if not 1 <= len(name) <= 20:
        raise ValueError("Use a name of 1 to 20 letters.")
    try:
        with db:
            if user is None:
                return db.execute("INSERT INTO users (name) VALUES (?)", (name,)).lastrowid
            db.execute("UPDATE users SET name = ? WHERE id = ?", (name, user))
            return user
    except sqlite3.IntegrityError:
        raise ValueError(f"There's already someone called {name}.")


def setting(db, name, default=None):
    row = db.execute("SELECT value FROM settings WHERE name = ?", (name,)).fetchone()
    return json.loads(row["value"]) if row else default


def save_setting(db, name, value):
    with db:
        db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (name, json.dumps(value)))


def my_services(db):
    return setting(db, "services", MY_SERVICES)


def set_favorite(db, imdb_id, on):
    show = db.execute("SELECT id FROM shows WHERE imdb_id = ?", (imdb_id,)).fetchone()
    if not show:
        raise LookupError("that show isn't saved")
    with db:
        db.execute("INSERT OR IGNORE INTO favorites VALUES (?, ?)" if on else
                   "DELETE FROM favorites WHERE user_id = ? AND show_id = ?",
                   (db.user, show["id"]))


def season_number(season, index):
    match = re.search(r"\d+", season["title"])
    if match:
        return int(match.group())
    return 0 if "special" in season["title"].lower() else index


def content_id(url):
    """The ID in a link: Prime's gti parameter if present, else the last path part."""
    parts = urlparse(url)
    gti = parse_qs(parts.query).get("gti")
    return gti[0] if gti else parts.path.rstrip("/").split("/")[-1]


def prime_id(short):
    """Prime's app only plays the long form of an ID; links to add-ons have the short.

    They're the same number: the short one is 2^128 plus the UUID, in base 36.
    """
    if not re.fullmatch(r"0[0-9A-Z]{25}", short):
        return short
    try:
        return f"amzn1.dv.gti.{uuid.UUID(int=int(short, 36) - 2**128)}"
    except ValueError:  # out of range, so not one of these
        return short


def service_rank(service):
    name = service.split(":")[0]
    return (PREFERRED.index(name) if name in PREFERRED else len(PREFERRED), ":" in service)


def offer(link):
    """The service that includes a link, as in my_services; None if it's a purchase."""
    if link["service"] not in ROKU_APP or link["type"] not in ("subscription", "free", "addon"):
        return None
    return link["service"] + (f":{link['addon']}" if link["type"] == "addon" else "")


def link_rank(option):
    """Sort a regular episode ahead of its extended cut on Peacock.

    Peacock carries The Office twice (regular and "Superfan"), unlabelled and in
    no fixed order. The original has the lower GMO asset number in every pair.
    """
    match = re.search(r"/GMO_(\d+)", option.get("videoLink") or option["link"])
    return int(match.group(1)) if match else 0


def save_show(db, show, favorite=True):
    """Insert a show, or replace its episodes and links if already saved.

    favorite puts it in the menu; False leaves a saved show where it is.
    """
    if not any(s.get("episodes") for s in show.get("seasons", [])):
        raise ValueError(f"no episodes in the data for {show.get('title')!r}")
    sid = show["id"]
    with db:  # one transaction: a failure leaves the old copy intact
        db.execute(
            """INSERT INTO shows (id, imdb_id, title, first_year, overview)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                   imdb_id = excluded.imdb_id, title = excluded.title,
                   first_year = excluded.first_year, overview = excluded.overview,
                   updated_at = CURRENT_TIMESTAMP""",
            (sid, show.get("imdbId"), show["title"], show.get("firstAirYear"),
             show.get("overview")),
        )
        if favorite:
            db.execute("INSERT OR IGNORE INTO favorites VALUES (?, ?)", (db.user, sid))
        db.execute("DELETE FROM episodes WHERE show_id = ?", (sid,))
        for index, season in enumerate(show["seasons"], 1):
            snum = season_number(season, index)
            for enum, ep in enumerate(season.get("episodes", []), 1):
                db.execute(
                    "INSERT INTO episodes VALUES (?, ?, ?, ?, ?, ?)",
                    (sid, snum, enum, ep["title"], ep.get("overview"),
                     ep.get("airYear")),
                )
                options = ep.get("streamingOptions", {}).get("us", [])
                for pos, o in enumerate(sorted(options, key=link_rank)):
                    url = o.get("videoLink") or o["link"]
                    db.execute(
                        "INSERT INTO links VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (sid, snum, enum, pos, o["service"]["id"], o["type"],
                         (o.get("addon") or {}).get("id"), o.get("quality"),
                         content_id(url), url),
                    )


def dated(episode):
    """Is this number a date? Daily shows have no others we can trust."""
    return episode >= 1_000_000


def code(season, episode):
    """What to call an episode's place: S2 E10, or 12/29/26 if all we have is a date."""
    if dated(episode):
        day = episode // 10  # the last digit tells apart two on one day
        return f"{day // 100 % 100}/{day % 100}/{day // 10_000:02}"
    return f"S{season} E{episode}"


def save_lists(db, imdb_id, title, lists):
    """Save a show from {service: (address, episodes, type)}, see readers.py.

    A service missing from lists keeps the episodes it has. Where two services use one
    number for different episodes, the preferred service's stays.
    """
    sid = f"read:{imdb_id}"
    with db:
        db.execute("INSERT INTO shows (id, imdb_id, title) VALUES (?, ?, ?) "
                   "ON CONFLICT(id) DO UPDATE SET updated_at = CURRENT_TIMESTAMP",
                   (sid, imdb_id, title))
        for service, (url, _, _) in lists.items():
            db.execute("DELETE FROM links WHERE show_id = ? AND service = ?", (sid, service))
            db.execute("INSERT OR REPLACE INTO readings (show_id, service, url) "
                       "VALUES (?, ?, ?)", (sid, service, url))
        db.execute("DELETE FROM episodes WHERE show_id = ? AND NOT EXISTS (SELECT 1 FROM links l "
                   "WHERE l.show_id = episodes.show_id AND l.season = episodes.season "
                   "AND l.episode = episodes.episode)", (sid,))
        for service in sorted(lists, key=service_rank):
            _, episodes, kind = lists[service]
            for e in episodes:
                key = sid, e["season"], e["episode"]
                have = db.execute("SELECT title FROM episodes WHERE show_id = ? AND season = ? "
                                  "AND episode = ?", key).fetchone()
                if not have:
                    db.execute("INSERT INTO episodes VALUES (?, ?, ?, ?, ?, NULL)",
                               (*key, e["title"], e["overview"] or None))
                elif not (repair.PLACEHOLDER.match(e["title"])
                          or repair.PLACEHOLDER.match(have["title"])
                          or repair.alike(have["title"], e["title"])):
                    continue
                db.execute("INSERT INTO links SELECT ?, ?, ?, ifnull(max(position), -1) + 1, "
                           "?, ?, NULL, NULL, ?, ? FROM links WHERE show_id = ? AND season = ? "
                           "AND episode = ?",
                           (*key, service, kind, e["content_id"], e["url"], *key))


def find_show(db, name):
    """Match a saved show by title, preferring an exact match."""
    rows = db.execute(
        "SELECT * FROM shows WHERE title LIKE ? ORDER BY length(title)",
        (f"%{name}%",),
    ).fetchall()
    if not rows:
        raise LookupError(f"no saved show matches {name!r}")
    return rows[0]


def search(db, show_id, text):
    """Episodes with every word of text in the title or description."""
    words = text.split()
    where = " AND ".join(["(title || ' ' || ifnull(overview, '')) LIKE ?"] * len(words))
    return db.execute(
        f"SELECT * FROM episodes WHERE show_id = ? AND {where or '1'} "
        "ORDER BY season, episode",
        [show_id] + [f"%{w}%" for w in words],
    ).fetchall()


def episode_links(db, show_id, season, episode, playable_only=False):
    rows = db.execute(
        "SELECT * FROM links WHERE show_id = ? AND season = ? AND episode = ? "
        "ORDER BY position",
        (show_id, season, episode),
    ).fetchall()
    if playable_only:  # included with one of your services, so never a purchase
        mine = my_services(db)
        rows = [dict(r) for r in rows if offer(r) in mine]
        rows.sort(key=lambda r: service_rank(offer(r)))
        for r in rows:
            if r["service"] == "prime":
                r["content_id"] = prime_id(r["content_id"])
    return rows


def fix(db, show_id):
    show = db.execute("SELECT * FROM shows WHERE id = ?", (show_id,)).fetchone()
    repair.tidy(db, show_id)
    result = repair.repair(db, show)
    if result is None:
        print(f"{show['title']}: couldn't reach TVmaze, so run repair later")
    elif any(result):
        print(f"{show['title']}: fixed {result[0]} titles, {result[1]} descriptions")


def main(args):
    with closing(connect()) as db:
        match args:
            case ["load", path]:
                show = json.loads(Path(path).read_text())
                save_show(db, show)
                print("saved", show["title"])
                fix(db, show["id"])
            case ["add", imdb_id]:
                show = get_show(imdb_id)
                save_show(db, show)
                print("saved", show["title"])
                fix(db, show["id"])
            case ["repair"]:
                for r in db.execute("SELECT id FROM shows ORDER BY title").fetchall():
                    fix(db, r["id"])
            case ["shows"]:
                for r in db.execute(
                    """SELECT s.*, count(e.episode) AS n FROM shows s
                       LEFT JOIN episodes e ON e.show_id = s.id
                       GROUP BY s.id ORDER BY s.title"""):
                    print(f"{r['title']} ({r['first_year']}): {r['n']} episodes, "
                          f"updated {r['updated_at']} UTC")
            case ["search", name, *words] if words:
                show = find_show(db, name)
                for e in search(db, show["id"], " ".join(words)):
                    print(f"S{e['season']} E{e['episode']} {e['title']}: {e['overview']}")
            case ["links", name, season, episode]:
                show = find_show(db, name)
                for r in episode_links(db, show["id"], int(season), int(episode)):
                    print(r["service"], r["type"], r["addon"] or "-", r["content_id"])
            case _:
                sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
