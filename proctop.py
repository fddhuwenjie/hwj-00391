#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
proctop - Terminal Process Manager
A full-featured terminal process manager built with Python curses.
"""

import curses
import os
import sys
import time
import signal
import argparse
import pwd
from collections import defaultdict, deque

try:
    import psutil
except ImportError:
    print("Error: psutil is required. Install with: pip install psutil")
    sys.exit(1)


# ---------------------------------------------------------------------------
# Data collection module
# ---------------------------------------------------------------------------

class SystemMonitor:
    def __init__(self, history_seconds=60):
        self.history_seconds = history_seconds
        self.cpu_history = deque(maxlen=history_seconds)
        self.mem_history = deque(maxlen=history_seconds)
        self.net_history = deque(maxlen=history_seconds)
        self.disk_history = deque(maxlen=history_seconds)

        self._last_net_io = psutil.net_io_counters()
        self._last_disk_io = psutil.disk_io_counters()
        self._last_time = time.time()

    def get_process_list(self):
        processes = []
        for proc in psutil.process_iter(['pid', 'ppid', 'name', 'username', 'cpu_percent',
                                          'memory_percent', 'status', 'create_time',
                                          'cmdline']):
            try:
                p = proc.info
                pid = p['pid']
                try:
                    p['pgid'] = os.getpgid(pid)
                except (OSError, ProcessLookupError):
                    p['pgid'] = 0
                try:
                    p['sid'] = os.getsid(pid)
                except (OSError, ProcessLookupError):
                    p['sid'] = 0
                p['cmdline_str'] = ' '.join(p['cmdline']) if p['cmdline'] else p['name']
                processes.append(p)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return processes

    def get_cpu_per_core(self):
        return psutil.cpu_percent(percpu=True)

    def get_memory_info(self):
        mem = psutil.virtual_memory()
        swap = psutil.swap_memory()
        return {
            'total': mem.total,
            'used': mem.used,
            'available': mem.available,
            'percent': mem.percent,
            'swap_total': swap.total,
            'swap_used': swap.used,
            'swap_percent': swap.percent,
        }

    def get_load_avg(self):
        return list(os.getloadavg())

    def get_uptime(self):
        return time.time() - psutil.boot_time()

    def get_net_io_rate(self):
        current = psutil.net_io_counters()
        now = time.time()
        dt = now - self._last_time if now > self._last_time else 1.0
        sent_rate = (current.bytes_sent - self._last_net_io.bytes_sent) / dt
        recv_rate = (current.bytes_recv - self._last_net_io.bytes_recv) / dt
        self._last_net_io = current
        self._last_time = now
        return sent_rate, recv_rate

    def get_disk_io_rate(self):
        current = psutil.disk_io_counters()
        now = time.time()
        dt = now - self._last_time if now > self._last_time else 1.0
        read_rate = (current.read_bytes - self._last_disk_io.read_bytes) / dt
        write_rate = (current.write_bytes - self._last_disk_io.write_bytes) / dt
        self._last_disk_io = current
        return read_rate, write_rate

    def sample_history(self):
        cpu_percent = psutil.cpu_percent()
        mem_percent = psutil.virtual_memory().percent
        sent, recv = self.get_net_io_rate()
        read, write = self.get_disk_io_rate()

        self.cpu_history.append(cpu_percent)
        self.mem_history.append(mem_percent)
        self.net_history.append((sent, recv))
        self.disk_history.append((read, write))


# ---------------------------------------------------------------------------
# Process tree building
# ---------------------------------------------------------------------------

def build_process_tree(processes):
    tree = defaultdict(list)
    pids = {p['pid'] for p in processes}
    for p in processes:
        parent = p['ppid'] if p['ppid'] in pids else 0
        tree[parent].append(p)
    return tree


def flatten_tree(processes, tree, collapsed, sort_key, sort_reverse,
                 user_filter=None, name_filter=None, parent=0, depth=0):
    result = []
    children = tree.get(parent, [])
    children_sorted = sorted(children, key=sort_key, reverse=sort_reverse)

    for p in children_sorted:
        if user_filter and p['username'] != user_filter:
            continue
        if name_filter and name_filter.lower() not in (p['name'] or '').lower() \
                and name_filter.lower() not in (p['cmdline_str'] or '').lower():
            continue

        p_copy = dict(p)
        p_copy['_depth'] = depth
        p_copy['_has_children'] = len(tree.get(p['pid'], [])) > 0
        p_copy['_collapsed'] = collapsed.get(p['pid'], False)
        result.append(p_copy)

        if not collapsed.get(p['pid'], False):
            result.extend(flatten_tree(processes, tree, collapsed, sort_key,
                                       sort_reverse, user_filter, name_filter,
                                       p['pid'], depth + 1))
    return result


def flatten_list(processes, sort_key, sort_reverse, user_filter=None, name_filter=None):
    result = []
    for p in processes:
        if user_filter and p['username'] != user_filter:
            continue
        if name_filter and name_filter.lower() not in (p['name'] or '').lower() \
                and name_filter.lower() not in (p['cmdline_str'] or '').lower():
            continue
        p_copy = dict(p)
        p_copy['_depth'] = 0
        p_copy['_has_children'] = False
        p_copy['_collapsed'] = False
        result.append(p_copy)
    return sorted(result, key=sort_key, reverse=sort_reverse)


# ---------------------------------------------------------------------------
# Signal definitions
# ---------------------------------------------------------------------------

SIGNAL_LIST = [
    ('SIGTERM', signal.SIGTERM, 'Terminate gracefully'),
    ('SIGKILL', signal.SIGKILL, 'Force kill'),
    ('SIGHUP', signal.SIGHUP, 'Hang up / reload'),
    ('SIGSTOP', signal.SIGSTOP, 'Stop (suspend)'),
    ('SIGCONT', signal.SIGCONT, 'Continue (resume)'),
]


# ---------------------------------------------------------------------------
# Main Application
# ---------------------------------------------------------------------------

class ProcTopApp:
    SORT_FIELDS = ['cpu', 'mem', 'pid', 'time']
    SORT_LABELS = {'cpu': 'CPU%', 'mem': 'MEM%', 'pid': 'PID', 'time': 'TIME'}

    def __init__(self, args):
        self.args = args
        self.monitor = SystemMonitor(history_seconds=60)
        self.refresh_delay = args.delay

        # UI state
        self.sort_field = args.sort_field
        self.sort_reverse = True
        self.view_tree = False
        self.user_filter = args.user
        self.name_filter = None
        self.search_mode = False
        self.search_str = ''

        # Selection state
        self.selected_idx = 0
        self.marked_pids = set()
        self.collapsed = set()

        # Display
        self.show_charts = True
        self.status_msg = ''
        self.status_time = 0

        # Current data
        self.processes = []
        self.display_list = []
        self.tree = defaultdict(list)

        # Screen
        self.stdscr = None
        self.height = 0
        self.width = 0

    # ---------- Utilities ----------

    def sort_key_func(self, p):
        if self.sort_field == 'cpu':
            return p['cpu_percent'] or 0.0
        elif self.sort_field == 'mem':
            return p['memory_percent'] or 0.0
        elif self.sort_field == 'pid':
            return p['pid']
        elif self.sort_field == 'time':
            return p['create_time'] or 0.0
        return 0

    def set_status(self, msg):
        self.status_msg = msg
        self.status_time = time.time()

    def refresh_data(self):
        self.monitor.sample_history()
        self.processes = self.monitor.get_process_list()
        self.tree = build_process_tree(self.processes)

        if self.view_tree:
            self.display_list = flatten_tree(
                self.processes, self.tree, self.collapsed,
                self.sort_key_func, self.sort_reverse,
                self.user_filter, self.name_filter
            )
        else:
            self.display_list = flatten_list(
                self.processes, self.sort_key_func, self.sort_reverse,
                self.user_filter, self.name_filter
            )

        if self.selected_idx >= len(self.display_list):
            self.selected_idx = max(0, len(self.display_list) - 1)

    # ---------- Drawing helpers ----------

    def get_color_pair(self, status):
        status = status or ''
        if status.startswith('R'):
            return curses.color_pair(1)
        elif status.startswith('Z'):
            return curses.color_pair(2)
        else:
            return curses.color_pair(3)

    @staticmethod
    def format_bytes(b):
        if b is None:
            return '0 B'
        for unit in ['B', 'K', 'M', 'G', 'T']:
            if abs(b) < 1024.0:
                return f'{b:5.1f}{unit}'
            b /= 1024.0
        return f'{b:5.1f}P'

    @staticmethod
    def format_uptime(seconds):
        seconds = int(seconds)
        days, rem = divmod(seconds, 86400)
        hours, rem = divmod(rem, 3600)
        minutes, _ = divmod(rem, 60)
        if days > 0:
            return f'{days}d {hours}h {minutes}m'
        elif hours > 0:
            return f'{hours}h {minutes}m'
        else:
            return f'{minutes}m'

    @staticmethod
    def format_time(ts):
        if not ts:
            return '--:--'
        return time.strftime('%H:%M', time.localtime(ts))

    def make_bar(self, percent, width):
        filled = int(percent / 100 * width)
        filled = max(0, min(filled, width))
        return '█' * filled + '░' * (width - filled)

    # ---------- Drawing: status bar (top) ----------

    def draw_status_bar(self, stdscr):
        if self.height < 6:
            return 0

        mem_info = self.monitor.get_memory_info()
        load_avg = self.monitor.get_load_avg()
        uptime = self.monitor.get_uptime()
        cpu_cores = self.monitor.get_cpu_per_core()
        cpu_total = sum(cpu_cores) / len(cpu_cores) if cpu_cores else 0.0

        # Count by status
        status_counts = defaultdict(int)
        for p in self.processes:
            s = p.get('status', '?') or '?'
            status_counts[s[0]] += 1
        total_procs = len(self.processes)

        line = 0
        try:
            # Line 1: Host info, uptime, load
            hostname = os.uname()[1] if hasattr(os, 'uname') else 'host'
            title = f' proctop - {hostname} '
            info1 = f' Uptime: {self.format_uptime(uptime)} '
            info2 = f' Load: {load_avg[0]:.2f} {load_avg[1]:.2f} {load_avg[2]:.2f} '
            info3 = f' Procs: {total_procs} '

            stdscr.attron(curses.color_pair(4) | curses.A_REVERSE)
            stdscr.addstr(line, 0, ' ' * self.width)
            stdscr.addstr(line, 0, title[:self.width])
            pos = len(title)
            if pos + len(info1) < self.width:
                stdscr.addstr(line, pos, info1)
                pos += len(info1)
            if pos + len(info2) < self.width:
                stdscr.addstr(line, pos, info2)
                pos += len(info2)
            if pos + len(info3) < self.width:
                stdscr.addstr(line, pos, info3)
            stdscr.attroff(curses.color_pair(4) | curses.A_REVERSE)
            line += 1

            # Line 2: CPU per core bars
            stdscr.attron(curses.color_pair(4))
            stdscr.addstr(line, 0, ' ' * self.width)
            cpu_header = f'CPU Total: {cpu_total:5.1f}%  Cores: '
            stdscr.addstr(line, 0, cpu_header[:self.width])
            pos = len(cpu_header)
            bar_w = max(2, (self.width - pos) // max(1, len(cpu_cores)) - 1)
            for i, core_pct in enumerate(cpu_cores):
                if pos + bar_w + 2 > self.width:
                    break
                color = 5
                if core_pct > 80:
                    color = 2
                elif core_pct > 50:
                    color = 6
                stdscr.attron(curses.color_pair(color))
                stdscr.addstr(line, pos, self.make_bar(core_pct, bar_w))
                stdscr.attroff(curses.color_pair(color))
                pos += bar_w + 1
            stdscr.attroff(curses.color_pair(4))
            line += 1

            # Line 3: Memory bar
            stdscr.attron(curses.color_pair(4))
            stdscr.addstr(line, 0, ' ' * self.width)
            mem_bar_w = max(10, self.width - 60)
            mem_bar = self.make_bar(mem_info['percent'], mem_bar_w)
            mem_str = f'MEM: {self.format_bytes(mem_info["used"])}/{self.format_bytes(mem_info["total"])} ({mem_info["percent"]:.1f}%) '
            stdscr.addstr(line, 0, mem_str)
            pos = len(mem_str)
            mem_color = 5
            if mem_info['percent'] > 80:
                mem_color = 2
            elif mem_info['percent'] > 50:
                mem_color = 6
            stdscr.attron(curses.color_pair(mem_color))
            stdscr.addstr(line, pos, mem_bar)
            stdscr.attroff(curses.color_pair(mem_color))
            pos += mem_bar_w
            swap_str = f'  SWAP: {self.format_bytes(mem_info["swap_used"])}/{self.format_bytes(mem_info["swap_total"])} ({mem_info["swap_percent"]:.1f}%)'
            if pos + len(swap_str) < self.width:
                stdscr.addstr(line, pos, swap_str)
            stdscr.attroff(curses.color_pair(4))
            line += 1

            # Line 4: Process count by status
            stdscr.attron(curses.color_pair(4))
            stdscr.addstr(line, 0, ' ' * self.width)
            status_parts = []
            for status_char, label in [('R', 'Running'), ('S', 'Sleeping'), ('Z', 'Zombie'), ('D', 'Disk'), ('T', 'Stopped')]:
                count = status_counts.get(status_char, 0)
                if count > 0:
                    status_parts.append(f'{label}:{count}')
            status_info = '  '.join(status_parts)
            sort_info = f'Sort: {self.SORT_LABELS[self.sort_field]}  '
            view_info = f'View: {"Tree" if self.view_tree else "List"}  '
            filter_info = ''
            if self.user_filter:
                filter_info += f'User:{self.user_filter}  '
            if self.name_filter:
                filter_info += f'Search:"{self.name_filter}"  '

            full = sort_info + view_info + filter_info + ' | ' + status_info
            stdscr.addstr(line, 0, full[:self.width])
            stdscr.attroff(curses.color_pair(4))
            line += 1

        except curses.error:
            pass
        return line

    # ---------- Drawing: process list ----------

    def draw_process_header(self, stdscr, line):
        try:
            fmt = f'{"PID":>7} {"USER":<10} {"CPU%":>6} {"MEM%":>6} {"STAT":<5} {"START":>6} {"PGID":>7} {"SID":>7}  COMMAND'
            if self.width >= 10:
                fmt = fmt[:self.width - 1]
            stdscr.attron(curses.A_REVERSE)
            stdscr.addstr(line, 0, ' ' * self.width)
            stdscr.addstr(line, 0, fmt)
            stdscr.attroff(curses.A_REVERSE)
        except curses.error:
            pass

    def draw_process_list(self, stdscr, start_line, end_line):
        if start_line >= end_line:
            return

        # Header
        self.draw_process_header(stdscr, start_line)
        list_start = start_line + 1
        list_end = end_line
        visible_count = list_end - list_start

        if visible_count <= 0:
            return

        # Scroll offset
        if self.selected_idx < 0:
            self.selected_idx = 0
        if self.selected_idx >= len(self.display_list):
            self.selected_idx = max(0, len(self.display_list) - 1)

        scroll = 0
        if self.selected_idx >= visible_count:
            scroll = self.selected_idx - visible_count + 1

        selected_pid = self.display_list[self.selected_idx]['pid'] if self.display_list else -1
        # Collect all descendant PIDs for highlighting
        selected_descendants = set()
        if self.view_tree and selected_pid > 0:
            stack = [selected_pid]
            while stack:
                pid = stack.pop()
                for child in self.tree.get(pid, []):
                    selected_descendants.add(child['pid'])
                    stack.append(child['pid'])

        for i in range(visible_count):
            disp_idx = scroll + i
            y = list_start + i
            if y >= end_line:
                break
            if disp_idx >= len(self.display_list):
                try:
                    stdscr.addstr(y, 0, ' ' * self.width)
                except curses.error:
                    pass
                continue

            p = self.display_list[disp_idx]
            is_selected = (disp_idx == self.selected_idx)
            is_marked = p['pid'] in self.marked_pids
            is_descendant = p['pid'] in selected_descendants

            try:
                status = p.get('status', '?') or '?'
                color = self.get_color_pair(status)

                if is_selected:
                    attr = curses.A_REVERSE | curses.A_BOLD
                elif is_marked:
                    attr = curses.color_pair(6) | curses.A_BOLD
                elif is_descendant:
                    attr = curses.color_pair(7) | curses.A_BOLD
                else:
                    attr = color

                stdscr.attron(attr)
                stdscr.addstr(y, 0, ' ' * self.width)

                # Build row
                indent = p.get('_depth', 0) * 2
                has_children = p.get('_has_children', False)
                collapsed = p.get('_collapsed', False)

                prefix = ''
                if self.view_tree:
                    if has_children:
                        prefix = '[-] ' if not collapsed else '[+] '
                    else:
                        prefix = '    '
                    prefix = ' ' * indent + prefix

                cmd_display = p.get('cmdline_str', p.get('name', '')) or ''
                if len(cmd_display) > 100:
                    cmd_display = cmd_display[:100]

                row = (f'{p["pid"]:>7} '
                       f'{(p.get("username") or "?")[:10]:<10} '
                       f'{(p.get("cpu_percent") or 0.0):>6.1f} '
                       f'{(p.get("memory_percent") or 0.0):>6.1f} '
                       f'{status[:5]:<5} '
                       f'{self.format_time(p.get("create_time")):>6} '
                       f'{(p.get("pgid") or 0):>7} '
                       f'{(p.get("sid") or 0):>7}  '
                       f'{prefix}{cmd_display}')

                if self.width > 1:
                    row = row[:self.width - 1]
                stdscr.addstr(y, 0, row)
                stdscr.attroff(attr)

            except curses.error:
                pass

    # ---------- Drawing: charts (bottom) ----------

    def draw_ascii_chart(self, stdscr, y, title, data, max_val, height, width, color_pair, unit='%'):
        try:
            if width < 20:
                return
            stdscr.attron(curses.color_pair(4))
            header = f' {title} '
            stdscr.addstr(y, 0, ' ' * self.width)
            stdscr.addstr(y, 0, header[:self.width])
            stdscr.attroff(curses.color_pair(4))

            chart_w = min(width - 10, len(data))
            if chart_w <= 0:
                return
            data_slice = list(data)[-chart_w:]

            blocks = ' ▁▂▃▄▅▆▇█'
            for row in range(height):
                line_y = y + 1 + row
                if line_y >= self.height - 1:
                    break
                threshold = (height - row) / height * max_val
                label = f'{threshold:5.0f} │'
                try:
                    stdscr.addstr(line_y, 0, label)
                except curses.error:
                    pass

                for i, val in enumerate(data_slice):
                    x = 8 + i
                    if x >= self.width - 1:
                        break
                    try:
                        if isinstance(val, tuple):
                            v = sum(val) / len(val)
                        else:
                            v = val or 0
                        if v >= threshold:
                            stdscr.attron(color_pair)
                            stdscr.addch(line_y, x, '█')
                            stdscr.attroff(color_pair)
                        else:
                            ratio = v / max_val if max_val > 0 else 0
                            block_idx = int(ratio * len(blocks))
                            block_idx = max(0, min(len(blocks) - 1, block_idx))
                            stdscr.addch(line_y, x, blocks[block_idx])
                    except curses.error:
                        pass
        except curses.error:
            pass

    def draw_charts(self, stdscr, start_line, end_line):
        if not self.show_charts:
            return start_line
        if end_line - start_line < 8:
            return start_line

        try:
            net_io = self.monitor.net_history[-1] if self.monitor.net_history else (0, 0)
            disk_io = self.monitor.disk_history[-1] if self.monitor.disk_history else (0, 0)

            # CPU chart
            self.draw_ascii_chart(stdscr, start_line,
                                  f'CPU History (last 60s) {self.monitor.cpu_history[-1]:.1f}%'
                                  if self.monitor.cpu_history else 'CPU History',
                                  self.monitor.cpu_history, 100,
                                  min(3, end_line - start_line - 2),
                                  self.width, curses.color_pair(5), '%')

            # MEM chart
            mem_line = start_line + 4
            if mem_line < end_line - 2:
                self.draw_ascii_chart(stdscr, mem_line,
                                      f'MEM History {self.monitor.mem_history[-1]:.1f}%'
                                      if self.monitor.mem_history else 'MEM History',
                                      self.monitor.mem_history, 100,
                                      min(3, end_line - mem_line - 2),
                                      self.width, curses.color_pair(6), '%')

            # Net & Disk info on one line
            info_line = min(end_line - 1, self.height - 2)
            if info_line > start_line:
                info = (f'  Net ↑:{self.format_bytes(net_io[0])}/s  ↓:{self.format_bytes(net_io[1])}/s  |  '
                        f'Disk R:{self.format_bytes(disk_io[0])}/s  W:{self.format_bytes(disk_io[1])}/s')
                try:
                    stdscr.attron(curses.color_pair(4))
                    stdscr.addstr(info_line, 0, ' ' * self.width)
                    stdscr.addstr(info_line, 0, info[:self.width])
                    stdscr.attroff(curses.color_pair(4))
                except curses.error:
                    pass

        except curses.error:
            pass

        return end_line

    # ---------- Drawing: help bar ----------

    def draw_help_bar(self, stdscr):
        try:
            help_text = (' F10/Q:Quit  ↑↓/J/K:Select  PgUp/PgDn:Scroll  '
                         'F6:Sort  /:Search  U:UserFilter  T:TreeView  '
                         'Space:Mark  K:Kill  C:ToggleCharts  Enter:Collapse')
            if self.search_mode:
                help_text = f' Search: {self.search_str} [ESC to cancel, Enter to apply]'

            if time.time() - self.status_time < 3 and self.status_msg:
                help_text = ' ' + self.status_msg + ' ' * max(0, self.width - len(self.status_msg) - 2)

            stdscr.attron(curses.color_pair(4) | curses.A_REVERSE)
            stdscr.addstr(self.height - 1, 0, ' ' * self.width)
            if self.width >= 2:
                stdscr.addstr(self.height - 1, 0, help_text[:self.width - 1])
            stdscr.attroff(curses.color_pair(4) | curses.A_REVERSE)
        except curses.error:
            pass

    # ---------- Full draw ----------

    def draw(self, stdscr):
        stdscr.erase()
        self.height, self.width = stdscr.getmaxyx()
        if self.height < 10 or self.width < 40:
            try:
                stdscr.addstr(0, 0, 'Terminal too small. Need at least 40x10.')
            except curses.error:
                pass
            stdscr.refresh()
            return

        status_lines = self.draw_status_bar(stdscr)
        proc_start = status_lines

        if self.show_charts:
            chart_lines = 9
            proc_end = self.height - 1 - chart_lines
            if proc_end < proc_start + 3:
                proc_end = self.height - 2
                self.draw_process_list(stdscr, proc_start, proc_end)
            else:
                self.draw_process_list(stdscr, proc_start, proc_end)
                self.draw_charts(stdscr, proc_end, self.height - 1)
        else:
            proc_end = self.height - 1
            self.draw_process_list(stdscr, proc_start, proc_end)

        self.draw_help_bar(stdscr)
        stdscr.refresh()

    # ---------- Modal dialogs ----------

    def show_confirm_dialog(self, stdscr, title, message):
        h, w = 8, max(50, len(message) + 8)
        y = max(0, (self.height - h) // 2)
        x = max(0, (self.width - w) // 2)
        try:
            win = curses.newwin(h, w, y, x)
            win.box()
            win.attron(curses.A_REVERSE | curses.A_BOLD)
            win.addstr(0, 2, title[:w - 4])
            win.attroff(curses.A_REVERSE | curses.A_BOLD)
            win.addstr(2, 2, message[:w - 4])
            win.addstr(5, 2, ' [Y] Yes    [N] No ')
            win.refresh()

            while True:
                ch = win.getch()
                if ch in (ord('y'), ord('Y')):
                    del win
                    return True
                if ch in (ord('n'), ord('N'), 27):
                    del win
                    return False
        except curses.error:
            return False
        return False

    def show_signal_dialog(self, stdscr):
        h, w = 12, 55
        y = max(0, (self.height - h) // 2)
        x = max(0, (self.width - w) // 2)
        try:
            win = curses.newwin(h, w, y, x)
            selected = 0
            while True:
                win.erase()
                win.box()
                win.attron(curses.A_REVERSE | curses.A_BOLD)
                win.addstr(0, 2, ' Send Signal ')
                win.attroff(curses.A_REVERSE | curses.A_BOLD)
                for i, (name, sig, desc) in enumerate(SIGNAL_LIST):
                    attr = curses.A_REVERSE if i == selected else curses.A_NORMAL
                    win.attron(attr)
                    line = f' {name:<10} {desc} '
                    win.addstr(2 + i, 2, line[:w - 4])
                    win.attroff(attr)
                win.addstr(h - 2, 2, ' Enter:Select  ↑↓:Move  ESC:Cancel ')
                win.refresh()
                ch = win.getch()
                if ch == 27:
                    del win
                    return None
                elif ch in (curses.KEY_UP,):
                    selected = (selected - 1) % len(SIGNAL_LIST)
                elif ch in (curses.KEY_DOWN,):
                    selected = (selected + 1) % len(SIGNAL_LIST)
                elif ch in (curses.KEY_ENTER, 10, 13):
                    result = SIGNAL_LIST[selected]
                    del win
                    return result
        except curses.error:
            return None
        return None

    def show_input_dialog(self, stdscr, title, prompt):
        h, w = 6, max(50, len(prompt) + 20)
        y = max(0, (self.height - h) // 2)
        x = max(0, (self.width - w) // 2)
        try:
            win = curses.newwin(h, w, y, x)
            curses.echo()
            curses.curs_set(1)
            try:
                win.erase()
                win.box()
                win.attron(curses.A_REVERSE | curses.A_BOLD)
                win.addstr(0, 2, title[:w - 4])
                win.attroff(curses.A_REVERSE | curses.A_BOLD)
                win.addstr(2, 2, prompt[:w - 4])
                win.refresh()
                result = win.getstr(3, 2, 50).decode('utf-8', errors='ignore').strip()
            finally:
                curses.noecho()
                curses.curs_set(0)
            del win
            return result
        except curses.error:
            return None

    # ---------- Actions ----------

    def send_signal_to_pids(self, pids, signum, signame):
        success = 0
        failed = 0
        for pid in pids:
            try:
                os.kill(pid, signum)
                success += 1
            except (OSError, ProcessLookupError, PermissionError):
                failed += 1
        self.set_status(f'Sent {signame} to {success} process(es), {failed} failed')

    def action_kill(self, stdscr):
        target_pids = set()
        if self.marked_pids:
            target_pids = set(self.marked_pids)
        elif self.display_list:
            target_pids = {self.display_list[self.selected_idx]['pid']}

        if not target_pids:
            self.set_status('No processes selected')
            return

        sig = self.show_signal_dialog(stdscr)
        if not sig:
            return
        signame, signum, _ = sig

        msg = f'Send {signame} to {len(target_pids)} process(es)?'
        if self.show_confirm_dialog(stdscr, 'Confirm', msg):
            self.send_signal_to_pids(target_pids, signum, signame)
            self.marked_pids.clear()

    def action_toggle_collapse(self):
        if not self.display_list or not self.view_tree:
            return
        p = self.display_list[self.selected_idx]
        pid = p['pid']
        if p.get('_has_children'):
            if pid in self.collapsed:
                self.collapsed.discard(pid)
            else:
                self.collapsed.add(pid)

    def action_move(self, delta):
        if not self.display_list:
            return
        self.selected_idx = max(0, min(len(self.display_list) - 1, self.selected_idx + delta))

    def action_page(self, page_size, direction):
        if not self.display_list:
            return
        self.selected_idx = max(0, min(len(self.display_list) - 1,
                                       self.selected_idx + direction * page_size))

    def action_toggle_mark(self):
        if not self.display_list:
            return
        pid = self.display_list[self.selected_idx]['pid']
        if pid in self.marked_pids:
            self.marked_pids.discard(pid)
        else:
            self.marked_pids.add(pid)
        self.action_move(1)

    # ---------- Input handling ----------

    def handle_search_key(self, ch):
        if ch == 27:
            self.search_mode = False
            self.search_str = ''
            self.name_filter = None
            self.set_status('Search cancelled')
        elif ch in (curses.KEY_ENTER, 10, 13):
            self.search_mode = False
            self.name_filter = self.search_str if self.search_str else None
            self.selected_idx = 0
            self.set_status(f'Filter: "{self.name_filter}"' if self.name_filter else 'Filter cleared')
        elif ch in (curses.KEY_BACKSPACE, 127, 8):
            self.search_str = self.search_str[:-1]
        elif 32 <= ch <= 126:
            self.search_str += chr(ch)

    def handle_key(self, stdscr, ch):
        if self.search_mode:
            self.handle_search_key(ch)
            return True

        if ch in (ord('q'), ord('Q'), curses.KEY_F10):
            return False

        # Navigation
        elif ch in (curses.KEY_UP, ord('k'), ord('K')):
            self.action_move(-1)
        elif ch in (curses.KEY_DOWN, ord('j'), ord('J')):
            self.action_move(1)
        elif ch == curses.KEY_PPAGE:
            self.action_page(max(1, self.height // 2), -1)
        elif ch == curses.KEY_NPAGE:
            self.action_page(max(1, self.height // 2), 1)
        elif ch in (curses.KEY_HOME,):
            self.selected_idx = 0
        elif ch in (curses.KEY_END,):
            self.selected_idx = max(0, len(self.display_list) - 1)

        # Space = mark
        elif ch == ord(' '):
            self.action_toggle_mark()

        # Enter = collapse/expand in tree mode
        elif ch in (curses.KEY_ENTER, 10, 13):
            self.action_toggle_collapse()

        # F6 = switch sort
        elif ch == curses.KEY_F6:
            idx = self.SORT_FIELDS.index(self.sort_field)
            self.sort_field = self.SORT_FIELDS[(idx + 1) % len(self.SORT_FIELDS)]
            self.selected_idx = 0
            self.set_status(f'Sort by: {self.SORT_LABELS[self.sort_field]}')

        # / = search
        elif ch == ord('/'):
            self.search_mode = True
            self.search_str = ''

        # U = user filter
        elif ch in (ord('u'), ord('U')):
            user = self.show_input_dialog(stdscr, 'User Filter', 'Username (blank to clear):')
            if user is not None:
                self.user_filter = user if user else None
                self.selected_idx = 0
                self.set_status(f'User filter: {self.user_filter}' if self.user_filter else 'User filter cleared')

        # T = toggle tree view
        elif ch in (ord('t'), ord('T')):
            self.view_tree = not self.view_tree
            self.selected_idx = 0
            self.set_status(f'View: {"Tree" if self.view_tree else "List"}')

        # K = kill / signal
        elif ch in (ord('k'),):
            self.action_kill(stdscr)

        # C = toggle charts
        elif ch in (ord('c'), ord('C')):
            self.show_charts = not self.show_charts

        return True

    # ---------- Main loop ----------

    def run(self, stdscr):
        self.stdscr = stdscr
        curses.curs_set(0)
        stdscr.nodelay(True)
        stdscr.timeout(int(self.refresh_delay * 1000))

        # Colors
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_GREEN, -1)
        curses.init_pair(2, curses.COLOR_RED, -1)
        curses.init_pair(3, curses.COLOR_CYAN, -1)
        curses.init_pair(4, curses.COLOR_WHITE, curses.COLOR_BLUE)
        curses.init_pair(5, curses.COLOR_GREEN, -1)
        curses.init_pair(6, curses.COLOR_YELLOW, -1)
        curses.init_pair(7, curses.COLOR_MAGENTA, -1)

        # Initial data
        psutil.cpu_percent(percpu=True)
        self.refresh_data()

        running = True
        while running:
            self.refresh_data()
            self.draw(stdscr)
            try:
                ch = stdscr.getch()
                if ch != -1:
                    running = self.handle_key(stdscr, ch)
            except KeyboardInterrupt:
                break


def parse_args():
    parser = argparse.ArgumentParser(description='proctop - Terminal Process Manager')
    parser.add_argument('-u', '--user', type=str, default=None,
                        help='Filter by username')
    parser.add_argument('-s', '--sort-field', type=str, default='cpu',
                        choices=['cpu', 'mem', 'pid', 'time'],
                        help='Initial sort field (default: cpu)')
    parser.add_argument('-d', '--delay', type=float, default=2.0,
                        help='Refresh delay in seconds (default: 2.0)')
    return parser.parse_args()


def main():
    args = parse_args()
    app = ProcTopApp(args)
    try:
        curses.wrapper(app.run)
    except KeyboardInterrupt:
        pass
    print('proctop exited.')


if __name__ == '__main__':
    main()
