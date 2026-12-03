"""Side panels of the register-array GUI: profile rail, inspectors, bit picking and links."""
import os
import re

from PyQt5 import QtCore, QtGui, QtWidgets
from PyQt5.QtCore import Qt

import spi_model as m
from spi_links import CLOCKS_KHZ, VOLTAGES
from spi_widgets import (ACCENT, ACCENT_SOFT, DIM_ON, DIM_TEXT, INK, INK3, LINE2, ORANGE, ORANGE_SOFT, ORANGE_TEXT,
                         BitStrip, Combo, FlowLayout, Stepper, Switch, dot_icon, mono, sans, set_prop)


# ---------------------------------------------------------------- small helpers

def label(text='', name=None, wrap=False, mono_pt=None, selectable=False):
    w = QtWidgets.QLabel(text)
    if name:
        w.setObjectName(name)
    if wrap:
        w.setWordWrap(True)
    if mono_pt:
        w.setFont(mono(mono_pt))
    if selectable:
        w.setTextInteractionFlags(Qt.TextSelectableByMouse)
    return w


def button(text, slot=None, primary=False, danger=False, flat=False, checkable=False, tip=None):
    b = QtWidgets.QPushButton(text)
    for prop, on in (('primary', primary), ('danger', danger), ('flat', flat)):
        if on:
            b.setProperty(prop, True)
    b.setCheckable(checkable)
    b.setCursor(Qt.PointingHandCursor)
    if tip:
        b.setToolTip(tip)
    if slot is not None:
        b.clicked.connect(lambda _checked=False: slot())
    return b


def hbox(*items, spacing=6):
    w = QtWidgets.QWidget()
    lay = QtWidgets.QHBoxLayout(w)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(spacing)
    for it in items:
        if it is None:
            lay.addStretch(1)
        elif isinstance(it, int):
            lay.addSpacing(it)
        else:
            lay.addWidget(it)
    return w


def set_idle(edit, text):
    """Update a line edit unless the user is typing in it."""
    if not edit.hasFocus() and edit.text() != text:
        edit.setText(text)


def style_pill(lbl, kind, accent=ACCENT):
    colors = {'pending': (ORANGE_SOFT, ORANGE_TEXT), 'ok': (ACCENT_SOFT, accent), 'idle': ('#EFEDE7', '#4F5257')}
    bg, fg = colors[kind]
    lbl.setStyleSheet('background:%s; color:%s; border-radius:6px; padding:7px 12px; font-weight:500;' % (bg, fg))


def clear_layout(lay):
    while lay.count():
        item = lay.takeAt(0)
        if item.widget() is not None:
            item.widget().deleteLater()
        elif item.layout() is not None:
            clear_layout(item.layout())


# ---------------------------------------------------------------- right panel: lists and details

def profile_summary(session):
    """Protocol, chips, registers and names of the profile (the profile button's tooltip)."""
    s, p = session, session.profile
    chips = []
    for chip in p.chips:
        link = s.links.get(chip.link)
        name = link.name if link else chip.link
        if chips and chips[-1][0] == name:
            chips[-1][1].append(chip.label)
        else:
            chips.append((name, [chip.label]))
    nf = sum(len(r.fields) for r in p.registers)
    named = sum(1 for r in p.registers if r.name)
    lines = ['Classic, chip select' if p.protocol == m.CLASSIC else 'Chip address (CA)']
    lines += ['%s → %s' % (' '.join(c), n) for n, c in chips]
    lines += m.register_summary(p.registers)
    lines.append('%d field names%s' % (nf, ', %d register names' % named if named else '') if nf or named
                 else 'No names yet: name registers as you learn them')
    return '\n'.join(lines)


