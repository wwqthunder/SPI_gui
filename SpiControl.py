"""SPI Control: a register-array GUI for Okada Lab's SPI chips (NI USB-8452 and Pico W links).

    python SpiControl.py [profile.json | old table .csv/.xlsx/.xlsm]

Layers: spi_model (profiles, values, operations; no Qt), spi_links (NI / Pico / simulator),
spi_widgets + spi_panels (GUI).  The old GuiMain.py is untouched.
"""
import os
import sys
import threading
import traceback

from PyQt5 import QtCore, QtGui, QtWidgets
from PyQt5.QtCore import Qt

import spi_model as m
from spi_links import LinkError, LinkSet
from spi_worker import IoRunner
from spi_panels import (AddRegistersDialog, LayoutInspector, LinksPanel, PickPanel, ProfileDialog, RegisterInspector,
                        Rail, WatchInspector, RegisterGroupDialog, RegisterGroupInspector, button, hbox, label)
from spi_widgets import QSS, AutoWriteButton, BitsMap, LinksButton, TileGrid, dot_icon, set_prop

HERE = os.path.dirname(os.path.abspath(__file__))
FILE_FILTER = 'Profiles and old tables (*.json *.csv *.xlsx *.xls *.xlsm);;All files (*)'


class InputBlocker(QtCore.QObject):
    """While a transfer runs, swallow clicks, keys and shortcuts aimed at the window.

    Disabling the widgets instead would grey everything out on every auto-write click and
    drop the keyboard focus.  The status bar (Stop after transfer) stays usable.
    Releases pass: a button pressed before the transfer must see its release, or a held
    [+] keeps repeating.  A click it completes is ignored by run() and _submit() while busy.
    """
    INPUT = {QtCore.QEvent.MouseButtonPress, QtCore.QEvent.MouseButtonDblClick,
             QtCore.QEvent.KeyPress, QtCore.QEvent.ContextMenu}

    def __init__(self, *roots):
        super().__init__()
        self.roots = roots

    def eventFilter(self, obj, e):
        t = e.type()
        if t == QtCore.QEvent.Shortcut:
            return True
        if t in self.INPUT and isinstance(obj, QtWidgets.QWidget):
            return any(r is obj or r.isAncestorOf(obj) for r in self.roots)
        return False


