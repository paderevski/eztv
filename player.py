"""Pick an episode, play it on the Roku, and log it.

    python player.py play office                 # next episode
    python player.py play office christmas       # one matching a title/description
    python player.py play office --random        # one not seen in the past year
    python player.py mark tng 3 14               # "I've seen up to S3 E14"
    python player.py history
    python player.py now                         # what's on the TV

Add --dry to a play command to see the choice without touching the TV. These use the
first user's history; other users have the web page.
"""

import random
import re
import sys
import time
import urllib.error
import xml.etree.ElementTree as ET
from bisect import bisect_left, bisect_right
from contextlib import closing

import catalog
import start

ALIASES = {
    "tng": "tt0092455", "next generation": "tt0092455",
    "tos": "tt0060028", "original star trek": "tt0060028",
    "original transformers": "tt0086817",
}
# The API's titles don't line up with the links for these, so a request for a
# particular episode can't be trusted: Pawn Stars, MythBusters.
ANY_EPISODE_ONLY = {"tt1492088", "tt0383126"}
RECENT = "-365 days"
FINISHED = 0.8  # an episode counts as watched from here
FINISHED_SECONDS = 15 * 60  # or after this long, if the app gives no length
LATER_PART = re.compile(r"\b(?:part|pt\.?)\s*(?:[2-9]|II+)\b|\([2-9]\)\s*$", re.I)

SCHEMA = """
CREATE TABLE IF NOT EXISTS plays (
    id          INTEGER PRIMARY KEY,
    show_id     TEXT NOT NULL,
    season      INTEGER NOT NULL,
    episode     INTEGER NOT NULL,
    pick        TEXT NOT NULL,              -- next, chosen, random, match, seen;
                                            -- mark: seen up to here; place: this is next
    service     TEXT,
    content_id  TEXT,                       -- identifies what really played
    played_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    user_id     INTEGER                     -- whose history it's in
);
-- Everything seen on the TV, whoever started it. Written by watcher.py.
CREATE TABLE IF NOT EXISTS sessions (
    id          INTEGER PRIMARY KEY,
    app_id      TEXT NOT NULL,
    app         TEXT,
    show_id     TEXT,                       -- these three are NULL if unknown
    season      INTEGER,
    episode     INTEGER,
    source      TEXT,                       -- launch, length, autoplay
    pick        TEXT,
    play_id     INTEGER,                    -- row in plays
    duration    INTEGER,                    -- ms; NULL if the app doesn't say
    position    INTEGER NOT NULL,           -- ms; the furthest point reached
    watched     INTEGER NOT NULL DEFAULT 0, -- seconds spent playing
    finished    INTEGER NOT NULL DEFAULT 0,
    started_at  INTEGER NOT NULL,           -- Unix time
    last_seen   INTEGER NOT NULL,
    live        INTEGER NOT NULL DEFAULT 0,
    user_id     INTEGER                     -- who started it here; NULL if by remote
);
"""


def connect(path=catalog.DB):
    db = catalog.connect(path)
    db.executescript(SCHEMA)
    if "live" not in catalog.columns(db, "sessions"):
        db.execute("ALTER TABLE sessions ADD COLUMN live INTEGER NOT NULL DEFAULT 0")
    old = [t for t in ("plays", "sessions", "roku_plays")
           if "user_id" not in (catalog.columns(db, t) or ["user_id"])]  # may not exist yet
    if old:  # from before there were users
        db.execute("BEGIN IMMEDIATE")
        with db:
            for table in old:
                if "user_id" not in catalog.columns(db, table):  # nobody else just did it
                    db.execute(f"ALTER TABLE {table} ADD COLUMN user_id INTEGER")
                    db.execute(f"UPDATE {table} SET user_id = ?", (db.user,))
    return db


