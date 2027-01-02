"""Watch the TV: what's playing now, and a record of everything played.

The Roku reports the app, position and length, but never a title. A title comes
from, in order:

    launch    we started it
    length    it's exactly as long as one episode we launched before in that app
    autoplay  the previous episode finished and another began (a guess)

Anything else is still recorded, without a title.

Only what was started here goes in someone's history: whoever launched it, and any
autoplay after that. Things started with the remote are nobody's.

Some apps (Prime Video, at least sometimes) don't report a length. Then a new
episode can only be told from an ad by its position, so it takes a few minutes.
"""

import threading
import time
import xml.etree.ElementTree as ET
from contextlib import closing

import catalog
import player
import start

INTERVAL = 10           # seconds between polls
SAME_GAP = 30 * 60      # a session survives this long out of sight
LAUNCH_WINDOW = 10 * 60 # a launch can take this long to show up (ads first)
SHORTEST = 240_000      # ms; anything shorter is an ad or a preview
SERVICE = {app: name for name, app in start.ROKU_APP.items()}

_lock = threading.Lock()
_latest = (0.0, {"state": "idle"})
_other = None  # a show started without knowing its episode: app_id, title, at, session


def started(app_id, title, now=None):
    """Note that a show with no saved episodes has just started."""
    global _other
    _other = {"app_id": app_id, "title": title, "session": None,
              "at": int(time.time() if now is None else now)}


def snapshot():
    """What the Roku says right now."""
    root = ET.fromstring(start.get("/query/media-player"))
    plugin = root.find("plugin")

    def ms(tag):
        return int((root.findtext(tag) or "0").split()[0])

    return {
        "state": root.get("state"),
        "app_id": plugin.get("id") if plugin is not None else None,
        "app": plugin.get("name") if plugin is not None else None,
        "position": ms("position"),
        "duration": ms("duration"),
        "live": (root.findtext("is_live") or "").strip() == "true",
    }


def muted():
    """Whether the TV's sound is muted, or None if it won't say."""
    try:
        said = ET.fromstring(start.get("/query/audio-device")).findtext("global/muted")
        if said == "true":  # a TV that's off says so too
            power = ET.fromstring(start.get("/query/device-info")).findtext("power-mode")
            return power in (None, "PowerOn")
    except (OSError, ET.ParseError):
        return None
    return False if said == "false" else None


def new_launch(db, app_id, now):
    """The latest play we launched in this app that has no session yet."""
    row = db.execute(
        """SELECT *, CAST(strftime('%s', played_at) AS INTEGER) AS at FROM plays
           WHERE service = ? AND id > (SELECT ifnull(max(play_id), 0) FROM sessions)
           ORDER BY id DESC LIMIT 1""", (SERVICE.get(app_id),)).fetchone()
    return row if row and now - row["at"] <= LAUNCH_WINDOW else None


def by_length(db, app_id, duration):
    rows = db.execute(
        """SELECT DISTINCT show_id, season, episode FROM sessions
           WHERE source = 'launch' AND app_id = ? AND abs(duration - ?) <= 50""",
        (app_id, duration)).fetchall()
    return tuple(rows[0]) if len(rows) == 1 else None


def following(db, session):
    """The next episode after a session that the same app can play."""
    for e in db.execute(
        "SELECT * FROM episodes WHERE show_id = ? AND (season, episode) > (?, ?) "
        "ORDER BY season, episode",
        (session["show_id"], session["season"], session["episode"])):
        links = catalog.episode_links(db, e["show_id"], e["season"], e["episode"], True)
        if any(start.ROKU_APP[l["service"]] == session["app_id"] for l in links):
            return e["show_id"], e["season"], e["episode"]
    return None


def identify(db, prev, snap, restarted, now):
    """(source, episode, pick) for something we didn't launch."""
    if snap["live"]:
        return None, (None, None, None), None
    if snap["duration"] and not restarted:
        episode = by_length(db, snap["app_id"], snap["duration"])
        if episode:
            return "length", episode, "seen"
    if (prev and prev["finished"] and prev["show_id"] and now - prev["last_seen"] < 300
            and prev["app_id"] == snap["app_id"]
            and snap["position"] < (180_000 if snap["duration"] else SHORTEST + 60_000)):
        episode = following(db, prev)
        if episode:
            return "autoplay", episode, prev["pick"]
    return None, (None, None, None), None


