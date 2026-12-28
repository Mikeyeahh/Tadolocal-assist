# Setting up your phones

There are two separate things here, and you can do either one on its own:

1. [Notifications](#notifications), so the Pi can tell you what it's doing.
2. [Heating before you get home](#heating-before-you-get-home), using your phone's location.

You don't need either for basic home and away. That works by looking for your phones on the WiFi, with nothing
installed on them.

Both use [ntfy](https://ntfy.sh), a free service that passes messages between devices. Messages go to a named
"topic", and you don't need an account. Anyone who knows the name of a topic can read it, so treat the name like a
password.

## Notifications

### On the Pi

Make up a topic name. This gives you one nobody will guess:

```
echo "heating_$(openssl rand -hex 8)"
```

Open the config with `sudo nano /opt/tado-aa-local/config.yaml` and put the name in the `notify` section:

```yaml
notify:
  enabled: true
  topic: "heating_0123456789abcdef"
```

Restart it:

```
sudo systemctl restart tado-aa-controller
```

### On an iPhone

1. Install **ntfy** from the App Store.
2. Open it, tap **+** and type the topic name exactly as it is in the config. Capitals matter. Leave the server as ntfy.sh.
3. Say yes when it asks to send notifications.
4. If you use a Focus such as Sleep or Do Not Disturb, go to **Settings**, **Focus**, pick the Focus, and add ntfy
   under **Apps** if you want alerts to get through.

### On Android

1. Install **ntfy** from Google Play or F-Droid.
2. Open it, tap **+** and type the topic name exactly.
3. If you got it from Google Play, turn on **instant delivery** for the topic. Without it, messages can turn up late or not
   at all. The F-Droid version always has it on.

Do the same on every phone that should get the alerts. They all use the same topic.

### Test it

Run this on the Pi, or any computer:

```
curl -d "Hello from the Pi" https://ntfy.sh/heating_0123456789abcdef
```

It should reach your phone in a few seconds. If it shows up in the app but your phone never alerts you, it's a notification or
Focus setting on the phone. If it isn't in the app either, check the topic name.

### Why some alerts come late

Two settings hold alerts back on purpose:

* **Quiet hours**, 22:00 to 07:00. You get one summary in the morning. Faults and the bedroom night check still come through.
* **The hourly gap.** ntfy.sh has been losing a lot of iPhone pushes between about 5 to and 23 past each hour, so alerts made then
  wait until about 25 past.

You can turn both off with the switches on the dashboard. If everyone has Android with instant delivery on, you don't need the
hourly gap.

The damp room, slow to warm and bedroom alerts have their own switches there too. For the rest, take the ones you
don't want out of the `events` list in the config.

## Heating before you get home

The Pi only sees your phone once it's back on the WiFi, so on its own it starts heating as you walk in. To get a head start,
your phone can tell it when you're nearby.

The phone does the location part and sends one short message when you cross a circle around your house. Your location
never leaves the phone.

### On the Pi

Make a second topic and a secret word:

```
echo "arrive_$(openssl rand -hex 8)"
openssl rand -hex 8
```

Use a different topic from your notifications one, and don't subscribe to it in the ntfy app. It's only for the Pi to
listen to.

Put them in the `arrival` section of `/opt/tado-aa-local/config.yaml`:

```yaml
arrival:
  enabled: true
  topic: "arrive_0123456789abcdef"
  secret: "fedcba9876543210"
  window_minutes: 90
```

Restart and check it's listening:

```
sudo systemctl restart tado-aa-controller
sleep 10
journalctl -u tado-aa-controller -n 10 --no-pager
```

You're looking for `listening for arrival messages`.

### On an iPhone

This uses the Shortcuts app that comes with the phone. Apple moves the buttons around between iOS versions, so yours
may look a bit different.

**Make the shortcut**

1. Open **Shortcuts**, tap **+** and call it `Heating Arriving`.
2. Add the action **Get Contents of URL** and set the URL to `https://ntfy.sh`.
3. Tap the arrow to show more options. Set **Method** to **POST** and **Request Body** to **JSON**.
4. Tap **Add new field**, choose **Text**, and fill in the first row below. Then do the same for the second.

   | Key | Text |
   |---|---|
   | `topic` | `arrive_0123456789abcdef` |
   | `message` | `arriving fedcba9876543210 Alex` |

   Use your own topic, secret and name. The message is the word `arriving`, a space, the secret, a space, then the name.
5. Press play once. If it asks to send data to ntfy.sh, choose **Always Allow**, otherwise it can't run from your pocket.

**Make it run by itself**

1. Go to the **Automation** tab, tap **+** and choose **Arrive**.
2. Choose your home address, then drag the edge of the blue circle to make it bigger.
3. Set it to run without asking. Depending on the version that's **Run Immediately**, or **Confirm Before Run** switched off.
4. Add the action **Run Shortcut** and pick `Heating Arriving`.
5. Go to **Settings**, **Privacy & Security**, **Location Services**, **Shortcuts**. If you're offered **Always**, choose that, and turn on
   **Precise Location**.

You can't share an automation, so each person sets up their own. You can share the shortcut. Just change
the name at the end of the message, and remember it has your secret in it.

If the banner that appears each time gets annoying, turn it off in **Settings**, **Notifications**, **Shortcuts**.

### On Android

I use iPhones, so I haven't tried this one myself. [MacroDroid](https://www.macrodroid.com) should do it, and any app
that can send a web request when you enter an area will work.

1. In MacroDroid's **Geofences** settings, add a zone around your home.
2. Make a macro with the **Geofence Trigger**, set to fire when you enter that zone.
3. Add an **HTTP Request** action. Set it to **POST** to `https://ntfy.sh/arrive_0123456789abcdef`, with this as plain text in the body:

   ```
   arriving fedcba9876543210 Alex
   ```
4. Allow location all the time, and exclude the app from battery saving.

If you get it working, tell me what you did and I'll update this page.

### How big should the circle be?

Start at about 3 km and see how it goes. If the house is still cold when you get in, make it bigger. The **Graphs and stats** page shows how
long each room takes to warm up by a degree once it's seen a few warm ups, which tells you how much of a head start you need.

It only fires when you cross into the circle from outside. If you're often somewhere inside it, like a
relative's house, either make the circle smaller than that, or add another automation that runs the same shortcut when you leave there.

### Test it

It only does anything when the house is on away, because otherwise the heating is already on. So:

1. Turn off WiFi on every phone the Pi looks for, and wait until the dashboard says **AWAY**. That takes 20 minutes, unless you lower
   **Away after phones unseen** in Settings while you test.
2. Run the shortcut by hand.
3. The dashboard should say who's on the way, and the rooms should go back to their normal targets.
4. Turn the WiFi back on, and put the setting back if you changed it.

Don't use the dashboard's **Away** button for this. It means "stay on away", so the Pi ignores the message.

You can also send the message from a computer:

```
curl -d "arriving fedcba9876543210 Alex" https://ntfy.sh/arrive_0123456789abcdef
```

The heating stays on until a phone joins the WiFi, or `window_minutes` runs out. To stop it early, press **Cancel preheat**
on the dashboard or send `cancel fedcba9876543210` instead.

### If nothing happens

Look at the log:

```
journalctl -u tado-aa-controller -n 20 --no-pager
```

| It says | What's wrong |
|---|---|
| `ignored, the house is already home` | Nothing. Your phone got through, but somebody's home. |
| `ignored, presence is forced to away` | Press **Auto** on the dashboard. |
| `ignored, automation is paused` | Press **Resume automation** on the dashboard. |
| `message with a wrong secret ignored` | The secret on the phone doesn't match the config. |
| `ignoring an old message` | It took more than 5 minutes to arrive. |
| `arrival preheat disabled` | The topic or secret is missing from the config. |
| Nothing about arrival | The topic on the phone is wrong, or the automation didn't run. Try the shortcut by hand. |