def remove_user(db, user):
    """Delete someone, with their menu and history. Raises ValueError for the last one."""
    with db:
        if db.execute("SELECT count(*) FROM users").fetchone()[0] < 2:
            raise ValueError("There has to be someone.")
        # What was on the TV stays, as nobody's. It mustn't point at plays that are gone,
        # because their numbers get used again.
        db.execute("UPDATE sessions SET user_id = NULL, play_id = NULL WHERE user_id = ? "
                   "OR play_id IN (SELECT id FROM plays WHERE user_id = ?)", (user, user))
        db.execute("DELETE FROM plays WHERE user_id = ?", (user,))
        if catalog.columns(db, "roku_plays"):
            db.execute("DELETE FROM roku_plays WHERE user_id = ?", (user,))
        db.execute("DELETE FROM users WHERE id = ?", (user,))  # favorites go with it


def words(text):
    return re.sub(r"[^a-z0-9 ]", "", text.lower().replace("-", " ")).split()


def find_show(db, name):
    """Match by IMDb ID, alias or title words.

    Among several, one in the menu wins, then the one watched last.
    """
    query = words(name)
    imdb_id = name if re.fullmatch(r"tt\d+", name) else ALIASES.get(" ".join(query))
    shows = db.execute(
        """SELECT s.*, (SELECT max(id) FROM plays p WHERE p.show_id = s.id AND p.user_id = :me)
           AS last, EXISTS (SELECT 1 FROM favorites f WHERE f.show_id = s.id AND f.user_id = :me)
           AS favorite FROM shows s""", {"me": db.user}
    ).fetchall()
    if imdb_id:
        found = [s for s in shows if s["imdb_id"] == imdb_id]
    else:
        found = [s for s in shows
                 if query and all(w in " ".join(words(s["title"])) for w in query)]
    if not found:
        raise LookupError(f"no saved show matches {name!r}")
    return min(found, key=lambda s: (-s["favorite"], -(s["last"] or 0), len(s["title"])))


def playable(db, show_id, episodes):
    """[(episode, best link)], leaving out episodes with nothing to play."""
    pairs = []
    for e in episodes:
        links = catalog.episode_links(db, show_id, e["season"], e["episode"], True)
        if links:
            pairs.append((e, links[0]))
    return pairs


def abandoned(db, play):
    """True if the watcher saw this play stop early and it isn't still on."""
    row = db.execute(
        """SELECT count(*) AS n, max(finished) AS finished, max(last_seen) AS seen
           FROM sessions WHERE show_id = ? AND season = ? AND episode = ? AND user_id = ?
           AND id >= (SELECT min(id) FROM sessions WHERE play_id = ?)""",
        (play["show_id"], play["season"], play["episode"], db.user, play["id"])).fetchone()
    return bool(row["n"]) and not row["finished"] and time.time() - row["seen"] > 120


def on_now(db, show_id):
    """(season, episode) of this show if you have it on the TV, else None."""
    row = db.execute("SELECT * FROM sessions ORDER BY id DESC LIMIT 1").fetchone()
    if row and row["show_id"] == show_id and row["user_id"] == db.user and time.time() - row["last_seen"] <= 120:
        return row["season"], row["episode"]
    return None


def last_place(db, show_id):
    """The play that says where you are. One-off random and match plays don't."""
    return db.execute(
        "SELECT * FROM plays WHERE show_id = ? AND user_id = ? "
        "AND pick IN ('next', 'chosen', 'mark', 'place') ORDER BY id DESC LIMIT 1",
        (show_id, db.user)).fetchone()


def why_next(db, show, episode):
    """What the next episode is to you: start, continue, next, or over (from the top)."""
    last = last_place(db, show["id"])
    if not last:
        return "start"
    here, place = (episode["season"], episode["episode"]), (last["season"], last["episode"])
    if here == place and last["pick"] != "place":
        return "continue"
    return "over" if here < place else "next"


def stopped_at(db, show, episode):
    """Seconds into an episode when it was last on the TV, or None."""
    row = db.execute(
        "SELECT position FROM sessions WHERE show_id = ? AND season = ? AND episode = ? "
        "AND user_id = ? ORDER BY id DESC LIMIT 1",
        (show["id"], episode["season"], episode["episode"], db.user)).fetchone()
    return row["position"] // 1000 if row else None