def compare(prev, duration, position):
    """Is this still the previous session? "same", "restarted", "new" or "hold".

    "hold" means it could be an ad: wait until it's too long to be one.
    """
    if duration and prev["duration"]:
        if abs(duration - prev["duration"]) > 2000:
            return "new"
        return "restarted" if prev["finished"] and position < 60_000 else "same"
    carries_on = position >= prev["position"] - 30_000
    if duration:  # the length has just turned up, perhaps after an ad without one
        early = prev["play_id"] and prev["watched"] < 300
        return "same" if carries_on or early else "new"
    if carries_on or (not prev["duration"] and prev["position"] < SHORTEST):
        return "same"
    return "hold" if position < SHORTEST else "new"


def record(db, snap, now):
    """Update or start the session for what's on. Returns its row, or None."""
    now = int(now)
    app, position = snap["app_id"], snap["position"]
    if snap["state"] not in ("play", "pause") or app in (None, "native-ui"):
        return None
    if not (snap["duration"] or snap["live"] or position):
        return None  # still loading
    duration = None if snap["live"] else snap["duration"] or None
    prev = db.execute("SELECT * FROM sessions ORDER BY id DESC LIMIT 1").fetchone()
    recent = (prev and prev["app_id"] == app and now - prev["last_seen"] < SAME_GAP
              and prev["live"] == snap["live"])
    if not recent:
        verdict = "new"
    elif snap["live"]:
        verdict = "same"
    else:
        verdict = compare(prev, duration, position)

    if (duration and duration < SHORTEST) or (
            verdict == "hold" and not new_launch(db, app, now)):
        if recent:  # an ad: keep what it interrupted alive
            with db:
                db.execute("UPDATE sessions SET last_seen = ? WHERE id = ?",
                           (now, prev["id"]))
        return None

    same = verdict in ("same", "restarted")
    restarted = verdict == "restarted"
    launched = new_launch(db, app, now)
    # A session first seen moments before its launch was logged is that launch.
    adopt = (same and launched and not prev["play_id"]
             and abs(launched["at"] - prev["started_at"]) <= 60)
    other = (_other if _other and not _other["session"] and not launched
             and _other["app_id"] == app and now - _other["at"] <= LAUNCH_WINDOW else None)
    adopt_other = (other and same and not prev["play_id"]
                   and abs(other["at"] - prev["started_at"]) <= 60)

    with db:
        if (same and not restarted and (adopt or not launched)
                and (adopt_other or not other)):
            sid = prev["id"]
            gap = now - prev["last_seen"]
            watched = gap if snap["state"] == "play" and gap <= 3 * INTERVAL else 0
            db.execute(
                """UPDATE sessions SET last_seen = ?, watched = watched + ?,
                   position = CASE WHEN duration IS NULL AND ? IS NOT NULL THEN ?
                                   ELSE max(position, ?) END,
                   duration = ifnull(duration, ?) WHERE id = ?""",
                (now, watched, duration, position, position, duration, sid))
        else:
            source, episode, pick = (None, (None, None, None), None)
            if not launched and not other:
                source, episode, pick = identify(db, prev, snap, restarted, now)
            sid = db.execute(
                """INSERT INTO sessions (app_id, app, show_id, season, episode, source,
                   pick, duration, position, started_at, last_seen, live, user_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (app, snap["app"], *episode, source, pick, duration, position,
                 now, now, snap["live"],
                 prev["user_id"] if source == "autoplay" else None)).lastrowid
        if launched:
            db.execute(
                """UPDATE sessions SET show_id = ?, season = ?, episode = ?,
                   source = 'launch', pick = ?, play_id = ?, user_id = ? WHERE id = ?""",
                (launched["show_id"], launched["season"], launched["episode"],
                 launched["pick"], launched["id"], launched["user_id"], sid))

        if other:  # whatever we guessed, it isn't an episode we know
            db.execute("UPDATE sessions SET show_id = NULL, season = NULL, episode = NULL, "
                       "source = NULL, pick = NULL, user_id = NULL WHERE id = ?", (sid,))
            other["session"] = sid

        row = db.execute("SELECT * FROM sessions WHERE id = ?", (sid,)).fetchone()
        if row["duration"]:
            done = row["position"] >= player.FINISHED * row["duration"]
        else:
            done = not row["live"] and row["watched"] >= player.FINISHED_SECONDS
        if done and not row["finished"]:
            play_id = row["play_id"]
            if row["show_id"] and row["user_id"] and not play_id:  # an autoplay
                play_id = log_seen(db, row)
            db.execute("UPDATE sessions SET finished = 1, play_id = ? WHERE id = ?",
                       (play_id, sid))
    return db.execute("SELECT * FROM sessions WHERE id = ?", (sid,)).fetchone()


def log_seen(db, row):
    links = catalog.episode_links(db, row["show_id"], row["season"], row["episode"], True)
    link = next((l for l in links if start.ROKU_APP[l["service"]] == row["app_id"]), None)
    return db.execute(
        """INSERT INTO plays (show_id, season, episode, pick, service, content_id, user_id)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (row["show_id"], row["season"], row["episode"], row["pick"],
         SERVICE.get(row["app_id"]), link["content_id"] if link else None,
         row["user_id"])).lastrowid


