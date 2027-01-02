"""Web page and JSON API for the player.

    python server.py            # then open http://<this computer>:8765

    GET  /api/shows                                           those in the menu
    GET  /api/shows?also=tt0386676                            and this one
    GET  /api/setup                                           shows, services, quota
    GET  /api/episodes?show=tt0386676
    GET  /api/recent?show=tt0386676                           places to go back to
    GET  /api/status                                          the last launch
    GET  /api/now                                             what's on the TV
    POST /api/play   {"show": "office", "text": "christmas"}   text is optional
                     {"show": "office", "pick": "random"}      pick: next or random
                     {"show": "office", "season": 2, "episode": 10}
    POST /api/place  {"show": "office", "season": 2, "episode": 10}   play it next
    POST /api/key    {"key": "Select"}
                     {"key": "Right", "hold": true}            Left or Right; repeat it
                     {"key": "Right", "hold": false}           every half second, then let go
    POST /api/search   {"text": "fargo"}                      find new shows
    POST /api/open     {"show": "tt2802850"}                  save its episodes
                     {"show": "tt0068120", "roku": "<its loose id>"}   if it has one
    POST /api/start    {"roku": "...", "service": "hulu"}     a random one; service is optional
    POST /api/favorite {"show": "tt2802850", "on": true}      in the menu or not
    GET  /api/users
    POST /api/user     {"name": "Sam"}                        add someone
                     {"id": 2, "name": "Samantha"}            rename them
                     {"id": 2, "remove": true}                with their history
    POST /api/service  {"service": "hbo", "on": true}         yours or not

Send an X-User header with an ID from /api/users to act as that person; without one
it's the first. Services, episodes and the TV are shared. There are no passwords.

Anyone on the home network can use it. Don't expose it to the internet.
"""

import json
import sys
import threading
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import catalog
import finder
import player
import repair
import rokuweb
import start
import watcher

PORT = 8765
PAGE = Path(__file__).with_name("index.html")
ICON = Path(__file__).with_name("icon.png")
MANIFEST = {"name": "eztv", "start_url": "/", "display": "standalone",
            "background_color": "#17182b", "theme_color": "#17182b",
            "icons": [{"src": "/icon.png", "sizes": "512x512", "type": "image/png"}]}
KEYS = {"Up", "Down", "Left", "Right", "Select", "Back", "Home", "Play",
        "InstantReplay", "VolumeUp", "VolumeDown", "VolumeMute", "PowerOff"}
HOLDS = {"Left", "Right"}  # what holding them does is up to the app on the TV
HOLD_LIMIT = 1.5  # seconds to go on holding without hearing from the phone again

GONE = {"ok": False, "gone": True, "message": "That person was removed. Choose who you are."}

launching = threading.Lock()  # one launch at a time
changing = threading.Lock()  # one change of services at a time
holding = threading.Lock()
held = None  # the key being held down on the TV: key, until
status = {"state": "idle", "message": ""}


def set_status(state, message):
    global status
    status = {"state": state, "message": message}


def connect(user=None):
    """The database as someone sees it; the first user if nobody's named."""
    db = player.connect()
    db.user = user or db.user
    return closing(db)


def list_shows(also=(), user=None):
    """The shows in the menu, plus any others asked for."""
    with connect(user) as db:
        shows = []
        for show in db.execute(
                f"""SELECT * FROM (SELECT s.*, EXISTS (SELECT 1 FROM favorites f
                   WHERE f.show_id = s.id AND f.user_id = ?) AS favorite FROM shows s)
                   WHERE favorite OR imdb_id IN ({','.join('?' * len(also))})""",
                (db.user, *also)).fetchall():
            try:
                e, link = player.choose(db, show, "next")
            except LookupError:
                continue
            why = player.why_next(db, show, e)
            shows.append({
                "id": show["imdb_id"], "title": show["title"],
                "searchable": show["imdb_id"] not in player.ANY_EPISODE_ONLY,
                "season": e["season"], "episode": e["episode"],
                "next": f"{catalog.code(e['season'], e['episode'])} {e['title']}",
                "why": why,
                "stopped": player.stopped_at(db, show, e) if why == "continue" else None,
                "service": link["service"], "favorite": bool(show["favorite"]),
            })
    return sorted(shows, key=lambda s: s["title"].removeprefix("The "))