def around(options):
    """Where to go when there's no next episode: the first, or a daily show's latest."""
    latest = options[-1][0] if isinstance(options[-1], tuple) else options[-1]
    return options[-1] if catalog.dated(latest["episode"]) else options[0]


def choose(db, show, pick, text=""):
    sid = show["id"]
    if pick == "match":
        if show["imdb_id"] in ANY_EPISODE_ONLY:
            raise LookupError(f"can't pick a specific {show['title']} episode: "
                              "its titles don't match its links")
        episodes = catalog.search(db, sid, text)
    else:
        episodes = catalog.search(db, sid, "")
    options = playable(db, sid, episodes)
    if not options:
        raise LookupError(f"nothing playable in {show['title']}"
                          + (f" for {text!r}" if text else ""))

    if pick == "next":
        last = last_place(db, sid)
        if last:
            place = (last["season"], last["episode"])
            again = last["pick"] == "place" or abandoned(db, last)
            showing = on_now(db, sid)  # "next" during an episode means skip it
            for e, link in options:
                here = (e["season"], e["episode"])
                if here != showing and (here > place or (again and here == place)):
                    return e, link
        return around(options)  # never started, or finished

    # Don't drop someone into the second half of a story.
    options = [o for o in options if not LATER_PART.search(o[0]["title"])] or options
    played = {r["content_id"]: r for r in db.execute(
        "SELECT content_id, max(played_at) AS last, max(id) AS id FROM plays "
        "WHERE show_id = ? AND user_id = ? AND content_id IS NOT NULL GROUP BY content_id",
        (sid, db.user))}
    cutoff = db.execute("SELECT datetime('now', ?)", (RECENT,)).fetchone()[0]
    fresh = [o for o in options if o[1]["content_id"] not in played
             or played[o[1]["content_id"]]["last"] < cutoff]
    if fresh:
        return random.choice(fresh)
    return min(options, key=lambda o: played[o[1]["content_id"]]["id"])


def choose_exact(db, show, season, episode):
    row = db.execute(
        "SELECT * FROM episodes WHERE show_id = ? AND season = ? AND episode = ?",
        (show["id"], season, episode)).fetchone()
    if not row:
        raise LookupError(f"{show['title']} has no {catalog.code(season, episode)}")
    options = playable(db, show["id"], [row])
    if not options:
        raise LookupError(f"{show['title']} {catalog.code(season, episode)} isn't on your services")
    return options[0]


def episode_list(db, show):
    """Every episode, with the service that would play it and whether it's been seen."""
    sid = show["id"]
    mine = catalog.my_services(db)
    service = {}
    for l in db.execute(
        "SELECT * FROM links WHERE show_id = ? "
        "ORDER BY season, episode, position", (sid,)):
        key, offer = (l["season"], l["episode"]), catalog.offer(l)
        if offer in mine and (key not in service or catalog.service_rank(offer)
                              < catalog.service_rank(service[key])):
            service[key] = offer
    seen = {tuple(r) for r in db.execute(
        """SELECT season, episode FROM sessions WHERE show_id = ? AND user_id = ?
           AND finished = 1
           UNION
           SELECT season, episode FROM plays WHERE show_id = ? AND user_id = ?
           AND pick NOT IN ('mark', 'place')
           AND id NOT IN (SELECT play_id FROM sessions WHERE play_id IS NOT NULL)""",
        (sid, db.user, sid, db.user))}
    marks = [tuple(r) for r in db.execute(
        "SELECT season, episode FROM plays WHERE show_id = ? AND user_id = ? AND pick = 'mark'",
        (sid, db.user))]
    upto = max(marks, default=(-1, -1))
    return [{"season": e["season"], "episode": e["episode"], "title": e["title"],
             "overview": e["overview"] or "",
             "service": service.get((e["season"], e["episode"])),
             "seen": (e["season"], e["episode"]) in seen
                     or (e["season"], e["episode"]) <= upto}
            for e in db.execute(
                "SELECT * FROM episodes WHERE show_id = ? ORDER BY season, episode", (sid,))]