class Library(QtWidgets.QWidget):
    """The right panel: groups with their presets, lookup tables, and Details (the inspector of
    whatever is selected).  Watches are tiles of the Variables view, so they have no list here.

    Pages only change when asked to (a tab, double-click, Details), except that a new group or
    table selection shows its page and Edit layout / bit picking show Details."""
    PAGES = (('groups', 'Groups'), ('tables', 'Tables'), ('details', 'Details'), ('log', 'Log'))
    LOG_LINES = 5000                        # lines kept in view (the file keeps everything)

    def __init__(self, session, win, group_insp, lookup_insp, details):
        super().__init__()
        self.setObjectName('Inspector')
        self.s, self.win = session, win
        self.group_insp, self.lookup_insp = group_insp, lookup_insp
        self.cur = ('all', None)            # tree item shown: ('all', None), ('group', gi) or ('preset', n)
        self._filling = False
        self._loaded = None
        self.read_buttons = []
        self.write_all_btn_row = None
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        bar = QtWidgets.QWidget()
        bar.setObjectName('TabBar')
        bar.setAttribute(Qt.WA_StyledBackground, True)
        bl = QtWidgets.QHBoxLayout(bar)
        bl.setContentsMargins(10, 0, 10, 0)
        bl.setSpacing(2)
        self.tabs = {}
        tab_group = QtWidgets.QButtonGroup(self)
        for key, text in self.PAGES:
            b = QtWidgets.QPushButton(text)
            b.setProperty('tab', True)
            b.setCheckable(True)
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(lambda _c=False, key=key: self.show_page(key))
            tab_group.addButton(b)
            bl.addWidget(b)
            self.tabs[key] = b
        bl.addStretch(1)
        lay.addWidget(bar)
        self.stack = QtWidgets.QStackedWidget()
        lay.addWidget(self.stack, 1)
        self.pages = {}
        for key, page in (('groups', self._groups_page()), ('tables', self._tables_page()), ('details', details),
                          ('log', self._log_page())):
            self.pages[key] = page
            self.stack.addWidget(page)
        self.show_page('groups')

    # -- pages
    @staticmethod
    def _page():
        page = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(page)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(8)
        return page, lay

    def _groups_page(self):
        page, lay = self._page()
        lay.addWidget(hbox(label('GROUPS AND PRESETS', 'Eyebrow'), None,
                           button('+ Group', self.win.new_group, tip='A group of registers, or some of their bits '
                                  '(or select tiles and press Ctrl+G)')))
        self.tree = QtWidgets.QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.setColumnCount(2)
        self.tree.header().setStretchLastSection(False)
        self.tree.header().setSectionResizeMode(0, QtWidgets.QHeaderView.Stretch)
        self.tree.header().setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeToContents)
        self.tree.setIndentation(16)
        self.tree.setUniformRowHeights(True)
        self.tree.currentItemChanged.connect(lambda item, _old: self._picked(item))
        self.tree.itemDoubleClicked.connect(lambda item, _col: self._activated(item))
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._tree_menu)
        lay.addWidget(self.tree, 2)

        self.all_panel = QtWidgets.QWidget()
        al = QtWidgets.QVBoxLayout(self.all_panel)
        al.setContentsMargins(0, 4, 0, 0)
        al.setSpacing(8)
        al.addWidget(label('ALL REGISTERS', 'Eyebrow'))
        al.addWidget(label('Every register of every chip. Its presets hold every known value, like the old '
                           'InfoSave sheets; a group\'s presets hold only its bits.', 'Muted', wrap=True))
        self.read_all_btn = button('Read all', lambda: self.win.run(self.s.read_all))
        self.write_all_btn = button('Write pending', lambda: self.win.run(self.s.write_all))
        al.addWidget(hbox(self.read_all_btn, self.write_all_btn, None))
        lay.addWidget(self.all_panel)
        lay.addWidget(self.group_insp, 3)

        self.preset_panel = QtWidgets.QWidget()
        pl = QtWidgets.QVBoxLayout(self.preset_panel)
        pl.setContentsMargins(0, 4, 0, 0)
        pl.setSpacing(8)
        pl.addWidget(label('PRESET', 'Eyebrow'))
        self.p_name = QtWidgets.QLineEdit()
        self.p_name.setFont(mono(12, True))
        self.p_name.setToolTip('Preset name · type to rename')
        self.p_name.editingFinished.connect(self._rename)
        pl.addWidget(self.p_name)
        self.p_info = label('', 'Muted', wrap=True)
        pl.addWidget(self.p_info)
        self.p_diff = label('', wrap=True)
        pl.addWidget(self.p_diff)
        self.p_load = button('Load', lambda: self._on_preset(self.win.apply_preset),
                             tip='Load as unsent changes (double-click)')
        self.p_write = button('Load and write', lambda: self._on_preset(lambda n: self.win.apply_preset(n, write=True)),
                              primary=True, tip='Load, then write every register it holds')
        pl.addWidget(hbox(self.p_load, self.p_write, None))
        self.p_update = button('Save array values', lambda: self._on_preset(
            lambda n: self.win.run(self.s.update_preset, n)), tip='Replace the preset\'s values by the values now in '
            'the array (only its registers, or its group\'s bits)')
        pl.addWidget(hbox(self.p_update, None, button('Export…', lambda: self._on_preset(self.win.export_settings_dialog),
                                                      tip='Save as a name, value settings file')))
        pl.addWidget(hbox(None, button('Delete…', lambda: self._on_preset(self.win._delete_preset), danger=True)))
        pl.addWidget(label('To change a preset: load it, change the values in the array, then Save array values. '
                           'Only its bits change when it is loaded, so a group\'s preset switches that group alone.',
                           'Muted', wrap=True))
        pl.addStretch(1)
        lay.addWidget(self.preset_panel, 3)

        self.save_title = label('', 'Muted', wrap=True)
        lay.addWidget(self.save_title)
        self.save_name = QtWidgets.QLineEdit()
        self.save_name.setPlaceholderText('name · empty: date and time')
        self.save_name.returnPressed.connect(self._save)
        self.save_btn = button('Save preset', self._save, primary=True)
        self.save_row = hbox(self.save_name, self.save_btn)
        lay.addWidget(self.save_row)
        return page

    def _tables_page(self):
        page, lay = self._page()
        lay.addWidget(hbox(label('LOOKUP TABLES', 'Eyebrow'), None,
                           button('+ Table', self.win.add_lookup, tip='A CSV table whose rows set several variables at once')))
        self.lookups = QtWidgets.QListWidget()
        self.lookups.setMaximumHeight(110)
        self.lookups.itemClicked.connect(lambda item: self.s.select_lookup(self.lookups.row(item)))
        self.lookups.setContextMenuPolicy(Qt.CustomContextMenu)
        self.lookups.customContextMenuRequested.connect(self._lookup_menu)
        lay.addWidget(self.lookups)
        self.table_hint = label('A table (a phase table, a LUT) whose rows set several variables at once. '
                                '+ Table loads a CSV with a header row.', 'Muted', wrap=True)
        lay.addWidget(self.table_hint)
        lay.addWidget(self.lookup_insp, 1)
        return page

    def _log_page(self):
        page, lay = self._page()
        lay.addWidget(hbox(label('TRANSFER LOG', 'Eyebrow'), None,
                           button('Open file', self.win.open_log_file, tip="Today's log in your text editor"),
                           button('Folder', self.win.open_logs_folder, tip='Every day has its own file'),
                           button('Clear', lambda: self.log_view.clear(), tip='Clear this view; the file keeps everything')))
        self.log_view = QtWidgets.QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setLineWrapMode(QtWidgets.QPlainTextEdit.NoWrap)
        self.log_view.setMaximumBlockCount(self.LOG_LINES)
        self.log_view.setFont(mono(8))
        lay.addWidget(self.log_view, 1)
        lay.addWidget(label('Every read and write with its value (hex, binary, decimal) and the bytes on the wire. '
                            'R right after W is the read-back (the Read back switch). Saved to\n%s'
                            % self.win.transfer_log.folder, 'Muted', wrap=True, selectable=True))
        return page

    def append_log(self, line):
        bar = self.log_view.verticalScrollBar()
        follow = bar.value() >= bar.maximum() - 2           # at the end: keep following new lines
        self.log_view.appendPlainText(line)
        if follow:
            bar.setValue(bar.maximum())

    def show_page(self, key):
        self.stack.setCurrentWidget(self.pages[key])
        self.tabs[key].setChecked(True)

    def page(self):
        return next(k for k, w in self.pages.items() if w is self.stack.currentWidget())

    # -- the groups and presets tree
    def _picked(self, item):
        if self._filling or item is None:
            return
        self.cur = item.data(0, Qt.UserRole)
        kind, n = self.cur
        p = self.s.profile
        if kind == 'group':
            self.s.select_group(n)                      # its bits are ringed on the tiles
        elif kind == 'preset':
            gi = next((g for g, grp in enumerate(p.groups) if grp.name == p.presets[n].scope), None)
            if gi is not None:
                self.s.select_group(gi)
        self.refresh(set())

    def _activated(self, item):
        kind, n = item.data(0, Qt.UserRole)
        if kind == 'preset':
            self.win.apply_preset(n)
        elif kind == 'group':
            self.win.edit_group()

    def _tree_menu(self, pos):
        item = self.tree.itemAt(pos)
        if item is None:
            return
        self.tree.setCurrentItem(item)
        kind, n = item.data(0, Qt.UserRole)
        menu = (self.win.group_menu(n) if kind == 'group' else self.win.preset_menu(n) if kind == 'preset'
                else None)
        self.win.show_menu(menu, self.tree.viewport().mapToGlobal(pos))

    def _on_preset(self, fn):
        if self.cur[0] == 'preset' and self.cur[1] < len(self.s.profile.presets):
            fn(self.cur[1])

    def _rename(self):
        if self.cur[0] == 'preset' and self.cur[1] < len(self.s.profile.presets):
            set_prop(self.p_name, 'bad', bool(self.win.run(self.s.rename_preset, self.cur[1], self.p_name.text())))

    def _save(self):
        p = self.s.profile
        gi = self.cur[1] if self.cur[0] == 'group' else None
        before = len(p.presets)
        self.win.save_preset(gi, self.save_name.text())
        if len(p.presets) > before:
            self.save_name.clear()
            self.cur = ('preset', len(p.presets) - 1)
            self.refresh({'presets'})

    def _fill_tree(self):
        p = self.s.profile
        self._filling = True
        try:
            self.tree.clear()
            self.read_buttons = []
            self.write_all_btn_row = None
            names = {g.name for g in p.groups}
            top = QtWidgets.QTreeWidgetItem(self.tree, ['All registers'])
            top.setData(0, Qt.UserRole, ('all', None))
            top.setToolTip(0, 'Every register · %d presets' % sum(1 for pr in p.presets if pr.scope not in names))
            self._row_buttons(top, (('Read', lambda: self.win.run(self.s.read_all), 'Read every register of every chip'),
                                    ('Write', lambda: self.win.run(self.s.write_all), 'Write every unsent change')))
            parents = {'': top}
            for gi, g in enumerate(p.groups):
                item = QtWidgets.QTreeWidgetItem(self.tree, ['%s  ·  %d regs%s' % (
                    g.name, len(g.addresses), ' (some bits)' if g.masks else '')])
                item.setData(0, Qt.UserRole, ('group', gi))
                item.setToolTip(0, g.range_text())
                self._row_buttons(item, (('Read', lambda gi=gi: self.win.run(self.s.read_group, gi, False),
                                          'Read the whole group from the current chip'),))
                parents[g.name] = item
            for n, pr in enumerate(p.presets):
                parent = parents.get(pr.scope, top)
                regs = max((len(r) for r in pr.values.values()), default=0)
                item = QtWidgets.QTreeWidgetItem(parent, [pr.name])
                item.setData(0, Qt.UserRole, ('preset', n))
                item.setForeground(0, QtGui.QBrush(QtGui.QColor(ACCENT)))
                if n == self.s.preset_loaded:
                    font = item.font(0)
                    font.setBold(True)
                    item.setFont(0, font)
                item.setToolTip(0, '%d register%s · %s%s · double-click to load' % (
                    regs, '' if regs == 1 else 's', ', '.join(pr.values) or 'no chip',
                    ' · its group %s is gone' % pr.scope if pr.scope and pr.scope not in names else ''))
            it = QtWidgets.QTreeWidgetItemIterator(self.tree)
            while it.value() is not None:           # every row as tall as one with buttons
                it.value().setSizeHint(0, QtCore.QSize(0, self.ROW_H))
                it.value().setSizeHint(1, QtCore.QSize(it.value().data(1, Qt.UserRole) or 0, self.ROW_H))
                it += 1
            self.tree.expandAll()
        finally:
            self._filling = False

    ROW_H = 32                          # tree rows with buttons need room for them

    def _row_buttons(self, item, buttons):
        """Read (and Write) buttons at the right end of a tree row."""
        box = QtWidgets.QWidget()
        lay = QtWidgets.QHBoxLayout(box)
        lay.setContentsMargins(0, 0, 2, 0)
        lay.setSpacing(4)
        lay.addStretch(1)
        for text, slot, tip in buttons:
            b = button(text, slot, tip=tip)
            b.setStyleSheet('QPushButton { min-height: 0; padding: 0 10px; }')
            b.setFixedHeight(24)
            b.setSizePolicy(QtWidgets.QSizePolicy.Fixed, QtWidgets.QSizePolicy.Fixed)
            lay.addWidget(b)
            if text == 'Read':
                self.read_buttons.append(b)
            else:
                self.write_all_btn_row = b
        self.tree.setItemWidget(item, 1, box)
        item.setData(1, Qt.UserRole, box.sizeHint().width() + 8)    # its buttons + the row's padding

    def _item(self, cur):
        it = QtWidgets.QTreeWidgetItemIterator(self.tree)
        while it.value() is not None:
            if it.value().data(0, Qt.UserRole) == cur:
                return it.value()
            it += 1
        return None

    def _preset_text(self, n):
        s, pr = self.s, self.s.profile.presets[n]
        regs = max((len(r) for r in pr.values.values()), default=0)
        return '%s · %d register%s on %s' % ('group ' + pr.scope if pr.scope else 'all registers', regs,
                                             '' if regs == 1 else 's', ', '.join(pr.values) or 'no chip')

    # -- refresh
    def refresh(self, kinds):
        s = self.s
        p = s.profile
        kind, n = s.sel
        if kinds & {'profile', 'groups', 'presets'} or (kinds & {'values'} and self._loaded != s.preset_loaded):
            self._loaded = s.preset_loaded
            self._fill_tree()
        # keep what is shown valid, and follow a group selected elsewhere (Ctrl+G, the dialog)
        ck, cn = self.cur
        if (ck == 'group' and cn >= len(p.groups)) or (ck == 'preset' and cn >= len(p.presets)) or 'profile' in kinds:
            self.cur = ('all', None)
        if kind == 'group' and n < len(p.groups) and 'select' in kinds:
            in_group = self.cur[0] == 'preset' and p.presets[self.cur[1]].scope == p.groups[n].name
            if not in_group:
                self.cur = ('group', n)
        item = self._item(self.cur)
        if item is not None and self.tree.currentItem() is not item:
            self._filling = True
            self.tree.setCurrentItem(item)
            self._filling = False
        ck, cn = self.cur
        self.all_panel.setVisible(ck == 'all')
        self.group_insp.setVisible(ck == 'group')
        self.preset_panel.setVisible(ck == 'preset')
        self.save_row.setVisible(ck != 'preset')
        self.save_title.setVisible(ck != 'preset')
        if ck == 'group':
            self.group_insp.show_group(cn)
            self.save_title.setText('New preset of group %s: keeps only its bits.' % p.groups[cn].name)
        else:
            self.save_title.setText('New preset of all registers: keeps every known value.')
        online = any(s.online(k) for k in range(len(p.chips)))
        for b in self.read_buttons:
            b.setEnabled(online)
        if self.write_all_btn_row is not None:
            self.write_all_btn_row.setEnabled(s.pending_count(online_only=True) > 0)
        self.read_all_btn.setEnabled(online)
        self.write_all_btn.setEnabled(s.pending_count(online_only=True) > 0)
        if ck == 'preset':
            set_idle(self.p_name, p.presets[cn].name)
            self.p_info.setText(self._preset_text(cn) + (' · loaded last' if cn == s.preset_loaded else ''))
            self.p_write.setEnabled(online)
            diff = s.preset_diff(cn)
            if diff:
                where = ', '.join('%sA%d' % (lab + ' ' if len(p.chips) > 1 else '', a) for lab, a in diff[:8])
                self.p_diff.setText('%d register%s in the array differ from it: %s%s' % (
                    len(diff), '' if len(diff) == 1 else 's', where, ' …' if len(diff) > 8 else ''))
                self.p_diff.setStyleSheet('color:%s;' % ORANGE_TEXT)
            else:
                self.p_diff.setText('The array holds exactly these values.')
                self.p_diff.setStyleSheet('color:#166534;')
            set_prop(self.p_update, 'primary', bool(diff))
        if kinds & {'profile', 'lookups'}:
            self.lookups.clear()
            for lu in p.lookups:
                item = QtWidgets.QListWidgetItem('%s  ·  %d rows' % (lu.name, len(lu.rows)))
                item.setToolTip('%d columns, %d go to variables' % (len(lu.columns), len(lu.targets)))
                self.lookups.addItem(item)
        table = kind == 'lookup' and n < len(p.lookups)
        if table:
            self.lookups.setCurrentRow(n)
        else:
            self.lookups.clearSelection()
        self.lookup_insp.setVisible(table)
        self.table_hint.setVisible(not table)

    # -- right-click on a table
    def _lookup_menu(self, pos):
        item = self.lookups.itemAt(pos)
        if item is not None:
            self.win.show_menu(self.win.lookup_menu(self.lookups.row(item)), self.lookups.viewport().mapToGlobal(pos))


# ---------------------------------------------------------------- register inspector

