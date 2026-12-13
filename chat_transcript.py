"""Paste a finished YouTube live stream link, get its chat replay as .srt or .txt."""
import glob
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import traceback

# pyw has no console: send output to error.log next to this file, so any crash (even an import error) is visible.
if sys.stdout is None or sys.stderr is None:
    sys.stdout = sys.stderr = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "error.log"),
                                   "w", encoding="utf-8", buffering=1)

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from yt_dlp import YoutubeDL

SRT_SECONDS = 4         # how long each message stays on screen in .srt
LINES_PER_FILE = 10000  # max messages (txt lines / srt entries) per output file
SETTINGS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "settings.json")  # remembers last folder
RETRIES = 10           # per request; waits 2, 4, 8, 16, 32, then 60s each: about 6 minutes before giving up


def hms(seconds, srt=False):
    seconds = max(0.0, seconds)  # pre-stream messages have negative time
    h, rem = divmod(int(seconds), 3600)
    m, s = divmod(rem, 60)
    if srt:
        return f"{h:02}:{m:02}:{s:02},{int((seconds % 1) * 1000):03}"
    return f"{h:02}:{m:02}:{s:02}"


# ---------- reading yt-dlp's live_chat.json (one JSON action per line) ----------

RENDERERS = {
    "liveChatTextMessageRenderer": "text_message",
    "liveChatPaidMessageRenderer": "paid_message",
    "liveChatPaidStickerRenderer": "paid_sticker",
    "liveChatMembershipItemRenderer": "membership_item",
    "liveChatSponsorshipsGiftPurchaseAnnouncementRenderer": "membership_gift",
    "liveChatSponsorshipsGiftRedemptionAnnouncementRenderer": "membership_gift_received",
}


def runs_text(obj):
    """YouTube text object ({simpleText} or {runs: [text | emoji]}) -> plain string."""
    if not obj:
        return ""
    if "simpleText" in obj:
        return obj["simpleText"]
    out = []
    for r in obj.get("runs", []):
        if "text" in r:
            out.append(r["text"])
        elif "emoji" in r:
            e = r["emoji"]
            out.append((e.get("shortcuts") or [""])[0] if e.get("isCustomEmoji") else e.get("emojiId", ""))
    return "".join(out)


def parse_line(line):
    """One line of live_chat.json -> list of chat items (dicts used by build())."""
    try:
        replay = json.loads(line).get("replayChatItemAction") or {}
    except ValueError:
        return []
    t = int(replay.get("videoOffsetTimeMsec") or 0) / 1000
    items = []
    for action in replay.get("actions", []):
        item = (action.get("addChatItemAction") or {}).get("item") or {}
        for key, kind in RENDERERS.items():
            r = item.get(key)
            if r is None:
                continue
            if kind == "membership_gift":
                r = (r.get("header") or {}).get("liveChatSponsorshipsHeaderRenderer") or {}
                msg = runs_text(r.get("primaryText"))
            else:
                msg = runs_text(r.get("message")) or runs_text(r.get("headerSubtext"))
            items.append({"time_in_seconds": t, "author": {"name": runs_text(r.get("authorName")) or "?"},
                          "message": msg, "message_type": kind,
                          "money": {"text": runs_text(r.get("purchaseAmountText"))}})
    return items


# ---------- writing transcripts ----------

def line_text(item):
    name = (item.get("author") or {}).get("name", "?")
    msg = item.get("message") or ""
    kind = item.get("message_type", "text_message")
    if kind == "text_message":
        return f"{name}: {msg}"
    money = (item.get("money") or {}).get("text", "")
    label = {"paid_message": "SUPER CHAT", "paid_sticker": "SUPER STICKER", "membership_item": "MEMBERSHIP",
             "membership_gift": "GIFTED MEMBERSHIPS", "membership_gift_received": "GIFT RECEIVED",
             }.get(kind, kind.replace("_", " ").upper())
    label = f"{label} {money}".strip()
    return f"[{label}] {name}: {msg}".rstrip(": ")