def look(db, now=None):
    """Poll once, record it, and describe what's playing."""
    try:
        snap = snapshot()
    except (OSError, ET.ParseError, ValueError):
        return {"state": "unreachable"}
    session = record(db, snap, time.time() if now is None else now)
    if snap["state"] not in ("play", "pause"):
        return {"state": "idle"}
    result = {
        "state": "playing" if snap["state"] == "play" else "paused",
        "app": snap["app"], "live": snap["live"],
        "position": snap["position"] // 1000, "duration": snap["duration"] // 1000,
        "title": None, "sure": False,
    }
    if session and session["show_id"]:
        e = db.execute(
            """SELECT s.imdb_id AS id, s.title AS show, e.title FROM shows s LEFT JOIN episodes e
               ON e.show_id = s.id AND e.season = ? AND e.episode = ? WHERE s.id = ?""",
            (session["season"], session["episode"], session["show_id"])).fetchone()
        result.update(id=e["id"], show=e["show"], season=session["season"],
                      episode=session["episode"], title=e["title"],
                      sure=session["source"] != "autoplay")
    elif session and _other and _other["session"] == session["id"]:
        result.update(show=_other["title"], sure=True)
    return result


def now_playing(max_age=0, path=catalog.DB):
    """What's on, polling the TV unless the last answer is fresh enough."""
    global _latest
    with _lock:
        if time.monotonic() - _latest[0] >= max_age or not _latest[0]:
            with closing(player.connect(path)) as db:
                result = look(db)
            if result["state"] != "unreachable":
                result["muted"] = muted()
            _latest = (time.monotonic(), result)
        return _latest[1]


def forget():
    """Ask the TV again next time, however fresh the last answer is."""
    global _latest
    with _lock:
        _latest = (0.0, _latest[1])


def describe(now):
    if now["state"] == "idle":
        return "nothing playing"
    if now["state"] == "unreachable":
        return "can't reach the TV"
    if now["title"]:
        what = f"{now['show']} {catalog.code(now['season'], now['episode'])} {now['title']}"
        what = what if now["sure"] else f"probably {what}"
    else:
        what = now.get("show") or "something"
    clock = f"{now['position'] / 60:.0f}"
    if now["duration"]:
        clock += f" of {now['duration'] / 60:.0f}"
    clock = "live" if now["live"] else clock + " min"
    return f"{what} on {now['app']}, {clock}, {now['state']}"


def run():
    """Poll forever."""
    while True:
        try:
            now_playing(max_age=INTERVAL / 2)
        except Exception as error:  # keep watching whatever happens
            print(f"watcher: {error!r}")
        time.sleep(INTERVAL)