def list_episodes(name, user=None):
    with connect(user) as db:
        return player.episode_list(db, player.find_show(db, name))


def list_recent(name, user=None):
    with connect(user) as db:
        return player.recent(db, player.find_show(db, name))


def setup(user=None):
    with connect(user) as db:
        mine = catalog.my_services(db)
        names = sorted([*start.ROKU_APP, *catalog.ADDONS], key=catalog.service_rank)
        return {
            "shows": [dict(r) for r in db.execute(
                "SELECT imdb_id AS id, title, first_year AS year FROM shows "
                "JOIN favorites ON show_id = id WHERE user_id = ? "
                "ORDER BY CASE WHEN title LIKE 'The %' "
                "THEN substr(title, 5) ELSE title END", (db.user,))],
            "services": [{"id": s, "on": s in mine} for s in names],
            "quota": catalog.setting(db, "quota")}


def refresher():
    """Keep the lists read from services' pages up to date."""
    while True:
        try:
            with connect() as db:
                finder.refresh(db)
        except Exception as error:  # try again later whatever happens
            print(f"refresher: {error!r}")
        time.sleep(3600)


def run(begin, label):
    try:
        ok, message = begin()
        set_status("playing" if ok else "error",
                   label if ok else f"{label}: {message}")
    except Exception as error:
        set_status("error", f"{label}: {error!r}")
        raise
    finally:
        launching.release()


def request_play(body, user=None):
    """Choose now and launch in the background, so callers get a quick answer."""
    show, text, pick = (body.get(k) or "" for k in ("show", "text", "pick"))
    if not all(isinstance(v, str) for v in (show, text, pick)) or not show.strip():
        return 400, {"ok": False, "message": "Which show?"}
    if pick not in ("", "next", "random") or (text.strip() and pick):
        return 400, {"ok": False, "message": "Use text, or pick next or random."}
    exact = None
    if "season" in body or "episode" in body:
        exact = body.get("season"), body.get("episode")
        if not all(type(n) is int for n in exact) or text.strip() or pick:
            return 400, {"ok": False, "message": "Send season and episode numbers."}
    if not launching.acquire(blocking=False):
        return 409, {"ok": False, "message": "Still starting the last one."}
    try:
        choice = player.prepare(show, text.strip(), pick or None, exact=exact, user=user)
        label = player.describe(choice)
        set_status("starting", label)
        threading.Thread(target=run, args=(lambda: player.start_choice(choice), label),
                         daemon=True).start()
    except LookupError as error:
        launching.release()
        return 404, {"ok": False, "message": str(error)}
    except BaseException:
        launching.release()
        raise
    return 202, {"ok": True, "message": f"Starting {label}"}


def request_start(body, user=None):
    """Play something from a show we have no episodes of. It moves nobody's place."""
    roku, service = body.get("roku"), body.get("service")
    if not isinstance(roku, str) or not isinstance(service, (str, type(None))):
        return 400, {"ok": False, "message": "Send a show, and a service or null."}
    if not launching.acquire(blocking=False):
        return 409, {"ok": False, "message": "Still starting the last one."}
    try:
        with connect(user) as db:
            title, found = rokuweb.choices(db, roku)
            service, content_id = rokuweb.surprise(db, found, service)
        label = f"{title} on {catalog.NAMES[service]}"

        def begin():
            ok, message = player.start_link({"service": service, "content_id": content_id})
            if ok:
                watcher.started(start.ROKU_APP[service], title)
                with connect(user) as db:
                    rokuweb.log(db, content_id)
            return ok, message

        set_status("starting", label)
        threading.Thread(target=run, args=(begin, label), daemon=True).start()
    except LookupError as error:
        launching.release()
        return 404, {"ok": False, "message": str(error)}
    except BaseException:
        launching.release()
        raise
    return 202, {"ok": True, "message": f"Starting {label}"}