class RegisterInspector(QtWidgets.QWidget):
    def __init__(self, session, run):
        super().__init__()
        self.s = session
        self.run = run
        self.i = None
        self.key = None
        self._busy = False
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        self.eyebrow = label('', 'Eyebrow')
        lay.addWidget(self.eyebrow)
        lay.addWidget(label('Name', 'Muted'))
        self.name = QtWidgets.QLineEdit()
        self.name.setFont(mono(10, True))
        self.name.editingFinished.connect(self._rename)
        lay.addWidget(self.name)

        self.big = label('', 'Big')
        self.big.setFont(mono(22))
        self.read_btn = button('Read', lambda: self.run(self.s.read_one, self.i))
        self.write_btn = button('Write', lambda: self.run(self.s.write_one, self.i), primary=True)
        lay.addWidget(hbox(self.big, None, self.read_btn, self.write_btn))
        self.valline = label('', 'Muted', mono_pt=8.5, selectable=True)
        lay.addWidget(self.valline)
        self.status = label('', wrap=True)
        lay.addWidget(self.status)

        self.bits_title = label('', 'Muted')
        self.bits_hint = label('', 'Muted')
        lay.addWidget(hbox(self.bits_title, None, self.bits_hint))
        self.bits = BitStrip()
        self.bits.clicked.connect(self._bit)
        lay.addWidget(self.bits)

        # a DAC-style field shown as a voltage
        self.scaled = QtWidgets.QFrame()
        self.scaled.setObjectName('Soft')
        sl = QtWidgets.QVBoxLayout(self.scaled)
        sl.setContentsMargins(12, 10, 12, 12)
        self.s_name = label('', mono_pt=9)
        self.s_range = label('', 'Muted', mono_pt=8)
        sl.addWidget(hbox(self.s_name, None, self.s_range))
        self.s_volts = label('')
        self.s_volts.setFont(sans(17))
        self.s_vedit = QtWidgets.QLineEdit()
        self.s_vedit.setPlaceholderText('type volts')
        self.s_vedit.setMaximumWidth(96)
        self.s_vedit.editingFinished.connect(self._volts_typed)
        sl.addWidget(hbox(self.s_volts, None, self.s_vedit))
        self.s_slider = QtWidgets.QSlider(Qt.Horizontal)
        self.s_slider.setTracking(False)            # one write per release, not per pixel
        self.s_slider.valueChanged.connect(self._slide)
        sl.addWidget(self.s_slider)
        steps = []
        for d in (-10, -1, 1, 10):
            steps.append(button(('%+d' % d).replace('-', '−'), lambda d=d: self._step(d)))
        sl.addWidget(hbox(*steps))
        lay.addWidget(self.scaled)

        # named fields: switches for single bits, spin boxes for multi-bit fields
        self.fields = QtWidgets.QWidget()
        fl = QtWidgets.QVBoxLayout(self.fields)
        fl.setContentsMargins(0, 0, 0, 0)
        fl.addWidget(label('Fields in this register', 'Muted'))
        self.fields_grid = QtWidgets.QGridLayout()
        self.fields_grid.setHorizontalSpacing(8)
        self.fields_grid.setVerticalSpacing(2)
        fl.addLayout(self.fields_grid)
        self.field_ctl = []
        lay.addWidget(self.fields)

        # register without fields: the width can still be changed
        self.width_box = QtWidgets.QWidget()
        wl = QtWidgets.QVBoxLayout(self.width_box)
        wl.setContentsMargins(0, 0, 0, 0)
        wl.addWidget(label('Register width', 'Muted'))
        self.w5 = button('5-bit', lambda: self.s.set_width(self.i, 5), checkable=True)
        self.w13 = button('13-bit', lambda: self.s.set_width(self.i, 13), checkable=True)
        wl.addWidget(hbox(self.w5, self.w13))
        lay.addWidget(self.width_box)

        # the same address on every chip
        self.chips = QtWidgets.QWidget()
        cl = QtWidgets.QVBoxLayout(self.chips)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.addWidget(label('Same address on every chip', 'Muted'))
        self.chips_grid = QtWidgets.QGridLayout()
        self.chips_grid.setVerticalSpacing(2)
        cl.addLayout(self.chips_grid)
        self.chip_rows = []
        self.copy_btn = button('', lambda: self.run(self.s.copy_to_all, self.i))
        cl.addWidget(self.copy_btn)
        lay.addWidget(self.chips)
        lay.addStretch(1)

    # -- structure
    def show_reg(self, i):
        s = self.s
        reg = s.reg(i)
        key = (id(s.profile), i, reg.width, len(reg.fields), len(s.profile.chips))
        self.i = i
        if key != self.key:
            self.key = key
            self._build_fields(reg)
            self._build_chips()
        self.update_values()

    def _build_fields(self, reg):
        clear_layout(self.fields_grid)
        self.field_ctl = []
        if reg.scaled_field() is not None or not reg.fields:
            return
        for row, f in enumerate(reversed(reg.fields)):
            name = label(f.name, mono_pt=8.5)
            name.setToolTip(f.name)
            name.setMinimumWidth(40)
            name.setSizePolicy(QtWidgets.QSizePolicy.Ignored, QtWidgets.QSizePolicy.Preferred)
            loc = label('[%d]' % f.lo if f.width == 1 else '[%d:%d]' % (f.hi, f.lo), 'Muted', mono_pt=8)
            if f.width == 1:
                ctl = Switch()
                ctl.setToolTip(f.name)
                ctl.toggled.connect(lambda on, f=f: self._field(f, 1 if on else 0))
            else:
                ctl = Stepper(f.full)
                ctl.valueChanged.connect(lambda v, f=f: self._field(f, v))
            self.fields_grid.addWidget(name, row, 0)
            self.fields_grid.addWidget(loc, row, 1)
            self.fields_grid.addWidget(ctl, row, 2)
            self.field_ctl.append((f, ctl))
        self.fields_grid.setColumnStretch(0, 1)

    def _build_chips(self):
        clear_layout(self.chips_grid)
        self.chip_rows = []
        s = self.s
        if len(s.profile.chips) < 2:
            return
        for k, chip in enumerate(s.profile.chips):
            b = button(chip.label, lambda k=k: s.set_chip(k), flat=True)
            b.setFont(mono(9, True))
            edit = QtWidgets.QLineEdit()
            edit.setFont(mono(9))
            edit.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            edit.setMaximumWidth(72)
            edit.editingFinished.connect(lambda k=k, e=edit: self._chip_typed(k, e))
            extra = label('', 'Muted', mono_pt=8)
            diff = label('')
            diff.setFont(sans(10, QtGui.QFont.Bold))
            for col, w in enumerate((b, edit, extra, diff)):
                self.chips_grid.addWidget(w, k, col)
            self.chip_rows.append((b, edit, extra, diff))
        self.chips_grid.setColumnStretch(2, 1)

    # -- values
    def update_values(self):
        s = self.s
        if self.i is None or s.profile is None or self.i >= len(s.profile.registers):
            return
        self._busy = True
        try:
            self._update()
        finally:
            self._busy = False

    def _update(self):
        s, i, k = self.s, self.i, self.s.chip
        reg = s.reg(i)
        v, cv = s.val[k][i], s.chipv[k][i]
        unknown = v is None
        dim = s.unconfirmed_mask(k, i)
        pend = s.pending(k, i)
        online = s.online(k)
        link = s.chip_link(k)
        chip = s.profile.chips[k]
        self.eyebrow.setText('%s · A%d · %d-BIT%s' % (chip.label, reg.addr, reg.width, ' · READ-ONLY' if reg.ro else ''))
        self.name.setPlaceholderText(reg.title() or 'Name this register')
        set_idle(self.name, reg.name)
        self.big.setText('—' if unknown else str(v))
        self.big.setStyleSheet('color:%s;' % DIM_TEXT if dim else '')
        self.valline.setText('not read yet' if unknown else '0x%0*X · 0b%s' % ((reg.width + 3) // 4, v, format(v, '0%db' % reg.width)))
        if not online:
            text = ('Unsent — %s is offline' % link.name) if pend else ('Offline — not read yet' if unknown else
                                                                          'Offline — last value read over %s' % link.name)
            style_pill(self.status, 'pending' if pend else 'idle')
        elif pend:
            text = 'Unsent — chip holds %s' % ('an unread value' if cv is None else cv)
            style_pill(self.status, 'pending')
        elif dim:
            text = 'Last known value — read to confirm'
            style_pill(self.status, 'idle')
        else:
            text = 'Not read yet' if unknown else 'Read-only readout' if reg.ro else (
                'Written — auto-write is on' if s.auto else 'In sync with chip')
            style_pill(self.status, 'ok' if not unknown else 'idle')
        self.status.setText(text)
        self.read_btn.setEnabled(online)
        self.write_btn.setEnabled(online and pend)

        # bits, most significant first; while picking they show their position in the new watch
        pos = {x: lab for lab, x in s.pick_labels() if x is not None}
        wide = reg.width > 5
        items = []
        for b in range(reg.width - 1, -1, -1):
            used = reg.used(b)
            on = not unknown and (v >> b) & 1
            lab = pos.get((reg.addr, b))
            if lab is not None:
                bg, fg, bd, text = ORANGE_SOFT, ORANGE_TEXT, ORANGE, lab
            elif on and dim >> b & 1:
                bg, fg, bd, text = DIM_ON, '#FFFFFF', DIM_ON, '1'
            elif on:
                bg, fg, bd, text = ACCENT, '#FFFFFF', ACCENT, '1'
            elif not unknown and dim >> b & 1:
                bg, fg, bd, text = '#FFFFFF', DIM_TEXT, LINE2, '0'
            else:
                bg, fg, bd = ('#FFFFFF', INK, LINE2) if used else ('#EFEDE7', INK3, LINE2)
                text = '·' if unknown else '0'
            nxt = b - 1
            gap = 2 if wide else (8 if nxt >= 0 and reg.fields and reg.field_at(b) is not reg.field_at(nxt) else 4)
            tip = 'A%d bit %d%s' % (reg.addr, b, (' · ' + reg.bit_name(b)) if reg.bit_name(b) else '')
            items.append({'kind': 'bit', 'text': text, 'sub': str(b), 'bg': bg, 'fg': fg, 'bd': bd, 'tip': tip,
                          'gap': gap, 'enabled': s.pick is not None or not reg.ro})
        self.bits.set_items(items, 20 if wide else 46)
        unused = sum(1 for b in range(reg.width) if not reg.used(b))
        self.bits_title.setText('All %d bits%s' % (reg.width, ', unused ones too' if unused else ''))
        self.bits_hint.setText('click to pick' if s.pick is not None else ('' if reg.ro else 'click to flip'))

        sf = reg.scaled_field()
        self.scaled.setVisible(sf is not None)
        if sf is not None:
            code = 0 if unknown else (v >> sf.lo) & sf.full
            self.s_name.setText(sf.name)
            self.s_range.setText('field [%d:%d] · %g–%g V' % (sf.hi, sf.lo, sf.vmin, sf.vmax))
            self.s_volts.setText('—' if unknown else '%.3f V' % sf.volts(code))
            self.s_slider.setRange(0, sf.full)
            self.s_slider.setValue(code)
            self.s_slider.setEnabled(not reg.ro)

        self.fields.setVisible(bool(self.field_ctl))
        for f, ctl in self.field_ctl:
            fv = 0 if unknown else (v >> f.lo) & f.full
            ctl.setEnabled(not reg.ro)
            if isinstance(ctl, Switch):
                ctl.setChecked(bool(fv))
            else:
                ctl.setValue(fv)

        self.width_box.setVisible(not reg.fields and s.profile.protocol == m.CLASSIC)
        self.w5.setChecked(reg.width == 5)
        self.w13.setChecked(reg.width == 13)

        self.chips.setVisible(bool(self.chip_rows))
        for kk, (b, edit, extra, diff) in enumerate(self.chip_rows):
            kv = s.val[kk][i]
            lnk = s.chip_link(kk)
            b.setText('%s  %s' % (s.profile.chips[kk].label, lnk.short if lnk else '?'))
            b.setIcon(dot_icon(s.online(kk)))
            b.setStyleSheet('background:%s;' % ACCENT_SOFT if kk == k else '')
            set_idle(edit, '' if kv is None else str(kv))
            edit.setEnabled(not reg.ro)
            set_prop(edit, 'bad', False)
            edit.setStyleSheet('border-color:%s;' % ORANGE if s.pending(kk, i) else '')
            txt = 'not read' if kv is None else ('%.3f V' % sf.volts((kv >> sf.lo) & sf.full) if sf else '0x%X' % kv)
            extra.setText(txt + ('' if s.online(kk) else ' · offline'))
            diff.setText('≠' if kv != s.val[0][i] else '')
        self.copy_btn.setText('Copy %s value to all chips' % chip.label)
        self.copy_btn.setEnabled(not unknown and not reg.ro)

    # -- slots
    def _rename(self):
        if self.i is not None and self.name.text().strip() != self.s.reg(self.i).name:
            self.s.rename(self.i, self.name.text())

    def _bit(self, n):
        s = self.s
        reg = s.reg(self.i)
        b = reg.width - 1 - n
        if s.pick is not None:
            s.pick_bit(reg.addr, b)
        else:
            self.run(s.toggle_bit, self.i, b)

    def _field(self, f, code):
        if not self._busy:
            self.run(self.s.set_field, self.i, f, code)

    def _slide(self, code):
        sf = self.s.reg(self.i).scaled_field()
        if not self._busy and sf is not None:
            self.run(self.s.set_field, self.i, sf, code)

    def _step(self, d):
        sf = self.s.reg(self.i).scaled_field()
        v = self.s.val[self.s.chip][self.i]
        if sf is not None:
            code = 0 if v is None else (v >> sf.lo) & sf.full
            self.run(self.s.set_field, self.i, sf, code + d)

    def _volts_typed(self):
        sf = self.s.reg(self.i).scaled_field()
        text = self.s_vedit.text().strip().lower().rstrip('v').strip()
        if sf is None or not text:
            return
        try:
            volts = float(text)
        except ValueError:
            self.s.say('Type a voltage such as 0.5')
            return
        self.s_vedit.clear()
        self.run(self.s.set_field, self.i, sf, sf.code(volts))

    def _chip_typed(self, k, edit):
        if self._busy:
            return
        v = self.s.val[k][self.i]
        if not self.s.unconfirmed_mask(k, self.i) and edit.text().strip() == ('' if v is None else str(v)):
            return
        err = self.run(self.s.type_value, self.i, edit.text(), k)
        set_prop(edit, 'bad', bool(err))


# ---------------------------------------------------------------- watch inspector

class WatchInspector(QtWidgets.QWidget):
    """One variable: a watch, or a field / register tile of the variable view."""
    sweepRequested = QtCore.pyqtSignal(object)      # the variable to sweep

    def __init__(self, session, run):
        super().__init__()
        self.s = session
        self.run = run
        self.wi = None                  # index of a watch, or None for a variable-view tile
        self.w = None
        self.key = None
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        self.eyebrow = label('', 'Eyebrow')
        lay.addWidget(self.eyebrow)
        self.name = label('', mono_pt=13)
        self.name.setFont(mono(13, True))
        self.range = label('', 'Muted', mono_pt=10)
        lay.addWidget(hbox(self.name, self.range, None))
        self.big = label('')
        self.big.setFont(mono(22))
        self.read_btn = button('Read', lambda: self.run(self.s.read_var, self._w()))
        self.write_btn = button('Write', lambda: self.run(self.s.write_var, self._w()), primary=True)
        lay.addWidget(hbox(self.big, None, self.read_btn, self.write_btn))
        self.valline = label('', 'Muted', mono_pt=8.5, wrap=True, selectable=True)
        lay.addWidget(self.valline)
        self.status = label('', wrap=True)
        lay.addWidget(self.status)
        self.edit = QtWidgets.QLineEdit()
        self.edit.setFont(mono(11))
        self.edit.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.edit.editingFinished.connect(self._typed)
        dec = button('−', lambda: self._step(-1))
        inc = button('+', lambda: self._step(1))
        for b in (dec, inc):
            b.setFixedWidth(48)
        lay.addWidget(hbox(dec, self.edit, inc))
        self.step = Stepper(1 << 20)
        self.step.setToolTip('What − and + add or subtract (kept in the profile)')
        self.step.valueChanged.connect(lambda _v: self._set_step())
        self.wrap = Switch('Wrap at the ends')
        self.wrap.setToolTip('Past the top start again at 0 (and the other way round)')
        self.wrap.clicked.connect(lambda _on: self._set_step())
        lay.addWidget(hbox(label('Step', 'Muted'), self.step, 10, self.wrap, None))
        self.sweep_btn = button('Sweep…', lambda: self.sweepRequested.emit(self._w()),
                                tip='Write a range of values one after another, optionally reading another variable')
        lay.addWidget(hbox(self.sweep_btn, None))
        lay.addWidget(label('Bits · most significant first · click to toggle', 'Muted'))
        self.bits = BitStrip()
        self.bits.clicked.connect(self._bit)
        lay.addWidget(self.bits)
        self.range_title = label('Range, most significant first', 'Muted')
        lay.addWidget(self.range_title)
        self.range_text = QtWidgets.QLineEdit()
        self.range_text.setFont(mono(9))
        self.range_text.editingFinished.connect(self._set_range)
        lay.addWidget(self.range_text)
        lay.addWidget(label('Registers it writes', 'Muted'))
        self.regs_box = QtWidgets.QVBoxLayout()
        self.regs_box.setSpacing(2)
        lay.addLayout(self.regs_box)
        self.reg_rows = []
        self.watch_row = hbox(button('Edit bits', lambda: self.s.start_pick(edit=self.wi)), None,
                              button('Delete watch', self._delete, danger=True))
        lay.addWidget(self.watch_row)
        lay.addStretch(1)

    def _w(self):
        """The variable shown, as it is now (a layout change can rebuild the variable-view tiles)."""
        s = self.s
        if self.wi is not None:
            return s.profile.watches[self.wi] if self.wi < len(s.profile.watches) else None
        return (s.var_by_bits(self.w.bits) or self.w) if self.w is not None else None

    def show_watch(self, wi):
        self.show_var(self.s.profile.watches[wi], wi)

    def show_var(self, w, wi=None):
        s = self.s
        key = (id(s.profile), wi, id(w) if wi is not None else tuple(w.bits))
        self.wi, self.w = wi, w
        if key != self.key:
            self.key = key
            set_prop(self.edit, 'bad', False)       # an invalid entry belonged to the previous watch
            clear_layout(self.regs_box)
            self.reg_rows = []
            for i in s.watch_regs(w):
                b = button('', lambda i=i: s.select_reg(i), flat=True)
                b.setFont(mono(9))
                self.regs_box.addWidget(b)
                self.reg_rows.append((i, b))
        self.update_values()

    def update_values(self):
        s = self.s
        w = self._w()
        if w is None:
            return
        k = s.chip
        raw = s.watch_raw(w)
        known = s.watch_known(w)
        shown = known or s.watch_shown(w)
        n, frac = w.width, w.frac
        online = s.online(k)
        pend = [i for i, _b in self.reg_rows if s.pending(k, i)] if s.var_pending(w, k) else []
        size = '%d+%d-BIT FIXED POINT' % (n - frac, frac) if frac else '%d-BIT' % n
        if self.wi is not None:
            self.eyebrow.setText('WATCH · %s · %s' % (size, 'FOUND IN FIELD NAMES' if w.src == 'names' else 'PICKED BY HAND'))
        else:
            self.eyebrow.setText('%s · %s' % ('FIELD' if w.src == 'field' else 'REGISTER', size))
        self.watch_row.setVisible(self.wi is not None)
        self.range_text.setReadOnly(self.wi is None)
        self.range_title.setText('Range, most significant first%s' % (' · type to change' if self.wi is not None else ''))
        step, wrap = s.step_of(w)
        self.step.setMaximum(max(1, w.full))
        self.step.setValue(step)
        self.wrap.setChecked(wrap)
        ro = s.var_ro(w)
        self.sweep_btn.setEnabled(not ro)
        self.name.setText(w.name)
        self.range.setText(w.width_label())
        self.big.setText(w.fmt(raw) if shown else '—')
        self.big.setStyleSheet('' if known else 'color:%s;' % DIM_TEXT)
        b = format(raw, '0%db' % n)
        bpt = (b[:n - frac] or '0') + '.' + b[n - frac:] if frac else b
        self.valline.setText('%s0x%X · 0b%s' % ('raw ' if frac else '', raw, bpt) if shown else 'Not all bits have been read or set')
        if pend:
            text = 'Unsent — %d register%s%s' % (len(pend), '' if len(pend) == 1 else 's',
                                                ' to write' if online else ', %s is offline' % s.chip_link(k).name)
            style_pill(self.status, 'pending')
        elif not known:
            text = ('Last known value — read to confirm' if shown else 'Not read yet') if online else (
                    'Offline — last values read over %s' % s.chip_link(k).name if shown else 'Offline — not read yet')
            style_pill(self.status, 'idle')
        else:
            text = 'In sync with chip' if online else 'Offline — last values read over %s' % s.chip_link(k).name
            style_pill(self.status, 'ok' if online else 'idle')
        self.status.setText(text)
        self.read_btn.setEnabled(online)
        self.write_btn.setEnabled(online and bool(pend))
        self.edit.setReadOnly(ro)
        set_idle(self.edit, w.fmt(raw) if known else '')
        items = []
        if frac == n:
            items.append({'kind': 'point', 'gap': 8})
        for kbit in range(n - 1, -1, -1):
            a, bit = w.bits[kbit]
            on = (raw >> kbit) & 1
            i = s.profile.index(a)
            bit_known = i >= 0 and s.known_mask(k, i) & (1 << bit)
            bit_shown = bit_known or (i >= 0 and s.val[k][i] is not None)
            nxt = w.bits[kbit - 1][0] if kbit > 0 else a
            gap = 2 if (frac and kbit == frac) else (10 if nxt != a else 2)
            hue = ACCENT if bit_known else DIM_ON
            items.append({'kind': 'bit', 'text': ('1' if on else '0') if bit_shown else '·', 'sub': '%d.%d' % (a, bit),
                          'bg': hue if on else '#FFFFFF', 'fg': '#FFFFFF' if on else INK if bit_known else DIM_TEXT,
                          'bd': hue if on else LINE2, 'gap': gap, 'enabled': i >= 0 and not s.reg(i).ro,
                          'tip': '%s bit %d = A%d bit %d' % (w.name, kbit - frac, a, bit)})
            if frac and kbit == frac:
                items.append({'kind': 'point', 'gap': 8})
        self.bits.set_items(items, 24)
        set_idle(self.range_text, w.range_text())
        if not self.range_text.hasFocus():
            set_prop(self.range_text, 'bad', False)
        for i, btn in self.reg_rows:
            v = s.val[k][i]
            reg = s.reg(i)
            btn.setText('A%-4d %s   %s' % (reg.addr, '—' if v is None else '0b' + format(v, '0%db' % reg.width),
                                           'unsent' if s.pending(k, i) else 'not read' if v is None else
                                           'last known' if s.unconfirmed_mask(k, i) else 'in sync'))
            btn.setStyleSheet('color:%s;' % ORANGE_TEXT if s.pending(k, i) else '')

    def _typed(self):
        w = self._w()
        if w is None or self.edit.isReadOnly():
            return
        # Retyping a last known value is a deliberate write, not a no-op.
        if self.s.watch_known(w) and self.edit.text().strip() == w.fmt(self.s.watch_raw(w)):
            return
        err = self.run(self.s.type_var, w, self.edit.text())
        set_prop(self.edit, 'bad', bool(err))

    def _step(self, d):
        w = self._w()
        if w is not None:
            self.run(self.s.step_var, w, d)

    def _set_step(self):
        w = self._w()
        if w is not None:
            self.s.set_step(w, max(1, self.step.value()), self.wrap.isChecked())
            self.step.setValue(self.s.step_of(w)[0])        # 0 typed or stepped to: back to 1

    def _set_range(self):
        if self.wi is None or self.range_text.isReadOnly():
            return
        w = self._w()
        if w is not None and self.range_text.text().strip() != w.range_text():
            set_prop(self.range_text, 'bad', bool(self.s.set_watch_range(self.wi, self.range_text.text())))

    def _bit(self, n):
        w = self._w()
        items = [x for x in self.bits.items]
        kbits = [x for x in items if x['kind'] == 'bit']
        pos = kbits.index(items[n])
        kbit = w.width - 1 - pos
        self.run(self.s.toggle_var_bit, w, kbit)

    def _delete(self):
        w = self.s.profile.watches[self.wi]
        if QtWidgets.QMessageBox.question(self, 'Delete watch', 'Delete watch %s?' % w.name) == QtWidgets.QMessageBox.Yes:
            self.s.delete_watch(self.wi)


# ---------------------------------------------------------------- picking bits

class PickPanel(QtWidgets.QFrame):
    """The old Picker window, now a panel: bits are clicked right on the tiles."""

    def __init__(self, session):
        super().__init__()
        self.setObjectName('Pick')
        self.s = session
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(6)
        self.title = label('', wrap=True)
        self.title.setSizePolicy(QtWidgets.QSizePolicy.Ignored, QtWidgets.QSizePolicy.Preferred)
        self.title.setStyleSheet('color:%s; font-weight:600;' % ORANGE_TEXT)
        self.close_btn = button('×', self.s.cancel_pick, tip='Exit picking (Esc)')
        self.close_btn.setStyleSheet('padding:0; min-width:28px; min-height:28px;')
        self.close_btn.setFixedSize(30, 30)
        title_row = hbox(self.title, self.close_btn)
        title_row.layout().setStretch(0, 1)
        lay.addWidget(title_row)
        lay.addWidget(label('Click bits in the tiles, most significant first. Click a picked bit again to drop it.',
                            wrap=True))
        lay.addWidget(label('Name', 'Muted'))
        self.name = QtWidgets.QLineEdit()
        self.name.setFont(mono(9.5))
        self.name.setPlaceholderText('e.g. FLL_KP')
        self.name.textEdited.connect(lambda t: self.s.pick_rename(t))
        lay.addWidget(self.name)
        lay.addWidget(label('Order, most significant first', 'Muted'))
        self.chips = QtWidgets.QWidget()
        self.flow = FlowLayout(self.chips, 4)
        self.selection_scroll = QtWidgets.QScrollArea()
        self.selection_scroll.setWidgetResizable(True)
        self.selection_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.selection_scroll.setMinimumHeight(40)
        self.selection_scroll.setMaximumHeight(150)
        self.selection_scroll.setWidget(self.chips)
        lay.addWidget(self.selection_scroll)
        self.empty = label('No bits picked yet', 'Muted')
        lay.addWidget(self.empty)
        self.summary = label('', 'Muted', wrap=True)
        lay.addWidget(self.summary)
        self.point_btn = button('Add point', lambda: self.s.pick_point(),
                                tip='Bits after the point are the fraction part (fixed point)')
        lay.addWidget(hbox(self.point_btn, button('Undo last', lambda: self.s.pick_undo()),
                           button('Clear', lambda: self.s.pick_clear())))
        self.save_btn = button('Save watch', self._save, primary=True)
        self.cancel_btn = button('Exit picking (Esc)', self.s.cancel_pick)
        lay.addWidget(hbox(self.save_btn, self.cancel_btn))

    def _save(self):
        self.s.pick_rename(self.name.text())
        self.s.save_pick()

    def refresh(self):
        s = self.s
        self.setVisible(s.pick is not None)
        if s.pick is None:
            return
        edit = s.pick['edit']
        self.title.setText('Editing watch %s' % s.profile.watches[edit].name if edit is not None else 'New watch')
        set_idle(self.name, s.pick['name'])
        self.flow.clear()
        labels = s.pick_labels()
        for n, (lab, x) in enumerate(labels):
            text = '.' if x is None else '%s  A%d[%d]' % (lab, x[0], x[1])
            b = QtWidgets.QPushButton(text)
            b.setFont(mono(8.5, True) if x is None else mono(8.5))
            b.setCursor(Qt.PointingHandCursor)
            b.setToolTip('Remove the point' if x is None else 'Drop A%d bit %d' % x)
            b.setStyleSheet('QPushButton { background:#FFFFFF; border:1px solid %s; border-radius:11px;'
                            ' padding:0 8px; min-height:22px; }' % (ORANGE_TEXT if x is None else ORANGE))
            b.clicked.connect(lambda _c=False, n=n: self.s.pick_drop(n))
            self.flow.addWidget(b)
        w = s.pick_watch()
        self.empty.setVisible(not w.bits)
        if w.bits:
            self.summary.setText('%d bit%s · %s · %s' % (w.width, '' if w.width == 1 else 's',
                                                        '%d integer + %d fraction' % (w.width - w.frac, w.frac)
                                                        if w.frac else 'integer', w.range_text()))
        else:
            self.summary.setText('Use Add point where the fraction starts, if the value has one.')
        has_point = None in s.pick['seq']
        self.point_btn.setText('Remove point' if has_point else 'Add point')
        self.save_btn.setText('Save changes' if edit is not None else 'Save watch')
        self.save_btn.setEnabled(bool(w.bits))
        self.chips.updateGeometry()


class RegisterGroupDialog(QtWidgets.QDialog):
    """Validate an address group without changing the active profile until Save."""
    def __init__(self, session, parent=None, gi=None):
        super().__init__(parent)
        self.s, self.gi = session, gi
        self.setWindowTitle('Edit register group' if gi is not None else 'New register group')
        self.setMinimumWidth(430)
        layout = QtWidgets.QVBoxLayout(self)
        layout.addWidget(label('Name'))
        self.name = QtWidgets.QLineEdit()
        self.name.setPlaceholderText('e.g. PLL configuration')
        layout.addWidget(self.name)
        layout.addWidget(label('Registers, bits or names · both ends included'))
        self.range_edit = QtWidgets.QLineEdit()
        self.range_edit.setPlaceholderText('A1-A16, A20[3:0], A25[4], FLL_EN')
        layout.addWidget(self.range_edit)
        layout.addWidget(label('Whole registers (A1-A8), some bits of one (A12[3], A13[4:2]) or variable, field and '
                               'register names. Use register addresses, not old table row numbers.\n'
                               'Read/write this group on the current chip, or choose all chips.', 'Muted', wrap=True))
        self.preview = label('', wrap=True)
        layout.addWidget(self.preview)
        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Save | QtWidgets.QDialogButtonBox.Cancel)
        self.save_btn = buttons.button(QtWidgets.QDialogButtonBox.Save)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.name.textChanged.connect(self._validate)
        self.range_edit.textChanged.connect(self._validate)
        if gi is not None:
            group = session.profile.groups[gi]
            self.name.setText(group.name)
            self.range_edit.setText(group.range_text())
        self._validate()

    def _validate(self):
        try:
            group = self.s.parse_group(self.name.text(), self.range_edit.text())
        except ValueError as e:
            self.preview.setText(str(e))
            self.preview.setStyleSheet('color:#A8480A;')
            self.save_btn.setEnabled(False)
        else:
            self.preview.setText('%d registers · %s' % (len(group.addresses), group.range_text()))
            self.preview.setStyleSheet('color:#166534;')
            self.save_btn.setEnabled(True)

    def _save(self):
        try:
            self.s.save_group(self.name.text(), self.range_edit.text(), self.gi)
        except ValueError:
            self._validate()
            return
        self.accept()


class RegisterGroupInspector(QtWidgets.QWidget):
    def __init__(self, session, win):
        super().__init__()
        self.s, self.win, self.gi = session, win, None
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(label('REGISTER GROUP', 'Eyebrow'))
        self.name = QtWidgets.QLineEdit()
        self.name.setFont(mono(12, True))
        self.name.setToolTip('Group name · type to rename')
        self.name.editingFinished.connect(self._rename)
        self.range_text = label('', 'Muted', wrap=True, mono_pt=9)
        lay.addWidget(self.name)
        lay.addWidget(self.range_text)
        self.scope = Switch('All chips in this profile')
        self.scope.toggled.connect(lambda _on: self.update_values())
        lay.addWidget(self.scope)
        self.info = label('', wrap=True)
        lay.addWidget(self.info)
        self.read_btn = button('Read group', lambda: win.run(session.read_group, self.gi, self.scope.isChecked()))
        self.write_btn = button('Write group', lambda: win.run(session.write_group, self.gi, self.scope.isChecked()), primary=True)
        lay.addWidget(hbox(self.read_btn, self.write_btn))
        self.ones_btn = button('All 1', lambda: win.run(session.set_group_bits, self.gi, True, self.scope.isChecked()),
                               tip='Set every bit of the group to 1 (only the listed bits of a partly included register)')
        self.zeros_btn = button('All 0', lambda: win.run(session.set_group_bits, self.gi, False, self.scope.isChecked()),
                                tip='Set every bit of the group to 0')
        lay.addWidget(hbox(self.ones_btn, self.zeros_btn, None))
        lay.addWidget(label('Write sends the current value of every writable register in this group (whole registers, '
                            'also for a register only partly in it). Read-only and unset registers are skipped; other '
                            'registers are untouched.', 'Muted', wrap=True))
        self.rows = QtWidgets.QTreeWidget()
        self.rows.setHeaderLabels(['Address', 'Value', 'State'])
        self.rows.setRootIsDecorated(False)
        self.rows.setMinimumHeight(120)
        self.rows.header().setSectionResizeMode(QtWidgets.QHeaderView.ResizeToContents)
        self.rows.itemDoubleClicked.connect(lambda item, _col: session.select_reg(item.data(0, Qt.UserRole)))
        lay.addWidget(self.rows)
        lay.addWidget(label('Change it: select tiles in the array (registers, or fields in the Variables view), '
                            'then add or remove them.', 'Muted', wrap=True))
        lay.addWidget(hbox(button('Add selected', lambda: win.run(session.change_group, self.gi, True),
                                  tip='Add the tiles selected in the array to this group'),
                           button('Remove selected', lambda: win.run(session.change_group, self.gi, False),
                                  tip='Take the tiles selected in the array out of this group'), None,
                           button('Edit range…', lambda: win.edit_group(self.gi))))
        lay.addWidget(hbox(None, button('Delete group', lambda: win.delete_group(self.gi), danger=True)))

    def show_group(self, gi):
        if gi != self.gi:
            self.scope.setChecked(False)
        self.gi = gi
        self.update_values()

    def _rename(self):
        if self.gi is not None and self.gi < len(self.s.profile.groups):
            set_prop(self.name, 'bad', bool(self.s.rename_group(self.gi, self.name.text())))

    def update_values(self):
        if self.gi is None or self.gi >= len(self.s.profile.groups):
            return
        s, g = self.s, self.s.profile.groups[self.gi]
        set_idle(self.name, g.name)
        self.range_text.setText(g.range_text())
        self.scope.setVisible(len(s.profile.chips) > 1)
        targets = list(range(len(s.profile.chips))) if self.scope.isChecked() else [s.chip]
        self.info.setText('%d registers × %d chip%s · %s' % (len(g.addresses), len(targets),
                         '' if len(targets) == 1 else 's', ', '.join(s.profile.chips[k].label for k in targets)))
        self.read_btn.setEnabled(any(s.online(k) for k in targets))
        # Same rule as the group write: a register with only a last known value sends nothing.
        writable = any(s.online(k) and not s.reg(s.profile.index(a)).ro and s.val[k][s.profile.index(a)] is not None
                       and s.known_mask(k, s.profile.index(a)) for k in targets for a in g.addresses)
        self.write_btn.setEnabled(writable)
        self.rows.clear()
        self.ones_btn.setEnabled(not all(s.reg(s.profile.index(a)).ro for a in g.addresses))
        self.zeros_btn.setEnabled(self.ones_btn.isEnabled())
        for a in g.addresses:
            i = s.profile.index(a)
            v = s.val[s.chip][i]
            state = ('read-only' if s.reg(i).ro else 'unsent' if s.pending(s.chip, i) else 'unset' if v is None else
                     'last known' if s.unconfirmed_mask(s.chip, i) else 'in sync')
            where = m.bits_text(a, g.masks[a]) if a in g.masks else 'A%d' % a
            item = QtWidgets.QTreeWidgetItem([where, '—' if v is None else str(v), state])
            item.setData(0, Qt.UserRole, i)
            item.setToolTip(0, s.reg(i).title())
            self.rows.addTopLevelItem(item)


# ---------------------------------------------------------------- layout editing

def _number(text, cast=int):
    """'12', 'A12', '0x0C' -> 12; '' -> None; anything else raises ValueError."""
    t = text.strip()
    if not t:
        return None
    if cast is int:
        return int(t[1:] if t[:1] in 'Aa' and t[1:].isdigit() else t, 0)
    return cast(t)


class LayoutInspector(QtWidgets.QWidget):
    """Edit layout mode: address, width, name, read-only flag and fields of one register.

    Each box applies when you leave it; a rejected change leaves the profile as it was and
    the box marked red, with the reason in the status bar.
    """
    def __init__(self, session, win):
        super().__init__()
        self.s, self.win = session, win
        self.i = None
        self.key = None
        self.rows = []
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        self.eyebrow = label('', 'Eyebrow')
        lay.addWidget(self.eyebrow)
        lay.addWidget(label('Changes apply when you leave a box. Values stay with their register.', 'Muted', wrap=True))

        grid = QtWidgets.QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)
        self.addr = QtWidgets.QLineEdit()
        self.addr.setFont(mono(10, True))
        self.addr.setToolTip('Register address: 12, A12 or 0x0C')
        self.addr.editingFinished.connect(self._apply_addr)
        self.width = Stepper(13)
        self.width.valueChanged.connect(self._apply_width)
        self.name = QtWidgets.QLineEdit()
        self.name.setPlaceholderText('optional · field names are used otherwise')
        self.name.editingFinished.connect(self._apply_name)
        self.ro = Switch('Read-only')
        self.ro.setToolTip('Read-only registers are read but never written')
        self.ro.clicked.connect(lambda: self._apply(ro=self.ro.isChecked()))
        self.nocheck = Switch('Never read back')
        self.nocheck.setToolTip('Read back skips this register (bits that clear themselves)')
        self.nocheck.clicked.connect(lambda: self._apply(nocheck=self.nocheck.isChecked()))
        for r, (text, w) in enumerate((('Address', self.addr), ('Width (bits)', self.width), ('Name', self.name))):
            grid.addWidget(label(text, 'Muted'), r, 0)
            grid.addWidget(w, r, 1)
        grid.addWidget(self.ro, 3, 1)
        grid.addWidget(self.nocheck, 4, 1)
        grid.setColumnStretch(1, 1)
        lay.addLayout(grid)

        lay.addWidget(hbox(label('Fields', 'Muted'), None, button('+ Field', self._add_field)))
        self.fields_hint = label('No fields: the whole register is one value. Bits count from 0 (least significant).',
                                 'Muted', wrap=True)
        lay.addWidget(self.fields_hint)
        self.fields_box = QtWidgets.QVBoxLayout()
        self.fields_box.setSpacing(6)
        lay.addLayout(self.fields_box)

        lay.addSpacing(6)
        lay.addWidget(hbox(button('Insert register after', win.add_register), button('Add registers…', win.add_registers_dialog)))
        lay.addWidget(hbox(button('Profile and chips…', win.profile_dialog), None))
        self.delete_btn = button('Delete register', lambda: win.delete_register(self.i), danger=True)
        lay.addWidget(hbox(None, self.delete_btn))
        lay.addStretch(1)

    # -- structure
    def show_reg(self, i):
        reg = self.s.reg(i)
        self.i = i
        key = (i, len(reg.fields))
        if key != self.key:             # same register and field count: keep the boxes (and focus)
            self.key = key
            self._build_rows(reg)
        self.update_values()

    def _build_rows(self, reg):
        while self.fields_box.count():
            w = self.fields_box.takeAt(0).widget()
            if w is not None:
                w.deleteLater()
        self.rows = []
        for n in range(len(reg.fields)):
            box = QtWidgets.QFrame()
            box.setObjectName('Soft')
            g = QtWidgets.QGridLayout(box)
            g.setContentsMargins(10, 8, 8, 8)
            g.setHorizontalSpacing(6)
            g.setVerticalSpacing(4)
            row = {'box': box}
            for key, tip, width in (('name', 'Field name, e.g. FLL_en or DAC<9:0>', None), ('lo', 'Lowest bit', 34),
                                    ('width', 'Number of bits', 34), ('vmin', 'Voltage at code 0', 52),
                                    ('vmax', 'Voltage at the top code · empty: not a voltage', 52)):
                e = QtWidgets.QLineEdit()
                e.setToolTip(tip)
                if width:
                    e.setFixedWidth(width)
                    e.setFont(mono(9))
                e.editingFinished.connect(self._apply_fields)
                row[key] = e
            row['vmax'].setPlaceholderText('none')
            drop = button('×', lambda n=n: self._drop_field(n), flat=True, tip='Remove this field')
            drop.setFixedWidth(26)
            g.addWidget(row['name'], 0, 0, 1, 6)
            g.addWidget(drop, 0, 6)
            g.addWidget(label('bit', 'Muted'), 1, 0)
            g.addWidget(row['lo'], 1, 1)
            g.addWidget(label('×', 'Muted'), 1, 2)
            g.addWidget(row['width'], 1, 3)
            g.addWidget(label('V', 'Muted'), 1, 4)
            g.addWidget(hbox(row['vmin'], label('–', 'Muted'), row['vmax'], spacing=3), 1, 5, 1, 2)
            self.fields_box.addWidget(box)
            self.rows.append(row)

    def update_values(self):
        s = self.s
        if self.i is None or self.i >= len(s.profile.registers):
            return
        reg = s.reg(self.i)
        self.eyebrow.setText('LAYOUT · A%d · %d BITS' % (reg.addr, reg.width))
        set_idle(self.addr, str(reg.addr))
        self.width.setMaximum(11 if s.profile.protocol == m.CA else 13)
        self.width.setValue(reg.width)
        set_idle(self.name, reg.name)
        self.ro.setChecked(reg.ro)
        self.nocheck.setChecked(reg.nocheck)
        for row, f in zip(self.rows, reg.fields):
            for key, text in (('name', f.name), ('lo', str(f.lo)), ('width', str(f.width)),
                              ('vmin', '%g' % f.vmin if f.vmax is not None else ''),
                              ('vmax', '' if f.vmax is None else '%g' % f.vmax)):
                set_idle(row[key], text)
                if not row[key].hasFocus():
                    set_prop(row[key], 'bad', False)
        self.fields_hint.setVisible(not reg.fields)
        self.delete_btn.setEnabled(len(s.profile.registers) > 1)
        for w in (self.addr, self.name):
            if not w.hasFocus():
                set_prop(w, 'bad', False)

    # -- applying
    def _apply(self, widget=None, **change):
        i = self.i
        err = self.win.run(lambda: self.s.set_register(i, **change))
        if widget is not None:
            set_prop(widget, 'bad', bool(err))
        return err

    def _apply_addr(self):
        reg = self.s.reg(self.i)
        try:
            addr = _number(self.addr.text())
        except ValueError:
            addr = -1
        if addr == reg.addr:
            return
        if addr is None or addr < 0:
            set_prop(self.addr, 'bad', True)
            self.s.say('Type an address such as 12, A12 or 0x0C.')
            return
        self._apply(self.addr, addr=addr)

    def _apply_width(self, w):
        if w != self.s.reg(self.i).width:
            if w < 1:
                self.width.setValue(self.s.reg(self.i).width)
                return
            if self._apply(width=w):
                self.width.setValue(self.s.reg(self.i).width)

    def _apply_name(self):
        if self.name.text().strip() != self.s.reg(self.i).name:
            self._apply(self.name, name=self.name.text())

    def _fields_from_rows(self):
        fields = []
        for row in self.rows:
            try:
                lo, width = _number(row['lo'].text()), _number(row['width'].text())
                vmin = _number(row['vmin'].text(), float) or 0.0
                vmax = _number(row['vmax'].text(), float)
                if lo is None or width is None:
                    raise ValueError
            except ValueError:
                for key in ('lo', 'width', 'vmin', 'vmax'):
                    set_prop(row[key], 'bad', True)
                self.s.say('Field bits and widths are whole numbers; voltages are numbers or empty.')
                return None
            fields.append((row['name'].text(), lo, width, vmin, vmax))
        return fields

    def _apply_fields(self):
        if self.i is None:
            return
        fields = self._fields_from_rows()
        if fields is None:
            return
        reg = self.s.reg(self.i)
        if fields == [(f.name, f.lo, f.width, f.vmin if f.vmax is not None else 0.0, f.vmax) for f in reg.fields]:
            return
        err = self.win.run(self.s.set_fields, self.i, fields)
        for row in self.rows:
            for key in ('name', 'lo', 'width', 'vmin', 'vmax'):
                set_prop(row[key], 'bad', bool(err))

    def _add_field(self):
        reg = self.s.reg(self.i)
        free = [b for b in range(reg.width) if reg.fields and reg.field_at(b) is None]
        if reg.fields and not free:
            return self.s.say('Every bit of A%d already belongs to a field · widen the register first.' % reg.addr)
        fields = [(f.name, f.lo, f.width, f.vmin, f.vmax) for f in reg.fields]
        lo = free[0] if reg.fields else 0
        width = 1 if reg.fields else reg.width      # the first field covers the whole register
        fields.append(('A%d_%d' % (reg.addr, lo) if width == 1 else 'A%d<%d:0>' % (reg.addr, width - 1),
                       lo, width, 0.0, None))
        self.win.run(self.s.set_fields, self.i, fields)

    def _drop_field(self, n):
        reg = self.s.reg(self.i)
        fields = [(f.name, f.lo, f.width, f.vmin, f.vmax) for k, f in enumerate(reg.fields) if k != n]
        self.win.run(self.s.set_fields, self.i, fields)


