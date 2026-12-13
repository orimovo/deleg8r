"""POSIX terminal helpers for orimovo/standards cli/STANDARD.md (8e2f691)."""

import contextlib
import errno
import fcntl
import functools
import json
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import termios
import threading
import tty

# Shared semantic tokens, with accent and selection sampled from the deleg8r icon.
PALETTE = dict(accent="0fd0ff", select="5327fa", ok="7ee0a1", warn="ffd166",
               danger="ff6f59", muted="6b73a3", strong="ffffff")
LEVELS = (0, 95, 135, 175, 215, 255)
LIVE_COMMANDS = {"stats", "monitor"}
ROWS = (
    ("Doctor", "Check clients and hooks", "doctor"),
    ("Stats", "Review delegation activity", "stats"),
    ("Monitor", "Watch live handoffs", "monitor"),
    ("Chats", "List recent chats", "chats"),
    ("Live plans", "Open the browser dashboard", "web"),
    ("About", "Show version and installation", "about"),
)


@functools.lru_cache(maxsize=1024)
def xterm_index(value):
    rgb = bytes.fromhex(value)
    indices = [min(range(6), key=lambda i: abs(LEVELS[i] - c)) for c in rgb]
    cube = 16 + 36 * indices[0] + 6 * indices[1] + indices[2]
    grey = max(0, min(23, round((sum(rgb) / 3 - 8) / 10)))
    if sum((c - 8 - grey * 10)**2 for c in rgb) < sum((c - LEVELS[i])**2 for c, i in zip(rgb, indices)):
        cube = 232 + grey
    return cube


def colour_code(value, background=False, truecolour=False):
    prefix = 48 if background else 38
    if truecolour:
        return f"\033[{prefix};2;{';'.join(map(str, bytes.fromhex(value)))}m"
    return f"\033[{prefix};5;{xterm_index(value)}m"


