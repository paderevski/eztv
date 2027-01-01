import json
from pathlib import Path
import urllib.request, urllib.parse, time
import xml.etree.ElementTree as ET

CONFIG = Path(__file__).with_name("config.json")
if not CONFIG.exists():
    raise SystemExit("Copy config.example.json to config.json and fill it in.")
_config = json.loads(CONFIG.read_text())

ROKU = _config["roku"]


def get(path):
    return urllib.request.urlopen(ROKU + path, timeout=5).read().decode()


def post(path):
    return urllib.request.urlopen(ROKU + path, data=b"", timeout=10).status


def key(name):
    return post("/keypress/" + name)


def keydown(name):
    return post("/keydown/" + name)


def keyup(name):
    return post("/keyup/" + name)


def apps():
    return {a.text: a.get("id") for a in ET.fromstring(get("/query/apps"))}


def launch(app_id, content_id, media_type="episode"):
    q = urllib.parse.urlencode({"contentId": content_id, "mediaType": media_type})
    return post(f"/launch/{app_id}?{q}")


def status():
    p = ET.fromstring(get("/query/media-player"))
    ms = lambda t: int((p.findtext(t) or "0").split()[0]) / 60000
    plugin = p.find("plugin")
    return (
        p.get("state"),
        plugin.get("name") if plugin is not None else None,
        f"{ms('position'):.1f} of {ms('duration'):.1f} min",
    )


ROKU_APP = {
    "netflix": "12",
    "prime": "13",
    "hulu": "2285",
    "hbo": "61322",
    "disney": "291097",
    "paramount": "31440",
    "peacock": "593099",
    "apple": "551012",
    # free, or only if you use them
    "roku": "151908",
    "tubi": "41468",
    "plutotv": "74519",
    "pbs": "23353",
    "xumoplay": "96065",
    "discovery": "593290",
    "britbox": "143088",
    "curiosity": "61657",
}
MINE = set(ROKU_APP)


def test(service, content_id, media_type="episode", wait=25):
    key("Home")
    time.sleep(3)
    launch(ROKU_APP[service], content_id, media_type)
    time.sleep(wait)
    return status()


import json
import urllib
import urllib.request, urllib.parse, time
import xml.etree.ElementTree as ET
from start import *

KEY = _config["api_key"]  # Movie of the Night
MINE = {"netflix", "hulu", "peacock", "paramount", "disney"}


def find(title, kind):  # kind: "movie" or "series"
    q = {"country": "us", "title": title, "show_type": kind}
    if kind == "series":
        q["series_granularity"] = "episode"
    url = (
        "https://api.movieofthenight.com/v4/shows/search/title?"
        + urllib.parse.urlencode(q)
    )
    req = urllib.request.Request(
        url, headers={"X-API-Key": KEY, "User-Agent": "tv/1.0"}
    )
    return json.load(urllib.request.urlopen(req, timeout=30))


def links(item):
    return [
        (o["service"]["id"], o.get("videoLink") or o["link"])
        for o in item.get("streamingOptions", {}).get("us", [])
        if o["service"]["id"] in MINE and o["type"] in ("subscription", "free")
    ]


def all_links(item):
    return [
        (o["service"]["id"], o.get("videoLink") or o["link"])
        for o in item.get("streamingOptions", {}).get("us", [])
    ]


def content_id(link):
    return urllib.parse.urlparse(link).path.rstrip("/").split("/")[-1]


def play_movie(title):
    service, link = links(find(title, "movie")[0])[0]
    print(service, content_id(link))
    test(service, content_id(link), "movie")


def play_show(title):
    service, link = links(find(title, "series")[0])[0]
    print(service, content_id(link))
    test(service, content_id(link), "movie")


"""# Dynamic: a movie
for m in find("ghostbusters", "movie"):
    print(m.get("releaseYear"), m["title"], links(m))

# Static: every episode of a show
for s in find("house", "series"):
    print("==", s.get("firstAirYear"), s["title"])
    for season in s.get("seasons", [])[:1]:
        for e in season["episodes"][:3]:
            print("  ", season["title"], "|", e["title"], links(e))
"""


def get_show(imdb_id):
    url = f"https://api.movieofthenight.com/v4/shows/{imdb_id}?country=us&series_granularity=episode"
    req = urllib.request.Request(
        url, headers={"X-API-Key": KEY, "User-Agent": "tv/1.0"}
    )
    return json.load(urllib.request.urlopen(req, timeout=30))


"""
office = get_show("tt0386676")
json.dump(office, open("office.json", "w"))
for s in office["seasons"]:
    print(s["title"], len(s["episodes"]))
"""
