#!/usr/bin/env python3
"""Pick an agent by number, or navigate and press Enter to focus."""

import json
from datetime import datetime
import fcntl
import os
from pathlib import Path
import pty
import re
import select
import signal
import struct
import termios
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib
import unicodedata

from agent_completion_times import (
    cache_path, completion_age, completion_timestamp, display_status, load_times, record_event,
)
from agent_reminders import ReminderStore, alarm_badges, current_context, ensure_worker, sync_sidebar


HERDR = os.environ.get("HERDR_BIN_PATH", "herdr")
FZF = shutil.which("fzf")


def request(*arguments):
    completed = subprocess.run(
        [HERDR, *arguments], text=True, capture_output=True, check=True, timeout=3
    )
    response = json.loads(completed.stdout)
    if "error" in response:
        raise RuntimeError(response["error"].get("message", "Herdr request failed"))
    return response["result"]


def label(value):
    # Keep each item on one line and prevent terminal controls in agent titles.
    return " ".join("".join(c if c.isprintable() else " " for c in str(value or "")).split())


def display_title(value):
    # Remove model metadata separated by middle dots, preserving task text.
    parts = label(value).split(" · ")
    model = r"(?:[\w.-]+/)?(?:gpt-[\w.-]+|claude-[\w.-]+|gemini-[\w.-]+|o\d[\w.-]*)"
    return " · ".join(
        part for index, part in enumerate(parts)
        if index == 0 or not re.fullmatch(model, part, re.IGNORECASE)
    )


def preview(pane_id):
    if not pane_id or pane_id == '@section':
        return
    try:
        # Use the agent's own rendering for every kind; never rebuild its Markdown.
        result = subprocess.run(
            [HERDR, 'pane', 'read', pane_id, '--source', 'recent-unwrapped', '--lines', '30', '--format', 'ansi'],
            text=True, capture_output=True, check=True, timeout=3,
        )
        styles = re.compile(r'\x1b\[[0-9;:]*m')
        rows = [(line, styles.sub('', line).rstrip('\r\n'))
                for line in result.stdout.splitlines(keepends=True)]
        # A blank framed row identifies the outer edge without confusing table cells.
        frame_columns = {len(plain) for _, plain in rows if re.fullmatch(r' +[│┃]', plain)}
        cleaned = []
        for line, plain in rows:
            if plain.endswith(('│', '┃')):
                # shortcut: CJK/combining widths; revisit for joined emoji at the frame edge.
                columns = sum(0 if unicodedata.category(character) in ('Mn', 'Me', 'Cf') else
                              2 if unicodedata.east_asian_width(character) in ('W', 'F') else 1
                              for character in plain)
                if columns in frame_columns:
                    line = re.sub(r'([│┃])((?:\x1b\[[0-9;:]*m)*)$', r'\2', line,
                                  flags=re.MULTILINE)
            cleaned.append(line)
        text = re.sub(r'(?:[ \t]|\x1b\[[0-9;:]*m)+$',
                      lambda match: ''.join(styles.findall(match[0])), ''.join(cleaned),
                      flags=re.MULTILINE)
        # Let fzf render ANSI styles; stripping ESC leaves visible code fragments.
        sys.stdout.write(text)
        return True
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError):
        print('Preview unavailable')
        return False


def attach_guard(terminal_id, control_fd):
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    attached = subprocess.Popen([HERDR, 'terminal', 'attach', terminal_id])
    try:
        while attached.poll() is None:
            if select.select([control_fd], [], [], 0.1)[0] and not os.read(control_fd, 1):
                break
    finally:
        if attached.poll() is None:
            attached.terminate()
            try:
                attached.wait(timeout=2)
            except subprocess.TimeoutExpired:
                attached.kill()
                attached.wait()
        os.close(control_fd)


