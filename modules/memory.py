#!/usr/bin/python3 -u
"""
Description: Memory module with grouping and colorized process breakdown
Author: thnikk
"""
import glob
import os
import time

import common as c
import psutil
import gi
gi.require_version('Gtk', '4.0')
from gi.repository import Gtk  # noqa


class MemoryBar(c.PillBar):
    """ Custom drawing area for memory usage breakdown """

    def __init__(self, height=12, radius=6):
        super().__init__(height=height, radius=radius, wrap_width=40, hover_delay=0)
        self.set_has_tooltip(False)

    def update(self, percent, procs=None, proc_percent=None,
               unaccounted_text=None):
        procs = procs or []
        segments = []

        # 1. Add process segments
        for p in procs:
            if 'rgb' in p:
                tooltip = p.get('cmd', p.get('name', ''))
                if len(tooltip) > 300:
                    tooltip = tooltip[:297] + "..."
                segments.append({
                    'percent': p['percent'],
                    'color': p['rgb'],
                    'tooltip': tooltip
                })

        # 2. Add remaining used memory
        top_percent = sum(p['percent'] for p in procs)

        if proc_percent is not None:
            # Calculate other processes (all processes - top processes)
            other_proc_percent = max(0, proc_percent - top_percent)

            # Calculate available space in the bar (total used - top processes)
            available_percent = max(0, percent - top_percent)

            # Determine how much of "Other Processes" fits
            visible_other = min(available_percent, other_proc_percent)

            # The rest is "Unaccounted"
            visible_unaccounted = max(0, available_percent - visible_other)

            if visible_other > 0:
                segments.append({
                    'percent': visible_other,
                    'color': (1.0, 1.0, 1.0),
                    'tooltip': "Other Processes"
                })

            if visible_unaccounted > 0:
                segments.append({
                    'percent': visible_unaccounted,
                    'color': (0.5, 0.5, 0.5),
                    'tooltip': unaccounted_text or "Unaccounted"
                })
        else:
            # Fallback for swap or if proc_percent is missing
            other_percent = max(0, percent - top_percent)
            if other_percent > 0:
                segments.append({
                    'percent': other_percent,
                    'color': (1.0, 1.0, 1.0),
                    'tooltip': "Other Processes"
                })

        super().update(segments)


