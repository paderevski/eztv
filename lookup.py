import json
import urllib
import urllib.request, urllib.parse, time
import xml.etree.ElementTree as ET
from start import *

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
