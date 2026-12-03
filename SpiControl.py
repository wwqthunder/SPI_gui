"""SPI Control: a register-array GUI for Okada Lab's SPI chips (NI USB-8452 and Pico W links).

    python SpiControl.py [profile.json | old table .csv/.xlsx/.xlsm]

Layers: spi_model (profiles, values, operations; no Qt), spi_links (NI / Pico / simulator),
spi_widgets + spi_panels (GUI).  The old GuiMain.py is untouched.
"""
import glob
import os
import re
import sys
import threading
import time
import traceback

from PyQt5 import QtCore, QtGui, QtWidgets
from PyQt5.QtCore import Qt

import spi_model as m
from spi_links import LinkError, LinkSet, TransferLog
from spi_worker import IoRunner
from spi_panels import (AddRegistersDialog, LayoutInspector, Library, LinksPanel, LookupDialog, LookupInspector,
                        PickPanel, ProfileDialog, RegisterInspector, SelectionBar, SweepDialog, WatchInspector,
                        RegisterGroupDialog, RegisterGroupInspector, button, hbox, label, profile_summary)
from spi_widgets import ORANGE_SOFT, QSS, AutoWriteButton, BitsMap, LinksButton, TileGrid, VarGrid, dot_icon, set_prop

HERE = os.path.dirname(os.path.abspath(__file__))
FILE_FILTER = ('Profiles, register lists and old tables (*.json *.txt *.map *.csv *.xlsx *.xls *.xlsm);;'
               'Register list: address width names (*.txt *.map);;All files (*)')