class SelectionBar(QtWidgets.QFrame):
    """Above the tiles while several registers or variables are selected: change them together."""
    def __init__(self, session, win):
        super().__init__()
        self.setObjectName('SelBar')
        self.s, self.win = session, win
        outer = QtWidgets.QVBoxLayout(self)
        outer.setContentsMargins(10, 6, 6, 6)
        host = QtWidgets.QWidget()
        flow = FlowLayout(host, 6)
        outer.addWidget(host)
        self.eyebrow = label('', 'Eyebrow')
        self.value = QtWidgets.QLineEdit()
        self.value.setFont(mono(10))
        self.value.setFixedWidth(96)
        self.value.setPlaceholderText('value')
        self.value.setToolTip('One value for every selected register or variable: decimal, 0x… or 0b…')
        self.value.returnPressed.connect(self._set_all)
        self.read_btn = button('Read', lambda: self.win.run(self.s.read_selection, self.scope.isChecked()))
        self.write_btn = button('Write', lambda: self.win.run(self.s.write_selection, self.scope.isChecked()))
        self.scope = Switch('All chips')
        self.scope.setToolTip('Read / write the selected registers on every chip of the profile')
        self.scope.clicked.connect(lambda _on: self.update_values())
        self.group_name = QtWidgets.QLineEdit()
        self.group_name.setFixedWidth(120)
        self.group_name.setPlaceholderText('group name')
        self.group_name.setToolTip('Empty: the address range')
        self.group_name.returnPressed.connect(self._create_group)
        self.join_btn = button('Join', lambda: self.win.run(self.s.join_vars, list(self.s.multi_vars)),
                               tip='Join into one variable: the first listed (or Ctrl+clicked) is the most significant')
        # Edit layout only: width, read-only and delete for all of them
        self.width_box = Stepper(13)
        self.width_btn = button('Set width', self._apply_width)
        self.ro_btn = button('Read-only', lambda: self._layout(ro=True))
        self.rw_btn = button('Writable', lambda: self._layout(ro=False))
        self.delete_btn = button('', lambda: win.delete_registers(self.s.selected_regs()), danger=True)
        self.layout_widgets = (self.width_box, self.width_btn, self.ro_btn, self.rw_btn, self.delete_btn)
        close = button('×', self._keep_first, tip='Keep only the first (Esc)')
        close.setFixedWidth(32)
        for w in (self.eyebrow, self.value, button('Set all', self._set_all),
                  button('All 1', lambda: self.win.run(self.s.set_selection_bits, True),
                         tip="Every bit to 1 (only the fields' bits of a register with fields)"),
                  button('All 0', lambda: self.win.run(self.s.set_selection_bits, False), tip='Every bit to 0'),
                  self.read_btn, self.write_btn, self.scope, self.join_btn, self.group_name,
                  button('Create group', self._create_group, primary=True)) + self.layout_widgets + (close,):
            flow.addWidget(w)

    def update_values(self):
        s = self.s
        idx = s.selected_regs()
        if not idx:
            return
        k = s.chip
        if s.sel[0] == 'vars':
            ws = s.multi_vars
            what, items = '%d VARIABLES' % len(ws), ', '.join(w.name for w in ws)
            pend = sum(1 for w in ws if s.var_pending(w, k))
            ro = sum(1 for w in ws if s.var_ro(w))
            unread = sum(1 for w in ws if not s.watch_shown(w, k))
        else:
            what, items = '%d REGISTERS' % len(idx), m.RegisterGroup('', [s.reg(i).addr for i in idx]).range_text()
            pend = sum(1 for i in idx if s.pending(k, i))
            ro = sum(1 for i in idx if s.reg(i).ro)
            unread = sum(1 for i in idx if s.val[k][i] is None)
        parts = (['%d unsent' % pend] if pend else []) + (['%d read-only' % ro] if ro else []) + \
                (['%d not read' % unread] if unread else [])
        text = '%s · %s' % (what, items)
        fm = QtGui.QFontMetrics(self.eyebrow.font())
        self.eyebrow.setText(fm.elidedText(text, Qt.ElideRight, 260))
        self.eyebrow.setToolTip('%s\n%s on %s · Ctrl+click adds or removes, Esc keeps only the first' % (
            text, ', '.join(parts) or 'all in sync', s.profile.chips[k].label))
        chips = range(len(s.profile.chips)) if self.scope.isChecked() else [k]
        online = any(s.online(c) for c in chips)
        self.read_btn.setEnabled(online)
        self.write_btn.setEnabled(online and not all(s.reg(i).ro for i in idx))
        self.scope.setVisible(len(s.profile.chips) > 1)
        self.join_btn.setVisible(s.sel[0] == 'vars')
        layout = self.win.editing and s.sel[0] == 'regs'
        for w in self.layout_widgets:
            w.setVisible(layout)
        self.width_box.setMaximum(11 if s.profile.protocol == m.CA else 13)
        self.width_box.setValue(max(s.reg(i).width for i in idx))
        self.delete_btn.setText('Delete %d…' % len(idx))
        self.delete_btn.setEnabled(len(idx) < len(s.profile.registers))
        set_prop(self.value, 'bad', False)

    def _keep_first(self):
        s = self.s
        if s.sel[0] == 'vars' and s.multi_vars:
            s.select_var(s.multi_vars[0])
        elif s.sel[0] == 'regs' and s.multi:
            s.select_reg(s.multi[0])

    def _create_group(self):
        name = self.group_name.text()
        self.group_name.clear()
        self.win.group_from_selection(name)

    def _set_all(self):
        if not self.value.text().strip():
            return
        if self.s.sel[0] == 'vars':
            err = self.win.run(self.s.set_vars_text, list(self.s.multi_vars), self.value.text())
        else:
            err = self.win.run(self.s.set_many, self.s.selected_regs(), self.value.text())
        set_prop(self.value, 'bad', bool(err))

    def _layout(self, **change):
        idx = self.s.selected_regs()
        self.win.run(lambda: self.s.set_registers(idx, **change))

    def _apply_width(self):
        if self.width_box.value() >= 1:
            self._layout(width=self.width_box.value())