class MainWindow(QtWidgets.QMainWindow):
    update_checked = QtCore.pyqtSignal(bool, bool)      # newer release found, silent check
    update_finished = QtCore.pyqtSignal(bool)

    def __init__(self, path=None):
        super().__init__()
        self.editing = False                # Edit layout mode
        self._find = ('', 0)                # last search text and which match it showed
        self._updating = False
        ini = os.environ.get('SPICONTROL_INI')          # tests keep their settings out of the registry
        self.settings = (QtCore.QSettings(ini, QtCore.QSettings.IniFormat) if ini
                         else QtCore.QSettings('OkadaLab', 'SPIControl'))
        self.links = LinkSet(simulate=self.settings.value('simulate', False, type=bool),
                             clock_khz=self.settings.value('clock_khz', 1000, type=int),
                             voltage=float(self.settings.value('voltage', 2.5)))
        self.s = m.Session(self.links)
        self._closing = False
        self._closed = False
        self.runner = None
        self._insp_key = None
        self._busy_shown = False
        self._busy_timer = QtCore.QTimer(self, singleShot=True, interval=300, timeout=self._show_busy)
        self._build()
        self.blocker = InputBlocker(self.centralWidget(), self.menuBar(), self.links_panel)
        self.s.subscribe(self.on_change)
        start = path or self.settings.value('last_path', '', type=str)
        if not (start and os.path.exists(start) and self.open_path(start, quiet=not path)):
            self.s.load(m.blank_profile(), status='New profile · 64 registers · connect a link and press Read all')
        self.runner = IoRunner(self)
        self.runner.finished.connect(self._job_done)
        QtWidgets.QApplication.instance().aboutToQuit.connect(self.runner.application_quitting)
        self.update_checked.connect(self._update_checked)
        self.update_finished.connect(self._update_finished)

    # ------------------------------------------------------------ layout
    def _build(self):
        self.setWindowTitle('SPI Control')
        central = QtWidgets.QWidget()
        central.setObjectName('Body')
        root = QtWidgets.QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        self.setCentralWidget(central)

        # header: links, auto-write, read / write everything
        header = self.header = QtWidgets.QFrame()
        header.setObjectName('Header')
        header.setFixedHeight(64)
        hl = QtWidgets.QHBoxLayout(header)
        hl.setContentsMargins(18, 0, 18, 0)
        hl.setSpacing(10)
        title = label('SPI Control')
        title.setStyleSheet('font-size:12pt; font-weight:600;')
        hl.addWidget(title)
        hl.addSpacing(12)
        self.ni_status = label('NI USB-8452 · NOT CONNECTED')
        self.ni_status.setObjectName('NiStatus')
        hl.addWidget(self.ni_status)
        self.ni_connect_btn = button('Connect NI', lambda: self.toggle_link(self.links.get('ni')))
        hl.addWidget(self.ni_connect_btn)
        self.links_btn = LinksButton(self.links)
        self.links_btn.setToolTip('Links: connect the NI adapter or Pico W boards')
        self.links_btn.clicked.connect(self.show_links)
        hl.addWidget(self.links_btn)
        hl.addStretch(1)
        self.auto_btn = AutoWriteButton()
        self.auto_btn.clicked.connect(lambda: self.s.set_auto(self.auto_btn.isChecked()))
        self.read_all_btn = button('Read all', lambda: self.run(self.s.read_all))
        self.discard_btn = button('Discard', lambda: self.s.discard(), tip='Drop unsent changes')
        self.write_btn = button('Write', lambda: self.run(self.s.write_all))
        self.write_btn.setObjectName('WriteBtn')
        for b in (self.auto_btn, self.read_all_btn, self.discard_btn, self.write_btn):
            hl.addWidget(b)
        root.addWidget(header)

        # sub bar: profile, chip tabs, view toggle
        sub = QtWidgets.QFrame()
        sub.setObjectName('SubBar')
        sub.setFixedHeight(50)
        sl = QtWidgets.QHBoxLayout(sub)
        sl.setContentsMargins(16, 0, 16, 0)
        sl.setSpacing(8)
        sl.addWidget(label('Chip profile', 'Muted'))
        self.prof_label = label('')
        self.prof_label.setStyleSheet('font-weight:600;')
        sl.addWidget(self.prof_label)
        sl.addSpacing(8)
        self.edit_btn = button('Edit layout', lambda: self.set_editing(self.edit_btn.isChecked()), checkable=True,
                               tip='Add, delete and change registers, fields and chips (Ctrl+E)')
        sl.addWidget(self.edit_btn)
        sl.addSpacing(12)
        self.find_edit = QtWidgets.QLineEdit()
        self.find_edit.setPlaceholderText('Find register or field  (Ctrl+F)')
        self.find_edit.setClearButtonEnabled(True)
        self.find_edit.setFixedWidth(240)
        self.find_model = QtCore.QStringListModel(self)
        completer = QtWidgets.QCompleter(self.find_model, self)
        completer.setCaseSensitivity(Qt.CaseInsensitive)
        completer.setFilterMode(Qt.MatchContains)
        completer.activated[str].connect(self.find)
        self.find_edit.setCompleter(completer)
        self.find_edit.returnPressed.connect(lambda: self.find(self.find_edit.text()))
        sl.addWidget(self.find_edit)
        sl.addStretch(1)
        self.chip_bar = QtWidgets.QWidget()
        self.chip_lay = QtWidgets.QHBoxLayout(self.chip_bar)
        self.chip_lay.setContentsMargins(0, 0, 0, 0)
        self.chip_lay.setSpacing(4)
        self.chip_group = QtWidgets.QButtonGroup(self)
        self.chip_group.setExclusive(True)
        sl.addWidget(self.chip_bar)
        sl.addSpacing(10)
        self.tiles_btn = button('Tiles', lambda: self.set_view(0), checkable=True)
        self.bits_btn = button('Bits', lambda: self.set_view(1), checkable=True)
        view_group = QtWidgets.QButtonGroup(self)
        view_group.addButton(self.tiles_btn)
        view_group.addButton(self.bits_btn)
        self.tiles_btn.setChecked(True)
        sl.addWidget(hbox(self.tiles_btn, self.bits_btn, spacing=0))
        root.addWidget(sub)

        body = QtWidgets.QWidget()
        bl = QtWidgets.QHBoxLayout(body)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(0)

        self.rail = Rail(self.s, self)
        rail_scroll = QtWidgets.QScrollArea()
        rail_scroll.setWidgetResizable(True)
        rail_scroll.setWidget(self.rail)
        rail_scroll.setFixedWidth(248)
        rail_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        rail_scroll.setStyleSheet('QScrollArea { border-right:1px solid #D8D5CC; }')
        bl.addWidget(rail_scroll)

        center = QtWidgets.QWidget()
        center.setObjectName('Center')
        cl = QtWidgets.QVBoxLayout(center)
        cl.setContentsMargins(18, 12, 12, 8)
        cl.setSpacing(8)
        heading = label('Register array', 'Title')
        self.meta = label('', 'Muted', wrap=True)
        legend = label('<span style="color:#1D4E89">■</span> 1 &nbsp; <span style="color:#D3CFC5">■</span> 0 &nbsp; '
                       '<span style="color:#C8671F">●</span> unsent &nbsp; <b>≠</b> chips differ &nbsp; '
                       '<span style="color:#BDB8AC">- - -</span> click to type', 'Muted', wrap=True)
        self.tiles = TileGrid(self.s, self.run, scale=self.settings.value('tile_scale', 1.0, type=float))
        self.tiles.addRequested.connect(self.add_register)
        self.zoom_label = label('', 'Muted', mono_pt=8.5)
        self.zoom_label.setFixedWidth(40)
        self.zoom_label.setAlignment(Qt.AlignCenter)
        zoom_out = button('−', lambda: self.tiles.set_scale(self.tiles.k - 0.1), tip='Smaller tiles (Ctrl + wheel, Ctrl+−)')
        zoom_in = button('+', lambda: self.tiles.set_scale(self.tiles.k + 0.1), tip='Larger tiles (Ctrl + wheel, Ctrl+=)')
        for b in (zoom_out, zoom_in):
            b.setProperty('step', True)
            b.setFixedSize(26, 26)
        self.tiles.scaleChanged.connect(self._scale_changed)
        self._scale_changed(self.tiles.k, save=False)
        cl.addWidget(hbox(heading, None, zoom_out, self.zoom_label, zoom_in, spacing=6))
        meta_row = hbox(self.meta, legend, spacing=8)
        meta_row.layout().setStretch(0, 2)
        meta_row.layout().setStretch(1, 3)
        cl.addWidget(meta_row)
        self.banner = QtWidgets.QFrame()
        self.banner.setObjectName('Banner')
        bnl = QtWidgets.QHBoxLayout(self.banner)
        bnl.setContentsMargins(12, 6, 8, 6)
        self.banner_text = label('', wrap=True)
        bnl.addWidget(self.banner_text, 1)
        bnl.addWidget(button('Reconnect', self.reconnect_current))
        cl.addWidget(self.banner)
        self.stack = QtWidgets.QStackedWidget()
        self.tiles_scroll = QtWidgets.QScrollArea()
        self.tiles_scroll.setWidgetResizable(True)
        self.tiles_scroll.setWidget(self.tiles)
        self.tiles_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.stack.addWidget(self.tiles_scroll)
        self.bitsmap = BitsMap(self.s)
        bits_scroll = QtWidgets.QScrollArea()
        bits_scroll.setWidgetResizable(True)
        bits_scroll.setWidget(self.bitsmap)
        self.stack.addWidget(bits_scroll)
        cl.addWidget(self.stack, 1)
        bl.addWidget(center, 1)

        insp = QtWidgets.QWidget()
        insp.setObjectName('Inspector')
        il = QtWidgets.QVBoxLayout(insp)
        il.setContentsMargins(18, 16, 18, 16)
        il.setSpacing(12)
        self.pick_panel = PickPanel(self.s)
        il.addWidget(self.pick_panel)
        self.insp_stack = QtWidgets.QStackedWidget()
        self.reg_insp = RegisterInspector(self.s, self.run)
        self.watch_insp = WatchInspector(self.s, self.run)
        self.group_insp = RegisterGroupInspector(self.s, self)
        self.layout_insp = LayoutInspector(self.s, self)
        self.insp_stack.addWidget(self.reg_insp)
        self.insp_stack.addWidget(self.watch_insp)
        self.insp_stack.addWidget(self.group_insp)
        self.insp_stack.addWidget(self.layout_insp)
        il.addWidget(self.insp_stack)
        il.addStretch(1)
        insp_scroll = self.insp_scroll = QtWidgets.QScrollArea()
        insp_scroll.setWidgetResizable(True)
        insp_scroll.setWidget(insp)
        insp_scroll.setFixedWidth(356)
        insp_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        insp_scroll.setStyleSheet('QScrollArea { border-left:1px solid #D8D5CC; background:#FFFFFF; }')
        bl.addWidget(insp_scroll)
        root.addWidget(body, 1)

        self.status_text = label('', mono_pt=8.5)
        last = label('Last')
        last.setStyleSheet('font-weight:600; padding-left:8px;')
        self.statusBar().addWidget(last)
        self.statusBar().addWidget(self.status_text, 1)
        self.cancel_btn = button('Stop after transfer', self.cancel_io)
        self.cancel_btn.hide()
        self.statusBar().addPermanentWidget(self.cancel_btn)
        self.statusBar().setSizeGripEnabled(False)

        self.links_panel = LinksPanel(self)
        self.links_panel.closed.connect(lambda: self.links_btn.setChecked(False))

        self._build_menu()
        for keys, slot in (('Ctrl+=', lambda: self.tiles.set_scale(self.tiles.k + 0.1)),
                           ('Ctrl++', lambda: self.tiles.set_scale(self.tiles.k + 0.1)),
                           ('Ctrl+-', lambda: self.tiles.set_scale(self.tiles.k - 0.1)),
                           ('Ctrl+0', lambda: self.tiles.set_scale(1.0))):
            QtWidgets.QShortcut(QtGui.QKeySequence(keys), self, activated=slot)

    def _build_menu(self):
        bar = self.menuBar()
        self._file_menu(bar.addMenu('&File'))
        def action(menu, text, slot, shortcut=None):
            a = menu.addAction(text, slot)
            if shortcut:
                a.setShortcut(shortcut)
            return a
        connection = bar.addMenu('&Connection')
        action(connection, 'Manage links…', self.show_links, 'Ctrl+L')
        self.ni_action = action(connection, 'Connect NI', lambda: self.toggle_link(self.links.get('ni')))
        action(connection, 'Discover Pico', self.discover)
        connection.addSeparator()
        self.sim_action = connection.addAction('Simulate hardware')
        self.sim_action.setCheckable(True)
        self.sim_action.triggered.connect(self.set_simulate)
        registers = bar.addMenu('&Registers')
        action(registers, 'Read all chips', lambda: self.run(self.s.read_all), 'F5')
        action(registers, 'Write pending changes', lambda: self.run(self.s.write_all), 'F9')
        registers.addSeparator()
        self.copy_action = action(registers, 'Copy value', self.copy_value, QtGui.QKeySequence.Copy)
        self.paste_action = action(registers, 'Paste values', self.paste_values, QtGui.QKeySequence.Paste)
        action(registers, 'Find register or field', self.focus_find, QtGui.QKeySequence.Find)
        registers.addSeparator()
        self.edit_action = action(registers, 'Edit layout', lambda: self.set_editing(not self.editing), 'Ctrl+E')
        self.edit_action.setCheckable(True)
        action(registers, 'Add registers…', self.add_registers_dialog)
        action(registers, 'Profile and chips…', self.profile_dialog)
        registers.addSeparator()
        action(registers, 'Pick bits / exit picking', self.toggle_pick, 'Ctrl+P')
        self.exit_pick_action = action(registers, 'Exit picking', self.s.cancel_pick, 'Esc')
        registers.addSeparator()
        action(registers, 'New register group…', self.new_group, 'Ctrl+G')
        self.edit_group_action = action(registers, 'Edit selected group…', self.edit_group)
        self.read_group_action = action(registers, 'Read selected group', self.read_selected_group, 'F6')
        self.write_group_action = action(registers, 'Write selected group', self.write_selected_group, 'F7')
        view = bar.addMenu('&View')
        action(view, 'Register tiles', lambda: self.set_view(0), 'Ctrl+1')
        action(view, 'Bits overview', lambda: self.set_view(1), 'Ctrl+2')
        help_menu = bar.addMenu('&Help')
        action(help_menu, 'Check for updates…', lambda: self.check_updates(silent=False))

    # ------------------------------------------------------------ layout editing
    def set_editing(self, on):
        """Edit layout mode: tiles select instead of changing values, a "+" tile adds a register
        and the inspector edits the selected register's layout."""
        on = bool(on)
        if on:
            self.s.cancel_pick()
        self.editing = self.tiles.editing = on
        self.edit_btn.setChecked(on)
        self.edit_btn.setText('Done editing' if on else 'Edit layout')
        self.edit_btn.setProperty('primary', on)
        self.edit_btn.style().unpolish(self.edit_btn)
        self.edit_btn.style().polish(self.edit_btn)
        self.edit_action.setChecked(on)
        self.tiles.relayout()
        self._refresh_inspector({'layout'})
        if on:
            self.set_view(0)
            self.s.say('Editing the layout · click a tile to change it, + to add one · values stay with their register')

    def toggle_pick(self):
        if self.editing:
            self.set_editing(False)
        self.s.toggle_pick()

    def _selected_reg(self):
        return self.s.sel[1] if self.s.sel[0] == 'reg' else None

    def add_register(self):
        if self.run(self.s.add_register, self._selected_reg()) is None:
            self.tiles.ensure_visible(self.s.sel[1])

    def add_registers_dialog(self):
        if self.runner.busy:
            return
        dialog = AddRegistersDialog(self.s, self)
        try:
            if dialog.exec_():
                self.tiles.ensure_visible(self.s.sel[1])
        finally:
            dialog.deleteLater()

    def profile_dialog(self):
        if self.runner.busy:
            return
        dialog = ProfileDialog(self.s, self.links, self)
        try:
            dialog.exec_()
        finally:
            dialog.deleteLater()

    def delete_register(self, i):
        if i is None or self.runner.busy:
            return
        reg = self.s.reg(i)
        watches, groups = self.s.layout_refs([i])
        text = 'Delete A%d %s?' % (reg.addr, reg.title())
        if watches:
            text += '\n\nWatches using it are deleted too: %s' % ', '.join(watches)
        if groups:
            text += '\n\nIt is removed from the group%s %s.' % ('s' if len(groups) > 1 else '', ', '.join(groups))
        if QtWidgets.QMessageBox.question(self, 'Delete register', text) == QtWidgets.QMessageBox.Yes:
            self.run(self.s.delete_registers, [i])

    # ------------------------------------------------------------ find, copy, paste
    def focus_find(self):
        self.find_edit.setFocus()
        self.find_edit.selectAll()

    def find(self, text):
        """Select the first match; Enter again with the same text shows the next one."""
        hits = self.s.find(text)
        if not hits:
            self._find = ('', 0)
            self.s.say('Nothing matches "%s"' % text.strip())
            return
        n = self._find[1] + 1 if self._find[0] == text else 0
        self._find = (text, n)
        kind, i = hits[n % len(hits)]
        if kind == 'reg':
            self.set_view(0)
            self.s.select_reg(i)
            self.tiles.ensure_visible(i)
            self.s.say('A%d %s · match %d of %d%s' % (self.s.reg(i).addr, self.s.reg(i).title(), n % len(hits) + 1,
                       len(hits), ' · Enter for the next' if len(hits) > 1 else ''))
        else:
            self.s.select_watch(i)
            self.s.say('Watch %s · match %d of %d' % (self.s.profile.watches[i].name, n % len(hits) + 1, len(hits)))

    def copy_value(self):
        text = self.s.copy_text()
        if not text:
            self.s.say('Nothing to copy · read the value first')
            return
        QtWidgets.QApplication.clipboard().setText(text)
        n = text.count('\n') + 1
        self.s.say('Copied %s' % (text if n == 1 else '%d values' % n))

    def paste_values(self):
        text = QtWidgets.QApplication.clipboard().text()
        if not text.strip():
            self.s.say('The clipboard is empty')
            return
        self.run(self.s.paste_values, text)

    # ------------------------------------------------------------ updates
    def check_updates(self, silent=False):
        """Ask GitHub for a newer release without freezing the window (the old Help ▸ Check Update)."""
        if self._updating:
            return
        self._updating = True

        def work():
            import updater
            newer = updater.check_update()
            try:
                self.update_checked.emit(newer, silent)
            except RuntimeError:            # the window is gone
                pass
        threading.Thread(target=work, daemon=True).start()

    def _update_checked(self, newer, silent):
        if not newer:
            self._updating = False
            if not silent:
                QtWidgets.QMessageBox.information(self, 'Up to date', 'You are using the latest version.')
            return
        if QtWidgets.QMessageBox.question(self, 'Update available', 'A new version is available.\n'
                                          'Update now? Restart SPI Control afterwards.') != QtWidgets.QMessageBox.Yes:
            self._updating = False
            return
        self.s.say('Downloading the update…')

        def work():
            import updater
            ok = bool(updater.update_main())
            try:
                self.update_finished.emit(ok)
            except RuntimeError:
                pass
        threading.Thread(target=work, daemon=True).start()

    def _update_finished(self, ok):
        self._updating = False
        if ok:
            self.s.say('Update installed · restart SPI Control to use it')
            QtWidgets.QMessageBox.information(self, 'Update complete', 'The update is installed.\n'
                                              'Restart SPI Control to use the new version.')
        else:
            self.s.say('Update failed · nothing was changed')
            QtWidgets.QMessageBox.warning(self, 'Update failed', 'The update failed; nothing was changed.\n'
                                          'Please try again later.')

    def new_group(self):
        self.s.cancel_pick()
        self._group_dialog()

    def edit_group(self):
        if self.s.sel[0] == 'group':
            self._group_dialog(self.s.sel[1])

    def _group_dialog(self, gi=None):
        dialog = RegisterGroupDialog(self.s, self, gi)
        try:
            dialog.exec_()
        finally:
            dialog.deleteLater()

    def delete_group(self):
        if self.s.sel[0] == 'group':
            gi = self.s.sel[1]
            if QtWidgets.QMessageBox.question(self, 'Delete group', 'Delete group %s?' %
                    self.s.profile.groups[gi].name) == QtWidgets.QMessageBox.Yes:
                self.s.delete_group(gi)

    def read_selected_group(self):
        if self.s.sel[0] == 'group':
            self.run(self.s.read_group, self.s.sel[1], self.group_insp.scope.isChecked())

    def write_selected_group(self):
        if self.s.sel[0] == 'group':
            self.run(self.s.write_group, self.s.sel[1], self.group_insp.scope.isChecked())

    def _scale_changed(self, k, save=True):
        self.zoom_label.setText('%d%%' % round(k * 100))
        if save:
            self.settings.setValue('tile_scale', k)

    def _file_menu(self, menu):
        for item in (('Open profile or old table…', self.open_dialog, 'Ctrl+O'),
                     ('Save profile as…', self.save_profile_dialog, 'Ctrl+S'), None,
                     ('Save values…', self.save_values_dialog, None),
                     ('Load values…', self.load_values_dialog, None), None,
                     ('New chip (A1–A64, 5-bit)', self.new_blank, None), None,
                     ('Quit', self.close, 'Ctrl+Q')):
            if item is None:
                menu.addSeparator()
                continue
            text, slot, keys = item
            act = menu.addAction(text, slot)
            if keys:
                act.setShortcut(QtGui.QKeySequence(keys))
                self.addAction(act)             # the shortcut works while the menu is closed
        return menu

    # ------------------------------------------------------------ refresh
    def on_change(self, kinds):
        s = self.s
        if s.profile is None:
            return
        if kinds == {'status'}:
            self.status_text.setText(s.status)
            return
        if kinds & {'profile', 'names', 'layout'}:
            self._update_title()
            self.find_model.setStringList(s.find_entries())
        if 'profile' in kinds:
            self._insp_key = None
            self.group_insp.gi = None
            self.group_insp.scope.setChecked(False)
            kinds = kinds | {'links', 'watches', 'groups', 'snapshots', 'layout'}
        if 'layout' in kinds:
            self.tiles.relayout()
            self.bitsmap.relayout()
        if kinds & {'profile', 'links', 'chip'}:
            self._build_chip_tabs()
        self.tiles.update()
        self.bitsmap.update()
        self.links_btn.updateGeometry()
        self.links_btn.update()
        self._refresh_header()
        k = s.chip
        link = s.chip_link(k)
        self.meta.setText('%d registers · %s via %s' % (len(s.profile.registers), s.profile.chips[k].label,
                                                          link.short if link else '?'))
        self.banner.setVisible(not s.online(k))
        if not s.online(k):
            self.banner_text.setText('%s hangs on %s, which is not connected. You can still edit; changes wait '
                                     'until it is back.' % (s.profile.chips[k].label, link.name if link else s.profile.chips[k].link))
        self.rail.refresh(kinds | {'values'})
        if kinds & {'pick', 'profile'}:
            self.pick_panel.refresh()
            self.insp_stack.setVisible(s.pick is None)
            if s.pick is not None:
                self.set_view(0)
                self.insp_scroll.verticalScrollBar().setValue(0)
        self._refresh_inspector(kinds)
        self.status_text.setText(s.status)
        if 'links' in kinds and self.links_panel.isVisible():
            self.links_panel.rebuild()

    def _update_title(self):
        name = self.s.profile.name + ('  •' if self.s.dirty else '')
        self.prof_label.setText(name)
        self.prof_label.setToolTip('Layout changed · File ▸ Save profile as… keeps it' if self.s.dirty else '')
        self.setWindowTitle('SPI Control — %s' % name)

    def _refresh_header(self):
        s = self.s
        ni = self.links.get('ni')
        used = {c.link for c in s.profile.chips}
        connected = sum(bool(self.links.get(x) and self.links.get(x).connected) for x in used)
        state = 'simulation' if self.links.simulate else 'online' if connected == len(used) else 'partial' if connected else 'offline'
        set_prop(self.header, 'connectionState', state)
        ni_text = ('SIMULATED ONLINE' if ni.connected else 'SIMULATOR OFFLINE') if self.links.simulate else (
                   'CONNECTED' if ni.connected else 'NOT CONNECTED')
        self.ni_status.setText('●  NI USB-8452\n%s' % ni_text)
        self.ni_status.setToolTip('Simulation mode: no physical NI connection' if self.links.simulate else
                                 'NI USB-8452 hardware connection status')
        set_prop(self.ni_status, 'online', ni.connected)
        self.ni_connect_btn.setText('Disconnect NI' if ni.connected else 'Connect NI')
        self.ni_action.setText(self.ni_connect_btn.text())
        self.sim_action.setChecked(self.links.simulate)
        self.exit_pick_action.setEnabled(s.pick is not None)
        group = s.sel[0] == 'group'
        self.edit_group_action.setEnabled(group)
        self.read_group_action.setEnabled(group)
        self.write_group_action.setEnabled(group)
        on = s.pending_count(online_only=True)
        allp = s.pending_count()
        self.write_btn.setText('Write %d register%s' % (on, '' if on == 1 else 's') if on else
                               ('%d waiting for a link' % allp if allp else 'Write'))
        self.write_btn.setEnabled(on > 0)
        self.discard_btn.setVisible(allp > 0)
        self.auto_btn.setChecked(s.auto)
        self.auto_btn.update()

    def _build_chip_tabs(self):
        s = self.s
        for b in self.chip_group.buttons():
            self.chip_group.removeButton(b)
            b.deleteLater()
        self.chip_bar.setVisible(len(s.profile.chips) > 1)
        if len(s.profile.chips) < 2:
            return
        for k, chip in enumerate(s.profile.chips):
            link = s.chip_link(k)
            b = QtWidgets.QPushButton('%s  %s' % (chip.label, link.short if link else '?'))
            b.setProperty('chipTab', True)
            b.setCheckable(True)
            b.setChecked(k == s.chip)
            b.setIcon(dot_icon(s.online(k), '#FFFFFF' if k == s.chip else '#1D4E89'))
            b.setToolTip('%s on %s%s' % (chip.label, link.name if link else chip.link, '' if s.online(k) else ' · offline'))
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(lambda _c=False, k=k: self.s.set_chip(k))
            self.chip_group.addButton(b)
            self.chip_lay.addWidget(b)

    def _refresh_inspector(self, kinds):
        s = self.s
        kind, n = s.sel
        if kind == 'group' and n < len(s.profile.groups):
            self.insp_stack.setCurrentWidget(self.group_insp)
            self._insp_key = ('g', n)
            self.group_insp.show_group(n)
        elif kind == 'watch' and n < len(s.profile.watches):
            self.insp_stack.setCurrentWidget(self.watch_insp)
            key = ('w', n, id(s.profile.watches[n]))
            if key != self._insp_key or kinds & {'profile', 'watches'}:
                self._insp_key = key
                self.watch_insp.key = None if kinds & {'profile', 'watches'} else self.watch_insp.key
                self.watch_insp.show_watch(n)
            else:
                self.watch_insp.update_values()
        elif self.editing:
            self.insp_stack.setCurrentWidget(self.layout_insp)
            i = n if kind == 'reg' and n < len(s.profile.registers) else 0
            self._insp_key = ('l', i)
            self.layout_insp.show_reg(i)
        else:
            self.insp_stack.setCurrentWidget(self.reg_insp)
            i = n if kind == 'reg' and n < len(s.profile.registers) else 0
            if ('r', i) != self._insp_key or kinds & {'profile', 'layout'}:
                self._insp_key = ('r', i)
                if kinds & {'profile', 'layout'}:
                    self.reg_insp.key = None
                self.reg_insp.show_reg(i)
            else:
                self.reg_insp.update_values()

    # ------------------------------------------------------------ actions
    def run(self, fn, *args):
        """Call a session or link operation; show link errors instead of crashing."""
        if self._closing or (self.runner is not None and self.runner.busy):
            return None
        if getattr(fn, '__self__', None) is self.s:
            name = fn.__name__
            io_methods = {'read_one', 'write_one', 'read_all', 'write_all', 'reset_chips',
                          'read_watch', 'write_watch', 'read_group', 'write_group'}
            auto_methods = {'set_value', 'set_field', 'toggle_bit', 'type_value', 'copy_to_all',
                            'set_watch', 'type_watch', 'toggle_watch_bit', 'paste_values'}
            if name in io_methods or (self.s.auto and name in auto_methods):
                if name in ('type_value', 'type_watch'):
                    v, err = (m.parse_value(args[1], self.s.reg(args[0]).full) if name == 'type_value'
                              else m.parse_watch_value(args[1], self.s.profile.watches[args[0]]))
                    if err:
                        self.s.say(err)
                        return err
                    if v is None:
                        return None             # nothing typed: no job to run
                self._submit('session', name, args)
                return None
        try:
            return fn(*args)
        except Exception as e:
            traceback.print_exc()
            self._show_error(e)
        return None

    def _show_error(self, error):
        self.s.say('Error: %s' % error)
        QtWidgets.QMessageBox.critical(self, 'SPI Error' if isinstance(error, LinkError) else 'Error', str(error))

    def _submit(self, scope, method, args=(), callback=None):
        if self.runner.busy:
            return
        self.runner.submit(self.s, scope, method, args, callback)
        QtWidgets.QApplication.instance().installEventFilter(self.blocker)
        self.cancel_btn.setEnabled(True)
        if self._closing:
            self.status_text.setText('Closing connections…')
        else:
            self._busy_timer.start()        # a quick transfer shows nothing at all

    def _show_busy(self):
        if self.runner.busy and not self._busy_shown:
            self._busy_shown = True
            self.cancel_btn.setVisible(not self._closing)
            self.status_text.setText('Working…')
            QtWidgets.QApplication.setOverrideCursor(Qt.BusyCursor)

    def cancel_io(self):
        if self.runner is not None:
            self.runner.cancel()
            self.cancel_btn.setEnabled(False)
            self.status_text.setText('Waiting for the current transfer to finish…')

    def _job_done(self, job):
        self.s.accept_io(job.session)
        QtWidgets.QApplication.instance().removeEventFilter(self.blocker)
        self._busy_timer.stop()
        if self._busy_shown:
            self._busy_shown = False
            QtWidgets.QApplication.restoreOverrideCursor()
        self._refresh_header()
        self.cancel_btn.hide()
        if job.scope == 'close':
            if job.error:
                print(job.trace, file=sys.stderr)
            self.runner.shutdown()
            self._closed = True
            self.close()
            return
        if self._closing:
            self._submit('close', '')
            return
        if isinstance(job.error, m.OperationCancelled):
            self.s.say(str(job.error))
        elif job.error is not None:
            print(job.trace, file=sys.stderr)
            self._show_error(job.error)
        elif job.callback is not None:
            job.callback(job.result)

    def set_view(self, n):
        self.stack.setCurrentIndex(n)
        (self.tiles_btn if n == 0 else self.bits_btn).setChecked(True)
        if n == 1:
            self.bitsmap.relayout()

    def show_links(self):
        self.links_panel.rebuild()
        pos = self.links_btn.mapToGlobal(QtCore.QPoint(0, self.links_btn.height() + 6))
        self.links_panel.move(pos)
        self.links_btn.setChecked(True)
        self.links_panel.show()

    def toggle_link(self, link):
        if link.connected:
            self._submit(link.id, 'disconnect', callback=lambda _r: self.s.say('%s disconnected' % link.name))
        else:
            # A Pico that moved to another address is found again by name.
            self._submit('links', 'connect_link', (link.id,), callback=lambda l: self.s.say(
                '%s connected%s' % (l.name, ' at ' + l.addr if l.kind == 'pico' and l.addr else '')))

    def reconnect_current(self):
        link = self.s.chip_link(self.s.chip)
        if link is not None and not link.connected:
            self.toggle_link(link)

    def discover(self):
        def done(found):
            self.s.say('Discover on UDP 5006 · %d board%s answered' % (len(found), '' if len(found) == 1 else 's'))
            self.show_links()
        self._submit('links', 'discover', callback=done)

    def connect_found(self, name):
        self._submit('links', 'connect_found', (name,), callback=lambda link:
                     self.s.say('%s connected at %s' % (link.name, link.addr)))

    def set_simulate(self, on):
        if on == self.links.simulate:
            return
        def done(_result):
            self.settings.setValue('simulate', bool(on))
            self.s.say('Simulated hardware %s · connect a link to use it' % ('on' if on else 'off'))
        self._submit('links', 'set_simulate', (on,), done)

    def configure_links(self, clock_khz=None, voltage=None):
        self.links.configure_ni(clock_khz or self.links.clock_khz, voltage or self.links.voltage)
        self.settings.setValue('clock_khz', self.links.clock_khz)
        self.settings.setValue('voltage', self.links.voltage)
        # Every unconnected row shows the same setting.  Rebuilt after the signal returns,
        # since the combo box that sent it is replaced.
        QtCore.QTimer.singleShot(0, self.links_panel.rebuild)

    # ------------------------------------------------------------ files
    def _dir(self):
        return self.settings.value('last_dir', HERE, type=str)

    def _confirm_discard(self):
        """True when the current profile may be replaced: no unsaved layout, saved now, or dropped."""
        if not self.s.dirty:
            return True
        box = QtWidgets.QMessageBox(QtWidgets.QMessageBox.Question, 'Unsaved layout',
                                    'The layout of %s was changed. Save the profile first?' % self.s.profile.name,
                                    QtWidgets.QMessageBox.Save | QtWidgets.QMessageBox.Discard |
                                    QtWidgets.QMessageBox.Cancel, self)
        answer = box.exec_()
        if answer == QtWidgets.QMessageBox.Save:
            return self.save_profile_dialog()
        return answer == QtWidgets.QMessageBox.Discard

    def open_dialog(self):
        if not self._confirm_discard():
            return
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, 'Open profile or old table', self._dir(), FILE_FILTER)
        if path:
            self.open_path(path)

    def new_blank(self):
        if self._confirm_discard():
            self.s.load(m.blank_profile())

    def open_path(self, path, quiet=False):
        if self.runner is not None and (self.runner.busy or self._closing):
            return False
        try:
            if path.lower().endswith('.json'):
                profile, values = m.load_profile(path), None
            else:
                import FileIO
                data, shortcut = FileIO.load(path)
                rows = data.to_dict('records')
                name = os.path.splitext(os.path.basename(path))[0]
                profile, values = m.profile_from_table(rows, name, path)
                if shortcut is not None:
                    profile.watches += m.watches_from_shortcuts(rows, shortcut.to_dict('records'))
            self.s.load(profile, values)
        except Exception as e:
            traceback.print_exc()
            if not quiet:
                QtWidgets.QMessageBox.critical(self, 'Open failed', '%s\n\n%s: %s' % (path, type(e).__name__, e))
            return False
        self.settings.setValue('last_path', path)
        self.settings.setValue('last_dir', os.path.dirname(path))
        return True

    def save_profile_dialog(self):
        p = self.s.profile
        start = p.path if p.path.lower().endswith('.json') else os.path.join(self._dir(), p.name + '.profile.json')
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, 'Save profile', start, 'Profile (*.json)')
        if not path:
            return False
        try:
            m.save_profile(p, path)
        except Exception as e:
            self._show_error(e)
            return False
        self.settings.setValue('last_path', path)
        self.s.dirty = False
        self._update_title()
        self.s.say('Saved profile %s' % os.path.basename(path))
        return True

    def save_values_dialog(self):
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, 'Save values', os.path.join(
            self._dir(), self.s.profile.name + '.values.json'), 'Values (*.json)')
        if path:
            try:
                m.save_values(self.s, path)
            except Exception as e:
                self._show_error(e)
            else:
                self.s.say('Saved values to %s' % os.path.basename(path))

    def load_values_dialog(self):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, 'Load values', self._dir(), 'Values (*.json)')
        if path:
            try:
                self.s.apply_values(m.load_values(path))
            except Exception as e:
                self._show_error(e)
            else:
                self.s.say('Loaded %s as unsent changes' % os.path.basename(path))
                self.s.emit('values')

    # ------------------------------------------------------------ shutdown
    def closeEvent(self, e):
        if self._closed or self.runner is None:
            self.links_panel.close()
            return super().closeEvent(e)
        e.ignore()
        if not self._closing and not self._confirm_discard():
            return
        self._closing = True
        self.links_panel.hide()
        if self.runner.busy:
            self.cancel_io()
        else:
            self._submit('close', '')

    def excepthook(self, etype, value, tb):
        """Show unexpected errors instead of letting PyQt abort the process."""
        traceback.print_exception(etype, value, tb)
        try:
            QtWidgets.QMessageBox.critical(self, 'Unexpected error', '%s: %s' % (etype.__name__, value))
        except Exception:
            pass


def main():
    QtWidgets.QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QtWidgets.QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    app = QtWidgets.QApplication(sys.argv)
    app.setFont(QtGui.QFont('Segoe UI', 9))
    app.setStyleSheet(QSS)
    app.setWindowIcon(QtGui.QIcon(os.path.join(HERE, 'tokyotech.ico')))
    win = MainWindow(sys.argv[1] if len(sys.argv) > 1 else None)
    sys.excepthook = win.excepthook
    win.resize(1440, 900)
    win.show()
    QtCore.QTimer.singleShot(1500, lambda: win.check_updates(silent=True))     # quiet unless one exists
    sys.exit(app.exec_())


if __name__ == '__main__':
    main()