def live_preview(pane_id, lock_path):
    if not pane_id or pane_id == '@section':
        return
    try:
        columns = int(os.environ['FZF_PREVIEW_COLUMNS'])
        lines = int(os.environ['FZF_PREVIEW_LINES'])
        if not (0 < columns <= 65535 and 0 < lines <= 65535):
            raise ValueError('Invalid preview grid')
        with open(lock_path, 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            terminal_id = request('pane', 'get', pane_id)['pane']['terminal_id']
            master, slave = pty.openpty()
            control_read, control_write = os.pipe()
            attached = None
            try:
                fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', lines, columns, 0, 0))
                # A separate session gets the preview grid; the pipe and lock protect teardown.
                attached = subprocess.Popen(
                    [sys.executable, str(Path(__file__).resolve()), '--attach-guard', terminal_id, str(control_read)],
                    stdin=slave, stdout=slave, stderr=slave,
                    pass_fds=(control_read, lock.fileno()), start_new_session=True,
                )
                os.close(control_read)
                control_read = None
                os.close(slave)
                slave = None
                # The attach emits terminal setup before the server accepts it.
                data = b''
                deadline = time.monotonic() + 3
                while b'\x1b[2J' not in data:
                    if attached.poll() is not None or time.monotonic() >= deadline:
                        raise RuntimeError('Terminal attachment unavailable')
                    if select.select([master], [], [], 0.1)[0]:
                        data = (data + os.read(master, 65536))[-65536:]
                while True:
                    sys.stdout.write('\x1b[2J\x1b[H')
                    ok = preview(pane_id)
                    sys.stdout.flush()
                    if not ok:
                        return
                    deadline = time.monotonic() + 1
                    while time.monotonic() < deadline:
                        if attached.poll() is not None:
                            raise RuntimeError('Terminal attachment ended')
                        if select.select([master], [], [], min(0.1, max(0, deadline - time.monotonic())))[0]:
                            os.read(master, 65536)
            finally:
                os.close(control_write)
                if control_read is not None:
                    os.close(control_read)
                if attached is not None and attached.poll() is None:
                    try:
                        attached.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        try:
                            attached.terminate()
                            attached.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            os.killpg(attached.pid, signal.SIGKILL)
                            attached.wait()
                if slave is not None:
                    os.close(slave)
                os.close(master)
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError):
        print('Preview unavailable', flush=True)


def status_label(status):
    # Match Herdr's Dracula status palette and dot indicators.
    colors = {
        "working": (241, 250, 140),
        "blocked": (255, 85, 85),
        "done": (139, 233, 253),
        "idle": (80, 250, 123),
        "unknown": (98, 114, 164),
    }
    red, green, blue = colors.get(status, colors["unknown"])
    icon = "○" if status == "idle" else "·" if status == "unknown" else "●"
    return f"\033[38;2;{red};{green};{blue}m{icon} [{label(status)}]\033[39m"


def date_sections(agents, times, now):
    done, active, other, dates = [], [], [], {}
    today = datetime.fromtimestamp(now).date()
    for agent in agents:
        agent = dict(agent, agent_status=display_status(agent, times))
        if agent["agent_status"] == "done":
            done.append(agent)
            continue
        if agent["agent_status"] in ("blocked", "working"):
            active.append(agent)
            continue
        completed_at = completion_timestamp(agent, times)
        if completed_at is None:
            other.append(agent)
        else:
            day = datetime.fromtimestamp(completed_at).date()
            dates.setdefault(day, []).append((completed_at, agent))
    sections = []
    if done:
        done.sort(key=lambda agent: (
            completion_timestamp(agent, times) is not None,
            completion_timestamp(agent, times) or 0,
        ), reverse=True)
        sections.append(("Done", done))
    if active:
        sections.append(("Active", active))
    for day in sorted(dates, reverse=True):
        days_ago = (today - day).days
        heading = "Today" if days_ago == 0 else "Yesterday" if days_ago == 1 else day.isoformat()
        items = sorted(dates[day], key=lambda item: item[0], reverse=True)
        sections.append((heading, [agent for _, agent in items]))
    if other:
        sections.append(("Other", other))
    return sections


