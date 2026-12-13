# YouTube Live Chat Transcript

A Python desktop app that exports chat replay from a finished YouTube live stream as a timestamped `.txt` transcript or an `.srt` subtitle file. The stream must have chat replay available. The app downloads the chat replay without downloading the video.

## Setup

Install Python 3 with Tkinter. From the project folder, install the dependency and launch the app.

```sh
python -m pip install -U "yt-dlp[default]"
python chat_transcript.py
```

Install Deno and make sure `deno --version` works in your terminal so yt-dlp can use it for YouTube extraction. See the [yt-dlp JavaScript setup guide](https://github.com/yt-dlp/yt-dlp/wiki/EJS).

## Export a transcript

1. Paste the URL of a finished live stream with chat replay.
2. Choose `.txt` for a readable transcript or `.srt` for subtitles.
3. Choose a save folder. Leave the file name blank to use the stream title.
4. Click **Generate**.

SRT entries start at each message's replay timestamp and stay on screen for four seconds. The app splits exports longer than 10,000 messages into numbered files.

## Troubleshooting

- If the app reports that there is no replay, open the video on YouTube and check whether the replay is available.
- If extraction fails, run the install command again to update yt-dlp and check the terminal output. When launched without a console, the app writes diagnostics to `error.log` next to the script.

The app stores the last save folder in `settings.json`. Git ignores both `settings.json` and `error.log`.
