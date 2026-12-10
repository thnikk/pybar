#!/usr/bin/python3 -u
"""
Description: OpenCode Go subscription usage module
Author: thnikk
"""
import calendar
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
import requests
import common as c
import gi
gi.require_version('Gtk', '4.0')  # noqa


USAGE_URL = 'https://opencode.ai/zen/go/v1/usage'

WINDOWS = ('rolling', 'weekly', 'monthly')
WINDOW_LABELS = {
    'rolling': '5-Hour',
    'weekly': 'Weekly',
    'monthly': 'Monthly',
}

# Nominal window lengths, used to bound the local per-model aggregation
WINDOW_DURATIONS = {
    'rolling': timedelta(hours=5),
    'weekly': timedelta(days=7),
    'monthly': timedelta(days=30),
}

# Severity colors (rgb tuples) and CSS classes matching style.css
SEVERITY_COLORS = {
    'green': (0.639, 0.741, 0.549),   # #a3be8c
    'orange': (0.816, 0.530, 0.439),  # #d08770
    'red': (0.749, 0.380, 0.384),     # #bf616a
}
SEVERITY_CLASS = {
    'green': 'green-fg',
    'orange': 'orange-fg',
    'red': 'red-fg',
}

# Neutral color for the per-model bars (#8fa1be)
MODEL_BAR_COLOR = (0.561, 0.631, 0.745)

# Dim green for the pace segment while still under the elapsed pace
PACE_COLOR = (0.427, 0.541, 0.369)  # #6d8a5e


def opencode_auth_path():
    """Path to OpenCode's own auth.json (honors XDG_DATA_HOME)."""
    data_home = os.environ.get('XDG_DATA_HOME') or '~/.local/share'
    return os.path.expanduser(os.path.join(data_home, 'opencode', 'auth.json'))


def opencode_db_path():
    """Path to OpenCode's database (honors XDG_DATA_HOME)."""
    data_home = os.environ.get('XDG_DATA_HOME') or '~/.local/share'
    return os.path.expanduser(
        os.path.join(data_home, 'opencode', 'opencode.db'))


