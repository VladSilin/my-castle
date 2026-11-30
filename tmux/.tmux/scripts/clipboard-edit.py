#!/usr/bin/env python3
"""Open one clipboard file reference in a new tmux editor window."""

import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
from urllib.parse import unquote, urlsplit


def output(*args, **kwargs):
    kwargs.setdefault("stderr", subprocess.PIPE)
    return subprocess.check_output(args, text=True, **kwargs).strip()


def clipboard():
    if sys.platform == "darwin":
        return output("pbpaste")
    if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-paste"):
        return output("wl-paste", "--no-newline")
    if os.environ.get("DISPLAY") and shutil.which("xclip"):
        return output("xclip", "-selection", "clipboard", "-o")
    # Headless/SSH: use the most recent tmux copy-mode selection.
    return output("tmux", "save-buffer", "-")


def parse_reference(text):
    text = text.strip()
    if not text or "\n" in text or "\r" in text or "\0" in text:
        raise ValueError("Copy a single file path (optionally with :line:column).")
    # LLM output commonly wraps references in backticks or Markdown links.
    text = text.strip("`")
    link = re.fullmatch(r"\[[^\]]*\]\((.*)\)", text)
    if link:
        text = link[1]
    text = text.strip("<>\"'`")
    if text.startswith("file://"):
        url = urlsplit(text)
        if url.netloc not in ("", "localhost"):
            raise ValueError("Only local file:// links are supported.")
        text = unquote(url.path) + ("#" + url.fragment if url.fragment else "")
    elif "://" in text:
        raise ValueError("Copy a local file path, rather than a web URL.")
    location = re.search(r"(?::(\d+)(?::(\d+))?(?:-\d+)?|#L(\d+)(?:-L?\d+)?)$", text)
    line, column = None, 1
    if location:
        line = max(1, int(location[1] or location[3]))
        column = max(1, int(location[2] or 1))
        text = text[:location.start()].strip("\"'`")
    if not text:
        raise ValueError("The clipboard does not contain a file path.")
    return Path(text).expanduser(), line, column


def resolve_file(path, cwd):
    if path.is_absolute():
        if path.is_file():
            return path
        raise ValueError("No regular file at: " + str(path))

    # Git canonicalizes symlinks (notably /var -> /private/var on macOS).
    cwd = cwd.resolve()
    try:
        root = Path(output("git", "-C", str(cwd), "rev-parse", "--show-toplevel",
                           stderr=subprocess.DEVNULL))
    except (subprocess.CalledProcessError, FileNotFoundError):
        root = cwd
    # Stay inside this checkout, including when it is a Git worktree.
    directory = cwd
    while True:
        candidate = directory / path
        if candidate.is_file():
            return candidate
        if root not in directory.parents:
            break
        directory = directory.parent
    raise ValueError("File not found from this pane or its Git root: " + str(path))


def main():
    pane = sys.argv[1]
    action = "read the pane directory"
    try:
        cwd = Path(output("tmux", "display-message", "-p", "-t", pane,
                          "#{pane_current_path}"))
        session = output("tmux", "display-message", "-p", "-t", pane, "#{session_id}")
        action = "read the clipboard"
        path, line, column = parse_reference(clipboard())
        path = resolve_file(path, cwd)
        editor = shlex.split(os.environ.get("VISUAL") or os.environ.get("EDITOR") or "nvim")
        if not editor or not shutil.which(editor[0]):
            raise ValueError("Editor not found; set VISUAL or EDITOR (default: nvim).")
        # Numeric locations are editor commands only for the vi family.
        if line and Path(editor[0]).name in ("nvim", "vim", "vi", "view", "nvim-qt", "gvim"):
            editor.append("+call cursor(%d,%d)" % (line, column))
        # Multiple argv entries make tmux execute directly, without a shell.
        action = "open the editor window"
        subprocess.run(["tmux", "new-window", "-t", session + ":", "-c", str(cwd),
                        "-n", path.name, "--", *editor, "--", str(path)],
                       check=True, capture_output=True, text=True)
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        if isinstance(error, subprocess.CalledProcessError):
            detail = (error.stderr or "").strip() or "command exited with status %d" % error.returncode
            message = "Couldn't %s: %s" % (action, detail)
        else:
            message = str(error)
        # Keep failures in the status line. run-shell opens an output pane for
        # stderr or nonzero exits, obscuring both the original pane and message.
        message = " ".join(message.split())
        subprocess.run(["tmux", "display-message", "-l", "-d", "7000", "-t", pane, "--",
                        "Clipboard editor: " + message], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