class AddRegistersDialog(QtWidgets.QDialog):
    """Several registers at once, e.g. A20-A40 of one width (like the profile's "1-60")."""
    def __init__(self, session, parent=None):
        super().__init__(parent)
        self.s = session
        self.setWindowTitle('Add registers')
        self.setMinimumWidth(400)
        lay = QtWidgets.QVBoxLayout(self)
        lay.addWidget(label('Register addresses · both ends included'))
        self.addrs = QtWidgets.QLineEdit()
        self.addrs.setPlaceholderText('A20-A40, A50')
        lay.addWidget(self.addrs)
        self.width = Stepper(11 if session.profile.protocol == m.CA else 13)
        sel = session.sel[1] if session.sel[0] == 'reg' else 0
        self.width.setValue(session.reg(sel).width)
        self.ro = Switch('Read-only')
        lay.addWidget(hbox(label('Width (bits)'), self.width, 16, self.ro, None))
        lay.addWidget(label('Existing addresses are left as they are.', 'Muted', wrap=True))
        self.preview = label('', wrap=True)
        lay.addWidget(self.preview)
        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Ok | QtWidgets.QDialogButtonBox.Cancel)
        self.ok_btn = buttons.button(QtWidgets.QDialogButtonBox.Ok)
        self.ok_btn.setText('Add')
        buttons.accepted.connect(self._add)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)
        self.addrs.textChanged.connect(self._validate)
        self._validate()

    def _validate(self):
        try:
            addrs = m.parse_register_range(self.addrs.text()) if self.addrs.text().strip() else []
        except ValueError as e:
            self.preview.setText(str(e))
            self.preview.setStyleSheet('color:#A8480A;')
            self.ok_btn.setEnabled(False)
            return
        new = [a for a in addrs if self.s.profile.index(a) < 0]
        self.preview.setText('%d new register%s%s' % (len(new), '' if len(new) == 1 else 's',
                             ' · %d already exist' % (len(addrs) - len(new)) if len(addrs) > len(new) else ''))
        self.preview.setStyleSheet('color:#166534;' if new else 'color:#A8480A;')
        self.ok_btn.setEnabled(bool(new))

    def _add(self):
        err = self.s.add_registers(self.addrs.text(), max(1, self.width.value()), self.ro.isChecked())
        if err:
            self.preview.setText(err)
            self.preview.setStyleSheet('color:#A8480A;')
            return
        self.accept()