def recent(db, show, limit=5):
    """The last few places you were in a show, newest first, to go back to.

    Episodes watched in a row are one place, so a long run can't push out the
    one before it. "next" is what would play on returning there.
    """
    sid, now = show["id"], time.time()
    options = [e for e, _ in playable(db, sid, catalog.search(db, sid, ""))]
    if not options:
        return []
    order = [(e["season"], e["episode"]) for e in options]
    events = []
    for s in db.execute("SELECT * FROM sessions WHERE show_id = ? AND user_id = ?",
                        (sid, db.user)):
        on = now - s["last_seen"] <= 120
        if s["finished"] or on or s["watched"] >= 60:  # else just a glance
            events.append({
                "at": s["last_seen"], "began": s["started_at"], "on": on,
                "here": (s["season"], s["episode"]), "pick": s["pick"],
                "sure": s["source"] != "autoplay",
                "stopped": None if s["finished"] or on else s["position"] // 1000})
    for p in db.execute(
        """SELECT *, CAST(strftime('%s', played_at) AS INTEGER) AS at FROM plays
           WHERE show_id = ? AND user_id = ? AND id NOT IN
           (SELECT play_id FROM sessions WHERE play_id IS NOT NULL)""", (sid, db.user)):
        events.append({"at": p["at"], "began": p["at"], "on": False, "sure": True,
                       "here": (p["season"], p["episode"]), "pick": p["pick"],
                       "stopped": None})
    events.sort(key=lambda e: e["began"])

    def after(e):
        again = e["pick"] == "place" or e["stopped"] is not None
        n = (bisect_left if again else bisect_right)(order, e["here"])
        return options[n] if n < len(options) else around(options)

    runs = []
    for e in events:
        by_hand = e["pick"] in ("mark", "place")
        last = runs[-1] if runs else None
        if last and last["by_hand"] and not by_hand:
            n = after(last["end"])
            if (n["season"], n["episode"]) == e["here"]:
                runs.pop()  # carried on from there, so this run replaces it
                last = None
        if (last and not by_hand and not last["by_hand"] and 0 <=
                bisect_left(order, e["here"]) - bisect_left(order, last["end"]["here"]) <= 1):
            last["end"] = e
        else:
            runs.append({"first": e, "end": e, "by_hand": by_hand})

    places = {}  # one per next episode: the newest, but watching beats set by hand
    for run in reversed(runs):
        first, end, n = run["first"], run["end"], after(run["end"])
        key = n["season"], n["episode"]
        if key in places and not (places[key]["by_hand"] and not run["by_hand"]):
            continue
        places.pop(key, None)  # so the newer entry takes its turn by date
        places[key] = {
            "from": first["here"], "to": end["here"], "at": end["at"], "on": end["on"],
            "pick": first["pick"], "by_hand": run["by_hand"], "sure": end["sure"],
            "stopped": end["stopped"],
            "next": {"season": n["season"], "episode": n["episode"], "title": n["title"]}}
    return list(places.values())[:limit]


def set_place(db, show, season, episode):
    """Make this the next episode, without playing it."""
    choose_exact(db, show, season, episode)  # it exists and can be played
    log(db, show["id"], season, episode, "place")


def wake():
    mode = ET.fromstring(start.get("/query/device-info")).findtext("power-mode")
    if mode != "PowerOn":
        start.key("PowerOn")
        time.sleep(10)


def launch(link, timeout=45):
    """Start a link and wait until the right app reports it is playing."""
    app = start.ROKU_APP[link["service"]]
    wake()
    start.key("Home")
    time.sleep(3)
    try:
        start.launch(app, link["content_id"])
    except TimeoutError:
        pass  # the Roku got the command but was slow to answer; see if it plays
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(2)
        try:
            player = ET.fromstring(start.get("/query/media-player"))
        except urllib.error.HTTPError:
            raise
        except (OSError, ET.ParseError):
            continue  # busy loading the app; ask again until the deadline
        plugin = player.find("plugin")
        if player.get("state") == "play" and plugin is not None and plugin.get("id") == app:
            return True
    return False


def log(db, show_id, season, episode, pick, link=None):
    with db:
        db.execute(
            "INSERT INTO plays (show_id, season, episode, pick, service, content_id, user_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (show_id, season, episode, pick,
             link["service"] if link else None, link["content_id"] if link else None, db.user),
        )


def prepare(name, text="", pick=None, path=catalog.DB, exact=None, user=None):
    """Choose what to play, without touching the TV. exact is (season, episode)."""
    pick = "chosen" if exact else pick or ("match" if text else "next")
    with closing(connect(path)) as db:
        db.user = user or db.user
        show = find_show(db, name)
        episode, link = (choose_exact(db, show, *exact) if exact
                         else choose(db, show, pick, text))
    return {"show": show, "episode": episode, "link": link, "pick": pick, "user": user}


def describe(choice):
    e = choice["episode"]
    return (f"{choice['show']['title']} {catalog.code(e['season'], e['episode'])} "
            f"{e['title']} on {catalog.NAMES[choice['link']['service']]}")


def start_link(link):
    """Launch a link. Returns (ok, message)."""
    try:
        started = launch(link)
    except urllib.error.HTTPError as error:
        return False, (f"the TV refused the command (HTTP {error.code}). "
                       "Check Control by mobile apps in its settings. Not logged.")
    except OSError as error:
        return False, f"can't reach the TV at {start.ROKU}: {error}. Not logged."
    if not started:
        return False, ("it didn't start; the TV may be on a profile or sign-in "
                       "screen. Not logged.")
    return True, "playing"


def start_choice(choice, path=catalog.DB):
    """Launch a prepared choice and log it if it plays. Returns (ok, message)."""
    ok, message = start_link(choice["link"])
    if not ok:
        return ok, message
    with closing(connect(path)) as db:
        db.user = choice.get("user") or db.user
        log(db, choice["show"]["id"], choice["episode"]["season"],
            choice["episode"]["episode"], choice["pick"], choice["link"])
    return ok, message


def play(name, text="", pick=None, dry=False, path=catalog.DB):
    choice = prepare(name, text, pick, path)
    if dry:
        print("would play", describe(choice))
        return True
    print("starting", describe(choice))
    ok, message = start_choice(choice, path)
    print(message)
    return ok


def mark(name, season, episode, path=catalog.DB):
    """Record that you've watched up to and including this episode."""
    with closing(connect(path)) as db:
        show = find_show(db, name)
        row = db.execute(
            "SELECT title FROM episodes WHERE show_id = ? AND season = ? AND episode = ?",
            (show["id"], season, episode)).fetchone()
        if not row:
            raise LookupError(f"{show['title']} has no S{season} E{episode}")
        log(db, show["id"], season, episode, "mark")
        print(f"{show['title']}: seen up to S{season} E{episode} {row['title']}")


def history(limit=20, path=catalog.DB):
    with closing(connect(path)) as db:
        for r in db.execute(
            """SELECT p.*, s.title AS show, datetime(p.played_at, 'localtime') AS at
               FROM plays p JOIN shows s ON s.id = p.show_id
               WHERE p.user_id = ? ORDER BY p.id DESC LIMIT ?""", (db.user, limit)):
            print(r["at"], r["show"], f"S{r['season']} E{r['episode']}",
                  r["pick"], r["service"] or "")


def main(args):
    dry = "--dry" in args
    pick = "random" if "--random" in args else None
    args = [a for a in args if a not in ("--dry", "--random")]
    try:
        match args:
            case ["play", name, *text] if not (text and pick):
                sys.exit(0 if play(name, " ".join(text), pick, dry) else 1)
            case ["mark", name, season, episode]:
                mark(name, int(season), int(episode))
            case ["history"]:
                history()
            case ["now"]:
                import watcher
                print(watcher.describe(watcher.now_playing()))
            case _:
                sys.exit(__doc__)
    except LookupError as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main(sys.argv[1:])