def build(items, fmt):
    out = []
    for i, it in enumerate(items, 1):
        t = it.get("time_in_seconds", 0) or 0
        text = line_text(it)
        if fmt == "srt":
            out.append(f"{i}\n{hms(t, True)} --> {hms(max(0, t) + SRT_SECONDS, True)}\n{text}\n")
        else:
            out.append(f"[{hms(t)}] {text}")
    return "\n".join(out) + "\n"


def safe_name(title):
    return re.sub(r'[\\/:*?"<>|]+', "_", title).strip()[:120] or "chat"


def write_files(folder, title, items, fmt):
    """Write items in chunks of LINES_PER_FILE; returns the paths written."""
    chunks = [items[i:i + LINES_PER_FILE] for i in range(0, len(items), LINES_PER_FILE)]
    base = safe_name(title)
    paths = []
    for n, chunk in enumerate(chunks, 1):
        name = base if len(chunks) == 1 else f"{base} - part {n}"
        path = os.path.join(folder, f"{name}.{fmt}")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(build(chunk, fmt))
        paths.append(path)
    return paths


def load_folder():
    """Last used folder if it still exists, else Downloads."""
    try:
        with open(SETTINGS, encoding="utf-8") as fh:
            folder = json.load(fh).get("folder", "")
        if os.path.isdir(folder):
            return folder
    except (OSError, ValueError, AttributeError):
        pass
    return os.path.join(os.path.expanduser("~"), "Downloads")


def save_folder(folder):
    try:
        with open(SETTINGS, "w", encoding="utf-8") as fh:
            json.dump({"folder": folder}, fh)
    except OSError:
        pass  # not worth interrupting the user over


# ---------- fetching ----------

class Cancelled(Exception):
    pass


class Run:
    """State of one fetch. The worker thread writes; the UI thread reads, parses the chat file and finishes."""
    def __init__(self, url, fmt, folder):
        self.url, self.fmt, self.folder = url, fmt, folder
        self.tmp = tempfile.mkdtemp(prefix="ytchat_")
        self.items, self.title, self.duration = [], "chat", None
        self.offset = 0          # bytes of the chat file already parsed
        self.phase = "info"      # info -> chat
        self.cancelled = False
        self.finished = False    # set by the UI once results are saved
        self.done = False        # set by the worker when fetching stopped
        self.error = None
        self.note = ""           # latest retry warning, shown until new messages arrive
        self.note_at = None      # message count when the UI first showed the note

    def read_new(self):
        """Parse chat lines yt-dlp appended since last time (.part while running, renamed when done)."""
        paths = sorted(glob.glob(os.path.join(self.tmp, "*.live_chat.json*")))
        if not paths:
            return
        try:
            with open(paths[0], "rb") as fh:
                fh.seek(self.offset)
                data = fh.read()
        except OSError:
            return  # mid-rename; next tick picks up the new name
        end = data.rfind(b"\n") + 1  # only whole lines; the rest is still being written
        for line in data[:end].splitlines():
            self.items.extend(parse_line(line))
        self.offset += end


class YdlLogger:
    """Receives yt-dlp's messages: retries go to the status line, warnings/errors to error.log."""
    def __init__(self, run):
        self.run = run

    def debug(self, msg):
        pass

    def warning(self, msg):
        print("WARNING:", msg)
        m = re.search(r"Retrying.*\((\d+/\d+)\)", msg)
        if m:
            self.run.note = f"Connection problem, retrying (try {m.group(1)})..."
            self.run.note_at = None

    def error(self, msg):
        print("ERROR:", msg)