class Terminal:
    def __init__(self, args):
        self.interactive = (not args.plain and sys.stdin.isatty() and sys.stdout.isatty()
                            and os.getenv("TERM") != "dumb")
        force = os.getenv("FORCE_COLOR", "")
        self.colour = (not args.plain and not args.no_color and "NO_COLOR" not in os.environ
                       and (self.interactive or force not in ("", "0")))
        self.truecolour = force == "3" or os.getenv("COLORTERM") in ("truecolor", "24bit")
        locale = next((os.environ[k] for k in ("LC_ALL", "LC_CTYPE", "LANG") if os.getenv(k)), "UTF-8")
        self.utf8 = ("UTF8" in locale.upper().replace("-", "")
                     and (sys.stdout.encoding or "").lower().replace("-", "") == "utf8")

    def style(self, text, token):
        if not self.colour:
            return text
        code = colour_code(PALETTE[token], token == "select", self.truecolour)
        if token == "select":
            code += colour_code(PALETTE["strong"], False, self.truecolour)
        if token == "strong":
            code += "\033[1m"
        return code + text + "\033[0m"

    def mark(self, token):
        marks = {"ok": "✓+", "danger": "✗x", "warn": "!!", "select": "›>"}
        return self.style(marks[token][0 if self.utf8 else 1], token)

    @contextlib.contextmanager
    def waiting(self, reason):
        if not self.interactive or not sys.stderr.isatty():
            print(f"  {reason}...", file=sys.stderr, flush=True)
            yield
            return
        stop = threading.Event()

        def draw():
            frames = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏" if self.utf8 else "|/-\\"
            i = 0
            while not stop.is_set():
                print("\r  " + self.style(frames[i], "accent") + " " + reason,
                      end="", file=sys.stderr, flush=True)
                i = (i + 1) % len(frames)
                stop.wait(0.1)

        spinner = threading.Thread(target=draw, daemon=True)
        spinner.start()
        outcome = "danger"
        try:
            yield
            outcome = "ok"
        finally:
            stop.set()
            spinner.join()
            print("\r\033[K  " + self.mark(outcome) + " " + reason +
                  (" finished." if outcome == "ok" else " stopped."), file=sys.stderr)

    def block(self, size, lines, width):
        if not self.interactive or not self.colour or not self.utf8 or width < 60:
            return ["  " + line for line in lines]
        grid = json.loads(Path(__file__).with_name("logos.json").read_text())[str(size)]
        result = []
        for i in range(0, len(grid), 2):
            pixels = []
            for top, bottom in zip(grid[i].split(), grid[i + 1].split()):
                if top == bottom == "-":
                    pixels.append(" ")
                    continue
                if top != "-":
                    pixels.append(colour_code(top, False, self.truecolour))
                if bottom != "-":
                    pixels.append(colour_code(bottom, True, self.truecolour))
                pixels.append(("▀" if top != "-" else " ") + "\033[0m")
            result.append("  " + "".join(pixels) + "  " + (lines[i//2] if i//2 < len(lines) else ""))
        return result + [" " * (size + 4) + line for line in lines[len(result):]]

    def header(self, version, status, width, about=False):
        lines = [self.style("deleg8r", "strong") + "  " + self.style(version, "muted"), status]
        if about:
            lines.extend(["", *(self.style(f"{k:<12}", "muted") + v for k, v in about.items())])
        return (self.block(24 if about else 14, lines, width) +
                self.block(10, [self.style("Part of Orimovo", "muted")], width))

    def menu(self, prefix, version, status):
        fd = sys.stdin.fileno()
        original = termios.tcgetattr(fd)
        index, query, filtering, chosen = 0, "", False, False
        try:
            print("\033[?1049h\033[?25l", end="", flush=True)
            tty.setcbreak(fd)
            while True:
                width, height = shutil.get_terminal_size()
                rows = [row for row in ROWS if query.lower() in " ".join(row).lower()]
                index %= len(rows) or 1
                header = self.header(version, status, width if height >= 21 else 0)
                if height < 9 or width < 32:
                    header = []
                count = max(1, height - len(header) - 3)
                start = max(0, index - count + 1)
                lines = header + [""]
                for i, (label, hint, command) in enumerate(rows[start:start+count], start):
                    name = f"{i+1}  {label:<12}"[:max(0, width-5)]
                    if i == index:
                        lines.append("  " + self.mark("select") + " " + self.style(name, "select")
                                     + self.style(hint[:max(0, width-21)], "muted"))
                    else:
                        lines.append("    " + name + self.style(hint[:max(0, width-21)], "muted"))
                command = rows[index][2] if rows else ""
                keys = "/" + query if filtering else "j/k move  1-6 jump  / filter  enter open  q quit"
                label = "deleg8r " + command if command else "No matches"
                footer = self.style(label[:max(0, width-3)], "accent")
                if width > len(label) + 6:
                    footer += "   " + keys[:width-len(label)-6]
                print("\033[H\033[2J" + "\n".join(lines) + f"\033[{height};1H  " + footer, end="", flush=True)
                key = read_key(fd, (width, height))
                if key == "\x1b" or (not filtering and key == "q"):
                    return 0 if chosen else 130
                if key in ("up", "down") or (not filtering and key in ("j", "k")):
                    index += -1 if key in ("up", "k") else 1
                elif key in ("\r", "\n") and command:
                    chosen = True
                    if command not in LIVE_COMMANDS:
                        termios.tcsetattr(fd, termios.TCSADRAIN, original)
                    print("\033[H\033[2J\033[?25h", end="", flush=True)
                    error = run_child(prefix + [command])
                    tty.setcbreak(fd)
                    width, height = shutil.get_terminal_size()
                    if error:
                        print(f"\033[{height-1};1H\033[K  " + self.style(error[:width-3], "danger"), end="")
                    print(f"\033[?25l\033[{height};1H\033[K  enter back to the menu   q quit", end="", flush=True)
                    while True:
                        key = read_key(fd)
                        if key in ("q", "\x1b"):
                            return 0
                        if key in ("\r", "\n"):
                            break
                    index, query, filtering = 0, "", False
                elif filtering:
                    if key in ("\x7f", "\b"):
                        query = query[:-1]
                    elif key.isprintable():
                        query += key
                    index = 0
                elif key == "/":
                    filtering = True
                elif key.isdigit() and 1 <= int(key) <= len(rows):
                    index = int(key) - 1
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, original)
            print("\033[0m\033[?25h\033[?1049l", end="", flush=True)


def read_key(fd, size=None):
    while not select.select([fd], [], [], 0.1)[0]:
        if size and shutil.get_terminal_size() != size:
            return ""
    key = os.read(fd, 1)
    if key == b"\x1b" and select.select([fd], [], [], 0.05)[0]:
        seq = os.read(fd, 2)
        return {b"[A": "up", b"[B": "down", b"OA": "up", b"OB": "down"}.get(seq, "")
    if key == b"\x03":
        raise KeyboardInterrupt
    return key.decode("ascii", "ignore") if key else "\x1b"


def run_live(command, errors):
    """Keep curses inside the menu by filtering its alternate-screen switches."""
    master, slave = os.openpty()
    try:
        def size():
            return fcntl.ioctl(sys.stdout, termios.TIOCGWINSZ, bytes(8))

        current = size()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, current)
        with subprocess.Popen(command, stdout=slave, stderr=errors) as child:
            os.close(slave)
            slave = None
            try:
                pending = b""
                switches = (b"\033[?1049h", b"\033[?1049l")
                while True:
                    if size() != current:
                        current = size()
                        fcntl.ioctl(master, termios.TIOCSWINSZ, current)
                    if not select.select([master], [], [], 0.1)[0]:
                        continue
                    try:
                        data = os.read(master, 65536)
                    except OSError as exc:
                        if exc.errno != errno.EIO:
                            raise
                        break
                    if not data:
                        break
                    data = pending + data
                    for switch in switches:
                        data = data.replace(switch, b"")
                    tail = data[data.rfind(b"\033"):]
                    pending = tail if tail and switches[0].startswith(tail) else b""
                    sys.stdout.buffer.write(data[:len(data)-len(pending)])
                    sys.stdout.buffer.flush()
            except KeyboardInterrupt:
                child.send_signal(signal.SIGINT)
            return child.wait()
    finally:
        os.close(master)
        if slave is not None:
            os.close(slave)


def run_child(command):
    try:
        with tempfile.TemporaryFile(mode="w+", errors="replace") as errors:
            if command[-1] in LIVE_COMMANDS:
                code = run_live(command, errors)
            else:
                with subprocess.Popen(command, stderr=errors) as process:
                    try:
                        code = process.wait()
                    except KeyboardInterrupt:
                        process.send_signal(signal.SIGINT)
                        process.wait()
                        return ""
            if code and code not in (-2, 130):
                errors.seek(0)
                lines = errors.read().strip().splitlines()
                if lines:
                    return "".join(c if c.isprintable() else "?" for c in lines[-1])
                return f"Command exited with status {code}"
    except OSError as exc:
        return str(exc)
    return ""