# ---------------------------------------------------------------- lookup tables

def variable_names(session):
    """Names a combo box can offer: every variable of the variable view, once each."""
    seen = []
    for w in session.variables():
        if w.name not in seen:
            seen.append(w.name)
    return seen


class LookupInspector(QtWidgets.QWidget):
    """A lookup table: pick a row (double-click, or find the nearest one) and its mapped
    columns go into their variables, like the old Phase sheet's VLOOKUP but actually written."""
    def __init__(self, session, win):
        super().__init__()
        self.s, self.win, self.n, self.key = session, win, None, None
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        lay.addWidget(label('LOOKUP TABLE', 'Eyebrow'))
        self.name = label('', mono_pt=13)
        self.name.setFont(mono(13, True))
        lay.addWidget(self.name)
        self.info = label('', 'Muted', wrap=True)
        lay.addWidget(self.info)
        self.column = Combo()
        self.value = QtWidgets.QLineEdit()
        self.value.setFont(mono(10))
        self.value.setPlaceholderText('value')
        self.value.returnPressed.connect(self._find)
        lay.addWidget(hbox(label('Nearest', 'Muted'), self.column, self.value, button('Find', self._find)))
        self.table = QtWidgets.QTableWidget()
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)
        self.table.verticalHeader().setDefaultSectionSize(22)
        self.table.setMinimumHeight(260)
        self.table.itemDoubleClicked.connect(lambda _item: self._apply())
        lay.addWidget(self.table, 1)
        self.apply_btn = button('Set row', self._apply, primary=True,
                                tip='Put the selected row into its variables (sent at once with Auto-write)')
        lay.addWidget(hbox(self.apply_btn, None, button('Targets…', lambda: win.edit_lookup(self.n)),
                           button('Delete table', lambda: win.delete_lookup(self.n), danger=True)))
        lay.addWidget(label('Double-click a row to set it. Mapped columns (bold) go to variables; the others are '
                            'only shown. The highlighted row matches the current values.', 'Muted', wrap=True))

    def show_lookup(self, n):
        lu = self.s.profile.lookups[n]
        key = (id(self.s.profile), n, id(lu))
        self.n = n
        if key != self.key:
            self.key = key
            self.table.clear()
            self.table.setColumnCount(len(lu.columns))
            self.table.setRowCount(len(lu.rows))
            heads = ['%s\n→ %s' % (c, lu.targets[c]) if c in lu.targets else c for c in lu.columns]
            self.table.setHorizontalHeaderLabels(heads)
            bold = QtGui.QFont(mono(9))
            bold.setBold(True)
            for r, row in enumerate(lu.rows):
                for c, cell in enumerate(row):
                    item = QtWidgets.QTableWidgetItem(str(cell))
                    item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                    item.setFont(bold if lu.columns[c] in lu.targets else mono(9))
                    self.table.setItem(r, c, item)
            self.table.resizeColumnsToContents()
            self.column.clear()
            numeric = [c for k, c in enumerate(lu.columns) if any(isinstance(row[k], (int, float)) for row in lu.rows)]
            self.column.addItems([c for c in numeric if c not in lu.targets] + [c for c in numeric if c in lu.targets])
        self.update_values()

    def update_values(self):
        s = self.s
        if self.n is None or self.n >= len(s.profile.lookups):
            return
        lu = s.profile.lookups[self.n]
        self.name.setText(lu.name)
        cur = s.lookup_current(self.n)
        try:
            s.lookup_targets(self.n)
            problem = ''
        except ValueError as e:
            problem = str(e)
        self.info.setText(problem or '%d rows · %d of %d columns go to variables · %s' % (
            len(lu.rows), len(lu.targets), len(lu.columns),
            'current values = row %d' % (cur + 1) if cur is not None else 'current values match no row'))
        self.info.setStyleSheet('color:#A8480A;' if problem else '')
        for r in range(self.table.rowCount()):
            for c in range(self.table.columnCount()):
                item = self.table.item(r, c)
                if item is not None:
                    item.setBackground(QtGui.QBrush(QtGui.QColor(ACCENT_SOFT if r == cur else '#FFFFFF')))
        self.apply_btn.setEnabled(bool(lu.targets) and not problem)

    def _find(self):
        try:
            value = float(self.value.text())
        except ValueError:
            set_prop(self.value, 'bad', True)
            return
        set_prop(self.value, 'bad', False)
        r = self.s.lookup_nearest(self.n, self.column.currentText(), value)
        if r is not None:
            self.table.selectRow(r)
            self.table.scrollToItem(self.table.item(r, 0))

    def _apply(self):
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            self.s.say('Select a row first (or find the nearest one).')
            return
        self.win.run(self.s.apply_lookup_row, self.n, rows[0].row())


