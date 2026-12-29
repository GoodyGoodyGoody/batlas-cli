# Broadcast Atlas CLI

Search and play public television and radio from your terminal. Python 3.9 or
newer, standard library only. Free, with no account and no API key.
More at [broadcastatlas.com/cli](https://broadcastatlas.com/cli).

Install the command `batlas` with [pipx](https://pipx.pypa.io/stable/installation/):

```
pipx install git+https://github.com/GoodyGoodyGoody/batlas-cli
```

Or download `batlas.py` and run it as it is: `python3 batlas.py help`
(`py batlas.py help` on Windows). It needs no other Python packages. It is not
on PyPI yet. To play channels, install mpv, VLC, IINA or ffplay separately.

```
batlas search world news
batlas play NASA
batlas play NASA --stream 2
batlas radio jazz
batlas top United States
batlas now GB
batlas surprise --radio
batlas playlist Canada -o canada.m3u
batlas config
batlas help
batlas --version
```

Lists are numbered; type a number to play, or Enter to leave. `play` immediately
plays a single match, or a unique exact name even among several matches (case
and accents ignored). Otherwise choose from the list. Without a terminal,
ambiguous `play` prints the list and asks on stderr for the full name, exiting 1.
Piped lists do not prompt. List commands accept `--json`, returning just a JSON
array without prompts or playback. Lists show up to 20 matches, with country
and a radio label; long lines fit the terminal. Name searches fetch up to 60
candidates, ranking exact names, names starting with your words, whole-word
matches, then other matches, preserving API order within each group.

`surprise` picks a country from the API's filters (or uses your country setting),
then a random channel from one page of up to 100 channels in that country. With
no saved country, an empty page gets one try in a different country before
reporting no channels; a saved country is requested only once. It makes at most three selection
requests, then fetches the chosen channel's stream details; it never scans the
catalog. Your language setting and `--radio` apply to both tries; a saved
country stays in effect. Country names and two-letter codes both work.

Streams play in their API order, first stream by default. `--stream 2` selects
the second; nothing switches streams automatically. A quick player failure
shows the alternatives. YouTube/Twitch-only channels open their Broadcast Atlas
page in your browser. Radio uses mpv, VLC or ffplay's audio-only mode without a
window. Press Ctrl+C to stop; the player closes and completed counted minutes
are kept. IINA is supported for video; for radio, install one of those three.

Playlists stream to the terminal or the file named by `-o`, with a 60-second
network timeout and a 100 MB safety limit. Saved playlists use your normal file
permissions; keys and settings stay private. A failed download leaves an
existing destination file unchanged. Slow answers and offline connections have
different error messages.

## Settings

`batlas config` shows the path and opens the file using VISUAL, EDITOR, or the
system's usual text-file opener. On a headless system you can open that path
yourself. The location is `$XDG_CONFIG_HOME/batlas/config` (normally
`~/.config/batlas/config`) on Linux, `~/Library/Application Support/batlas/config`
on macOS, and `%APPDATA%\batlas\config` on Windows.

```
player = mpv --cache=yes
country =
language =
quality =
count_minutes = ask
```

All settings are optional. `player` may be a name, quoted executable path or
full command with arguments; it is never run through a shell. Windows paths
with spaces must use double quotes. An empty player setting finds mpv, VLC,
IINA or ffplay. Country and language are API filters (e.g. `US`, `eng`).
`quality` is an optional mpv HLS bitrate in bits per second (e.g. `2000000`);
it selects a rendition within the chosen stream, never another stream.
`count_minutes` accepts `ask`, `yes`, or `no`. Comments start with `#` on their
own line. Invalid settings give the line number; `config` still opens the file.

## Anonymous minutes, only with mpv

The first interactive mpv play asks once whether to count your played minutes.
Only `yes` enables it; Enter, EOF or cancellation means no. Noninteractive use
never grants consent. Set `count_minutes = no` to stop counting and sending.
There is no counting with other players: elapsed process time cannot tell us
whether they really played, paused or were muted.

mpv's local control connection must confirm playback, unpaused, unmuted, volume
above zero, no buffering, and an advancing media position. Uncertain samples,
seeks and polling gaps count nothing. Fractions reset on an inactive sample;
only complete played minutes count, for at most three hours after one start.
The player can keep playing after that. This deliberately undercounts brief
interruptions rather than counting minutes we cannot confirm.

The tool sends whole minutes and the public channel ID, app name and version,
period, and an anonymous report key to the documented public report API, at
most once per hour across invocations. It never sends your name, account,
station URL, computer name, or player settings. A private lock prevents two
CLI players counting together. Keys and pending reports live beside settings
in an owner-only `minutes.json` (0600 on Unix, protected owner DACL on Windows).
Queued reports expire after 48 hours. A failed send waits at least an hour;
unknown outcomes retry the same period. Short sessions may wait for a later
play before sending. No background service is installed.

For reviewer checks use `batlas play WORDS --test-reports`: a separate key and
`minutes-test.json` are used, and the server stores these reports as tests,
never ratings. This still requires consent. Delete the state file only when
you intend to discard the anonymous key and pending minutes.

## Safety and data

The CLI contacts only `https://broadcastatlas.com`, identifies itself with its
version, and honors API retry delays. Your player contacts the station directly;
your browser handles a channel page when requested. Stream URLs must be http
or https. Player output is suppressed to keep station metadata from injecting
terminal controls. Broadcast Atlas links to streams, never hosts or relays them.
Catalog credits: https://broadcastatlas.com/about#sources. Listings retain the
API's source credit in JSON. Availability and geographic restrictions vary.

## Add commands

Each built-in is a decorated function with its name, help and arguments together;
`COMMANDS` is the sole registry used by help, parsing and tests. An executable
`batlas-NAME` on your PATH runs as `batlas NAME`, with arguments passed as-is
without a shell. Built-ins always win. `help` lists extensions separately as
not from Broadcast Atlas. Install only extensions you trust: they are programs
on your computer, with the same access as any command you run yourself.

## Tests and contributions

Run `python3 -m unittest discover -v`. Tests use a local stand-in API and mpv;
they do not contact stations or send real viewing reports. The bundled workflow
runs on Linux, macOS and Windows with Python 3.9 and the newest Python.

[How to contribute](CONTRIBUTING.md). MIT licensed. Maintained by
[Broadcast Atlas](https://broadcastatlas.com), which publishes the releases.