SETTINGS_FILTER = 'Settings (*.csv *.txt *.tsv);;All files (*)'
BACKUPS_KEPT = 50                       # automatic value backups kept per profile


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
    log_line = QtCore.pyqtSignal(str)                    # a transfer-log line, from any thread

    def __init__(self, path=None):
        super().__init__()
        self.editing = False                # Edit layout mode
        self._find = ('', 0)                # last search text and which match it showed
        self._updating = False              # an update check or install is running
        self._installing = False            # program files are being replaced: no closing now
        ini = os.environ.get('SPICONTROL_INI')          # tests keep their settings out of the registry
        self.settings = (QtCore.QSettings(ini, QtCore.QSettings.IniFormat) if ini
                         else QtCore.QSettings('OkadaLab', 'SPIControl'))
        self.links = LinkSet(simulate=self.settings.value('simulate', False, type=bool),
                             clock_khz=self.settings.value('clock_khz', 1000, type=int),
                             voltage=float(self.settings.value('voltage', 2.5)))
        self.transfer_log = TransferLog(self.logs_dir())
        self.transfer_log.listeners.append(self.log_line.emit)
        self.links.logger = self.transfer_log
        self.s = m.Session(self.links)
        self.s.verify = self.settings.value('verify', True, type=bool)
        self._closing = False
        self._closed = False
        self.runner = None
        self._insp_key = None
        self._lookup_key = None
        self._last_sel = None
        self._page_before_edit = None
        self._busy_shown = False
        self._settings_queue = None         # settings files still to apply after an auto-write
        self._busy_timer = QtCore.QTimer(self, singleShot=True, interval=300, timeout=self._show_busy)
        self._build()
        self.log_line.connect(self.rail.append_log)
        self.blocker = InputBlocker(self.centralWidget(), self.menuBar(), self.links_panel)
        self.s.subscribe(self.on_change)
        start = path or self.settings.value('last_path', '', type=str)
        if not (start and os.path.exists(start) and self.open_path(start, quiet=not path)):
            self.s.load(m.blank_profile(), status='New profile · 64 registers · connect a link and press Read all')
        self.runner = IoRunner(self)
        self.runner.finished.connect(self._job_done)
        self.runner.progress.connect(self._progress)
        QtWidgets.QApplication.instance().aboutToQuit.connect(self.runner.application_quitting)
        self.update_checked.connect(self._update_checked)
        self.update_finished.connect(self._update_finished)
        view = self.settings.value('view', 0, type=int)
        if view in (1, 2):                      # the view used last time
            self.set_view(view)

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
        self.readback_btn = AutoWriteButton('Read back', 'Read every register back right after writing it')
        self.readback_btn.setChecked(self.s.verify)
        self.readback_btn.clicked.connect(lambda: self.set_verify(self.readback_btn.isChecked()))
        self.read_all_btn = button('Read all', lambda: self.run(self.s.read_all))
        self.discard_btn = button('Discard', lambda: self.s.discard(), tip='Drop unsent changes')
        self.write_btn = button('Write', lambda: self.run(self.s.write_all))
        self.write_btn.setObjectName('WriteBtn')
        for b in (self.auto_btn, self.readback_btn, self.read_all_btn, self.discard_btn, self.write_btn):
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
        self.prof_label = QtWidgets.QPushButton('')
        self.prof_label.setObjectName('ProfileBtn')
        self.prof_label.setCursor(Qt.PointingHandCursor)
        self.prof_label.clicked.connect(self.profile_dialog)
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
        self.tiles_btn = button('Registers', lambda: self.set_view(0), checkable=True,
                                tip='One tile per register (Ctrl+1)')
        self.vars_btn = button('Variables', lambda: self.set_view(2), checkable=True,
                               tip='One tile per variable: values spread over registers joined, registers holding '
                                   'several fields split (Ctrl+3)')
        self.bits_btn = button('Bits', lambda: self.set_view(1), checkable=True, tip='Every bit of every chip (Ctrl+2)')
        view_group = QtWidgets.QButtonGroup(self)
        for b in (self.tiles_btn, self.vars_btn, self.bits_btn):
            view_group.addButton(b)
        self.tiles_btn.setChecked(True)
        sl.addWidget(hbox(self.tiles_btn, self.vars_btn, self.bits_btn, spacing=0))
        root.addWidget(sub)

        body = QtWidgets.QWidget()
        bl = QtWidgets.QHBoxLayout(body)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(0)

        center = QtWidgets.QWidget()
        center.setObjectName('Center')
        cl = QtWidgets.QVBoxLayout(center)
        cl.setContentsMargins(18, 12, 12, 8)
        cl.setSpacing(8)
        heading = self.heading = label('Register array', 'Title')
        self.meta = label('', 'Muted', wrap=True)
        self.legend = legend = label('', 'Muted', wrap=True)
        self.tiles = TileGrid(self.s, self.run, scale=self.settings.value('tile_scale', 1.0, type=float))
        self.vargrid = VarGrid(self.s, self.run, scale=self.tiles.k)
        unsent = self.settings.value('unsent_color', ORANGE_SOFT, type=str)
        for grid in (self.tiles, self.vargrid):
            grid.set_unsent_color(unsent if QtGui.QColor(unsent).isValid() else ORANGE_SOFT)
        self._legend()
        self.tiles.addRequested.connect(self.add_register)
        self.tiles.menuRequested.connect(lambda i, pos: self.show_menu(self.register_menu(i), pos))
        self.vargrid.varMenu.connect(lambda j, pos: self.show_menu(self.var_menu(j), pos))
        self.tiles.detailsRequested.connect(self.show_details)
        self.vargrid.detailsRequested.connect(self.show_details)
        for grid in (self.tiles, self.vargrid):
            grid.busy = lambda: self.runner is not None and self.runner.busy
        self.zoom_label = label('', 'Muted', mono_pt=8.5)
        self.zoom_label.setFixedWidth(40)
        self.zoom_label.setAlignment(Qt.AlignCenter)
        zoom_out = button('−', lambda: self.set_scale(self.tiles.k - 0.1), tip='Smaller tiles (Ctrl + wheel, Ctrl+−)')
        zoom_in = button('+', lambda: self.set_scale(self.tiles.k + 0.1), tip='Larger tiles (Ctrl + wheel, Ctrl+=)')
        for b in (zoom_out, zoom_in):
            b.setProperty('step', True)
            b.setFixedSize(26, 26)
        self.tiles.scaleChanged.connect(self._scale_changed)
        self.vargrid.scaleChanged.connect(self._scale_changed)
        self._scale_changed(self.tiles.k, save=False)
        self.pick_btn = button('+ Variable', self.toggle_pick, checkable=True,
                               tip='Pick bits on the register tiles, most significant first, to make a variable '
                                   'of your own (Ctrl+P); click again or Esc to stop')
        cl.addWidget(hbox(heading, None, self.pick_btn, 14, zoom_out, self.zoom_label, zoom_in, spacing=6))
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
        self.sel_bar = SelectionBar(self.s, self)       # several registers or variables selected
        self.sel_bar.hide()
        cl.addWidget(self.sel_bar)
        self.stack = QtWidgets.QStackedWidget()
        self.tiles_scroll = QtWidgets.QScrollArea()
        self.tiles_scroll.setWidgetResizable(True)
        self.tiles_scroll.setWidget(self.tiles)
        self.tiles_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.stack.addWidget(self.tiles_scroll)
        self.bitsmap = BitsMap(self.s)
        self.bitsmap.menuRequested.connect(lambda i, pos: self.show_menu(self.register_menu(i), pos))
        bits_scroll = QtWidgets.QScrollArea()
        bits_scroll.setWidgetResizable(True)
        bits_scroll.setWidget(self.bitsmap)
        self.stack.addWidget(bits_scroll)
        self.vars_scroll = QtWidgets.QScrollArea()
        self.vars_scroll.setWidgetResizable(True)
        self.vars_scroll.setWidget(self.vargrid)
        self.vars_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.stack.addWidget(self.vars_scroll)          # index 2: the variable view
        cl.addWidget(self.stack, 1)
        bl.addWidget(center, 1)

        # right panel: watches, groups, presets and tables on pages of their own, and Details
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
        self.layout_insp = LayoutInspector(self.s, self)
        self.watch_insp.sweepRequested.connect(self.sweep_dialog)
        for w in (self.reg_insp, self.watch_insp, self.layout_insp):
            self.insp_stack.addWidget(w)
        il.addWidget(self.insp_stack)
        il.addStretch(1)
        insp_scroll = self.insp_scroll = QtWidgets.QScrollArea()
        insp_scroll.setWidgetResizable(True)
        insp_scroll.setWidget(insp)
        insp_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        insp_scroll.setStyleSheet('QScrollArea { border: 0; background: #FFFFFF; }')
        self.group_insp = RegisterGroupInspector(self.s, self)
        self.lookup_insp = LookupInspector(self.s, self)
        self.rail = Library(self.s, self, self.group_insp, self.lookup_insp, insp_scroll)
        side = QtWidgets.QFrame()
        side.setStyleSheet('QFrame#Side { background: #FFFFFF; border-left: 1px solid #D8D5CC; }')
        side.setObjectName('Side')
        side.setFixedWidth(360)
        sdl = QtWidgets.QVBoxLayout(side)
        sdl.setContentsMargins(1, 0, 0, 0)
        sdl.addWidget(self.rail)
        bl.addWidget(side)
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
        for keys, slot in (('Ctrl+=', lambda: self.set_scale(self.tiles.k + 0.1)),
                           ('Ctrl++', lambda: self.set_scale(self.tiles.k + 0.1)),
                           ('Ctrl+-', lambda: self.set_scale(self.tiles.k - 0.1)),
                           ('Ctrl+0', lambda: self.set_scale(1.0))):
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
        self.verify_action = connection.addAction('Read back after writes')
        self.verify_action.setCheckable(True)
        self.verify_action.setChecked(self.s.verify)
        self.verify_action.setToolTip('Read every register back right after writing it (the Read back switch)')
        self.verify_action.triggered.connect(self.set_verify)
        action(connection, 'Transfer log', lambda: self.rail.show_page('log'))
        self.sim_action = connection.addAction('Simulate hardware')
        self.sim_action.setCheckable(True)
        self.sim_action.triggered.connect(self.set_simulate)
        registers = bar.addMenu('&Registers')
        action(registers, 'Read all chips', lambda: self.run(self.s.read_all), 'F5')
        action(registers, 'Write pending changes', lambda: self.run(self.s.write_all), 'F9')
        action(registers, 'Read selected	R', lambda: self.run(self.s.read_selected))
        action(registers, 'Write selected	W', lambda: self.run(self.s.write_selected))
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
        registers.addSeparator()
        action(registers, 'Save preset', self.save_preset)
        action(registers, 'Sweep selected variable…', lambda: self.sweep_dialog(None))
        action(registers, 'Add lookup table…', self.add_lookup)
        view = bar.addMenu('&View')
        action(view, 'Register tiles', lambda: self.set_view(0), 'Ctrl+1')
        action(view, 'Bits overview', lambda: self.set_view(1), 'Ctrl+2')
        action(view, 'Variables (fields split, buses joined)', lambda: self.set_view(2), 'Ctrl+3')
        view.addSeparator()
        action(view, 'Details of the selection', self.show_details, 'Ctrl+I')
        view.addSeparator()
        self.unsent_menu = view.addMenu('Unsent colour')
        self.unsent_menu.aboutToShow.connect(self._fill_unsent_menu)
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
            if self.rail.page() != 'details':
                self._page_before_edit = self.rail.page()
            self.rail.show_page('details')
        elif self._page_before_edit:
            self.rail.show_page(self._page_before_edit)
            self._page_before_edit = None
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
        if i is not None:
            self.delete_registers([i])

    def delete_registers(self, indices):
        if not indices or self.runner.busy:
            return
        reg = self.s.reg(indices[0])
        watches, groups = self.s.layout_refs(indices)
        text = ('Delete A%d %s?' % (reg.addr, reg.title()) if len(indices) == 1 else
                'Delete %d registers: %s?' % (len(indices), m.RegisterGroup('', [self.s.reg(i).addr for i in indices])
                                              .range_text()))
        it = 'it' if len(indices) == 1 else 'them'
        if watches:
            text += '\n\nWatches using %s are deleted too: %s' % (it, ', '.join(watches))
        if groups:
            text += '\n\n%s removed from the group%s %s.' % ('It is' if it == 'it' else 'They are',
                                                         's' if len(groups) > 1 else '', ', '.join(groups))
        if QtWidgets.QMessageBox.question(self, 'Delete register', text) == QtWidgets.QMessageBox.Yes:
            self.run(self.s.delete_registers, list(indices))

    def group_from_selection(self, name=''):
        """Make the selected registers a register group at once (no dialog); its name, the
        address range unless given, is ready to be typed over in the group inspector."""
        if self.runner.busy:
            return
        if self.run(self.s.group_from_selection, name) is None and self.s.sel[0] == 'group':
            if not name.strip():
                self.group_insp.name.setFocus()
                self.group_insp.name.selectAll()

    # ------------------------------------------------------------ right-click menus
    UNSENT_COLORS = (('Orange (default)', ORANGE_SOFT), ('Yellow', '#FFF0A8'), ('Green', '#D9F2D6'),
                     ('Teal', '#CDEDEA'), ('Lavender', '#E9E0F7'), ('Pink', '#FADDE4'), ('Grey', '#E3E1DA'))

    TILE_COLORS = (('Red', '#F4B6B0'), ('Orange', '#F9CF9A'), ('Yellow', '#FBEA8C'), ('Green', '#BFE3B4'),
                   ('Teal', '#B2E0DA'), ('Blue', '#BCD3F2'), ('Purple', '#D5C4EF'), ('Grey', '#D6D3CB'))

    def show_menu(self, menu, pos):
        if menu is not None and not self.runner.busy:
            menu.exec_(pos)
        if menu is not None:
            menu.deleteLater()

    def _color_menu(self, menu, indices):
        """Background colour of these registers' tiles, kept in the profile."""
        sub = menu.addMenu('Background colour')
        now = {self.s.reg(i).color.upper() for i in indices}
        current = now.pop() if len(now) == 1 else None
        for name, value in (('Default', ''),) + self.TILE_COLORS:
            pix = QtGui.QPixmap(14, 14)
            pix.fill(QtGui.QColor(value or '#FFFFFF'))
            if not value:                       # the default tile: white, with its usual frame
                painter = QtGui.QPainter(pix)
                painter.setPen(QtGui.QColor('#BDB8AC'))
                painter.drawRect(0, 0, 13, 13)
                painter.end()
            a = sub.addAction(QtGui.QIcon(pix), name, lambda c=value: self.s.set_color(indices, c))
            a.setCheckable(True)
            a.setChecked(current == value.upper())
            if not value:
                sub.addSeparator()
        sub.addSeparator()
        sub.addAction('Custom…', lambda: self._custom_color(indices))
        return sub

    def _custom_color(self, indices):
        c = QtWidgets.QColorDialog.getColor(QtGui.QColor(self.s.reg(indices[0]).color or '#FFFFFF'), self,
                                            'Background colour')
        if c.isValid():
            self.s.set_color(indices, c.name())

    def _fill_unsent_menu(self):
        """View > Unsent colour: the background of registers whose changes are not written yet."""
        sub = self.unsent_menu
        sub.clear()
        current = self.tiles.unsent_soft.upper()
        for name, value in self.UNSENT_COLORS:
            pix = QtGui.QPixmap(14, 14)
            pix.fill(QtGui.QColor(value))
            a = sub.addAction(QtGui.QIcon(pix), name, lambda c=value: self.set_unsent_color(c))
            a.setCheckable(True)
            a.setChecked(current == value.upper())
        sub.addSeparator()
        sub.addAction('Custom…', self._custom_unsent_color)

    def _custom_unsent_color(self):
        c = QtWidgets.QColorDialog.getColor(QtGui.QColor(self.tiles.unsent_soft), self, 'Background of unsent registers')
        if c.isValid():
            self.set_unsent_color(c.name())

    def set_unsent_color(self, background):
        self.tiles.set_unsent_color(background)
        self.vargrid.set_unsent_color(background)
        self.settings.setValue('unsent_color', background)
        self._legend()

    def register_menu(self, i):
        """Right-click on a tile or a bits-overview row (the old table's context menu)."""
        s = self.s
        if s.sel[0] == 'regs' and i in s.multi:
            return self.selection_menu()
        menu = QtWidgets.QMenu(self)
        if i is not None and 0 <= i < len(s.profile.registers):
            s.select_reg(i)
            reg, k = s.reg(i), s.chip
            head = menu.addAction('A%d  %s' % (reg.addr, reg.title()))
            head.setEnabled(False)
            menu.addSeparator()
            menu.addAction('Details', self.show_details)
            menu.addAction('Read', lambda: self.run(s.read_one, i)).setEnabled(s.online(k))
            menu.addAction('Write', lambda: self.run(s.write_one, i)).setEnabled(
                s.online(k) and not reg.ro and s.val[k][i] is not None)
            menu.addSeparator()
            menu.addAction(self.copy_action)
            menu.addAction(self.paste_action)
            menu.addAction('Fill down…', lambda: self.fill_down_dialog(i)).setEnabled(
                s.val[k][i] is not None and i < len(s.profile.registers) - 1)
            if len(s.profile.chips) > 1:
                menu.addAction('Copy to all chips', lambda: self.run(s.copy_to_all, i))
            menu.addSeparator()
            self._color_menu(menu, [i])
            menu.addSeparator()
            menu.addAction('Insert register after', self.add_register)
            menu.addAction('Delete register…', lambda: self.delete_register(i)).setEnabled(len(s.profile.registers) > 1)
        else:
            menu.addAction('Add register', self.add_register)
        menu.addAction('Add registers…', self.add_registers_dialog)
        menu.addSeparator()
        menu.addAction('Done editing' if self.editing else 'Edit layout', lambda: self.set_editing(not self.editing))
        menu.addAction('Profile and chips…', self.profile_dialog)
        return menu

    def selection_menu(self):
        """Right-click inside a box / Ctrl selection: act on every selected register or variable."""
        s = self.s
        idx = s.selected_regs()
        addrs = [s.reg(i).addr for i in idx]
        online = s.online(s.chip)
        menu = QtWidgets.QMenu(self)
        if s.sel[0] == 'vars':
            head = menu.addAction('%d variables · %s' % (len(s.multi_vars), ', '.join(w.name for w in s.multi_vars)[:60]))
        else:
            head = menu.addAction('%d registers · %s' % (len(idx), m.RegisterGroup('', addrs).range_text()))
        head.setEnabled(False)
        menu.addSeparator()
        menu.addAction('Read selected', lambda: self.run(s.read_selection)).setEnabled(online)
        menu.addAction('Write selected', lambda: self.run(s.write_selection)).setEnabled(online)
        menu.addSeparator()
        menu.addAction(self.copy_action)
        menu.addAction(self.paste_action)
        menu.addAction('Set all to…', self.set_all_dialog)
        menu.addAction('All bits 1', lambda: self.run(s.set_selection_bits, True))
        menu.addAction('All bits 0', lambda: self.run(s.set_selection_bits, False))
        menu.addSeparator()
        menu.addAction('Create group', self.group_from_selection)
        if s.sel[0] == 'vars':
            menu.addAction('Join into one variable', lambda: self.run(s.join_vars, list(s.multi_vars)))
            return menu
        self._color_menu(menu, idx)
        layout = menu.addMenu('Layout')
        layout.addAction('Width…', self.width_dialog)
        layout.addAction('Read-only', lambda: self.run(lambda: s.set_registers(idx, ro=True)))
        layout.addAction('Writable', lambda: self.run(lambda: s.set_registers(idx, ro=False)))
        layout.addSeparator()
        layout.addAction('Delete %d registers…' % len(idx), lambda: self.delete_registers(idx)).setEnabled(
            len(idx) < len(s.profile.registers))
        menu.addSeparator()
        menu.addAction('Done editing' if self.editing else 'Edit layout', lambda: self.set_editing(not self.editing))
        return menu

    def set_all_dialog(self):
        s = self.s
        if s.sel[0] == 'vars':
            ws = list(s.multi_vars)
            text, ok = QtWidgets.QInputDialog.getText(self, 'Set all', 'Value for the %d selected variables '
                                                      '(decimal, 0x… or 0b…):' % len(ws))
            if ok and text.strip():
                self.run(s.set_vars_text, ws, text)
            return
        idx = s.selected_regs()
        text, ok = QtWidgets.QInputDialog.getText(self, 'Set all', 'Value for the %d selected registers '
                                                  '(decimal, 0x… or 0b…):' % len(idx))
        if ok and text.strip():
            self.run(s.set_many, idx, text)

    def width_dialog(self):
        s = self.s
        idx = s.selected_regs()
        top = 11 if s.profile.protocol == m.CA else 13
        w, ok = QtWidgets.QInputDialog.getInt(self, 'Width', 'Width in bits for the %d selected registers:' % len(idx),
                                              max(s.reg(i).width for i in idx), 1, top)
        if ok:
            self.run(lambda: s.set_registers(idx, width=w))

    def _delete_watch(self, wi):
        w = self.s.profile.watches[wi]
        what = 'Split %s back into its fields?' % w.name if w.src == 'names' else 'Delete variable %s?' % w.name
        if QtWidgets.QMessageBox.question(self, 'Variable', what) == QtWidgets.QMessageBox.Yes:
            self.s.delete_watch(wi)

    def _rename_watch(self, wi):
        name, ok = QtWidgets.QInputDialog.getText(self, 'Rename variable', 'Name:', text=self.s.profile.watches[wi].name)
        if ok:
            self.run(self.s.rename_watch, wi, name)

    def group_menu(self, gi):
        s = self.s
        if not 0 <= gi < len(s.profile.groups):
            return None
        s.select_group(gi)
        group = s.profile.groups[gi]
        indices = [s.profile.index(a) for a in group.addresses]
        menu = QtWidgets.QMenu(self)
        head = menu.addAction('Group %s · %d registers' % (group.name, len(indices)))
        head.setEnabled(False)
        menu.addSeparator()
        menu.addAction(self.read_group_action)
        menu.addAction(self.write_group_action)
        menu.addSeparator()
        menu.addAction(self.copy_action)
        menu.addAction(self.paste_action)
        menu.addAction('All bits 1', lambda: self.run(s.set_group_bits, gi, True, self.group_insp.scope.isChecked()))
        menu.addAction('All bits 0', lambda: self.run(s.set_group_bits, gi, False, self.group_insp.scope.isChecked()))
        menu.addAction('Select its registers', lambda: s.select_regs(indices))
        menu.addSeparator()
        menu.addAction('Save as preset', lambda: self.save_preset(gi))
        menu.addAction('Edit range…', self.edit_group)
        menu.addAction('Delete group…', self.delete_group)
        return menu

    def var_menu(self, j):
        """Right-click on a tile of the variable view."""
        s, grid = self.s, self.vargrid
        if s.sel[0] == 'vars' and 0 <= j < len(grid.vars) and grid.vars[j].bits in [w.bits for w in s.multi_vars]:
            return self.selection_menu()
        menu = QtWidgets.QMenu(self)
        if not 0 <= j < len(grid.vars):
            menu.addAction('Register tiles', lambda: self.set_view(0))
            return menu
        w = grid.vars[j]
        s.select_var(w)
        online, ro = s.online(s.chip), s.var_ro(w)
        head = menu.addAction('%s  %s' % (w.name, w.range_text()))
        head.setEnabled(False)
        menu.addSeparator()
        menu.addAction('Details', self.show_details)
        menu.addAction('Read', lambda: self.run(s.read_var, w)).setEnabled(online)
        menu.addAction('Write', lambda: self.run(s.write_var, w)).setEnabled(online and s.var_pending(w))
        menu.addSeparator()
        menu.addAction(self.copy_action)
        menu.addAction(self.paste_action)
        menu.addAction('Step up (+)', lambda: self.run(s.step_var, w, 1)).setEnabled(not ro)
        menu.addAction('Step down (−)', lambda: self.run(s.step_var, w, -1)).setEnabled(not ro)
        menu.addAction('Sweep…', lambda: self.sweep_dialog(w)).setEnabled(not ro)
        menu.addSeparator()
        menu.addAction('Create group', self.group_from_selection)
        wi = s.watch_index(w)
        menu.addSeparator()
        menu.addAction('Reverse bit order', lambda: self.run(s.reverse_var, w)).setEnabled(w.width > 1)
        if wi is not None:                      # joined from names or made by hand
            menu.addAction('Rename…', lambda: self._rename_watch(wi))
            menu.addAction('Edit bits', lambda: s.start_pick(edit=wi))
            menu.addAction('Split into its fields…' if w.src == 'names' else 'Delete variable…',
                           lambda: self._delete_watch(wi))
        first = s.profile.index(w.bits[-1][0])
        menu.addAction('Show its register', lambda: (self.set_view(0), s.select_reg(first), self.tiles.ensure_visible(first)))
        self._color_menu(menu, list(s.var_masks(w)))
        return menu

    # ------------------------------------------------------------ presets
    def save_preset(self, gi=None, name=''):
        """Keep the current values: of the selected (or given) register group, else of every register."""
        if gi is None and self.s.sel[0] == 'group':
            gi = self.s.sel[1]
        self.run(self.s.save_preset, name, gi)

    def apply_preset(self, n, write=False):
        if not 0 <= n < len(self.s.profile.presets) or self.runner.busy:
            return
        self.backup('before %s' % self.s.profile.presets[n].name)
        self.run(self.s.apply_preset, n, write)

    def preset_menu(self, n):
        s = self.s
        if not 0 <= n < len(s.profile.presets):
            return None
        pr = s.profile.presets[n]
        menu = QtWidgets.QMenu(self)
        head = menu.addAction('Preset %s%s' % (pr.name, ' · group ' + pr.scope if pr.scope else ''))
        head.setEnabled(False)
        menu.addSeparator()
        menu.addAction('Load as unsent changes', lambda: self.apply_preset(n))
        menu.addAction('Load and write', lambda: self.apply_preset(n, write=True)).setEnabled(
            any(s.online(k) for k in range(len(s.profile.chips))))
        menu.addSeparator()
        menu.addAction('Update from current values', lambda: self.run(s.update_preset, n))
        menu.addAction('Rename…', lambda: self._rename_preset(n))
        menu.addAction('Export as settings file…', lambda: self.export_settings_dialog(n))
        menu.addSeparator()
        menu.addAction('Delete preset…', lambda: self._delete_preset(n))
        return menu

    def _rename_preset(self, n):
        name, ok = QtWidgets.QInputDialog.getText(self, 'Rename preset', 'Name:', text=self.s.profile.presets[n].name)
        if ok:
            self.run(self.s.rename_preset, n, name)

    def _delete_preset(self, n):
        if QtWidgets.QMessageBox.question(self, 'Delete preset', 'Delete preset %s?' %
                                          self.s.profile.presets[n].name) == QtWidgets.QMessageBox.Yes:
            self.s.delete_preset(n)

    # ------------------------------------------------------------ settings files (name, value)
    def apply_settings_dialog(self):
        """Apply one or more 'name, value' files in order; each is all or nothing."""
        if self.runner.busy:
            return
        paths, _ = QtWidgets.QFileDialog.getOpenFileNames(self, 'Apply settings files (applied in the order chosen)',
                                                          self._dir(), SETTINGS_FILTER)
        if not paths:
            return
        self.backup('before settings')
        self._apply_settings_files(paths)

    def _apply_settings_files(self, paths):
        for n, path in enumerate(paths):
            try:
                with open(path, 'rb') as f:
                    raw = f.read()
                try:
                    text = raw.decode('utf-8-sig')
                except UnicodeDecodeError:
                    text = raw.decode('cp932', errors='replace')         # files saved by Japanese Excel
            except OSError as e:
                self._show_error(e)
                return
            err = self.run(self.s.apply_settings, text, os.path.basename(path))
            if err:
                QtWidgets.QMessageBox.warning(self, 'Settings not applied', err)
                return
            if self.runner.busy:                # auto-write: the next file waits for this one
                self._settings_queue = paths[n + 1:]
                return

    def export_settings_dialog(self, n=None):
        """The current chip's variables as 'name,value' lines (a preset: load it first)."""
        s = self.s
        scope = s.profile.groups[s.sel[1]].name if n is None and s.sel[0] == 'group' else ''
        if n is not None:
            scope = s.profile.presets[n].scope
        text = s.settings_text(scope)
        if not text:
            s.say('Nothing known to export · read the chip first')
            return
        base = (s.profile.presets[n].name if n is not None else scope or s.profile.name) + '.settings.csv'
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, 'Export settings', os.path.join(
            self._dir(), re.sub(r'[\\/:*?"<>|]+', '_', base)), 'Settings (*.csv)')
        if path:
            try:
                with open(path, 'w', encoding='utf-8', newline='') as f:
                    f.write(text)
            except OSError as e:
                self._show_error(e)
            else:
                s.say('Exported %d values to %s' % (text.count('\n') - 1, os.path.basename(path)))

    # ------------------------------------------------------------ automatic backups
    def backups_dir(self):
        return os.environ.get('SPICONTROL_BACKUPS') or os.path.join(
            os.environ.get('LOCALAPPDATA') or os.path.expanduser('~'), 'OkadaLab', 'SPIControl', 'backups')

    def backup(self, reason):
        """Save the known values before they are replaced (keep the newest BACKUPS_KEPT per profile)."""
        s = self.s
        if s.profile is None or not any(s.values_dict().values()):
            return None
        try:
            folder = self.backups_dir()
            os.makedirs(folder, exist_ok=True)
            safe = re.sub(r'[^\w.-]+', '_', s.profile.name)[:60] or 'profile'
            old = sorted(glob.glob(os.path.join(folder, safe + '_*.values.json')),
                         key=lambda f: (os.path.getmtime(f), f))               # oldest first
            if old:
                now = {label: {int(a): v for a, v in regs.items()} for label, regs in s.values_dict().items()}
                if m.load_values(old[-1]) == now:
                    return old[-1]          # nothing changed since the last backup
            now = time.time()
            path = os.path.join(folder, '%s_%s-%03d_%s.values.json' % (
                safe, time.strftime('%Y%m%d-%H%M%S', time.localtime(now)), int(now * 1000) % 1000,
                re.sub(r'[^\w.-]+', '_', reason)[:40]))
            m.save_values(s, path)
            for extra in old[:max(0, len(old) + 1 - BACKUPS_KEPT)]:
                os.remove(extra)
            return path
        except Exception:
            traceback.print_exc()
            s.say('Could not save a backup of the values (see the console)')
            return None

    # ------------------------------------------------------------ transfer log
    def logs_dir(self):
        return os.environ.get('SPICONTROL_LOGS') or os.path.join(
            os.environ.get('LOCALAPPDATA') or os.path.expanduser('~'), 'OkadaLab', 'SPIControl', 'logs')

    def open_log_file(self):
        path = self.transfer_log.path()
        if not os.path.exists(path):
            return self.s.say('Nothing logged today yet · %s' % path)
        QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(path))

    def open_logs_folder(self):
        folder = self.logs_dir()
        os.makedirs(folder, exist_ok=True)
        QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(folder))

    def open_backups(self):
        folder = self.backups_dir()
        os.makedirs(folder, exist_ok=True)
        QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(folder))
        self.s.say('Backups: %s · File ▸ Load values… loads one' % folder)

    # ------------------------------------------------------------ lookup tables
    def add_lookup(self):
        if self.runner.busy:
            return
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, 'Lookup table (CSV with a header row)', self._dir(),
                                                        'Tables (*.csv *.txt *.tsv);;All files (*)')
        if not path:
            return
        try:
            with open(path, 'r', encoding='utf-8-sig') as f:
                columns, rows = m.read_table_text(f.read())
        except (OSError, UnicodeDecodeError, ValueError) as e:
            QtWidgets.QMessageBox.warning(self, 'Not a table', '%s\n\n%s' % (path, e))
            return
        self._lookup_dialog(os.path.splitext(os.path.basename(path))[0], columns, rows)

    def edit_lookup(self, n):
        if n is not None and 0 <= n < len(self.s.profile.lookups):
            lu = self.s.profile.lookups[n]
            self._lookup_dialog(lu.name, lu.columns, lu.rows, lu.targets, n)

    def _lookup_dialog(self, name, columns, rows, targets=None, n=None):
        dialog = LookupDialog(self.s, name, columns, rows, targets, n, self)
        try:
            dialog.exec_()
        finally:
            dialog.deleteLater()

    def delete_lookup(self, n):
        if n is not None and 0 <= n < len(self.s.profile.lookups) and QtWidgets.QMessageBox.question(
                self, 'Delete lookup table', 'Delete %s?' % self.s.profile.lookups[n].name) == QtWidgets.QMessageBox.Yes:
            self.s.delete_lookup(n)

    def lookup_menu(self, n):
        if not 0 <= n < len(self.s.profile.lookups):
            return None
        self.s.select_lookup(n)
        menu = QtWidgets.QMenu(self)
        head = menu.addAction('Lookup table %s' % self.s.profile.lookups[n].name)
        head.setEnabled(False)
        menu.addSeparator()
        menu.addAction('Targets…', lambda: self.edit_lookup(n))
        menu.addAction('Delete table…', lambda: self.delete_lookup(n))
        return menu

    # ------------------------------------------------------------ sweep
    def sweep_dialog(self, w=None):
        s = self.s
        w = w or s.selected_var()
        if w is None:
            s.say('Select a variable (a watch, or a tile in the Variables view) to sweep.')
            return
        if self.runner.busy:
            return
        folder = os.path.dirname(s.profile.path) if s.profile.path else self._dir()
        dialog = SweepDialog(s, w, folder, self)
        try:
            if dialog.exec_():
                self.run(s.sweep, *dialog.params())
        finally:
            dialog.deleteLater()

    def set_verify(self, on):
        self.s.verify = bool(on)
        self.settings.setValue('verify', bool(on))
        self.verify_action.setChecked(bool(on))
        self.readback_btn.setChecked(bool(on))
        self.s.say('Read back after writes %s' % ('on' if on else 'off'))

    def set_scale(self, k):
        self.tiles.set_scale(k)

    def fill_down_dialog(self, i):
        s = self.s
        regs = s.profile.registers
        text, ok = QtWidgets.QInputDialog.getText(
            self, 'Fill down', 'Copy the value of A%d (%s) into the writable registers after it, up to:'
            % (regs[i].addr, s.val[s.chip][i]), text='A%d' % regs[min(i + 1, len(regs) - 1)].addr)
        if not ok:
            return
        match = re.fullmatch(r'\s*[Aa]?(\d+)\s*', text)
        if not match:
            s.say('Type an address such as A20.')
            return
        self.run(s.fill_down, i, int(match.group(1)))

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
        if kind == 'reg' and self.stack.currentIndex() == 2:
            j = self.vargrid.show_var_of(i)
            if j is not None:
                self.s.select_var(self.vargrid.vars[j])
            self.s.say('A%d %s · match %d of %d%s' % (self.s.reg(i).addr, self.s.reg(i).title(), n % len(hits) + 1,
                       len(hits), ' · Enter for the next' if len(hits) > 1 else ''))
        elif kind == 'reg':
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
        import updater
        if not updater.in_bundle(__file__):
            if not silent:                  # installed with uv / pip, or run from a git checkout
                QtWidgets.QMessageBox.information(
                    self, 'Updates', 'Only the portable bundle updates itself.\n\n'
                    'Installed with uv:  uv tool upgrade spicontrol\nRun from a git checkout:  git pull')
            return
        if self._updating:
            return
        self._updating = True

        def work():
            newer = updater.check_update()
            try:
                self.update_checked.emit(newer, silent)
            except RuntimeError:            # the window is gone
                pass
        threading.Thread(target=work, daemon=True).start()

    def _update_checked(self, newer, silent):
        if self._closing or self._closed:           # the answer came after the window closed
            self._updating = False
            return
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
        self._installing = True

        def work():
            import updater
            ok = bool(updater.update_main())
            try:
                self.update_finished.emit(ok)
            except RuntimeError:
                pass
        # Not a daemon: the process must not end halfway through replacing program files.
        threading.Thread(target=work).start()

    def _update_finished(self, ok):
        self._updating = self._installing = False
        if self._closing or self._closed:
            return
        if ok:
            self.s.say('Update installed · restart SPI Control to use it')
            QtWidgets.QMessageBox.information(self, 'Update complete', 'The update is installed.\n'
                                              'Restart SPI Control to use the new version.')
        else:
            self.s.say('Update failed · nothing was changed')
            QtWidgets.QMessageBox.warning(self, 'Update failed', 'The update failed; nothing was changed.\n'
                                          'Please try again later.')

    def new_group(self):
        if self.s.sel[0] in ('regs', 'vars'):   # Ctrl+G on a box selection: the group, right away
            return self.group_from_selection()
        self.s.cancel_pick()
        self._group_dialog()

    def edit_group(self, gi=None):
        if gi is None and self.s.sel[0] == 'group':
            gi = self.s.sel[1]
        if gi is not None and 0 <= gi < len(self.s.profile.groups):
            self._group_dialog(gi)

    def _group_dialog(self, gi=None):
        dialog = RegisterGroupDialog(self.s, self, gi)
        try:
            dialog.exec_()
        finally:
            dialog.deleteLater()

    def delete_group(self, gi=None):
        if gi is None and self.s.sel[0] == 'group':
            gi = self.s.sel[1]
        if gi is not None and 0 <= gi < len(self.s.profile.groups):
            name = self.s.profile.groups[gi].name
            n = sum(1 for pr in self.s.profile.presets if pr.scope == name)
            if QtWidgets.QMessageBox.question(self, 'Delete group', 'Delete group %s%s?' % (
                    name, ' and its %d preset%s' % (n, '' if n == 1 else 's') if n else '')) == QtWidgets.QMessageBox.Yes:
                self.s.delete_group(gi)

    def read_selected_group(self):
        if self.s.sel[0] == 'group':
            self.run(self.s.read_group, self.s.sel[1], self.group_insp.scope.isChecked())

    def write_selected_group(self):
        if self.s.sel[0] == 'group':
            self.run(self.s.write_group, self.s.sel[1], self.group_insp.scope.isChecked())

    def _scale_changed(self, k, save=True):
        for grid in (self.tiles, self.vargrid):         # both views share one zoom
            if abs(grid.k - k) > 1e-6:
                grid.set_scale(k)
        self.zoom_label.setText('%d%%' % round(k * 100))
        if save:
            self.settings.setValue('tile_scale', k)

    def _file_menu(self, menu):
        for item in (('Open profile or old table…', self.open_dialog, 'Ctrl+O'),
                     ('Save profile as…', self.save_profile_dialog, 'Ctrl+S'), None,
                     ('Save values…', self.save_values_dialog, None),
                     ('Load values…', self.load_values_dialog, None), None,
                     ('Apply settings file…', self.apply_settings_dialog, 'Ctrl+Shift+O'),
                     ('Export settings…', self.export_settings_dialog, None),
                     ('Backups folder', self.open_backups, None), None,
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
        if kinds & {'profile', 'names', 'layout', 'colors', 'watches', 'groups', 'presets', 'lookups', 'steps'}:
            self._update_title()
            self.find_model.setStringList(s.find_entries())
        if 'profile' in kinds:
            self._insp_key = None
            self._lookup_key = None
            self.group_insp.gi = None
            self.group_insp.scope.setChecked(False)
            kinds = kinds | {'links', 'watches', 'groups', 'presets', 'lookups', 'layout'}
        if 'layout' in kinds:
            self.tiles.relayout()
            self.bitsmap.relayout()
        if kinds & {'layout', 'watches', 'names'}:
            self.vargrid.relayout()
        if kinds & {'profile', 'links', 'chip'}:
            self._build_chip_tabs()
        self.tiles.update()
        self.vargrid.update()
        self.bitsmap.update()
        self.links_btn.updateGeometry()
        self.links_btn.update()
        self._refresh_header()
        k = s.chip
        link = s.chip_link(k)
        if self.stack.currentIndex() == 2:
            joined = sum(1 for w in s.profile.watches if w.src == 'names')
            self.meta.setText('%d variables · %d joined from field names, %d of your own · %s via %s' % (
                len(self.vargrid.vars), joined, len(s.profile.watches) - joined, s.profile.chips[k].label,
                link.short if link else '?'))
            self.meta.setToolTip('Names not joined (gaps, or one field holding several signals that do not add up '
                                 'to its width): %s' % ', '.join(s.profile.skipped) if s.profile.skipped else '')
        else:
            self.meta.setText('%d registers · %s via %s' % (len(s.profile.registers), s.profile.chips[k].label,
                                                              link.short if link else '?'))
            self.meta.setToolTip('')
        self.banner.setVisible(not s.online(k))
        if not s.online(k):
            self.banner_text.setText('%s hangs on %s, which is not connected. You can still edit; changes wait '
                                     'until it is back.' % (s.profile.chips[k].label, link.name if link else s.profile.chips[k].link))
        self.rail.refresh(kinds | {'values'})
        self.pick_btn.setChecked(s.pick is not None)
        self.pick_btn.setText('Exit picking' if s.pick is not None else '+ Variable')
        if kinds & {'pick', 'profile'}:
            self.pick_panel.refresh()
            self.insp_stack.setVisible(s.pick is None)
            if s.pick is not None:
                self.set_view(0)
                self.rail.show_page('details')          # the picker lives on Details
                self.insp_scroll.verticalScrollBar().setValue(0)
        self._refresh_inspector(kinds)
        if kinds & {'select', 'profile'} and s.sel != self._last_sel:
            if 'profile' not in kinds and s.sel[0] == 'group' and self.rail.page() != 'groups':
                self.rail.show_page('groups')           # a group was just selected or made
            elif 'profile' not in kinds and s.sel[0] == 'lookup':
                self.rail.show_page('tables')
            self._last_sel = s.sel
        self.status_text.setText(s.status)
        if 'links' in kinds and self.links_panel.isVisible():
            self.links_panel.rebuild()

    def _legend(self):
        self.legend.setText('<span style="color:#1D4E89">■</span> 1 &nbsp; <span style="color:#D3CFC5">■</span> 0 &nbsp; '
                            '<span style="color:%s">●</span> unsent &nbsp; <b>≠</b> chips differ &nbsp; '
                            '<span style="color:#BDB8AC">- - -</span> click to type &nbsp; '
                            'drag or Ctrl+click to select several' % self.tiles.unsent)

    def _update_title(self):
        name = self.s.profile.name + ('  •' if self.s.dirty else '')
        self.prof_label.setText(name)
        self.prof_label.setToolTip('%s\n\n%sClick: profile and chips' % (
            profile_summary(self.s), 'Changed · File ▸ Save profile as… keeps it\n' if self.s.dirty else ''))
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

    def show_details(self):
        """The Details page of the right panel: the inspector of the selection."""
        self.rail.show_page('details')

    def _refresh_inspector(self, kinds):
        s = self.s
        kind, n = s.sel
        p = s.profile
        # the Tables page (the Groups page refreshes its own panel)
        if kind == 'lookup' and n < len(p.lookups):
            key = ('lu', n, id(p.lookups[n]))
            if key != self._lookup_key or kinds & {'profile', 'lookups'}:
                self._lookup_key = key
                if kinds & {'profile', 'lookups'}:
                    self.lookup_insp.key = None
                self.lookup_insp.show_lookup(n)
            else:
                self.lookup_insp.update_values()
        # the bar above the tiles while several are selected
        multi = (kind == 'regs' and bool(s.multi)) or (kind == 'vars' and bool(s.multi_vars))
        self.sel_bar.setVisible(multi)
        if multi:
            self.sel_bar.update_values()
        # Details
        if kind == 'watch' and n < len(p.watches):
            self.insp_stack.setCurrentWidget(self.watch_insp)
            key = ('w', n, id(p.watches[n]))
            if key != self._insp_key or kinds & {'profile', 'watches'}:
                self._insp_key = key
                self.watch_insp.key = None if kinds & {'profile', 'watches'} else self.watch_insp.key
                self.watch_insp.show_watch(n)
            else:
                self.watch_insp.update_values()
        elif kind == 'var' and s.var is not None:
            self.insp_stack.setCurrentWidget(self.watch_insp)
            key = ('v', tuple(s.var.bits))
            if key != self._insp_key or kinds & {'profile', 'watches', 'layout'}:
                self._insp_key = key
                self.watch_insp.key = None
                self.watch_insp.show_var(s.selected_var())
            else:
                self.watch_insp.update_values()
        else:
            regs = s.selected_regs()
            i = n if kind == 'reg' and n < len(p.registers) else regs[0] if regs else 0
            if self.editing:
                self.insp_stack.setCurrentWidget(self.layout_insp)
                self._insp_key = ('l', i)
                self.layout_insp.show_reg(i)
            else:
                self.insp_stack.setCurrentWidget(self.reg_insp)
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
                          'read_watch', 'write_watch', 'read_group', 'write_group', 'read_selection', 'write_selection',
                          'read_var', 'write_var', 'sweep', 'read_selected', 'write_selected'}
            auto_methods = {'set_value', 'set_field', 'toggle_bit', 'type_value', 'copy_to_all',
                            'set_watch', 'type_watch', 'toggle_watch_bit', 'paste_values', 'fill_down', 'set_many',
                            'set_var', 'type_var', 'toggle_var_bit', 'step_var', 'set_vars_text', 'set_selection_bits',
                            'set_group_bits', 'apply_settings', 'apply_lookup_row', 'apply_preset'}
            if (name in io_methods or (self.s.auto and name in auto_methods) or
                    (name == 'apply_preset' and len(args) > 1 and args[1])):          # Load and write
                if name in ('type_value', 'type_watch', 'type_var'):
                    v, err = (m.parse_value(args[1], self.s.reg(args[0]).full) if name == 'type_value'
                              else m.parse_watch_value(args[1], self.s.profile.watches[args[0]] if name == 'type_watch'
                                                       else args[0]))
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
        queue, self._settings_queue = self._settings_queue, None
        if job.method == 'apply_settings' and job.error is None:
            if job.result:                      # the file was refused (all or nothing)
                QtWidgets.QMessageBox.warning(self, 'Settings not applied', job.result)
            elif queue:
                self._apply_settings_files(queue)

    def _progress(self, text):
        """Status lines a long job (a sweep, a group) reports while it runs."""
        if not self._closing:
            self.status_text.setText(text)

    def set_view(self, n):
        if n == 2:                              # values only: leave layout editing and bit picking
            if self.editing:
                self.set_editing(False)
            if self.s.pick is not None:
                self.s.cancel_pick()
        self.stack.setCurrentIndex(n)
        (self.tiles_btn, self.bits_btn, self.vars_btn)[n].setChecked(True)
        self.heading.setText('Variables' if n == 2 else 'Register array')
        self.settings.setValue('view', n)
        if n == 1:
            self.bitsmap.relayout()
        elif n == 2:
            self.vargrid.relayout()
            self.vargrid._show_selection()
        if self.s.profile is not None:
            self.on_change({'view'})            # the line under the heading depends on the view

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
        box = QtWidgets.QMessageBox(QtWidgets.QMessageBox.Question, 'Unsaved profile',
                                    'The profile %s was changed (layout, watches, groups, presets or tables). '
                                    'Save it first?' % self.s.profile.name,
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
            elif path.lower().endswith(('.txt', '.map')):          # address width names, one per line
                with open(path, 'rb') as f:
                    raw = f.read()
                try:
                    text = raw.decode('utf-8-sig')
                except UnicodeDecodeError:
                    text = raw.decode('cp932', errors='replace')
                profile, values = m.profile_from_map(text, os.path.splitext(os.path.basename(path))[0], path)
            else:
                import FileIO
                data, shortcut = FileIO.load(path)
                rows = data.to_dict('records')
                name = os.path.splitext(os.path.basename(path))[0]
                profile, values = m.profile_from_table(rows, name, path)
                if shortcut is not None:
                    records = shortcut.to_dict('records')
                    profile.watches += m.watches_from_shortcuts(rows, records)
                    profile.groups += m.groups_from_shortcuts(rows, records)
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
        if self._installing:
            QtWidgets.QMessageBox.information(self, 'Update in progress', 'The update is being installed.\n'
                                              'Close SPI Control when it has finished.')
            return
        if not self._closing and not self._confirm_discard():
            return
        if not self._closing:
            self.backup('on close')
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


def teardown(app, win):
    """Release the Qt objects in a fixed order before Python exits.

    Left to itself, Python frees the QApplication before the window (main's locals, module
    globals) and sip then destroys whatever is still alive in an address-dependent order, so
    about one exit in fifty crashed after a quit during a transfer.  Here: stop the IO thread,
    save the settings, deliver what is still queued while everything is alive, delete the
    popup and then the window (with its IO runner and thread) while the application exists,
    and finally keep sip from destroying leftovers at exit; the process is ending anyway.
    """
    from PyQt5 import sip
    import gc
    if win.runner is not None and win.runner.thread.isRunning():
        win.runner.application_quitting()
    win.settings.sync()
    app.processEvents()
    for widget in (win.links_panel, win):
        if not sip.isdeleted(widget):
            widget.hide()
            sip.delete(widget)
    app.sendPostedEvents(None, QtCore.QEvent.DeferredDelete)
    gc.collect()
    sip.setdestroyonexit(False)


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
    code = app.exec_()
    try:
        teardown(app, win)
    except Exception:                       # never let cleanup turn a clean exit into an error
        traceback.print_exc()
    sys.exit(code)


if __name__ == '__main__':
    main()