def fetch(run):
    """Worker thread: touches only `run`, never the window."""
    def hook(_status):
        if run.cancelled:
            raise Cancelled()

    backoff = lambda n: min(2 ** (n + 1), 60)
    opts = {
        "skip_download": True, "writesubtitles": True, "subtitleslangs": ["live_chat"],
        "outtmpl": os.path.join(run.tmp, "chat.%(ext)s"),
        "quiet": True, "noprogress": True, "logger": YdlLogger(run), "progress_hooks": [hook],
        "ignore_no_formats_error": True,  # we only need the chat, not playable video formats
        "retries": RETRIES, "fragment_retries": RETRIES, "extractor_retries": 3,
        "retry_sleep_functions": {"http": backoff, "fragment": backoff, "extractor": backoff},
    }
    try:
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(run.url, download=False)
            run.title = info.get("title") or "chat"
            run.duration = info.get("duration")
            if "live_chat" not in (info.get("subtitles") or {}):
                raise RuntimeError("This video has no chat replay. It may still be live, have chat replay "
                                   "turned off, or not be a past live stream.")
            run.phase = "chat"
            ydl.process_info(info)
    except Cancelled:
        pass
    except Exception as e:  # Wi-Fi gone past all retries, video unavailable, etc.
        traceback.print_exc()  # goes to error.log under pyw
        run.error = e
    finally:
        run.done = True


# ---------- window ----------