def render_rows():
    snapshot = request("api", "snapshot")["snapshot"]
    agents = [agent for agent in snapshot["agents"] if agent.get("agent")]
    if not agents:
        return ["@section\t── No running agents ──"], 1

    workspaces = {item["workspace_id"]: item["label"] for item in snapshot["workspaces"]}
    tabs = {item["tab_id"]: item["label"] for item in snapshot["tabs"]}
    config_path = Path(os.environ.get("HERDR_CONFIG_PATH", str(Path.home() / ".config/herdr/config.toml")))
    try:
        with config_path.open("rb") as config_file:
            config = tomllib.load(config_file)
    except FileNotFoundError:
        config = {}
    if config.get("ui", {}).get("agent_panel_sort") == "priority":
        priority = {"blocked": 4, "working": 3, "done": 2, "idle": 1, "unknown": 0}
        agents.sort(key=lambda agent: (priority.get(agent["agent_status"], 0), agent.get("state_change_seq", 0)), reverse=True)

    rows = []
    number = 0
    times = load_times(cache_path())
    alarms = alarm_badges()
    try:
        unread = ReminderStore().unread(current_context()['scope'])
    except (OSError, sqlite3.Error):
        unread = set()
    now = time.time()
    selected_index = 2
    for heading, items in date_sections(agents, times, now):
        if heading in ("Active", "Done", "Other"):
            color = "139;233;253" if heading == "Done" else "189;147;249"
            heading_label = f"\033[1;38;2;{color}m── {heading} ──\033[22;39m"
        else:
            heading_label = f"\033[2m── {heading} ──\033[22m"
        rows.append(f"@section\t{heading_label}")
        for agent in items:
            number_label = "    "
            number += 1
            if number <= 9:
                number_label = f"[{number}] "
            if number == 1 or agent.get("focused"):
                selected_index = len(rows) + 1
            location = "/".join(label(value) for value in (
                workspaces.get(agent["workspace_id"], agent["workspace_id"]),
                tabs.get(agent["tab_id"], agent["tab_id"]),
            ))
            name = label(agent.get("name") or agent.get("display_agent") or agent["agent"])
            title = display_title(agent.get("terminal_title_stripped") or agent.get("title")) or name
            agent_label = f" · {name}" if name != title else ""
            age = completion_age(agent, times, now)
            age_label = f"\033[2m{age}\033[22m " if age else ""
            alarm_label = ''
            if agent['pane_id'] in alarms:
                due = datetime.fromtimestamp(alarms[agent['pane_id']])
                alarm_label = f" \033[38;2;255;184;108m[alarm {due:%m-%d %H:%M}]\033[39m"
            unread_label = "\033[38;2;255;85;85m[!]\033[39m " if agent['pane_id'] in unread else ''
            rows.append(
                f"{agent['pane_id']}\t{number_label}{unread_label}{status_label(agent['agent_status'])} "
                f"{age_label}"
                f"\033[1m{title}\033[22m "
                f"\033[2m· {location}{agent_label}\033[22m{alarm_label}"
            )
    return rows, selected_index


def refresh_rows(path):
    try:
        rows, _ = render_rows()
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError):
        # A temporary API failure must not blank an already usable list.
        return path.read_text()
    content = "\n".join(rows) + "\n"
    temporary = path.with_suffix(".tmp")
    temporary.write_text(content)
    os.replace(temporary, path)
    return content


def refresh_action(path):
    # Only fetching the ready local file may use fzf's blocking ID tracking.
    # API calls run in a background transform, leaving the visible list usable.
    with path.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return ""
        previous = path.read_text()
        if refresh_rows(path) == previous:
            return ""
        return f"reload-sync:cat {shlex.quote(str(path))}"


