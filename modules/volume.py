#!/usr/bin/python3 -u
"""
Description: Pulse module refactored for unified state
Author: thnikk
"""
import weakref
import common as c
import pulsectl
import threading
import time
import gi
gi.require_version('Gtk', '4.0')
from gi.repository import Gtk, Gdk, GLib, GObject, Pango  # noqa


class Volume(c.BaseModule):
    SCHEMA = {
        'icons': {
            'type': 'dict',
            'default': {},
            'label': 'Custom Icons',
            'description': 'Custom icons to use for devices (name: icon)'
        },
        'group_programs': {
            'type': 'boolean',
            'default': False,
            'label': 'Group Application Streams',
            'description': (
                'Combine sink inputs from the same application binary '
                'into a single volume row'
            )
        }
    }

    @staticmethod
    def _sink_key(proplist):
        """Return the grouping key for a sink input proplist."""
        return (
            proplist.get('application.process.binary')
            or proplist.get('application.binary')
            or proplist.get('application.name')
            or 'Unknown Application'
        )

    def _group_programs(self, programs):
        """Collapse serialized sink inputs into per-binary groups."""
        groups = {}
        for program in programs:
            key = self._sink_key(program.get('proplist', {}))
            groups.setdefault(key, []).append(program)

        grouped = []
        for key, members in groups.items():
            proplists = [m.get('proplist', {}) for m in members]
            app_name = next(
                (p.get('application.name') for p in proplists
                 if p.get('application.name')),
                key)
            binary = next(
                (p.get('application.process.binary')
                 or p.get('application.binary') for p in proplists
                 if (p.get('application.process.binary')
                     or p.get('application.binary'))),
                None)
            grouped.append({
                'index': key,
                'name': binary or key,
                'description': app_name,
                'volume': (
                    sum(m.get('volume', 0) for m in members)
                    / len(members)),
                'mute': any(m.get('mute', False) for m in members),
                'proplist': proplists[0],
                'group': True,
                'group_key': key,
                'binary': binary,
                'members': [m['index'] for m in members],
                'stream_count': len(members),
            })
        grouped.sort(key=lambda g: min(g['members']))
        return grouped

    @staticmethod
    def _program_subtitle(device):
        """Return the subtitle for a grouped sink input row."""
        count = device.get('stream_count', 1)
        if count > 1:
            return f'{count} streams'
        return device.get('proplist', {}).get('media.name')

    def get_volume_data(self, pulse, blacklist=None):
        """ Get current pulse data """
        if blacklist is None:
            blacklist = {}
        try:
            default_sink = pulse.sink_default_get()
            default_source = pulse.source_default_get()
            sinks = pulse.sink_list()
            sources = pulse.source_list()
            sink_inputs = pulse.sink_input_list()

            # Filter blacklisted devices
            sink_bl = blacklist.get('sinks', [])
            source_bl = blacklist.get('sources', [])

            def is_allowed(device, blocklist):
                if not blocklist:
                    return True
                name = getattr(device, 'name', '') or ''
                desc = getattr(device, 'description', '') or ''
                return not any(b in name or b in desc for b in blocklist)

            sinks = [s for s in sinks if is_allowed(s, sink_bl)]
            sources = [s for s in sources if is_allowed(s, source_bl)]

            def serialize_device(d):
                # For programs (sink inputs), we often need to look at proplist
                # for a name
                name = getattr(d, 'name', None)
                description = getattr(d, 'description', None)
                proplist = dict(d.proplist) if hasattr(d, 'proplist') else {}

                if not description:
                    description = proplist.get(
                        'application.name',
                        proplist.get('media.name', name or 'Unknown'))
                if not name:
                    name = proplist.get(
                        'application.process.binary', description)

                return {
                    'index': d.index,
                    'name': name,
                    'description': description,
                    'volume': d.volume.value_flat,
                    'mute': bool(d.mute),
                    'proplist': proplist
                }

            programs = [serialize_device(s) for s in sink_inputs]
            if self.config.get('group_programs', False):
                programs = self._group_programs(programs)

            return {
                'default_sink': serialize_device(default_sink)
                if default_sink else None,
                'default_source': serialize_device(default_source)
                if default_source else None,
                'outputs': [serialize_device(s) for s in sinks],
                'inputs': [serialize_device(s) for s in sources],
                'programs': programs
            }
        except Exception as e:
            c.print_debug(f"Error fetching volume data: {e}", color='red')
            return None

    def run_worker(self):
        """ Background worker for volume """
        blacklist = self.config.get('blacklist', {})
        while True:
            try:
                with pulsectl.Pulse('pybar-volume-worker') as pulse:
                    def update():
                        try:
                            data = self.get_volume_data(pulse, blacklist)
                            if data:
                                c.state_manager.update(self.name, data)
                        except Exception as e:
                            c.print_debug(
                                f"Volume update failed: {e}", color='red')

                    # Initial update
                    update()

                    def event_callback(ev):
                        raise pulsectl.PulseLoopStop

                    pulse.event_mask_set('sink', 'sink_input', 'source')
                    pulse.event_callback_set(event_callback)

                    while True:
                        try:
                            # Use timeout to allow checking stop flag
                            pulse.event_listen(timeout=1)
                        except pulsectl.PulseLoopStop:
                            break
                        except Exception:
                            pass

                        # Check stop flag
                        import module
                        stop_event = module._worker_stop_flags.get(self.name)
                        if stop_event and stop_event.is_set():
                            break

                        update()
            except Exception as e:
                c.print_debug(f"Volume worker error: {e}", color='red')
                time.sleep(5)

    def handle_scroll(self, widget, dx, dy):
        """ Handle scroll on module """
        with pulsectl.Pulse('volume-action') as pulse:
            default = pulse.sink_default_get()
            if dy > 0:
                pulse.volume_change_all_chans(default, -0.01)
            elif dy < 0:
                if default.volume.value_flat < 1:
                    pulse.volume_change_all_chans(default, 0.01)
                else:
                    pulse.volume_set_all_chans(default, 1)

    def toggle_default_mute(self):
        """ Toggle default sink mute """
        with pulsectl.Pulse('volume-action') as pulse:
            default = pulse.sink_default_get()
            if default:
                pulse.mute(default, not default.mute)

    def cycle_output_device(self, blacklist=None):
        """ Cycle through output devices """
        if blacklist is None:
            blacklist = {}
        with pulsectl.Pulse('volume-action') as pulse:
            sinks = pulse.sink_list()
            if not sinks:
                return

            current = pulse.sink_default_get()
            if not current:
                return

            # Filter out monitors and blacklisted devices
            sink_bl = blacklist.get('sinks', [])
            valid_sinks = []
            for s in sinks:
                desc = getattr(s, 'description', '') or ''
                name = getattr(s, 'name', '') or ''
                if 'Monitor of' in desc:
                    continue
                if any(b in desc or b in name for b in sink_bl):
                    continue
                valid_sinks.append(s)

            if not valid_sinks:
                return

            # Find current index
            idx = -1
            for i, s in enumerate(valid_sinks):
                if s.name == current.name:
                    idx = i
                    break

            # Set next
            next_sink = valid_sinks[(idx + 1) % len(valid_sinks)]
            pulse.default_set(next_sink)

    def _find_sink_inputs(self, pulse, target):
        """Find sink inputs by index, or by group key for grouped rows."""
        try:
            sink_inputs = pulse.sink_input_list()
        except pulsectl.PulseError:
            return []
        if isinstance(target, str):
            return [
                s for s in sink_inputs
                if self._sink_key(dict(s.proplist)) == target
            ]
        return [s for s in sink_inputs if s.index == target]

    def toggle_mute(self, section, index, state):
        with pulsectl.Pulse('volume-action') as pulse:
            if section == 'Programs':
                for dev in self._find_sink_inputs(pulse, index):
                    pulse.mute(dev, state)
                return True

            dev = None
            if section == 'Outputs':
                dev = next((s for s in pulse.sink_list()
                           if s.index == index), None)
            elif section == 'Inputs':
                dev = next((s for s in pulse.source_list()
                           if s.index == index), None)

            if dev:
                pulse.mute(dev, state)
        return True

    def set_dev_volume(self, section, index, value):
        with pulsectl.Pulse('volume-action') as pulse:
            if section == 'Programs':
                for dev in self._find_sink_inputs(pulse, index):
                    pulse.volume_set_all_chans(dev, value / 100)
                return

            dev = None
            if section == 'Outputs':
                dev = next((s for s in pulse.sink_list()
                           if s.index == index), None)
            elif section == 'Inputs':
                dev = next((s for s in pulse.source_list()
                           if s.index == index), None)

            if dev:
                pulse.volume_set_all_chans(dev, value / 100)

    def set_default(self, section, name):
        with pulsectl.Pulse('volume-action') as pulse:
            if section == 'Outputs':
                sink = next(
                    (s for s in pulse.sink_list() if s.name == name), None)
                if sink:
                    pulse.default_set(sink)
            elif section == 'Inputs':
                source = next((s for s in pulse.source_list()
                              if s.name == name), None)
                if source:
                    pulse.default_set(source)

    def build_device_row(self, section, device, default_name=None):
        """Build a VolumeSliderRow for a single pulse device."""
        if device.get('group'):
            title = device.get('description') or str(device['index'])
            binary = device.get('binary')
            if binary and binary != title:
                title = f'{title} ({binary})'
            subtitle = self._program_subtitle(device)
        else:
            title = device.get('proplist', {}).get(
                'application.process.binary',
                device.get('description', 'Unknown'))
            subtitle = device.get('name')
        index = device['index']
        volume = round(device.get('volume', 0) * 100)
        is_muted = bool(device.get('mute', False))
        is_default = (
            default_name is not None
            and device.get('name') == default_name
        )

        # Only wire set_default_cb for sinks and sources, not programs
        if section in ('Outputs', 'Inputs'):
            def set_default_cb(idx, _sec=section, _name=device['name']):
                self.set_default(_sec, _name)
        else:
            set_default_cb = None

        row = c.VolumeSliderRow(
            title, subtitle, index, volume, is_muted,
            lambda idx, vol: self.set_dev_volume(section, idx, vol * 100),
            lambda idx, state: self.toggle_mute(section, idx, state),
            is_default=is_default,
            set_default_cb=set_default_cb,
        )
        return row

    def build_popover_content(self, widget, data):
        """ Build popover for volume """
        widget.popover_widgets = {'Outputs': {}, 'Inputs': {}, 'Programs': {}}
        # Store devices_box refs so update_ui can add/remove rows in place
        widget.popover_boxes = {'Outputs': None, 'Inputs': None,
                                'Programs': None}
        main_box = c.box('v', spacing=20, style='small-widget')
        main_box.append(c.label('Volume', style='heading'))

        content_box = c.box('v', spacing=20)

        default_sink_name = (
            data.get('default_sink') or {}
        ).get('name')
        default_source_name = (
            data.get('default_source') or {}
        ).get('name')

        sections = [
            ('Outputs', data.get('outputs', []), default_sink_name),
            ('Inputs', data.get('inputs', []), default_source_name),
            ('Programs', data.get('programs', []), None),
        ]

        for name, devices, default_name in sections:
            # Filter monitors from hardware sections
            if name != 'Programs':
                visible = [
                    d for d in devices
                    if 'Monitor of' not in d.get('description', '')
                ]
            else:
                visible = devices

            if not visible:
                continue

            section_box = c.box('v', spacing=10)
            section_box.append(c.label(name, style='title', ha='start'))
            devices_box = c.box('v', spacing=10)
            widget.popover_boxes[name] = devices_box

            for device in visible:
                row = self.build_device_row(name, device, default_name)
                widget.popover_widgets[name][device['index']] = row
                devices_box.append(row)

            vsgb = c.VScrollGradientBox(
                devices_box, gradient_size=60,
                bg_color="1c1f26",
                max_height=180)
            c.add_style(vsgb, "scroll")
            section_box.append(vsgb)
            content_box.append(section_box)

        main_box.append(content_box)
        return main_box

    def create_widget(self, bar):
        """ Create volume module widget """
        m = c.Module()
        m.set_position(bar.position)
        m.icons = self.config.get('icons', {})
        m.set_label('...')
        m.text.set_width_chars(5)
        m.set_icon('')
        c.add_style(m.icon, 'icon-volume')

        # Add scroll controller
        scroll_controller = Gtk.EventControllerScroll.new(
            Gtk.EventControllerScrollFlags.BOTH_AXES)
        scroll_controller.connect(
            'scroll', lambda _c, dx, dy: self.handle_scroll(m, dx, dy))
        m.add_controller(scroll_controller)

        # Add right-click for mute
        click_controller = Gtk.GestureClick.new()
        click_controller.set_button(3)  # Right click
        click_controller.connect(
            'released', lambda _c, _n, _x, _y: self.toggle_default_mute())
        m.add_controller(click_controller)

        # Add middle-click for cycling outputs
        middle_click_controller = Gtk.GestureClick.new()
        middle_click_controller.set_button(2)  # Middle click
        middle_click_controller.connect(
            'released', lambda _c, _n, _x, _y: self.cycle_output_device(
                self.config.get('blacklist', {})))
        m.add_controller(middle_click_controller)

        widget_ref = weakref.ref(m)

        def update_callback(data):
            widget = widget_ref()
            if widget is not None:
                self.update_ui(widget, data)

        sub_id = c.state_manager.subscribe(self.name, update_callback)
        m._subscriptions.append(sub_id)
        return m

    def update_ui(self, widget, data):
        """ Update volume UI """
        default = data.get('default_sink')
        widget.set_visible(True)
        if not default:
            widget.set_label('ERR')
            widget.set_icon('')
            return

        volume = round(default['volume'] * 100)
        widget.set_label(f'{volume}%')

        # Set icon
        if default['mute']:
            widget.set_icon('')
        else:
            found = False
            for name, icon in widget.icons.items():
                if name.lower() in default['name'].lower():
                    widget.set_icon(icon)
                    found = True
                    break
            if not found:
                widget.set_icon('')

        # Build the popover on first open; never replace it afterwards
        # to avoid dismissing an open popover
        if not widget.get_popover() or not hasattr(widget, 'popover_widgets'):
            widget.set_widget(self.build_popover_content(widget, data))
            return

        # Skip further processing if nothing relevant changed
        compare_data = data.copy()
        compare_data.pop('timestamp', None)
        if getattr(widget, 'last_popover_data', None) == compare_data:
            return
        widget.last_popover_data = compare_data

        default_sink_name = (data.get('default_sink') or {}).get('name')
        default_source_name = (
            data.get('default_source') or {}
        ).get('name')
        default_names = {
            'Outputs': default_sink_name,
            'Inputs': default_source_name,
            'Programs': None,
        }

        for section in ('Outputs', 'Inputs', 'Programs'):
            devices = data.get(section.lower(), [])
            # Filter monitors consistently with build_popover_content
            if section != 'Programs':
                visible = [
                    d for d in devices
                    if 'Monitor of' not in d.get('description', '')
                ]
            else:
                visible = devices

            rows = widget.popover_widgets[section]
            devices_box = widget.popover_boxes.get(section)
            new_ids = {d['index'] for d in visible}
            old_ids = set(rows.keys())

            # Remove rows for devices that have disappeared
            for idx in old_ids - new_ids:
                if devices_box is not None:
                    devices_box.remove(rows[idx])
                del rows[idx]

            # Add rows for devices that have appeared
            default_name = default_names[section]
            for d in visible:
                if d['index'] not in rows:
                    row = self.build_device_row(section, d, default_name)
                    rows[d['index']] = row
                    if devices_box is not None:
                        devices_box.append(row)

            # Update existing rows in place
            for d in visible:
                idx = d['index']
                if idx not in rows:
                    continue
                row = rows[idx]
                new_vol = round(d['volume'] * 100)
                if abs(row.adjustment.get_value() - new_vol) > 1:
                    row.set_volume_silent(new_vol)
                if row.is_muted != bool(d['mute']):
                    row.set_mute_silent(bool(d['mute']))
                if section == 'Programs' and d.get('group'):
                    new_subtitle = self._program_subtitle(d)
                    if row.subtitle_text != new_subtitle:
                        row.set_subtitle(new_subtitle)
                if section in ('Outputs', 'Inputs'):
                    row.set_is_default(
                        d.get('name') == default_names[section])


module_map = {
    'volume': Volume
}