class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("YouTube Chat Transcript")
        self.resizable(False, False)
        self.run = None
        pad = {"padx": 8, "pady": 4}

        tk.Label(self, text="YouTube link:").grid(row=0, column=0, sticky="w", **pad)
        self.url = tk.Entry(self, width=55)
        self.url.grid(row=0, column=1, columnspan=2, **pad)

        tk.Label(self, text="Format:").grid(row=1, column=0, sticky="w", **pad)
        self.fmt = tk.StringVar(value="txt")
        f = tk.Frame(self)
        f.grid(row=1, column=1, sticky="w")
        self.radios = [tk.Radiobutton(f, text=t, variable=self.fmt, value=v)
                       for t, v in ((".txt", "txt"), (".srt", "srt"))]
        for r in self.radios:
            r.pack(side="left")

        tk.Label(self, text="Save to:").grid(row=2, column=0, sticky="w", **pad)
        self.folder = tk.StringVar(value=load_folder())
        self.folder_entry = tk.Entry(self, textvariable=self.folder, width=45)
        self.folder_entry.grid(row=2, column=1, **pad)
        self.browse_btn = tk.Button(self, text="Browse...", command=self.browse)
        self.browse_btn.grid(row=2, column=2, **pad)

        tk.Label(self, text="File name:").grid(row=3, column=0, sticky="w", **pad)
        self.name_entry = tk.Entry(self, width=45)
        self.name_entry.grid(row=3, column=1, **pad)
        tk.Label(self, text="(blank = video title)", fg="#777").grid(row=3, column=2, sticky="w")

        b = tk.Frame(self)
        b.grid(row=4, column=1, **pad)
        self.go = tk.Button(b, text="Generate", width=15, command=self.start)
        self.go.pack(side="left", padx=4)
        self.cancel_btn = tk.Button(b, text="Cancel", width=15, command=self.cancel, state="disabled")
        self.cancel_btn.pack(side="left", padx=4)

        self.bar = ttk.Progressbar(self, length=520, maximum=100)
        self.bar.grid(row=5, column=0, columnspan=3, **pad)
        self.status = tk.Label(self, text="", fg="#555", anchor="w", justify="left", width=70, wraplength=520)
        self.status.grid(row=6, column=0, columnspan=3, sticky="w", **pad)

        # Windows can open a launched window behind others; pull it to the front once.
        self.attributes("-topmost", True)
        self.after(300, lambda: self.attributes("-topmost", False))
        self.focus_force()
        self.protocol("WM_DELETE_WINDOW", self.on_close)

    def browse(self):
        d = filedialog.askdirectory(initialdir=self.folder.get())
        if d:
            self.folder.set(d)
            save_folder(d)

    def lock(self, busy):
        state = "disabled" if busy else "normal"
        for w in (self.url, self.folder_entry, self.name_entry, self.browse_btn, self.go, *self.radios):
            w.config(state=state)
        self.cancel_btn.config(state="normal" if busy else "disabled")

    def start(self):
        url, folder = self.url.get().strip(), self.folder.get()
        if not url:
            return messagebox.showwarning("Missing link", "Paste a YouTube link first.")
        if not os.path.isdir(folder):
            return messagebox.showwarning("Bad folder", "Choose a folder that exists.")
        save_folder(folder)  # also covers a path typed or pasted into the box
        self.run = Run(url, self.fmt.get(), folder)
        # typed name wins over the video title; drop a typed .txt/.srt so it isn't doubled
        self.run.name = re.sub(r"\.(txt|srt)$", "", self.name_entry.get().strip(), flags=re.I)
        self.lock(True)
        self.bar.config(mode="indeterminate", value=0)
        self.bar.start(15)
        self.status.config(text="Opening video (reading title, length and chat replay)...")
        threading.Thread(target=fetch, args=(self.run,), daemon=True).start()
        self.after(250, self.tick, self.run)

    def tick(self, run):
        """UI-thread poll: parse new chat lines, show progress, save when the worker is done."""
        if run.finished:
            return
        if run.done:
            return self.finish(run, run.error)
        run.read_new()
        self.show_progress(run)
        self.after(250, self.tick, run)

    def show_progress(self, run):
        if run.note and run.note_at is None:
            run.note_at = len(run.items)  # count after this tick parsed what arrived before the warning
        if run.note and run.note_at == len(run.items):
            self.status.config(text=run.note[:300])
            return
        if not run.items:
            if run.phase == "chat":
                self.status.config(text="Downloading chat replay...")
            return
        covered = max((it.get("time_in_seconds") or 0 for it in run.items[-50:]), default=0)
        text = f"Fetched {len(run.items):,} messages · covered {hms(covered)}"
        if run.duration:
            pct = min(100.0, max(0.0, covered) / run.duration * 100)
            if str(self.bar.cget("mode")) != "determinate":
                self.bar.stop()
                self.bar.config(mode="determinate")
            self.bar.config(value=pct)
            text += f" of {hms(run.duration)} ({pct:.0f}%)"
        self.status.config(text=text)

    def cancel(self):
        if self.run and not self.run.finished:
            self.run.cancelled = True
            self.finish(self.run, None)

    def finish(self, run, error):
        if run.finished:
            return
        run.finished = True
        run.read_new()  # pick up the last lines written before stopping
        shutil.rmtree(run.tmp, ignore_errors=True)
        self.bar.stop()
        self.bar.config(mode="determinate")
        self.lock(False)
        items = list(run.items)
        if not items:
            reason = "Cancelled" if run.cancelled else f"Failed: {error}" if error else \
                "No chat messages found. Does this video have a chat replay?"
            self.status.config(text=f"{str(reason).rstrip('.')}. Nothing saved."[:300])
            if error:
                messagebox.showerror("Error", str(error))
            return
        try:
            paths = write_files(run.folder, run.name or run.title, items, run.fmt)
        except OSError as e:
            self.status.config(text=f"Could not save: {e}")
            return messagebox.showerror("Save failed", str(e))
        where = paths[0] if len(paths) == 1 else f"{len(paths)} files in {run.folder}"
        if run.cancelled:
            head = "Cancelled. Saved what was fetched"
        elif error:
            head = "Stopped by error. Saved what was fetched"
        else:
            head = "Done"
            self.bar.config(value=100)
        last = hms(max((it.get("time_in_seconds") or 0) for it in items[-50:]))
        self.status.config(text=f"{head}: {len(items):,} messages up to {last} -> {where}"[:400])

    def on_close(self):
        if self.run and not self.run.finished and self.run.items:
            if messagebox.askyesno("Fetch running", "Save what was fetched so far before closing?"):
                self.cancel()
        if self.run and not self.run.finished:
            shutil.rmtree(self.run.tmp, ignore_errors=True)
        self.destroy()


if __name__ == "__main__":
    App().mainloop()  # under pyw, any crash traceback lands in error.log (see top of file)