def request_place(body, user=None):
    show, *exact = (body.get(k) for k in ("show", "season", "episode"))
    if (not isinstance(show, str) or not show.strip()
            or not all(type(n) is int for n in exact)):
        return 400, {"ok": False, "message": "Send a show, season and episode."}
    try:
        with connect(user) as db:
            player.set_place(db, player.find_show(db, show), *exact)
    except LookupError as error:
        return 404, {"ok": False, "message": str(error)}
    return 200, {"ok": True, "message": f"{catalog.code(*exact)} is next"}


def let_go():
    """Release the held key. Call it with the holding lock."""
    global held
    if held:
        start.keyup(held["key"])
        held = None  # only once the TV has heard


def watch_hold(mine):
    """Let go of a key if the phone holding it goes quiet."""
    tries = 0
    while tries < 5:
        time.sleep(1 if tries else 0.1)
        with holding:
            if held is not mine:
                return
            if time.monotonic() >= mine["until"]:
                try:
                    let_go()
                except OSError:
                    tries += 1


def hold_key(name, on):
    global held
    with holding:
        if not on:
            if held and held["key"] == name:
                held["until"] = 0  # if this fails, watch_hold tries again
                let_go()
        elif held and held["key"] == name:
            held["until"] = time.monotonic() + HOLD_LIMIT
        else:
            let_go()
            held = {"key": name, "until": 0}  # if this fails, the TV may still have heard
            threading.Thread(target=watch_hold, args=(held,), daemon=True).start()
            start.keydown(name)
            held["until"] = time.monotonic() + HOLD_LIMIT


def request_key(body, user=None):
    name, hold = body.get("key"), body.get("hold")
    if not isinstance(name, str) or name not in KEYS:
        return 400, {"ok": False, "message": "Unknown key."}
    if "hold" in body and (type(hold) is not bool or name not in HOLDS):
        return 400, {"ok": False, "message": "Only Left and Right can be held: true or false."}
    try:
        if "hold" in body:
            hold_key(name, hold)
        else:
            start.key(name)
            if name.startswith("Volume"):
                watcher.forget()
    except OSError as error:
        return 502, {"ok": False, "message": f"TV: {error}"}
    return 200, {"ok": True, "message": name}


def request_search(body, user=None):
    text = body.get("text")
    if not isinstance(text, str) or not 2 <= len(text.strip()) <= 100:
        return 400, {"ok": False, "message": "Type at least two letters of a title."}
    try:
        with connect(user) as db:
            return 200, {"ok": True, "results": finder.search(db, text)}
    except finder.FindError as error:
        return 502, {"ok": False, "message": str(error)}


def request_open(body, user=None):
    show, roku = body.get("show"), body.get("roku")
    if not isinstance(show, str) or not isinstance(roku, (str, type(None))):
        return 400, {"ok": False, "message": "Which show?"}
    try:
        with connect(user) as db:
            if roku:
                found = finder.read(db, show, roku)
                if found:
                    return 200, {"ok": True, "message": "No episode list", "services": [
                        {"service": s, "episodes": n} for s, n in found.items()]}
            else:
                finder.load(db, show)
            player.choose(db, player.find_show(db, show), "next")  # is there anything to play?
    except finder.FindError as error:
        return 502, {"ok": False, "message": str(error)}
    except LookupError as error:
        return 404, {"ok": False, "message": str(error) if roku else
                     "None of its episodes are on your services."}
    return 200, {"ok": True, "message": "Ready"}


def request_favorite(body, user=None):
    show, on = body.get("show"), body.get("on")
    if not isinstance(show, str) or type(on) is not bool:
        return 400, {"ok": False, "message": "Send a show, and on as true or false."}
    try:
        with connect(user) as db:
            catalog.set_favorite(db, show, on)
    except LookupError as error:
        return 404, {"ok": False, "message": str(error)}
    return 200, {"ok": True, "message": "Added" if on else "Removed"}


def list_users():
    with connect() as db:
        return catalog.users(db)


