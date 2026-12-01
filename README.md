# doppler

Two playlists, one keypress each, and they follow you between your computer and your phone.

![The window on a computer](docs/desktop.png)

Press **1** and playlist 1 plays, shuffled. Press **2** and playlist 2 plays. Press the same key again to pause. Each playlist remembers its own shuffle and where you were in it, on every device: start 1 on your phone on the bus, press Ctrl+1 at your desk, and it carries on from the same song at the same second (the phone pauses itself).

- **A folder is a playlist.** Every folder in your music library is one, with no m3u files to keep up to date. So is every artist and every album, from the files' tags. Slots 1 and 2 start out as the folders named `1` and `2`. You can make your own playlists from any tracks, and put any playlist on either slot.
- **Untouched audio.** The file goes straight to the output: no volume scaling, ReplayGain, resampling filter or normalisation, on either side. A 24-bit FLAC stays 24-bit.
- **Out of the way.** On a computer it's a background service you drive from a keyboard shortcut, the media keys or the tray icon. The window only exists while you're looking at it.
- **Careful with the phone's speaker.** The phone asks before playing out loud when nothing is plugged in or connected.

<img src="docs/phone.png" width="300" alt="The phone app playing playlist 1">

## How it fits together

- **The hub** runs on one always-on machine that has the music. It indexes the library, serves the files and cover art, and keeps each playlist's shuffle and position. Python 3, nothing else (mutagen or ffprobe for tags, ffmpeg for art thumbnails, if present).
- **The player** on a Linux computer is a small daemon around [mpv](https://mpv.io). It plays the computer's own copy of the music if there is one, and streams from the hub otherwise. It keeps playing if the hub goes away, and catches up later.
- **The phone app** (Android 10+) plays the phone's own copy of a track when it has one, and streams it otherwise, but only on Wi-Fi. On mobile data it plays only what's on the phone (skipping the rest) and sends nothing but where you are in the song, capped at 10 MB a month; covers, play counts, playlist edits and news from other devices wait for Wi-Fi. If a stream stops because the phone left the Wi-Fi, it carries on by itself when the Wi-Fi is back within ten minutes (unless that would be out of the phone's speaker). When the music stops without you pausing it (another app took the sound, headphones disconnected, another device took over), the phone says why, and Settings keeps the last few. It keeps playing after you swipe it away, and has 2×1, 1×2 and 2×2 home-screen widgets with a 1 and a 2. Tap one to play it, and the widget shows the cover, title and artist with a small red 1 or 2 in the corner. Tap the middle to pause, the left or right edge to go back or skip, and the number to open its playlist. Pausing brings back the 1 and 2. Widgets only get taps, so there are no swipes. The 2×2 also shows today's screen time over the 1 and 2, from [ignition](https://github.com/ieatfood314/ignition) when it's installed; tap the time to open it.

Whichever device you last pressed play on is the one playing. The others go quiet.

## Install

### The hub

```sh
git clone https://github.com/ieatfood314/doppler ~/.local/share/doppler/app
~/.local/share/doppler/app/install.sh --serve ~/Music
```

It listens on `127.0.0.1:4635`. There's no login, so keep it off the open Internet. Publish it on a private network such as [Tailscale](https://tailscale.com/kb/1312/serve) (`tailscale serve --bg 4635`), or pass `--host` with a LAN address if you trust your LAN.

### A Linux computer

You need `mpv`. The window also needs Qt 6's `qml` runtime (`qt6-declarative`), and the media keys need `python-dbus` and `python-gobject`. The tray icon needs those and Ayatana AppIndicator (`gir1.2-ayatanaappindicator3-0.1`, or `libayatana-appindicator` on Arch).

```sh
git clone https://github.com/ieatfood314/doppler ~/.local/share/doppler/app
~/.local/share/doppler/app/install.sh --hub https://your-hub --root /path/to/your/copy/of/the/music
```

Leave out `--root` to stream everything from the hub. Then bind two shortcuts in your desktop's settings: `doppler 1` and `doppler 2`. To add or change the hub later, use **Settings** in Doppler's window (or `doppler connect URL`); the running player connects straight away.

### An Android phone

Install the APK from the [latest release](https://github.com/ieatfood314/doppler/releases/latest), or add this repository to [Obtainium](https://obtainium.imranr.dev). Tap the cog in the top corner, give it the hub's address and a name for the phone, and optionally let it use the music already on the phone.

## Using it

On the phone, tap a big numeral to play or pause it, and tap the name beside it (or long-press anywhere on it) to open that playlist: find or pick a track, see what's up next, sort it by title, artist, album or how often and how recently you've played each song, change its order, reshuffle, or put another playlist on the slot. Tap the song that's playing to open its playlist. **All music** opens the whole library, with search that finds artists and albums as well as songs, and **Artists** and **Albums** list them all, each with its own search. **Recent** shows the playlists and songs you played last.

Every song has a **⋯** button: add it to a custom playlist, move it into a folder after asking, take it out of a custom playlist, go to its artist or album, or delete it from the library. **Play next** moves a song in the current run to just after the playing one. Moving into a folder moves the file on the hub; deleting moves it to the hub's trash (empty that to get the space back, or restore it from there). If the music folder is shared with Syncthing, the copies on your other devices change too. To do several at once, long-press songs to pick them, or use **Pick all** (with a search on, it picks what the search found). In search results, **Recent** and **Listening**, a long-press opens the song's menu. A key with nothing on it takes you to **All music** to choose one. Confirmations and errors ("Added to Rainy day", "Can't reach the hub, so that wasn't saved") show at the foot of whatever page you're on; tap one to dismiss it.

In the window it's the same: click a numeral to play, its name to open the playlist, and **All music** or **Recent** at the bottom to open the side panel (the × in its corner or Esc closes it). Right-click a song, or use its **⋯**, for its song menu; the playing song has one too. Playlists can show **Up next**, and **Pick songs**, **Pick all** or a press-and-hold selects several to add, remove or delete together. Click the name of a playlist you made to rename it: Return or clicking elsewhere saves it, and Esc puts the old name back. The search on the Artists or Albums tab looks through that list alone.

On a computer:

```
doppler 1 | doppler 2      play that slot, or pause it if it's already playing
doppler toggle             pause or resume whatever was last playing
doppler next | prev        skip
doppler seek TIME          jump to 1:30, or move by +10 or -10 seconds
doppler play NAME          play any playlist, artist or album by name
doppler key 1|2 NAME       put any playlist, artist or album on key 1 or 2
doppler status             what's playing, where
doppler listening [MONTH]  how much you listened each month (MONTH like 2026-11)
doppler wrapped [YEAR]     your year in music
doppler ui                 open the window
```

Click Doppler's tray icon to play or pause, skip, start playlist 1 or 2 (the menu says what's on each), or open the window. Middle-click pauses or resumes. The icon stays after the window closes.

In the window, `1` and `2` play, Space pauses, the arrow keys skip, Shift and an arrow key seeks 10 seconds, Ctrl+F searches (inside a playlist when one is open), Ctrl+A picks every song in the open playlist, and Ctrl+Q or Esc closes it. Hovering over the progress line shows the time a click would jump to. A key with nothing on it opens **All music** to choose one. The window's title says what's playing.

A song counts as played once you've heard half of it, or four minutes of a long one. Plays from every device add up, and they're counted offline too.

**Listening** shows how much you listened each month, on every device together: the month's hours, the last twelve months side by side (tap or click one to see it), and the artists and songs you heard most. Only time with sound coming out counts, not paused or buffering. It's at the top of **Recent** on the phone, behind **Listening** in the window, and `doppler listening` prints it.

**Your year in music** comes out on 1 December: a few pages to tap through with how long you listened, your biggest month, your top artists and songs, and how many different songs you heard. Through December and January it's at the top of the phone's home screen and next to **Listening** in the window. Earlier years stay on **Listening** (pick a month of that year), and `doppler wrapped 2026` prints any year.

### Per-playlist EQ (optional)

If you use EasyEffects, the player can load a preset whenever a playlist starts. Add this to `~/.config/doppler/config.json`:

```json
"eq": {"f:1": "my-rock-preset", "f:2": "my-focus-preset"}
```

The keys are playlist ids: `f:` followed by the folder's path in the library, or `a:` followed by an artist's name.

## Updating

Run `update.sh` in the clone. The hub restarts straight away. The player restarts only if it isn't playing, so an update never cuts the music. The phone updates through Obtainium.

## License

MIT. The fonts in `desktop/fonts` and `android/app/src/main/res/font` are [Space Grotesk](https://github.com/floriankarsten/space-grotesk), under the SIL Open Font License (`desktop/fonts/OFL.txt`).
