# tadolocal-assist

I was using [tado_aa](https://github.com/adrianslabu/tado_aa) to get tado's Auto Assist features, and tado
blocked my account for making too many API calls. This does the same job from a Raspberry Pi at home. It
controls the heating over the local network instead of their cloud.

It needs [TadoLocal](https://github.com/AmpScm/TadoLocal), which handles the HomeKit connection to the bridge.
The installer fetches it for you. TadoLocal still signs in to tado to get room names and battery levels, and
checks those every few hours.

This isn't a tado product and tado GmbH has nothing to do with it. It switches real heating on and off, so run
it in dry run mode first and watch what it wants to do. I'll look at issues when I can, but I can't promise support.

| Dashboard | Graphs |
|---|---|
| ![Dashboard with room cards](docs/dashboard.png) | ![24 hour graphs per room](docs/graphs.png) |

(The rooms and readings in these pictures are made up.)

## Will it work for me?

You need a V3 or V3+ bridge with a HomeKit code printed on it, and something running Debian or Raspberry Pi OS
that stays on. tado X won't work, because it uses Matter and doesn't have this bridge.

If you already run Home Assistant, use that. It can control the bridge directly, and you can write most of these
rules yourself.

I've only run it in my own house: a Pi 2 on Raspberry Pi OS 13, a bridge from the V3 range, six rooms and two iPhones. The
newer parts (early resume, the damp and cold room alerts, the night check and the graphs) were only added in the
last few days, so expect a few rough edges. Tell me if something breaks on your setup.

## What it does

* Turns the heating down when no phone has been on the WiFi for a while, then puts each room back to the target it had.
* Starts heating before you get home, if your phone sends it a message on the way.
* Turns a room off when the temperature drops fast, and back on when it recovers or the time runs out.
* Caps how high any room can be set.
* Sends pushes through [ntfy](https://ntfy.sh) when the house goes to away or home, a window looks open, a room
  won't warm up, a room stays damp, a bedroom is too hot or cold at night, or something stops working.
* Gives you a dashboard that works on a phone, with 30 days of graphs and a CSV download.
* Backs itself up every night, encrypted, and can rebuild a new SD card from that.

If you switch a room off yourself, it stays off.

## Installing it

Do these first:

* Take a photo of the 8 digit HomeKit code on the bridge. Without it you may never be able to pair again.
* Give the bridge and your phones fixed addresses in your router.
* On each iPhone, go to Settings, WiFi, tap the (i) next to your network and set Private WiFi Address to Fixed.
  Otherwise the address changes and the Pi thinks you've gone out.
* If the bridge is in Apple Home, remove it. It only pairs with one thing at a time.

Then on the Pi:

```
git clone https://github.com/Mikeyeahh/tadolocal-assist.git
cd tadolocal-assist
./install-pi.sh
```

Everything goes in `/opt/tado-aa-local`. On a Pi 2 this takes a while.

Pair the bridge. You only do this once. The code goes in like `123-45-678`:

```
sudo -u tado /opt/tado-aa-local/venv/bin/tado-local \
  --state /opt/tado-aa-local/data/tado-local.db \
  --bridge-ip <bridge address> --pin <code on the bridge>
```

Open `http://<pi>:4407` and press Authenticate. You won't see any rooms until that sign in and the first sync have
finished. Once they show up, stop it with Ctrl+C and start it properly:

```
sudo systemctl enable --now tado-local
```

Now edit the config:

```
sudo nano /opt/tado-aa-local/config.yaml
```

Put in your phones' addresses, a dashboard password (`openssl rand -hex 12` will make one) and an ntfy topic
(`openssl rand -hex 16`), and subscribe to that topic in the ntfy app. Leave `dry_run: true` where it is.

```
sudo systemctl enable --now tado-aa-controller
journalctl -fu tado-aa-controller
```

The dashboard is at `http://<pi>:8080`. While it's in dry run it only logs what it would have done. Leave it like
that for a day, and if you agree with its decisions, turn on Live control on the dashboard.

There's a `docker-compose.yml` for 64 bit machines too. I don't use it myself, so it's had much less testing.

```
mkdir -p state && cp config.example.yaml state/config.yaml   # then edit it
docker compose run --rm tadolocal --bridge-ip <bridge address> --pin <code>
docker compose up -d
```

## Keep it off the internet

The dashboard is plain HTTP with one password, and TadoLocal on port 4407 has no login at all unless you set API
keys. Use a VPN if you want to reach it when you're out. Don't forward the ports.

Anyone who knows the name of an ntfy.sh topic can read it, so make the name long and random.

Your passwords and pairing keys are in `config.yaml`, `runtime.json` and `data/`. Git ignores all three. If you open
an issue, leave those out, and your HomeKit code too.

## How it decides

**Who's home.** It pings each phone every minute. Sleeping iPhones often ignore a ping but still answer ARP, so
either one counts. When nobody has been seen for `away_after_minutes`, any room set higher than `away_temperature`
comes down to it. If tado's schedule raises a room while you're out, it gets turned down again and the new target
is used when you're back.

**Open windows.** If a room is calling for heat and falls by `drop_c` within `window_minutes`, it goes off. It comes
back on once it has warmed by `recover_c` from its lowest point, or after `off_minutes`. If you'd rather it always
waited the full time, turn off "Resume early" on the dashboard. If everyone leaves while a room is still off, the
push tells you which one.

**Rooms that won't warm up.** If a room is a degree or more under target and gains less than 0.3 degrees in an
hour, you get a push. When several rooms do it together, it's probably the boiler.

**Damp rooms.** 65% humidity for two hours by default. You can set a different limit for each room.

**Bedrooms at night.** You pick the rooms and the limits. You'll get at most one too hot and one too cold push per
room each night. Leave a couple of degrees above your usual target, because radiators keep giving out heat after the
valve shuts.

The alerts never touch the heating. Anything you save on the dashboard is kept in `runtime.json` and beats what's
in `config.yaml`.

### Heating before you get home

Set `arrival.enabled: true`, with a second random topic and a secret word, and restart. Your phone then needs to
POST this to `https://ntfy.sh` as JSON:

```
{"topic": "<arrival topic>", "message": "arriving <secret> <your name>"}
```

On an iPhone that's a shortcut with one Get Contents of URL action, run by an Arrive automation with a wide circle
around your house. The heating goes back to normal until a phone joins the WiFi, or `window_minutes` runs out.
Sending `cancel <secret>` stops it.

### If your pushes turn up late

ntfy.sh has been losing a lot of iPhone pushes between about 5 to and 23 past every hour
([their issue](https://github.com/binwiederhier/ntfy/issues/2249)). I kept missing them, so anything sent in that gap
now waits until 25 past and tells you when it really happened. You can turn this off on the dashboard once ntfy have
fixed it.

## Backups and updates

```
sudo bash tools/tado-tools setup      # pick a server over SSH, Dropbox or Google Drive
sudo tado-tools list                  # see what's there
sudo tado-tools update                # install ~/controller.py, and undo it if it won't run
sudo tado-tools rollback              # undo it yourself
sudo bash tado-tools restore          # on a new SD card
```

Backups are encrypted with [restic](https://restic.net) before they leave the Pi. They include the pairing keys,
your settings and history, and your WireGuard config if you have one. Setup shows you a password once. Put it in a
password manager, because the backups are useless without it.

## Tests

```
pip install requests pyyaml
python -m unittest discover -s tests
```

These use a pretend house, so you don't need a bridge.

## Buy me a coffee

It's free to use. If it's saved you some hassle and you'd like to say thanks, you can
[buy me a coffee](https://buymeacoffee.com/mikeyeah).

## Licence

[MIT](LICENSE). TadoLocal is a separate project under Apache 2.0, and this wouldn't exist without it.