class LookupDialog(QtWidgets.QDialog):
    """Name a table and choose which columns go to which variables."""
    def __init__(self, session, name, columns, rows, targets=None, n=None, parent=None):
        super().__init__(parent)
        self.s, self.columns, self.rows, self.n = session, columns, rows, n
        self.setWindowTitle('Lookup table')
        self.setMinimumWidth(520)
        lay = QtWidgets.QVBoxLayout(self)
        lay.addWidget(label('Name'))
        self.name = QtWidgets.QLineEdit(name)
        lay.addWidget(self.name)
        lay.addWidget(label('%d rows. Pick the variable each column sets; leave a column empty to only show it '
                            '(a key such as the phase).' % len(rows), 'Muted', wrap=True))
        self.prefix = QtWidgets.QLineEdit()
        self.prefix.setPlaceholderText('e.g. TX1_  (then Fill: column PS_VC → TX1_PS_VC)')
        lay.addWidget(hbox(label('Prefix', 'Muted'), self.prefix, button('Fill', self._fill)))
        grid = QtWidgets.QGridLayout()
        grid.setHorizontalSpacing(10)
        names = [''] + variable_names(session)
        self.combos = {}
        for r, col in enumerate(columns):
            sample = ', '.join(str(row[r]) for row in rows[:3]) + (' …' if len(rows) > 3 else '')
            grid.addWidget(label(col), r, 0)
            grid.addWidget(label(sample, 'Muted', mono_pt=8.5), r, 1)
            combo = Combo()
            combo.setEditable(True)
            combo.addItems(names)
            combo.setCurrentText((targets or {}).get(col, ''))
            combo.setMinimumWidth(180)
            grid.addWidget(combo, r, 2)
            self.combos[col] = combo
        grid.setColumnStretch(1, 1)
        box = QtWidgets.QWidget()
        box.setLayout(grid)
        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(box)
        scroll.setMinimumHeight(min(360, 34 * len(columns) + 20))
        lay.addWidget(scroll, 1)
        self.error = label('', wrap=True)
        self.error.setStyleSheet('color:#A8480A;')
        lay.addWidget(self.error)
        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Save | QtWidgets.QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)

    def _fill(self):
        prefix = self.prefix.text().strip()
        for col, combo in self.combos.items():
            if self.s.resolve_name(prefix + col) is not None:
                combo.setCurrentText(prefix + col)

    def _save(self):
        targets = {col: combo.currentText().strip() for col, combo in self.combos.items()}
        err = self.s.save_lookup(self.name.text(), self.columns, self.rows, targets, self.n)
        if err:
            self.error.setText(err)
            return
        self.accept()


class SweepDialog(QtWidgets.QDialog):
    """Write a range of values to one variable, waiting after each and optionally reading another."""
    AFTER = (('restore', 'Go back to the value before'), ('keep', 'Stay at the last value'),
             ('min', 'Go to where the read-back was lowest'), ('max', 'Go to where the read-back was highest'))

    def __init__(self, session, w, folder, parent=None):
        super().__init__(parent)
        self.s, self.w, self.folder = session, w, folder
        self.setWindowTitle('Sweep %s' % w.name)
        self.setMinimumWidth(460)
        lay = QtWidgets.QVBoxLayout(self)
        lay.addWidget(label('%s · %s · 0–%d' % (w.name, w.range_text(), w.full), mono_pt=9, wrap=True))
        grid = QtWidgets.QGridLayout()
        grid.setHorizontalSpacing(10)
        self.start, self.stop, self.step = Stepper(w.full), Stepper(w.full), Stepper(max(1, w.full))
        self.dwell = Stepper(600000)
        self.start.setValue(session.watch_raw(w) if session.watch_known(w) else 0)
        self.stop.setValue(w.full)
        self.step.setValue(min(w.full or 1, session.step_of(w)[0]))
        self.dwell.setValue(100)
        self.dwell.setToolTip('Milliseconds')
        self.readback = Combo()
        self.vars = [None] + [v for v in session.variables() if v.bits != w.bits]
        self.readback.addItems(['(nothing)'] + ['%s%s' % (v.name, ' · read-only' if session.var_ro(v) else '')
                                                for v in self.vars[1:]])
        ro_first = next((n for n, v in enumerate(self.vars) if v is not None and session.var_ro(v)), 0)
        self.readback.setCurrentIndex(ro_first)
        self.after = Combo()
        self.after.addItems([text for _key, text in self.AFTER])
        self.log = QtWidgets.QLineEdit()
        self.log.setPlaceholderText('optional · CSV of time, value, read-back')
        for r, (text, widget) in enumerate((('From', self.start), ('To', self.stop), ('Step', self.step),
                                            ('Wait after each write', hbox(self.dwell, label('ms', 'Muted'), None)),
                                            ('Then read', self.readback), ('Afterwards', self.after))):
            grid.addWidget(label(text, 'Muted'), r, 0)
            grid.addWidget(widget if widget is not self.start and widget is not self.stop and widget is not self.step
                           else hbox(widget, None), r, 1)
        grid.addWidget(label('Log file', 'Muted'), 6, 0)
        grid.addWidget(hbox(self.log, button('…', self._browse)), 6, 1)
        grid.setColumnStretch(1, 1)
        lay.addLayout(grid)
        self.preview = label('', 'Muted', wrap=True)
        lay.addWidget(self.preview)
        lay.addWidget(label('The wait runs on this PC between transfers: expect it to be a few ms longer than set '
                            '(Windows timers), plus the transfer time. The log records when each value was really '
                            'written. Stop after transfer ends the sweep; "Go back" then still restores the start value.',
                            'Muted', wrap=True))
        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Ok | QtWidgets.QDialogButtonBox.Cancel)
        buttons.button(QtWidgets.QDialogButtonBox.Ok).setText('Start sweep')
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)
        for box in (self.start, self.stop, self.step, self.dwell):
            box.valueChanged.connect(self._preview)
        self.readback.currentIndexChanged.connect(self._preview)
        self._preview()

    def _browse(self):
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, 'Sweep log', self.log.text() or os.path.join(
            self.folder, '%s_sweep.csv' % re.sub(r'[^\w.-]+', '_', self.w.name)), 'CSV (*.csv)')
        if path:
            self.log.setText(path)

    def _preview(self):
        n = abs(self.stop.value() - self.start.value()) // max(1, self.step.value()) + 1
        rb = self.readback.currentIndex() > 0
        regs = len(self.s.var_masks(self.w)) + (len(self.s.var_masks(self.vars[self.readback.currentIndex()])) if rb else 0)
        self.preview.setText('%d steps · at least %.1f s of waiting · about %d transfers' % (
            n, n * self.dwell.value() / 1000.0, n * regs))

    def params(self):
        rb = self.vars[self.readback.currentIndex()]
        return (self.w, self.start.value(), self.stop.value(), max(1, self.step.value()), self.dwell.value(), rb,
                self.AFTER[self.after.currentIndex()][0], self.log.text().strip())


