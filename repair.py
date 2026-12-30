"""Fix broken titles and descriptions in the catalog, using TVmaze (tvmaze.com).

Movie of the Night sometimes gives an episode another season's title, a
placeholder like "Episode 26" or the show's name, or one description for a whole show. Only those
are touched: where the two sources merely disagree on order, ours has matched
what plays.
"""

import difflib
import html
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter

API = "https://api.tvmaze.com"
NUMBERED = re.compile(r"^S(\d+)\s*:?\s*E(\d+)\b\s*[-–:]?\s*", re.I)
PLACEHOLDER = re.compile(r"^Episode \d+$", re.I)


def clean(text):
    return html.unescape(re.sub(r"<[^>]+>", "", text or "")).strip()


def fetch(imdb_id):
    """TVmaze's episodes as {(season, episode): (title, description)}, or None."""
    def get(path):
        request = urllib.request.Request(API + path, headers={"User-Agent": "tv/1.0"})
        return json.load(urllib.request.urlopen(request, timeout=20))
    try:
        show = get("/lookup/shows?" + urllib.parse.urlencode({"imdb": imdb_id}))
        episodes = get(f"/shows/{show['id']}/episodes")
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return {(e["season"], e["number"]): (e["name"], clean(e["summary"]))
            for e in episodes if e["number"]}


def plain(title):
    title = NUMBERED.sub("", title).lower().replace("&", "and").replace("-", " ")
    return re.sub(r"[^a-z0-9 ]", "", re.sub(r"^(the|a) ", "", title)).strip()


def tidy(db, show_id=None):
    """Take "S01:E05 - " off the front of titles.

    One with another season's number stays as it is, for repair to see: the title is
    probably wrong. A different episode number only suggests another running order.
    """
    moved = Counter()
    with db:
        for e in db.execute("SELECT e.*, s.title AS show FROM episodes e JOIN shows s "
                            "ON s.id = e.show_id WHERE e.title LIKE 'S%' "
                            "AND (? IS NULL OR e.show_id = ?)", (show_id, show_id)).fetchall():
            match = NUMBERED.match(e["title"])
            if not match or int(match.group(1)) != e["season"]:
                continue
            moved[e["show"]] += int(match.group(2)) != e["episode"]
            db.execute(
                "UPDATE episodes SET title = ? WHERE show_id = ? AND season = ? AND episode = ?",
                (e["title"][match.end():] or f"Episode {e['episode']}",
                 e["show_id"], e["season"], e["episode"]))
    for name, count in moved.items():
        if count:
            print(f"{name}: {count} episodes are numbered differently in their titles")


def alike(a, b):
    return difflib.SequenceMatcher(None, plain(a), plain(b)).ratio() > 0.8


def apple_title(db, e):
    """Apple's links spell out the title, which gives a second opinion."""
    for (url,) in db.execute(
        "SELECT url FROM links WHERE show_id = ? AND season = ? AND episode = ? "
        "AND service = 'apple'", (e["show_id"], e["season"], e["episode"])):
        match = re.search(r"/episode/([^/]+)/", url)
        if match:
            return match.group(1)
    return None


def repair(db, show, source=None):
    """Fix one saved show. Returns (titles, descriptions) changed, None if offline."""
    episodes = db.execute(
        "SELECT * FROM episodes WHERE show_id = ? ORDER BY season, episode",
        (show["id"],)).fetchall()

    titled = Counter(plain(e["title"]) for e in episodes)  # some repeat the show's name

    def wrong_title(e):
        match = NUMBERED.match(e["title"])
        return ((match and int(match.group(1)) != e["season"]) or PLACEHOLDER.match(e["title"])
                or titled[plain(e["title"])] > 2)

    # Two-parters share a description; more than that and it's a generic one.
    uses = Counter(e["overview"] for e in episodes if not wrong_title(e))
    broken = [e for e in episodes
              if wrong_title(e) or not e["overview"] or uses[e["overview"]] > 2]
    if not broken:
        return 0, 0
    source = source or fetch(show["imdb_id"])
    if source is None:
        return None

    titles = descriptions = 0
    with db:
        for e in broken:
            title, overview = e["title"], e["overview"]
            if wrong_title(e):
                found = source.get((e["season"], e["episode"]))
                apple = apple_title(db, e)
                if not found or (apple and not alike(found[0], apple)):
                    continue  # no agreement, so leave it alone
                title, overview = found
            else:
                same = [s for s in source.values() if plain(s[0]) == plain(title)] or [
                    s for (season, _), s in source.items()
                    if season == e["season"] and alike(s[0], title)]
                overview = same[0][1] if len(same) == 1 else ""
            overview = overview or None
            titles += title != e["title"]
            descriptions += overview != e["overview"]
            db.execute(
                "UPDATE episodes SET title = ?, overview = ? "
                "WHERE show_id = ? AND season = ? AND episode = ?",
                (title, overview, e["show_id"], e["season"], e["episode"]))
    return titles, descriptions