class Memory(c.BaseModule):
    DEFAULT_INTERVAL = 5
    # Re-read PSS at most this often while a popover is open. Reading
    # smaps for every process is comparatively costly.
    PSS_REFRESH_INTERVAL = 15
    # Number of groups displayed in the popover.
    TOP_COUNT = 10
    # Groups ranked by RSS that are measured with PSS before re-ranking.
    # PSS can only shrink a group, so the real top list is among these.
    PSS_CANDIDATES = 25
    # Categories smaller than this are left out of the unaccounted tooltip.
    BREAKDOWN_MIN = 64 * 1024 ** 2
    # Largest tmpfs mounts shown individually before the rest are summed.
    TMPFS_ITEMS = 3
    SCHEMA = {
        'interval': {
            'type': 'integer',
            'default': 5,
            'label': 'Update Interval',
            'description': 'How often to update memory stats (seconds)',
            'min': 1,
            'max': 60
        },
        'group_processes': {
            'type': 'boolean',
            'default': True,
            'label': 'Group Processes',
            'description': (
                'Group child process memory into parent processes. Uses PSS '
                'so shared pages from forked workers are not counted twice.'
            )
        },
        'colorize_processes': {
            'type': 'boolean',
            'default': True,
            'label': 'Colorize Processes',
            'description': 'Show color breakdown for top processes'
        },
        'show_kill_button': {
            'type': 'boolean',
            'default': False,
            'label': 'Show Kill Button',
            'description': 'Show a button to terminate top processes'
        },
        'show_unaccounted': {
            'type': 'boolean',
            'default': True,
            'label': 'Show Unaccounted',
            'description': 'Show separate section for unaccounted memory'
        }
    }

    COLORS = [
        '#f28fad', '#f8bd96', '#fae3b0', '#abe9b3', '#89dceb',
        '#89b4fa', '#b4befe', '#cba6f7', '#f5c2e7', '#f2cdcd'
    ]

    def __init__(self, name, config):
        super().__init__(name, config)
        # Popovers currently mapped to the screen (tracked on the GTK
        # thread, read by the worker thread).
        self._open_popovers = set()
        # pid/create_time -> PSS in bytes, retained between refreshes so
        # the worker does not parse smaps every interval.
        self._pss_cache = {}
        self._pss_refreshed_at = 0.0
        # Summed PSS of every process, used for the unaccounted slice.
        self._total_pss = None
        # Latest system breakdown text, shown when hovering the bar item.
        self._breakdown_text = ''

    @staticmethod
    def _read_pss(pid):
        """Return resident PSS for a PID in bytes, or None if unavailable."""
        try:
            with open(f'/proc/{pid}/smaps_rollup', 'r') as f:
                for line in f:
                    if line.startswith('Pss:'):
                        return int(line.split()[1]) * 1024
        except (OSError, ValueError):
            pass
        # Fallback for kernels without smaps_rollup (or restricted /proc).
        try:
            return psutil.Process(pid).memory_full_info().pss
        except psutil.Error:
            return None

    @staticmethod
    def _read_meminfo():
        """ Read /proc/meminfo into a dict of byte values """
        values = {}
        try:
            with open('/proc/meminfo', 'r') as f:
                for line in f:
                    parts = line.split()
                    if len(parts) < 2:
                        continue
                    values[parts[0].rstrip(':')] = int(parts[1]) * 1024
        except (OSError, ValueError):
            pass
        return values

    @staticmethod
    def _tmpfs_usage():
        """ Return (mount point, used bytes) for mounted tmpfs filesystems """
        mounts = []
        try:
            with open('/proc/mounts', 'r') as f:
                lines = f.readlines()
        except OSError:
            return mounts

        for line in lines:
            parts = line.split()
            if len(parts) < 3 or parts[2] != 'tmpfs':
                continue
            mount = parts[1].replace('\\040', ' ')
            try:
                stat = os.statvfs(mount)
            except OSError:
                continue
            used = (stat.f_blocks - stat.f_bfree) * stat.f_frsize
            if used > 0:
                mounts.append((mount, used))
        return mounts

    @staticmethod
    def _format_bytes(value):
        """ Format a byte count for display """
        if value >= 1024 ** 3:
            return f"{value / (1024 ** 3):.1f} GB"
        return f"{value / (1024 ** 2):.0f} MB"

    def _system_breakdown(self, meminfo):
        """ List known system memory users not attributed to processes """
        items = []

        def add(label, value):
            if value >= self.BREAKDOWN_MIN:
                items.append({'label': label, 'bytes': int(value)})

        # Compressed swap: zram reports its footprint in mm_stat while
        # zswap reports its compressed size directly in meminfo.
        zram = 0
        for path in glob.glob('/sys/block/zram*/mm_stat'):
            try:
                with open(path, 'r') as f:
                    zram += int(f.read().split()[2])
            except (OSError, ValueError, IndexError):
                continue
        if zram:
            add('zram (compressed swap)', zram)
        else:
            add('zswap', meminfo.get('Zswap', 0))

        # Show the largest tmpfs mounts separately, then the remainder.
        mounts = sorted(
            self._tmpfs_usage(), key=lambda item: item[1], reverse=True)
        shown = 0
        rest = 0
        for mount, used in mounts:
            if shown < self.TMPFS_ITEMS and used >= self.BREAKDOWN_MIN:
                add(f'tmpfs {mount}', used)
                shown += 1
            else:
                rest += used
        add('other tmpfs', rest)

        add('GPU driver (RAM)',
            meminfo.get('GPUActive', 0) + meminfo.get('GPUReclaim', 0))
        add('slab (unreclaimable)', meminfo.get('SUnreclaim', 0))
        add('page tables',
            meminfo.get('PageTables', 0) + meminfo.get('SecPageTables', 0))
        add('kernel stacks', meminfo.get('KernelStack', 0))
        items.sort(key=lambda item: item['bytes'], reverse=True)
        return items

    def _build_breakdown_text(self, items):
        """ Build the hover text describing the unaccounted slice """
        lines = ["Not attributed to processes (approx.):"]
        lines.extend(
            f"{item['label']}: {self._format_bytes(item['bytes'])}"
            for item in items
        )
        return "\n".join(lines)

    @staticmethod
    def _build_cmd(root):
        """ Build a full command line from a process info dict """
        cmdline = root.get('cmdline') or []
        if cmdline:
            exe_path = root.get('exe') or cmdline[0]
            args = cmdline[1:] if len(cmdline) > 1 else []
            return f"{exe_path} {' '.join(args)}".strip()
        return root.get('exe') or root['name']

    def _group_processes(self, all_procs):
        """ Fold child processes into the root of their process tree """
        repr_cache = {}

        def get_repr(pid, depth=0):
            if pid in repr_cache:
                return repr_cache[pid]
            if depth > 10:
                return pid
            curr = all_procs.get(pid)
            if not curr:
                return pid
            ppid = curr['ppid']
            parent = all_procs.get(ppid)
            if not parent or ppid <= 1:
                return pid

            shared_exe = (curr['exe'] and parent['exe'] and
                          curr['exe'] == parent['exe'])
            name_in_cmd = (parent['name'].lower() in
                           curr['cmd'].lower())
            if shared_exe or name_in_cmd:
                res = get_repr(ppid, depth + 1)
                repr_cache[pid] = res
                return res
            repr_cache[pid] = pid
            return pid

        aggregates = {}
        for pid, info in all_procs.items():
            r_pid = get_repr(pid)
            if r_pid not in aggregates:
                root = all_procs.get(r_pid, info)
                aggregates[r_pid] = {
                    'pid': r_pid,
                    'name': root['name'],
                    'cmd': self._build_cmd(root),
                    'rss': 0,
                    'members': []
                }
            aggregates[r_pid]['rss'] += info['rss']
            aggregates[r_pid]['members'].append(
                (pid, info.get('create_time')))
        return list(aggregates.values())

    def _sweep_pss(self, all_procs):
        """ Measure every process, returning (cache, total PSS) """
        cache = {}
        total = 0
        for pid, info in all_procs.items():
            pss = self._read_pss(pid)
            if pss is None:
                # Restricted processes and kernel threads fall back to
                # RSS (usually 0) so their memory still counts.
                pss = info.get('rss') or 0
            cache[(pid, info.get('create_time'))] = pss
            total += pss
        return cache, total

    def _apply_pss(self, aggregates, all_procs):
        """
        Measure PSS for candidate groups, then return the top groups.

        RSS is only used to pick the candidate set because ranking by RSS
        overstates groups whose children share pages. PSS splits each
        shared page between its owners, so it is the realistic resident
        total, and since PSS <= RSS the displayed top list is always
        within the RSS-ranked candidates.

        The full sweep needed for the unaccounted total is comparatively
        expensive (a fraction of a second on a busy desktop), so it only
        runs while a popover is open, at most every PSS_REFRESH_INTERVAL.
        """
        now = time.monotonic()
        refresh = (
            bool(self._open_popovers) and
            now - self._pss_refreshed_at >= self.PSS_REFRESH_INTERVAL
        )
        if refresh:
            self._pss_refreshed_at = now

        candidates = sorted(
            aggregates, key=lambda g: g['rss'], reverse=True
        )[:self.PSS_CANDIDATES]

        if refresh or self._total_pss is None:
            self._pss_cache, self._total_pss = self._sweep_pss(all_procs)
        cache = self._pss_cache

        for group in candidates:
            total = 0
            for pid, create_time in group['members']:
                key = (pid, create_time)
                pss = cache.get(key)
                if pss is None:
                    pss = self._read_pss(pid)
                    if pss is not None:
                        cache[key] = pss
                if pss is None:
                    # Exited or restricted member: fall back to RSS for
                    # this member only, not the whole group.
                    info = all_procs.get(pid)
                    pss = info.get('rss', 0) if info else 0
                total += pss
            group['pss'] = total

        # Drop entries for processes that no longer exist so the cache
        # cannot grow without bound while the popover is closed.
        live = {
            (pid, info.get('create_time'))
            for pid, info in all_procs.items()
        }
        if any(key not in live for key in cache):
            self._pss_cache = {
                key: value for key, value in cache.items()
                if key in live
            }

        candidates.sort(key=lambda g: g['pss'], reverse=True)
        return candidates[:self.TOP_COUNT]

    def fetch_data(self):
        """ Get memory usage """
        mem = psutil.virtual_memory()
        swap = psutil.swap_memory()

        total = round(mem.total / (1024.0 ** 3), 1)
        used = round(mem.used / (1024.0 ** 3), 1)
        total_bytes = mem.total

        total_swap = round(swap.total / (1024.0 ** 3), 1)
        used_swap = round(swap.used / (1024.0 ** 3), 1)

        procs = []
        proc_percent = None
        try:
            all_procs = {}
            for p in psutil.process_iter(
                    ['name', 'ppid', 'exe', 'cmdline', 'memory_info',
                     'create_time']):
                try:
                    info = p.info
                    info['pid'] = p.pid
                    info['rss'] = (info['memory_info'].rss
                                   if info['memory_info'] else 0)
                    info['cmd'] = " ".join(info['cmdline'] or [])
                    all_procs[p.pid] = info
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue

            if self.config.get('group_processes', True):
                aggregates = self._group_processes(all_procs)
            else:
                aggregates = [{
                    'pid': pid,
                    'name': info['name'],
                    'cmd': info['cmd'] or info['name'],
                    'rss': info['rss'],
                    'members': [(pid, info.get('create_time'))]
                } for pid, info in all_procs.items()]

            top_items = self._apply_pss(aggregates, all_procs)

            if self._total_pss is not None:
                proc_percent = (self._total_pss / total_bytes) * 100

            for i, g in enumerate(top_items):
                mem_bytes = g.get('pss', g['rss'])
                mem_str = self._format_bytes(mem_bytes)

                proc_data = {
                    "pid": g['pid'],
                    "name": g['name'],
                    "cmd": g['cmd'],
                    "mem": mem_str,
                    "percent": (mem_bytes / total_bytes) * 100
                }

                if self.config.get('colorize_processes', True):
                    color_hex = self.COLORS[i % len(self.COLORS)]
                    proc_data["color"] = color_hex
                    h = color_hex.lstrip('#')
                    proc_data["rgb"] = tuple(
                        int(h[j:j+2], 16)/255.0 for j in (0, 2, 4))

                procs.append(proc_data)

        except Exception as e:
            c.print_debug(f"Failed to fetch processes: {e}", self.name)

        # Clear psutil's internal process cache (_pmap). Without this,
        # psutil retains a Process object for every pid seen since startup,
        # which accumulates ~2 MB/min of Python heap over time.
        psutil.process_iter.cache_clear()

        system_breakdown = self._system_breakdown(self._read_meminfo())
        unaccounted_text = self._build_breakdown_text(system_breakdown)

        return {
            "total": total,
            "used": used,
            "percent": mem.percent,
            "proc_percent": proc_percent,
            "swap_total": total_swap,
            "swap_used": used_swap,
            "swap_percent": swap.percent,
            "text": f"{round(used)}",
            "procs": procs,
            "system_breakdown": system_breakdown,
            "unaccounted_text": unaccounted_text
        }

    def _on_kill_btn_clicked(self, btn):
        """ Handler for the kill button """
        pid = getattr(btn, '_target_pid', None)
        if not pid:
            return

        # Turn button grey and show spinner
        btn.set_sensitive(False)
        spinner = Gtk.Spinner()
        spinner.start()
        btn.set_child(spinner)

        def run_pkexec(p_id):
            import subprocess
            try:
                subprocess.run(
                    ['pkexec', 'kill', '-15', str(p_id)], check=True)
                c.print_debug(
                    f"Terminated process {p_id} with pkexec", self.name)
            except Exception as e:
                c.print_debug(f"pkexec kill failed: {e}", self.name)

        try:
            p = psutil.Process(pid)
            p.terminate()
            c.print_debug(f"Terminated process {pid}", self.name)
        except psutil.AccessDenied:
            import threading
            c.print_debug(
                f"Access denied for {pid}, prompting for root", self.name)
            threading.Thread(
                target=run_pkexec, args=(pid,), daemon=True).start()
        except Exception as e:
            c.print_debug(f"Failed to kill process {pid}: {e}", self.name)

    def _on_row_enter(self, controller, x, y, data):
        """ Show kill button on hover """
        row, revealer = data
        if self.config.get("show_kill_button", False):
            row.add_css_class("hovered")
            revealer.set_reveal_child(True)

    def _on_row_leave(self, controller, data):
        """ Hide kill button when not hovering """
        row, revealer = data
        row.remove_css_class("hovered")
        revealer.set_reveal_child(False)

    def build_popover(self, widget, data):
        """ Build popover for memory """
        widget.popover_widgets = {}
        main_box = c.box('v', spacing=20, style='small-widget')
        main_box.append(c.label('Memory', style='heading'))

        usage_section = c.box('v', spacing=10)
        usage_section.append(c.label('Usage', style='title', ha='start'))

        usage_box = c.box('v', style='box')

        # RAM row
        ram_row = c.box('v', spacing=5, style='inner-box')
        ram_top = c.box('h')
        ram_top.append(c.label('RAM'))
        ram_val = c.label(
            f"{data['used']}GB / {data['total']}GB", ha='end', he=True)
        ram_top.append(ram_val)
        ram_row.append(ram_top)

        ram_bar = MemoryBar()
        show_unaccounted = self.config.get('show_unaccounted', True)
        proc_percent = (data.get('proc_percent')
                        if show_unaccounted else None)
        ram_bar.update(data['percent'], data.get('procs', []), proc_percent,
                       data.get('unaccounted_text'))
        ram_row.append(ram_bar)
        widget.popover_widgets['ram_bar'] = ram_bar

        usage_box.append(ram_row)
        usage_box.append(c.sep('h'))

        # Swap row
        swap_row = c.box('v', spacing=5, style='inner-box')
        swap_top = c.box('h')
        swap_top.append(c.label('Swap'))
        swap_val = c.label(
            f"{data['swap_used']}GB / {data['swap_total']}GB",
            ha='end', he=True)
        swap_top.append(swap_val)
        swap_row.append(swap_top)

        swap_bar = MemoryBar()
        swap_bar.update(data['swap_percent'])
        swap_row.append(swap_bar)
        widget.popover_widgets['swap_bar'] = swap_bar

        usage_box.append(swap_row)

        usage_section.append(usage_box)
        main_box.append(usage_section)

        # Processes section
        proc_section = c.box('v', spacing=10)
        proc_section.append(
            c.label('Top Processes', style='title', ha='start'))

        proc_list = c.box('v')

        for i in range(10):
            row = c.box('h', style='p-row')

            # Info side
            info = c.box('h', spacing=10, style='inner-box')
            info.set_hexpand(True)

            # Indicator (Pill shape)
            ind = Gtk.Box()
            ind.set_size_request(6, 16)
            ind.set_visible(False)
            ind._provider = Gtk.CssProvider()
            ind.get_style_context().add_provider(
                ind._provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
            info.append(ind)

            # Name
            name = c.label("name", ha='start', length=12)
            name.set_width_chars(12)
            name.set_max_width_chars(12)
            name.set_ellipsize(c.Pango.EllipsizeMode.END)
            name.set_xalign(0)
            info.append(name)

            # Command
            cmd = c.label("cmd", ha='start', he=True, length=20)
            cmd.set_xalign(0)
            info.append(cmd)

            # Memory
            mem = c.label("mem", ha='end')
            mem.get_style_context().add_class('dim-label')
            info.append(mem)

            row.append(info)

            # Action side (Swipe)
            rev = Gtk.Revealer()
            rev.set_transition_type(Gtk.RevealerTransitionType.SLIDE_LEFT)
            rev.set_transition_duration(250)
            rev.set_valign(Gtk.Align.FILL)

            action_box = c.box('h', style='p-action')
            action_box.set_valign(Gtk.Align.FILL)

            p_sep = c.sep('v', style='p-sep')
            p_sep.set_valign(Gtk.Align.FILL)
            action_box.append(p_sep)

            kill_btn = c.button('', style='kill-btn')
            kill_btn.set_valign(Gtk.Align.FILL)
            kill_btn.connect('clicked', self._on_kill_btn_clicked)
            action_box.append(kill_btn)

            rev.set_child(action_box)
            row.append(rev)

            # Hover controller
            motion = Gtk.EventControllerMotion.new()
            motion.connect("enter", self._on_row_enter, (row, rev))
            motion.connect("leave", self._on_row_leave, (row, rev))
            row.add_controller(motion)

            proc_list.append(row)
            if i < 9:
                proc_list.append(c.sep('h'))

            widget.popover_widgets[f'p_row_{i}'] = row
            widget.popover_widgets[f'p_info_{i}'] = info
            widget.popover_widgets[f'p_ind_{i}'] = ind
            widget.popover_widgets[f'p_name_{i}'] = name
            widget.popover_widgets[f'p_cmd_{i}'] = cmd
            widget.popover_widgets[f'p_mem_{i}'] = mem
            widget.popover_widgets[f'p_rev_{i}'] = rev
            widget.popover_widgets[f'p_kill_{i}'] = kill_btn

        vsgb = c.VScrollGradientBox(proc_list, height=250, width=400)
        c.add_style(vsgb, 'box')
        proc_section.append(vsgb)
        main_box.append(proc_section)

        widget.popover_widgets.update({
            'ram_val': ram_val,
            'swap_val': swap_val
        })
        return main_box

    def _on_popover_map(self, popover):
        """Refresh process stats with PSS while the popover is visible."""
        # The bar-item hover text and the popover would otherwise overlap.
        parent = popover.get_parent()
        hover = getattr(parent, '_hover_popover', None)
        if hover:
            hover.popdown()
        self._open_popovers.add(popover)
        # Force a fresh PSS pass on open regardless of the refresh throttle.
        self._pss_refreshed_at = 0.0
        import module
        module.force_update(self.name)

    def _on_popover_unmap(self, popover):
        """Stop refreshing PSS once the popover is hidden."""
        self._open_popovers.discard(popover)

    def create_widget(self, bar):
        # Use base class create_widget to benefit from weakref-protected subscription
        m = super().create_widget(bar)
        m.set_icon('')
        # Show the unaccounted breakdown on hover, without requiring the
        # popover to be open first.
        c.set_hover_popover(
            m, lambda: self._breakdown_text, delay=400, wrap_width=40)
        return m

    def update_ui(self, widget, data):
        if not data:
            return
        widget.set_label(data.get('text', ''))
        self._breakdown_text = data.get('unaccounted_text', '')

        compare_data = data.copy()
        compare_data.pop('timestamp', None)
        if (widget.get_popover() and
                getattr(widget, 'last_popover_data', None) == compare_data):
            return
        widget.last_popover_data = compare_data

        if not widget.get_popover():
            widget.set_widget(self.build_popover(widget, data))
            popover = widget.get_popover()
            if popover:
                popover.connect('map', self._on_popover_map)
                popover.connect('unmap', self._on_popover_unmap)
                popover.connect('destroy', self._on_popover_unmap)

        if hasattr(widget, 'popover_widgets'):
            pw = widget.popover_widgets
            pw['ram_val'].set_text(f"{data['used']}GB / {data['total']}GB")
            if 'ram_bar' in pw:
                show_unaccounted = self.config.get('show_unaccounted', True)
                proc_percent = data.get(
                    'proc_percent') if show_unaccounted else None
                pw['ram_bar'].update(
                    data['percent'], data.get('procs', []), proc_percent,
                    data.get('unaccounted_text'))

            pw['swap_val'].set_text(
                f"{data['swap_used']}GB / {data['total_swap'] if 'total_swap' in data else data['swap_total']}GB")
            if 'swap_bar' in pw:
                pw['swap_bar'].update(data['swap_percent'])

            procs = data.get('procs', [])
            show_kill = self.config.get('show_kill_button', False)

            for i in range(10):
                if i < len(procs):
                    p = procs[i]
                    pw[f'p_name_{i}'].set_text(p['name'])
                    cmd_text = p['cmd']
                    if len(cmd_text) > 300:
                        cmd_text = cmd_text[:297] + "..."
                    pw[f'p_cmd_{i}'].set_text(cmd_text)
                    pw[f'p_mem_{i}'].set_text(p['mem'])

                    ind = pw[f'p_ind_{i}']
                    if 'color' in p:
                        css = f"box {{ background-color: {p['color']}; border-radius: 999px; }}"
                        ind._provider.load_from_data(css.encode())
                        ind.set_visible(True)
                    else:
                        ind.set_visible(False)

                    kill_btn = pw[f'p_kill_{i}']
                    if show_kill:
                        kill_btn._target_pid = p['pid']
                        if not kill_btn.get_sensitive():
                            kill_btn.set_sensitive(True)
                            kill_btn.set_label('')

                    pw[f'p_row_{i}'].set_visible(True)
                else:
                    pw[f'p_row_{i}'].set_visible(False)


module_map = {'memory': Memory}
