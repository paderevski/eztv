"""Web page and JSON API for the player.

    python server.py            # then open http://<this computer>:8765

    GET  /api/shows
    GET  /api/episodes?show=tt0386676
    GET  /api/recent?show=tt0386676                           places to go back to
    GET  /api/status                                          the last launch
    GET  /api/now                                             what's on the TV
    POST /api/play   {"show": "office", "text": "christmas"}   text is optional
                     {"show": "office", "pick": "random"}      pick: next or random
                     {"show": "office", "season": 2, "episode": 10}
    POST /api/place  {"show": "office", "season": 2, "episode": 10}   play it next
    POST /api/key    {"key": "Select"}

Anyone on the home network can use it. Don't expose it to the internet.
"""

import json
import sys
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import player
import start
import watcher

PORT = 8765
PAGE = Path(__file__).with_name("index.html")
KEYS = {"Up", "Down", "Left", "Right", "Select", "Back", "Home", "Play",
        "InstantReplay", "VolumeUp", "VolumeDown", "PowerOff"}

launching = threading.Lock()  # one launch at a time
status = {"state": "idle", "message": ""}


def set_status(state, message):
    global status
    status = {"state": state, "message": message}


def list_shows():
    with closing(player.connect()) as db:
        shows = []
        for show in db.execute("SELECT * FROM shows").fetchall():
            try:
                e, link = player.choose(db, show, "next")
            except LookupError:
                continue
            shows.append({
                "id": show["imdb_id"], "title": show["title"],
                "searchable": show["imdb_id"] not in player.ANY_EPISODE_ONLY,
                "season": e["season"], "episode": e["episode"],
                "next": f"S{e['season']} E{e['episode']} {e['title']}",
                "service": link["service"],
            })
    return sorted(shows, key=lambda s: s["title"].removeprefix("The "))


def list_episodes(name):
    with closing(player.connect()) as db:
        return player.episode_list(db, player.find_show(db, name))


def list_recent(name):
    with closing(player.connect()) as db:
        return player.recent(db, player.find_show(db, name))


def run(choice, label):
    try:
        ok, message = player.start_choice(choice)
        set_status("playing" if ok else "error",
                   label if ok else f"{label}: {message}")
    except Exception as error:
        set_status("error", f"{label}: {error!r}")
        raise
    finally:
        launching.release()


def request_play(body):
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
        choice = player.prepare(show, text.strip(), pick or None, exact=exact)
        label = player.describe(choice)
        set_status("starting", label)
        threading.Thread(target=run, args=(choice, label), daemon=True).start()
    except LookupError as error:
        launching.release()
        return 404, {"ok": False, "message": str(error)}
    except BaseException:
        launching.release()
        raise
    return 202, {"ok": True, "message": f"Starting {label}"}


def request_place(body):
    show, *exact = (body.get(k) for k in ("show", "season", "episode"))
    if (not isinstance(show, str) or not show.strip()
            or not all(type(n) is int for n in exact)):
        return 400, {"ok": False, "message": "Send a show, season and episode."}
    try:
        with closing(player.connect()) as db:
            player.set_place(db, player.find_show(db, show), *exact)
    except LookupError as error:
        return 404, {"ok": False, "message": str(error)}
    return 200, {"ok": True, "message": f"S{exact[0]} E{exact[1]} is next"}


def request_key(body):
    name = body.get("key")
    if not isinstance(name, str) or name not in KEYS:
        return 400, {"ok": False, "message": "Unknown key."}
    try:
        start.key(name)
    except OSError as error:
        return 502, {"ok": False, "message": f"TV: {error}"}
    return 200, {"ok": True, "message": name}


class Handler(BaseHTTPRequestHandler):
    def reply(self, code, body, kind="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urlsplit(self.path)
        lists = {"/api/episodes": list_episodes, "/api/recent": list_recent}
        if url.path in lists:
            try:
                self.reply(200, lists[url.path](parse_qs(url.query).get("show", [""])[0]))
            except LookupError as error:
                self.reply(404, {"ok": False, "message": str(error)})
        elif self.path == "/":
            self.reply(200, PAGE.read_bytes(), "text/html")
        elif self.path == "/api/shows":
            self.reply(200, list_shows())
        elif self.path == "/api/status":
            self.reply(200, status)
        elif self.path == "/api/now":
            self.reply(200, watcher.now_playing(max_age=2))
        else:
            self.reply(404, {"ok": False, "message": "Not found."})

    def do_POST(self):
        action = {"/api/play": request_play, "/api/place": request_place,
                  "/api/key": request_key}.get(self.path)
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
        self.reply(*action(body))

    def log_message(self, format, *args):
        if self.path not in ("/api/status", "/api/now"):
            super().log_message(format, *args)


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else PORT
    print(f"http://localhost:{port}  (Ctrl-C to stop)")
    threading.Thread(target=watcher.run, daemon=True).start()
    try:
        ThreadingHTTPServer(("", port), Handler).serve_forever()
    except KeyboardInterrupt:
        pass