def main():
    if FZF is None:
        raise RuntimeError("fzf is required; see README.md for installation instructions")
    rows, selected_index = render_rows()
    try:
        ensure_worker()
    except (OSError, RuntimeError):
        # Scheduling errors are shown in the alarm menu; keep agent navigation usable.
        pass

    environment = os.environ.copy()
    for key in ("FZF_DEFAULT_OPTS", "FZF_DEFAULT_OPTS_FILE"):
        environment.pop(key, None)
    number_bindings = []
    for number in range(1, 10):
        # Count matches rather than raw rows, so headings and reloads cannot
        # make a shortcut point at a different agent than its displayed number.
        actions = "pos(1)" + "+down-match" * number + "+accept"
        number_bindings.append(
            f'--bind={number}:transform:if [ "$FZF_MATCH_COUNT" -ge {number} ]; '
            f"then printf '%s' '{actions}'; fi"
        )
    # Count agents rather than section headings, independently of window size.
    jump_bindings = [
        f"--bind={key}:" + "+".join([f"{direction}-match"] * 5)
        for key, direction in (("ctrl-d", "down"), ("ctrl-u", "up"))
    ]
    with tempfile.TemporaryDirectory(prefix="herdr-agent-picker-") as directory:
        cache = Path(directory) / "rows"
        content = "\n".join(rows) + "\n"
        cache.write_text(content)
        reload_command = shlex.join([
            sys.executable, str(Path(__file__).resolve()), "--refresh", str(cache),
        ])
        reminder_command = shlex.join([sys.executable, str(Path(__file__).with_name('agent_reminders.py').resolve())])
        preview_command = shlex.join([sys.executable, str(Path(__file__).resolve()), '--live-preview', str(cache.with_suffix('.preview-lock'))]) + ' {1}'
        search_keys = 'j,k,a,r,p,q,/,1,2,3,4,5,6,7,8,9,ctrl-d,ctrl-u'
        choice = subprocess.run(
            [FZF, "--ansi", "--color=dark,fg+:-1", "--sync", "--no-input", "--no-sort", "--no-multi", "--layout=reverse",
             "--track", "--id-nth=1",
             # Raw mode displays non-matching section headings; match navigation skips them.
             "--raw", "--query=!^──", "--with-shell=/bin/sh -c",
             "--delimiter=\t", "--with-nth=2..", "--border=rounded", "--border-label= Agents ",
             "--header=1-9/Enter: focus  Ctrl+D/U: jump  /: search  p: preview  a/r: alarm  Esc: back/close  q: close",
             f"--preview={preview_command}", "--preview-window=right:60%:wrap-word:hidden",
             f"--bind=/:show-input+clear-query+disable-raw+unbind({search_keys})",
             "--bind=p:toggle-preview,q:abort,resize:refresh-preview",
             f"--bind=j:down-match,k:up-match,down:down-match,up:up-match,ctrl-j:down-match,ctrl-k:up-match,load:pos({selected_index})+unbind(load)",
             f'--bind=esc:transform:if [ "$FZF_INPUT_STATE" = hidden ]; then printf abort; '
             f"else printf '%s' 'change-query(!^──)+enable-raw+rebind({search_keys})'; fi",
             # Hiding input inside transform would discard its query change.
             "--bind=esc:+hide-input",
             "--bind=enter:transform:if [ -n {1} ] && [ {1} != '@section' ]; then printf accept; fi",
             "--bind=double-click:transform:if [ -n {1} ] && [ {1} != '@section' ]; then printf accept; fi",
             f"--bind=every(1):bg-transform:{reload_command}",
             f"--bind=a:execute-silent:{reminder_command} menu {{1}}",
             f"--bind=r:execute-silent:{reminder_command} list",
             "--bind=a:+clear-screen,r:+clear-screen",
             *number_bindings, *jump_bindings],
            input=content, text=True, stdout=subprocess.PIPE, env=environment,
        )
    if choice.returncode in (1, 130):
        return 0
    if choice.returncode:
        raise RuntimeError(f"fzf exited with status {choice.returncode}")
    pane_id, separator, _ = choice.stdout.partition("\t")
    if not separator or not pane_id or pane_id == "@section":
        raise RuntimeError("Invalid agent selection")
    request("agent", "focus", pane_id)
    try:
        store, context = ReminderStore(), current_context()
        if store.acknowledge(context['scope'], pane_id):
            sync_sidebar(store, context, pane_id)
    except (OSError, sqlite3.Error, subprocess.SubprocessError) as error:
        print(f"Could not acknowledge alarm: {error}", file=sys.stderr)
    record_event({"event": "pane.focused", "data": {"pane_id": pane_id}}, cache_path(), time.time())
    return 0


if __name__ == "__main__":
    try:
        if len(sys.argv) == 4 and sys.argv[1] == '--attach-guard':
            attach_guard(sys.argv[2], int(sys.argv[3]))
        elif len(sys.argv) == 4 and sys.argv[1] == '--live-preview':
            signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
            live_preview(sys.argv[3], sys.argv[2])
        elif len(sys.argv) == 3 and sys.argv[1] == "--preview":
            preview(sys.argv[2])
        elif len(sys.argv) == 3 and sys.argv[1] == "--rows":
            # Keep already-open popups compatible until they are reopened.
            sys.stdout.write(refresh_rows(Path(sys.argv[2])))
        elif len(sys.argv) == 3 and sys.argv[1] == "--refresh":
            sys.stdout.write(refresh_action(Path(sys.argv[2])))
        else:
            sys.exit(main())
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"Agent picker error: {error}", file=sys.stderr)
        if sys.stdin.isatty():
            input("Press Enter to close")
        sys.exit(1)
