# eztv

Play a specific TV episode on a Roku from a web page, the command line, or
anything that can send an HTTP request.

It keeps a local catalog of your shows (from the
[Movie of the Night API](https://www.movieofthenight.com/about/api)), picks an
episode, launches it in the right streaming app, and logs what you watched.

Needs Python 3.10 or newer. There is nothing to install.

## Setup

1. On the Roku, set Settings > System > Advanced system settings >
   Control by mobile apps to Enabled. Reserve its IP address in your router.
2. Get a free Movie of the Night API key (1,000 requests a month).
3. Copy `config.example.json` to `config.json`, then fill in both values.
4. Run `python3 server.py`, open the page, and press the magnifying glass to
   search for shows and add them. The same screen lists your streaming services:
   tick the ones you have, including any you get through Prime Video. Each search and each new show costs one API request.

   Or add shows from the command line by IMDb ID:

   ```bash
   python3 catalog.py add tt0386676    # The Office (US)
   ```

   Run the same command again to refresh a show. Broken titles and descriptions
   are filled in from [TVmaze](https://www.tvmaze.com) (CC BY-SA);
   `python3 catalog.py repair` does that for every saved show.

## Use

```bash
python3 server.py                          # web page on port 8765

python3 player.py play office              # next episode
python3 player.py play office christmas    # match a title or description
python3 player.py play office --random     # one not seen in the past year
python3 player.py mark tng 3 14            # seen up to S3 E14
python3 player.py history
python3 player.py now                      # what's on the TV
```

On an iPhone, Share > Add to Home Screen gives the page an icon and a full screen.
Hold volume down to mute. Hold left or right to fast-forward or rewind, in apps that do that. Light or dark is in the menu under your initial.

Add `--dry` to a `play` command to see the choice without touching the TV.

## Run at boot (Linux with systemd)

With the repo cloned to `~/eztv`, and any running copy of `server.py` stopped:

```bash
sudo cp ~/eztv/eztv@.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now eztv@$USER
```

Check it with `systemctl status eztv@$USER`, read its log with
`journalctl -u eztv@$USER -e`, and after a `git pull` run
`sudo systemctl restart eztv@$USER`.

## A name without a port (Raspberry Pi)

The files in `pi/` give the page the address `http://eztv.local`. nginx answers on
port 80 and picks a service by name, and `mdns@.service` announces the name.

```bash
sudo apt install nginx avahi-daemon avahi-utils
sudo cp ~/eztv/pi/eztv.conf /etc/nginx/conf.d/
sudo cp ~/eztv/pi/mdns@.service /etc/systemd/system/
sudo nginx -t && sudo systemctl reload nginx
sudo systemctl daemon-reload
sudo systemctl enable --now mdns@eztv
```

If the Pi also runs Pi-hole, it needs version 6, and its admin page has to give up
port 80 before nginx is installed:

```bash
sudo pihole-FTL --config webserver.port "127.0.0.1:8080"
sudo systemctl restart pihole-FTL          # DNS stops for a moment
```

Then, once nginx is installed, send every other name to Pi-hole, so
`http://pihole.local/admin` keeps working:

```bash
sudo rm /etc/nginx/sites-enabled/default   # a link to nginx's sample site
sudo cp ~/eztv/pi/pihole.conf /etc/nginx/conf.d/
sudo nginx -t && sudo systemctl reload nginx
```

If the Pi has a firewall, allow port 80 from your home network. Some older Android
phones can't find `.local` names. For those, add a DNS record for
`eztv.home.arpa` that points to the Pi.

To add another service, copy `eztv.conf` with a new name and port, reload nginx, and
run `sudo systemctl enable --now mdns@<name>`.

## API

```bash
curl -H 'Content-Type: application/json' \
  -d '{"show": "office", "text": "christmas"}' http://localhost:8765/api/play
```

Leave out `text` for the next episode, send `"pick": "random"`, or name one with
`"season": 2, "episode": 10`, which also moves your place in the show. The reply
comes back at once and the TV starts in the background; check `/api/status`.

`GET /api/now` says what's on the TV.

`GET /api/recent?show=office` lists the last few places you were in a show, and
`POST /api/place` with a show, season and episode makes that episode the next one
without playing it. On the page these are "Recent" and "Set as my place".

To find new shows, `POST /api/search` with `{"text": "fargo"}`, then
`POST /api/open` with `{"show": "tt2802850"}` to save the episodes, which can then
be played. `POST /api/favorite` with `"on": true` or `false` puts a show in the
page's menu or takes it out; its history is kept either way. Searches are saved for
a week. `GET /api/setup` lists your shows and services and the API requests used.

Some shows aren't in the main source. If roku.com's own search has one on your
services, the result has a `loose` ID. Send that to `/api/open` too, as `roku`, and
the episodes are read from the public pages of the services that allow it, for now
Paramount+ and Tubi (see `readers.py`). For the shows in your menu, that's repeated
once a day. Daily shows go by date, and "next" starts at the latest one.

If no service's page has the episodes, the reply lists `services` instead, and
`POST /api/start` with the `roku` ID plays one at random, from one `service` if you
name it. There's no saying which one, so these shows can't go in the menu.

None of these pages are meant for this, so any of it can stop working. Then saved
episodes stay, and search carries on without the rest.

Everyone can have their own menu, places and history: tap the initial by the power
button. Services, saved episodes and the TV are shared. For the API, `GET /api/users`
lists people, and an `X-User` header with an ID acts as that person; without one, it's
the first. The command line uses the first person too.

There are no passwords, so anyone on your network can use the TV and see anyone's
history. Keep it on your home network.

## What it knows about your viewing

While `server.py` runs, it checks the TV every 10 seconds and records everything
in the `sessions` table, including things started with the remote. Roku doesn't
report titles, so one is filled in only when the app launched the episode, when
the length exactly matches one it launched before, or, as a guess, when an
episode finishes and another follows.

An episode counts as watched at 80%, or after 15 minutes if the app doesn't report
a length (Prime Video sometimes doesn't). Stop earlier and "next" offers it again.

Only what's started from the app goes in someone's history: whoever pressed Play, and
any autoplay after it. Things started with the remote are nobody's.

## Limits

- Launching is tested with Netflix, Hulu, Peacock, Paramount+, Prime Video,
  Disney+ and one free service.
- The API gives no episode numbers, so numbering follows its list order and can
  differ from TV guides.
- For some shows its titles don't match its links. `ANY_EPISODE_ONLY` in
  `player.py` lists shows where picking by title is turned off.