def request_user(body, user=None):
    """Add someone, or rename or remove the one with an ID."""
    name, who = body.get("name"), body.get("id")
    remove = body.get("remove") is True
    if not (remove or isinstance(name, str)) or not (type(who) is int or who is None and not remove):
        return 400, {"ok": False, "message": "Send a name, or an id to remove."}
    with changing, connect() as db:
        if who is not None and who not in [u["id"] for u in catalog.users(db)]:
            return 404, {"ok": False, "message": "That person was already removed."}
        try:
            if remove:
                player.remove_user(db, who)
            else:
                who = catalog.save_user(db, name, who)
        except ValueError as error:
            return 400, {"ok": False, "message": str(error)}
    return 200, {"ok": True, "message": "Removed" if remove else "Saved", "id": who}


def request_service(body, user=None):
    name, on = body.get("service"), body.get("on")
    if not isinstance(name, str) or type(on) is not bool:
        return 400, {"ok": False, "message": "Send a service, and on as true or false."}
    if name not in start.ROKU_APP and name not in catalog.ADDONS:
        return 404, {"ok": False, "message": "Unknown service."}
    with changing, connect() as db:
        mine = [s for s in catalog.my_services(db) if s != name]
        catalog.save_setting(db, "services", mine + [name] if on else mine)
    return 200, {"ok": True, "message": name}


class Handler(BaseHTTPRequestHandler):
    def reply(self, code, body, kind="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind if kind == "image/png" else f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def user(self):
        """Who's asking: an ID, None if they don't say, or False if that person is gone."""
        said = self.headers.get("X-User")
        if not said:
            return None
        return said.isdecimal() and int(said) in [u["id"] for u in list_users()] and int(said)

    def do_GET(self):
        url = urlsplit(self.path)
        user = self.user()
        if user is False:
            return self.reply(410, GONE)
        lists = {"/api/episodes": list_episodes, "/api/recent": list_recent}
        if url.path in lists:
            try:
                self.reply(200, lists[url.path](parse_qs(url.query).get("show", [""])[0], user))
            except LookupError as error:
                self.reply(404, {"ok": False, "message": str(error)})
        elif self.path == "/":
            self.reply(200, PAGE.read_bytes(), "text/html")
        elif self.path == "/icon.png":
            self.reply(200, ICON.read_bytes(), "image/png")
        elif self.path == "/manifest.json":
            self.reply(200, MANIFEST)
        elif url.path == "/api/shows":
            self.reply(200, list_shows(parse_qs(url.query).get("also", [])[:5], user))
        elif self.path == "/api/setup":
            self.reply(200, setup(user))
        elif self.path == "/api/users":
            self.reply(200, list_users())
        elif self.path == "/api/status":
            self.reply(200, status)
        elif self.path == "/api/now":
            self.reply(200, watcher.now_playing(max_age=2))
        else:
            self.reply(404, {"ok": False, "message": "Not found."})

    def do_POST(self):
        action = {"/api/play": request_play, "/api/place": request_place,
                  "/api/key": request_key, "/api/search": request_search,
                  "/api/open": request_open,
                  "/api/start": request_start, "/api/favorite": request_favorite,
                  "/api/service": request_service, "/api/user": request_user}.get(self.path)
        if not action:
            return self.reply(404, {"ok": False, "message": "Not found."})
        # Requiring JSON stops other websites from posting here via your browser.
        if self.headers.get_content_type() != "application/json":
            return self.reply(415, {"ok": False, "message": "Send JSON."})
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 0 <= length <= 10_000:
                raise ValueError
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self.reply(400, {"ok": False, "message": "Bad JSON."})
        user = self.user()
        self.reply(*((410, GONE) if user is False else action(body, user)))

    def log_message(self, format, *args):
        if self.path not in ("/api/status", "/api/now"):
            super().log_message(format, *args)


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else PORT
    with connect() as db:
        repair.tidy(db)  # shows saved by an older version
    print(f"http://localhost:{port}  (Ctrl-C to stop)")
    threading.Thread(target=watcher.run, daemon=True).start()
    threading.Thread(target=refresher, daemon=True).start()
    try:
        ThreadingHTTPServer(("", port), Handler).serve_forever()
    except KeyboardInterrupt:
        pass
