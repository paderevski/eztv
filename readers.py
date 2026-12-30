"""Episode lists from the streaming services' own public pages.

For shows the main source lacks. Each service has a small reader of its own, so when a
site changes, only that one stops working: its saved episodes stay, new ones don't come.

House rules, for any reader added here:
  - only public pages, never a login
  - only where the site's robots.txt lets anyone in (Hulu and Disney+ don't)
  - say who we are, go slowly, and ask for each page at most about once a day

A reader has two functions:
    find(title, play_ids)  ->  address of the show's list, or None
    read(address)          ->  [episode], or None if the page isn't as expected
An episode is {season, episode, title, overview, content_id, url}. When a service only
gives a date, that's the number: 2612290 is December 29, 2026, and 2612291 a second one
that day (see catalog.code).
"""

import html
import json
import re
import threading
import time
import urllib.error
import urllib.request
import urllib.robotparser
from datetime import date
from urllib.parse import urlsplit

import repair

AGENT = "eztv/1.0 (+https://github.com/paderevski/eztv)"
PAUSE = 1  # seconds between requests
MOST_SEASONS = 60

_lock = threading.Lock()
_robots = {}


def fetch(url):
    request = urllib.request.Request(url, headers={"User-Agent": AGENT})
    with urllib.request.urlopen(request, timeout=25) as reply:
        return reply.read().decode("utf-8", "replace")


def allowed(url):
    """Does the site's robots.txt let us have this page? If we can't tell, no."""
    host = urlsplit(url).netloc
    if host not in _robots:
        rules = urllib.robotparser.RobotFileParser()
        try:
            rules.parse(fetch(f"https://{host}/robots.txt").splitlines())
        except urllib.error.HTTPError as error:
            if error.code != 404:  # none there means no rules
                return False
            rules.parse([])
        except OSError:
            return False
        _robots[host] = rules
    return _robots[host].can_fetch("eztv", url)


def page(url):
    """A page's text, or None."""
    with _lock:  # one at a time, whoever's asking
        try:
            if not allowed(url):
                return None
            time.sleep(PAUSE)
            return fetch(url)
        except (OSError, ValueError):
            return None


def text(markup):
    return re.sub(r"\s+", " ", repair.clean(markup).replace("\u200b", "")).strip()


# Paramount+: a page per season with up to 50 episodes, newest first for daily shows.

PARAMOUNT = "https://www.paramountplus.com/shows/{}/episodes/"


def paramount_find(title, play_ids):
    """Its addresses are made from the title, so check that the page has our episodes."""
    words = re.findall(r"[a-z0-9]+", title.lower().replace("&", " and ").replace("'", ""))
    for joint in "_-":
        url = PARAMOUNT.format(joint.join(words))
        if {e["content_id"] for e in paramount_read(url) or []} & set(play_ids):
            return url
    return None


def paramount_season(markup, season):
    found = []
    for block in markup.split('<div class="episode">')[1:]:
        play_id = re.search(r'href="(/shows/video/(\w+)/)', block)
        title = re.search(r"<h2>(.*?)</h2>", block, re.S)
        if not play_id or not title:
            continue
        number = re.search(r"class=['\"]epNum['\"][^>]*>\s*E(\d+)", block)
        aired = re.search(r'datetime="(\d{4}-\d\d-\d\d)', block)
        about = re.search(r'id="js-episode-copy">(.*?)</div>', block, re.S)
        title = text(title.group(1))
        if number:
            number = int(number.group(1))
        elif aired:
            day = date.fromisoformat(aired.group(1))
            number = int(day.strftime("%y%m%d")) * 10
            if re.fullmatch(r"\d+/\d+/\d+", title):
                title = day.strftime("%A")  # the number already gives the date
            else:  # a special, perhaps on the same day as the regular show
                number += 1
                while number in {e["episode"] for e in found}:
                    number += 1
        else:
            continue
        found.append({"season": season, "episode": number, "title": title,
                      "overview": text(about.group(1)) if about else "",
                      "content_id": play_id.group(2),
                      "url": "https://www.paramountplus.com" + play_id.group(1)})
    return found


def paramount_read(url):
    first = page(url)
    menu = re.search(r'<select class="dropdown__filter__fake">(.*?)</select>', first or "", re.S)
    if not menu:
        return None
    seasons = [int(n) for n in re.findall(r'<option value="(\d+)"', menu.group(1))]
    shown = re.search(r'<option value="(\d+)"\s+selected', menu.group(1))
    found = []
    for n in seasons[-MOST_SEASONS:]:
        markup = first if shown and int(shown.group(1)) == n else page(f"{url}{n}/")
        if markup is None:
            return None  # better the last whole list than part of one
        found += paramount_season(markup, n)
    return found or None


# Tubi: any page of a show lists the ID and number of every episode, but few titles.

TUBI = "https://tubitv.com/{}/{}"


def tubi_find(title, play_ids):
    for play_id in play_ids[:2]:
        if not play_id.isdigit():
            continue
        series = re.search(r'"series_id":"0?(\d+)"', page(TUBI.format("tv-shows", play_id)) or "")
        if series:
            return TUBI.format("series", series.group(1))
    return None


def tubi_read(url):
    markup, found = page(url) or "", []
    titles = {(s, e): title for s, e, title in re.findall(
        r'"title":"S(\d+):E(\d+) - ((?:[^"\\]|\\.)*)"', markup)}
    start = re.search(r'"seasons":(?=\[\{"number":"\d+","name":)', markup)
    if not start:
        return None
    try:
        seasons, _ = json.JSONDecoder().raw_decode(markup[start.end():])
        for s in seasons:
            for e in s["episodes"]:
                title = titles.get((str(s["number"]), str(e["num"])))
                found.append({"season": int(s["number"]), "episode": int(e["num"]),
                              "title": html.unescape(json.loads(f'"{title}"')) if title
                              else f"Episode {e['num']}",
                              "overview": "", "content_id": str(e["id"]),
                              "url": TUBI.format("tv-shows", e["id"])})
    except (ValueError, KeyError, TypeError):
        return None
    return found or None


# service: (find, read, how it's paid for)
READERS = {"paramount": (paramount_find, paramount_read, "subscription"),
           "tubi": (tubi_find, tubi_read, "free")}


def lists(title, play_ids):
    """{service: (address, episodes)} from {service: [play IDs]}, for those that work."""
    found = {}
    for service, ids in play_ids.items():
        if service in READERS:
            find, read, _ = READERS[service]
            url = find(title, ids)
            episodes = url and read(url)
            if episodes:
                found[service] = url, episodes
    return found