def link_label(link_id):
    if link_id == 'ni':
        return 'NI USB-8452'
    if link_id == 'sim':
        return 'Simulator'
    return 'Pico ' + link_id[5:] if link_id.startswith('pico:') else link_id


def link_from_label(text):
    """'NI USB-8452' / 'ni' -> 'ni'; 'Pico #3', 'pico:#3', '#3' -> 'pico:#3'."""
    t = text.strip()
    low = t.lower()
    if low in ('ni', 'ni usb-8452'):
        return 'ni'
    if low in ('sim', 'simulator'):
        return 'sim'
    if low.startswith('pico:'):
        t = t[5:]
    elif low.startswith('pico'):
        t = t[4:]
    return 'pico:' + t.strip() if t.strip() else ''


class ProfileDialog(QtWidgets.QDialog):
    """Profile name, protocol and chips: label, link (the old Term column), SS and CAddr."""
    def __init__(self, session, links, parent=None):
        super().__init__(parent)
        self.s, self.links = session, links
        p = session.profile
        self.setWindowTitle('Profile and chips')
        self.setMinimumWidth(560)
        lay = QtWidgets.QVBoxLayout(self)
        lay.setSpacing(8)
        self.name = QtWidgets.QLineEdit(p.name)
        self.protocol = Combo()
        self.protocol.addItems(['Classic', 'Chip address (CA)'])
        self.protocol.setCurrentIndex(1 if p.protocol == m.CA else 0)
        self.protocol.currentIndexChanged.connect(self._protocol_changed)
        lay.addWidget(hbox(label('Name'), self.name, 12, label('Protocol'), self.protocol))
        lay.addWidget(label('Changing the protocol forgets the values read so far: the same address is then '
                            'another register.', 'Muted', wrap=True))
        lay.addWidget(label('Chips · each one hangs on a link (NI, or a Pico by its name) with a chip select',
                            'Muted', wrap=True))
        self.grid = QtWidgets.QGridLayout()
        self.grid.setHorizontalSpacing(8)
        for c, text in enumerate(('Label', 'Link', 'SS', 'CAddr')):
            self.grid.addWidget(label(text, 'Muted'), 0, c)
        lay.addLayout(self.grid)
        self.rows = []
        for k, chip in enumerate(p.chips):
            self._add_row(chip.label, chip.link, chip.ss, chip.caddr, k)
        lay.addWidget(hbox(button('+ Chip', self._new_chip), None))
        self.message = label('', wrap=True)
        self.message.setStyleSheet('color:#A8480A;')
        lay.addWidget(self.message)
        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Save | QtWidgets.QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)
        self._protocol_changed()

    def _add_row(self, text, link, ss, caddr, old):
        r = len(self.rows) + 1
        lab = QtWidgets.QLineEdit(text)
        combo = Combo()
        combo.setEditable(True)
        ids = ['ni'] + [x.id for x in self.links.all() if x.kind == 'pico']
        if link not in ids:
            ids.append(link)
        combo.addItems([link_label(x) for x in ids])
        combo.setCurrentText(link_label(link))
        combo.setToolTip('NI USB-8452, or a Pico by its name such as Pico #1')
        ss_box = QtWidgets.QLineEdit(str(ss))
        ss_box.setFixedWidth(46)
        ca_box = QtWidgets.QLineEdit('' if caddr is None else str(caddr))
        ca_box.setFixedWidth(46)
        drop = button('×', flat=True, tip='Remove this chip')
        drop.setFixedWidth(26)
        row = {'label': lab, 'link': combo, 'ss': ss_box, 'caddr': ca_box, 'drop': drop, 'old': old}
        drop.clicked.connect(lambda: self._drop(row))
        for c, w in enumerate((lab, combo, ss_box, ca_box, drop)):
            self.grid.addWidget(w, r, c)
        self.grid.setColumnStretch(0, 1)
        self.grid.setColumnStretch(1, 1)
        self.rows.append(row)
        self._protocol_changed()

    def _new_chip(self):
        used = {r['label'].text() for r in self.rows}
        n = 0
        while 'SS%d' % n in used:
            n += 1
        link = self.rows[-1]['link'].currentText() if self.rows else 'NI USB-8452'
        self._add_row('SS%d' % n, link_from_label(link) or 'ni', n, None, None)

    def _drop(self, row):
        if len(self.rows) == 1:
            self.message.setText('A profile needs at least one chip.')
            return
        for key in ('label', 'link', 'ss', 'caddr', 'drop'):
            row[key].hide()
            row[key].deleteLater()
        self.rows.remove(row)

    def _protocol_changed(self, *_):
        ca = self.protocol.currentIndex() == 1
        for row in self.rows:
            row['caddr'].setEnabled(ca)

    def _save(self):
        ca = self.protocol.currentIndex() == 1
        chips = []
        try:
            for row in self.rows:
                link = link_from_label(row['link'].currentText())
                if not link:
                    raise ValueError('Choose a link for %s.' % (row['label'].text() or 'every chip'))
                ss = _number(row['ss'].text())
                caddr = _number(row['caddr'].text()) if ca else None
                chips.append((row['label'].text(), link, 0 if ss is None else ss, caddr))
        except ValueError as e:
            self.message.setText(str(e) if str(e).startswith('Choose') else 'SS and CAddr are whole numbers.')
            return
        err = self.s.set_profile_info(self.name.text(), m.CA if ca else m.CLASSIC, chips,
                                      [row['old'] for row in self.rows])
        if err:
            self.message.setText(err)
            return
        self.accept()


# ---------------------------------------------------------------- links

def _hz(hz):
    return '%g MHz' % round(hz / 1e6, 3) if hz >= 1e6 else '%g kHz' % round(hz / 1e3, 3)


class LinksPanel(QtWidgets.QFrame):
    """Popup under the header's links chip: connect the NI adapter and Pico W boards."""
    closed = QtCore.pyqtSignal()

    def __init__(self, win):
        super().__init__(None, Qt.Popup)
        self.win = win
        self.setObjectName('Card')
        self.setStyleSheet('QFrame#Card { background:#FFFFFF; border:1px solid #CFCBC1; border-radius:8px; }')
        self.setFixedWidth(560)
        self.lay = QtWidgets.QVBoxLayout(self)
        self.lay.setContentsMargins(16, 14, 16, 16)
        self.lay.setSpacing(6)

    def hideEvent(self, e):
        super().hideEvent(e)
        self.closed.emit()

    def rebuild(self):
        clear_layout(self.lay)
        win, links, s = self.win, self.win.links, self.win.s
        title = label('Links')
        title.setFont(sans(11, QtGui.QFont.DemiBold))
        self.lay.addWidget(title)
        self.lay.addWidget(label('Each chip in the profile names its link and chip select, like the old '
                                 'Term and SS columns.', 'Muted', wrap=True))
        for link in links.all():
            used = [c.label for c in s.profile.chips if c.link == link.id]
            dot = QtWidgets.QLabel()
            dot.setPixmap(dot_icon(link.connected).pixmap(10, 10))
            name = label(link.name)
            name.setFont(sans(9.5, QtGui.QFont.DemiBold))
            addr = link.addr or ('USB' if link.kind == 'ni' else 'not discovered yet')
            if links.simulate and link.kind != 'sim':
                addr += ' · simulated'
            state = 'Connected' if link.connected else 'Not connected'
            actual = getattr(link.backend, 'actual_hz', None) if link.connected else None
            if actual:
                asked = getattr(link.backend, 'asked_hz', None) or actual
                state +=' · SPI %s%s' % (_hz(actual), '' if actual == asked else ' (asked %s)' % _hz(asked))
            info = label('%s · %s' % (state, 'this profile: ' + ', '.join(used) if used else 'not used by this profile'),
                         'Muted')
            col = QtWidgets.QWidget()
            cl = QtWidgets.QVBoxLayout(col)
            cl.setContentsMargins(0, 0, 0, 0)
            cl.setSpacing(0)
            cl.addWidget(hbox(name, label(addr, 'Muted', mono_pt=8), None))
            cl.addWidget(info)
            row = [dot, col, None]
            if link.kind in ('ni', 'pico') and not link.connected:
                clock = Combo()
                clock.addItems(['%d kHz' % c for c in CLOCKS_KHZ])
                clock.setCurrentIndex(CLOCKS_KHZ.index(links.clock_khz) if links.clock_khz in CLOCKS_KHZ else 14)
                clock.currentIndexChanged.connect(lambda n: win.configure_links(clock_khz=CLOCKS_KHZ[n]))
                row.append(clock)
                if link.kind == 'ni':
                    volt = Combo()
                    volt.addItems(['%.1f V' % v for v in VOLTAGES])
                    volt.setCurrentIndex(VOLTAGES.index(links.voltage) if links.voltage in VOLTAGES else 1)
                    volt.currentIndexChanged.connect(lambda n: win.configure_links(voltage=VOLTAGES[n]))
                    row.append(volt)
            btn = button('Disconnect' if link.connected else 'Connect',
                         lambda l=link: win.toggle_link(l), primary=not link.connected)
            btn.setMinimumWidth(100)
            row.append(btn)
            self.lay.addWidget(hbox(*row, spacing=8))
        line = QtWidgets.QFrame()
        line.setFrameShape(QtWidgets.QFrame.HLine)
        line.setStyleSheet('color:#E6E3DB;')
        self.lay.addWidget(line)
        note = ('%d board%s answered. Connect the ones you need.' % (len(links.found), '' if len(links.found) == 1 else 's')
                if links.found else 'Finds SPI/TCP v2 Pico firmware on UDP 5006.')
        self.lay.addWidget(hbox(button('Discover Pico', win.discover), label(note, 'Muted', wrap=True), None,
                                button('Reset chips', lambda: win.run(s.reset_chips), danger=True,
                                       tip='Reset command (cmd 7) to every chip on a connected link')))
        clashes = links.name_conflicts()
        for name, addrs in clashes.items():
            warn = label('%d boards answer as Pico %s (%s). Chips are routed by this name, so give each board '
                         'its own NUM in main.py.' % (len(addrs), name, ', '.join(addrs)), wrap=True)
            warn.setStyleSheet('color:%s;' % ORANGE_TEXT)
            self.lay.addWidget(warn)
        for name, ip, port in links.found:
            dot = QtWidgets.QLabel()
            dot.setPixmap(dot_icon(False).pixmap(10, 10))
            connect = button('Connect', lambda n=name: win.connect_found(n), primary=True)
            if name in clashes:
                connect.setEnabled(False)
                connect.setToolTip('Another board uses the same name')
            self.lay.addWidget(hbox(dot, label('Pico ' + name), label('%s:%d' % (ip, port), 'Muted', mono_pt=8), None,
                                    connect, spacing=8))
        sim = Switch('Simulate hardware (every link talks to in-memory chips)')
        sim.setChecked(links.simulate)
        sim.toggled.connect(win.set_simulate)
        self.lay.addWidget(sim)
        self.adjustSize()