class OpenCodeUsage(c.BaseModule):
    DEFAULT_INTERVAL = 300
    EMPTY_IS_ERROR = False

    SCHEMA = {
        'interval': {
            'type': 'integer',
            'default': 300,
            'label': 'Update Interval',
            'description': 'Seconds between usage checks',
            'min': 60,
            'max': 3600
        },
        'api_key': {
            'type': 'string',
            'default': '',
            'label': 'API Key',
            'description': (
                'OpenCode Go API key. Leave empty to use the key '
                'stored by OpenCode itself (auth.json), the '
                'OPENCODE_API_KEY env var, or pybar credentials.'
            )
        },
        'display': {
            'type': 'choice',
            'default': 'monthly',
            'label': 'Window',
            'description': 'Usage window shown in the bar',
            'choices': ['monthly', 'weekly', 'rolling', 'worst']
        },
        'show_remaining': {
            'type': 'boolean',
            'default': False,
            'label': 'Show Remaining',
            'description': (
                'Show remaining percent instead of used percent'
            )
        },
        'pace': {
            'type': 'choice',
            'default': 'monthly',
            'label': 'Pace Segment',
            'description': (
                'Mark how much of the window has elapsed behind the '
                'usage bar (dim green when under pace, red when over)'
            ),
            'choices': ['monthly', 'all', 'off']
        },
        'format': {
            'type': 'string',
            'default': '{}%',
            'label': 'Format',
            'description': 'Bar label format, with {} as the percent'
        },
        'icon': {
            'type': 'string',
            'default': '\uf121',
            'label': 'Icon',
            'description': (
                'Icon shown before the text (set to empty string '
                'to hide)'
            )
        },
        'warn': {
            'type': 'integer',
            'default': 80,
            'label': 'Warn Threshold',
            'description': 'Percent at which the widget turns orange',
            'min': 0,
            'max': 100
        },
        'critical': {
            'type': 'integer',
            'default': 95,
            'label': 'Critical Threshold',
            'description': 'Percent at which the widget turns red',
            'min': 0,
            'max': 100
        },
        'per_model': {
            'type': 'boolean',
            'default': True,
            'label': 'Per-Model Usage',
            'description': (
                "Show per-model cost from OpenCode's local database "
                '(this machine only)'
            )
        },
        'models_shown': {
            'type': 'integer',
            'default': 5,
            'label': 'Models Shown',
            'description': 'How many models to list in the popover',
            'min': 1,
            'max': 15
        },
        'db_path': {
            'type': 'string',
            'default': '',
            'label': 'Database Path',
            'description': (
                'Override the OpenCode database path '
                '(default: ~/.local/share/opencode/opencode.db)'
            )
        }
    }

    @staticmethod
    def _key_from_pybar_credentials():
        """Look for an api key in pybar's credentials.json."""
        try:
            config_path = c.state_manager.get('config_path')
            if not config_path:
                return None
            import credentials as creds_mod
            creds = creds_mod.load(config_path)
        except Exception as e:
            c.print_debug(
                f'OpenCode usage: failed to load pybar '
                f'credentials: {e}', color='yellow')
            return None
        for name in ('opencode', 'opencode_go'):
            entry = creds.get(name)
            if isinstance(entry, str):
                return entry.strip()
            if isinstance(entry, dict):
                for key_name in ('api_key', 'key'):
                    if entry.get(key_name):
                        return str(entry[key_name]).strip()
        return None

    @staticmethod
    def _key_from_opencode_auth():
        """Read the key OpenCode itself uses from its auth.json."""
        path = opencode_auth_path()
        try:
            with open(path, 'r') as f:
                auth = json.load(f)
        except Exception:
            return None
        for name in ('opencode-go', 'opencode'):
            entry = auth.get(name) or {}
            if isinstance(entry, dict) and entry.get('key'):
                return str(entry['key']).strip()
        return None

    def _find_key(self):
        """Resolve the API key, config override first."""
        key = (self.config.get('api_key') or '').strip()
        if key:
            return key
        key = (os.environ.get('OPENCODE_API_KEY') or '').strip()
        if key:
            return key
        key = self._key_from_pybar_credentials()
        if key:
            return key
        return self._key_from_opencode_auth()

    def _get_session(self):
        """Reuse a single session to avoid accumulating connections."""
        if not hasattr(self, '_session') or self._session is None:
            self._session = requests.Session()
        return self._session

    def _icon(self):
        """Resolve the bar icon from config (defaults to the linux glyph)."""
        icon = self.config.get('icon')
        return '\uf121' if icon is None else icon

    def _db_path(self):
        """Resolve the OpenCode database path."""
        override = (self.config.get('db_path') or '').strip()
        if override:
            return os.path.expanduser(override)
        return opencode_db_path()

    def _window_start_ms(self, window, windows):
        """Epoch ms marking the start of a usage window."""
        duration = WINDOW_DURATIONS.get(window, WINDOW_DURATIONS['monthly'])
        resets_at = (windows.get(window) or {}).get('resets_at')
        if resets_at:
            try:
                end = datetime.fromisoformat(
                    str(resets_at).replace('Z', '+00:00'))
                return int((end - duration).timestamp() * 1000)
            except (ValueError, TypeError):
                pass
        return int((datetime.now(timezone.utc) - duration).timestamp() * 1000)

    @staticmethod
    def _parse_reset(resets_at):
        """Parse a resetsAt timestamp into an aware UTC datetime."""
        try:
            dt = datetime.fromisoformat(str(resets_at).replace('Z', '+00:00'))
        except (ValueError, TypeError):
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    @staticmethod
    def _month_start(end):
        """Start of the monthly period ending at `end`."""
        year, month = end.year, end.month - 1
        if month < 1:
            year -= 1
            month = 12
        day = min(end.day, calendar.monthrange(year, month)[1])
        return end.replace(year=year, month=month, day=day)

    def _window_elapsed(self, window, resets_at):
        """Percent (0-100) of the usage window that has elapsed."""
        end = self._parse_reset(resets_at)
        if end is None:
            return None
        if window == 'monthly':
            start = self._month_start(end)
        else:
            start = end - WINDOW_DURATIONS.get(
                window, WINDOW_DURATIONS['monthly'])
        span = (end - start).total_seconds()
        if span <= 0:
            return None
        elapsed = (datetime.now(timezone.utc) - start).total_seconds()
        return max(0.0, min(100.0, elapsed / span * 100))

    def _fetch_models(self, window, windows):
        """Aggregate per-model cost from OpenCode's local database."""
        path = self._db_path()
        if not os.path.exists(path):
            return []
        limit = max(1, int(self.config.get('models_shown', 5)))
        query = (
            "SELECT json_extract(model, '$.id') AS model, "
            "round(sum(cost), 4) AS cost, "
            "sum(tokens_input + tokens_output) AS tokens "
            "FROM session_v2 "
            "WHERE json_extract(model, '$.providerID') = 'opencode-go' "
            "AND time_updated >= ? "
            "GROUP BY model ORDER BY cost DESC LIMIT ?"
        )
        try:
            conn = sqlite3.connect(
                f'file:{path}?mode=ro', uri=True, timeout=2)
            try:
                rows = conn.execute(
                    query,
                    (self._window_start_ms(window, windows), limit)
                ).fetchall()
            finally:
                conn.close()
        except Exception as e:
            c.print_debug(
                f'OpenCode usage: local DB query failed: {e}',
                color='yellow')
            return []
        models = []
        for model, cost, tokens in rows:
            if not model:
                continue
            models.append({
                'model': str(model),
                'cost': float(cost or 0),
                'tokens': int(tokens or 0)
            })
        return models

    @staticmethod
    def _fmt_cost(cost):
        """Format a dollar amount compactly."""
        if cost < 0.01:
            return '<$0.01'
        return f'${cost:.2f}'

    def fetch_data(self):
        """Fetch OpenCode Go usage windows."""
        key = self._find_key()
        if not key:
            c.print_debug(
                'OpenCode usage: no API key found (config, '
                'OPENCODE_API_KEY, credentials.json, auth.json)',
                color='yellow')
            return {}

        try:
            session = self._get_session()
            with session.get(
                USAGE_URL,
                headers={
                    'Authorization': f'Bearer {key}',
                    'Accept': 'application/json'
                },
                timeout=5
            ) as resp:
                if resp.status_code == 200:
                    usage = (resp.json() or {}).get('usage') or {}
                elif resp.status_code == 401:
                    c.print_debug(
                        'OpenCode usage: invalid API key (401)',
                        color='yellow')
                    return {}
                elif resp.status_code == 403:
                    c.print_debug(
                        'OpenCode usage: key has no Go '
                        'subscription (403)', color='yellow')
                    return {}
                else:
                    c.print_debug(
                        f'OpenCode usage: HTTP {resp.status_code}',
                        color='red')
                    return {}
        except Exception as e:
            c.print_debug(
                f'OpenCode usage fetch failed: {e}', color='red')
            return {}

        windows = {}
        for name in WINDOWS:
            w = usage.get(name) or {}
            try:
                percent = max(0, min(100, int(w.get('percent', 0) or 0)))
            except (TypeError, ValueError):
                percent = 0
            windows[name] = {
                'percent': percent,
                'status': w.get('status') or 'ok',
                'resets_at': w.get('resetsAt') or '',
                'elapsed': self._window_elapsed(
                    name, w.get('resetsAt') or '')
            }

        selected = self.config.get('display', 'monthly')
        if selected == 'worst':
            percent = max(w['percent'] for w in windows.values())
        else:
            percent = windows.get(selected, {}).get('percent', 0)
        if self.config.get('show_remaining', False):
            percent = max(0, 100 - percent)

        icon = self._icon()
        fmt = self.config.get('format') or '{}%'
        try:
            text = fmt.format(percent)
        except Exception:
            text = f'{percent}%'

        if self.config.get('per_model', True):
            window = selected if selected in WINDOW_DURATIONS else 'monthly'
            models = self._fetch_models(window, windows)
        else:
            models = []

        return {
            'windows': windows,
            'worst': max(w['percent'] for w in windows.values()),
            'selected': selected,
            'percent': percent,
            'icon': icon,
            'text': text,
            'models': models
        }

    def _severity(self, percent):
        """Return the severity key for a used percent."""
        if percent >= self.config.get('critical', 95):
            return 'red'
        if percent >= self.config.get('warn', 80):
            return 'orange'
        return 'green'

    def _resets_in(self, resets_at):
        """Human friendly countdown to a usage window reset."""
        if not resets_at:
            return ''
        dt = self._parse_reset(resets_at)
        if dt is None:
            return ''
        delta = dt - datetime.now(timezone.utc)
        total_min = int(delta.total_seconds() // 60)
        if total_min <= 0:
            return 'resets soon'
        days, rem = divmod(total_min, 1440)
        hours, mins = divmod(rem, 60)
        if days:
            return f'resets in {days}d {hours}h'
        if hours:
            return f'resets in {hours}h {mins}m'
        return f'resets in {mins}m'

    def _bar_segments(self, name, percent, severity, win):
        """PillBar segments for a window, with an optional pace segment."""
        used = max(0, min(100, percent))
        used_segment = {
            'percent': used,
            'color': SEVERITY_COLORS[severity],
            'tooltip': f'{used}% used'
        }

        mode = self.config.get('pace', 'monthly')
        show = mode == 'all' or (mode == 'monthly' and name == 'monthly')
        elapsed = win.get('elapsed')
        if not show or elapsed is None:
            return [used_segment]

        elapsed = max(0.0, min(100.0, float(elapsed)))
        if elapsed <= 0 or abs(used - elapsed) < 0.5:
            return [used_segment]

        if used < elapsed:
            return [
                used_segment,
                {
                    'percent': elapsed - used,
                    'color': PACE_COLOR,
                    'tooltip': (
                        f'{elapsed:.0f}% of window elapsed · '
                        f'{elapsed - used:.0f}% under pace'
                    )
                }
            ]

        return [
            {
                'percent': elapsed,
                'color': SEVERITY_COLORS[severity],
                'tooltip': f'{elapsed:.0f}% of window elapsed'
            },
            {
                'percent': used - elapsed,
                'color': SEVERITY_COLORS['red'],
                'tooltip': (
                    f'{used - elapsed:.0f}% over pace · '
                    f'{elapsed:.0f}% of window elapsed'
                )
            }
        ]

    def build_popover(self, widget, data):
        """Build popover with a bar per usage window."""
        main_box = c.box('v', spacing=14, style='small-widget')
        main_box.append(c.label('OpenCode Go', style='heading'))

        body = c.box('v', spacing=10)

        selected = data.get('selected', 'monthly')
        summary = f'Bar shows {selected} usage'
        body.append(c.label(summary, style='gray', ha='start'))

        for name in WINDOWS:
            win = data['windows'].get(name, {})
            percent = win.get('percent', 0)
            status = win.get('status', 'ok')
            severity = self._severity(percent)

            row = c.box('v', spacing=4)

            head = c.box('h', spacing=10)
            head.append(
                c.label(WINDOW_LABELS[name], style='title',
                        he=True, ha='start'))
            text = f'{percent}%'
            if status != 'ok':
                text += ' (limited)'
                severity = 'red'
            head.append(
                c.label(text, style=SEVERITY_CLASS[severity],
                        he=True, ha='end'))
            row.append(head)

            bar = c.PillBar(height=10, radius=5)
            bar.set_hexpand(True)
            bar.update(self._bar_segments(name, percent, severity, win))
            row.append(bar)

            reset = self._resets_in(win.get('resets_at'))
            if reset:
                row.append(c.label(reset, style='gray', ha='start'))

            body.append(row)
            if name != WINDOWS[-1]:
                body.append(c.sep('h'))

        models = data.get('models') or []
        if models:
            body.append(c.sep('h'))
            body.append(c.label('By model', style='title', ha='start'))
            max_cost = max(
                (m.get('cost', 0) for m in models), default=0) or 1
            for model in models:
                cost = model.get('cost', 0)
                row = c.box('v', spacing=4)

                head = c.box('h', spacing=10)
                head.append(c.label(
                    model.get('model', ''), he=True, ha='start'))
                head.append(c.label(
                    self._fmt_cost(cost), style='gray',
                    he=True, ha='end'))
                row.append(head)

                bar = c.PillBar(height=8, radius=4)
                bar.set_hexpand(True)
                bar.update([{
                    'percent': max(0, min(100, int((cost / max_cost) * 100))),
                    'color': MODEL_BAR_COLOR
                }])
                row.append(bar)

                body.append(row)

        main_box.append(body)
        return main_box

    def update_ui(self, widget, data):
        if not data:
            widget.set_visible(False)
            return
        widget.set_icon(self._icon())
        widget.set_label(data.get('text', ''))
        widget.set_visible(bool(data.get('text')))
        widget.reset_style()
        if data.get('stale'):
            c.add_style(widget, 'stale')
        else:
            severity = self._severity(data.get('percent', 0))
            c.add_style(widget, SEVERITY_CLASS[severity])

        # Rebuild the popover only when the underlying data changes
        models = data.get('models') or []
        fingerprint = (
            data.get('selected'),
            data.get('worst'),
            tuple(
                (
                    w.get('percent'), w.get('status'), w.get('resets_at'),
                    None if w.get('elapsed') is None
                    else int(w['elapsed'])
                )
                for w in data['windows'].values()
            ),
            tuple(
                (m.get('model'), m.get('cost'), m.get('tokens'))
                for m in models
            )
        )
        if fingerprint == getattr(widget, '_opencode_fingerprint', None) \
                and widget.get_popover() is not None:
            return
        widget._opencode_fingerprint = fingerprint
        widget.set_widget(self.build_popover(widget, data))


module_map = {
    'opencode_usage': OpenCodeUsage
}

alias_map = {
    'opencode': OpenCodeUsage,
    'opencode_go': OpenCodeUsage,
    'opencode-usage': OpenCodeUsage,
    'opencode-go': OpenCodeUsage,
}