"""Side panels of the register-array GUI: profile rail, inspectors, bit picking and links."""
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


# ---------------------------------------------------------------- left rail

class Rail(QtWidgets.QWidget):
    def __init__(self, session, win):
        super().__init__()
        self.setObjectName('Rail')
        self.s = session
        self.win = win
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(14, 16, 14, 16)
        lay.setSpacing(8)

        lay.addWidget(hbox(label('PROFILE', 'Eyebrow'), None, label('all you define', 'Muted')))
        card = QtWidgets.QFrame()
        card.setObjectName('Card')
        cl = QtWidgets.QVBoxLayout(card)
        cl.setContentsMargins(12, 10, 12, 10)
        cl.setSpacing(2)
        self.pf = {}
        for key, title, mono_pt in (('proto', 'Protocol', None), ('chips', 'Chips and links', 8.5),
                                    ('regs', 'Registers', 8.5), ('names', 'Names', None)):
            cl.addWidget(label(title, 'Muted'))
            self.pf[key] = label('', wrap=True, mono_pt=mono_pt)
            cl.addWidget(self.pf[key])
            cl.addSpacing(4)
        lay.addWidget(card)
        lay.addSpacing(10)

        self.w_title = label('WATCHES', 'Eyebrow')
        self.pick_btn = button('+ Pick bits', self.s.toggle_pick, checkable=True,
                               tip='Enter bit picking; click again or press Esc to exit')
        lay.addWidget(hbox(self.w_title, None, self.pick_btn))
        self.w_note = label('', 'Muted', wrap=True)
        lay.addWidget(self.w_note)
        self.tree = QtWidgets.QTreeWidget()
        self.tree.setColumnCount(2)
        self.tree.setHeaderHidden(True)
        self.tree.setRootIsDecorated(False)
        self.tree.setUniformRowHeights(True)
        self.tree.setFont(mono(8.5))
        self.tree.header().setStretchLastSection(False)
        self.tree.header().setSectionResizeMode(0, QtWidgets.QHeaderView.Stretch)
        self.tree.header().setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeToContents)
        self.tree.itemClicked.connect(lambda item, _col: self.s.select_watch(self.tree.indexOfTopLevelItem(item)))
        lay.addWidget(self.tree, 3)
        lay.addSpacing(10)

        lay.addWidget(hbox(label('REGISTER GROUPS', 'Eyebrow'), None,
                           button('+ Range', win.new_group, tip='Batch read/write whole registers by address')))
        self.groups = QtWidgets.QListWidget()
        self.groups.setMinimumHeight(70)
        self.groups.setMaximumHeight(140)
        self.groups.itemClicked.connect(lambda item: self.s.select_group(self.groups.row(item)))
        self.groups.itemDoubleClicked.connect(lambda _item: win.edit_group())
        lay.addWidget(self.groups, 1)
        lay.addWidget(label('Inclusive ranges, e.g. A1-A16, A20.', 'Muted', wrap=True))
        lay.addSpacing(10)

        lay.addWidget(label('SNAPSHOTS', 'Eyebrow'))
        self.snaps = QtWidgets.QListWidget()
        self.snaps.setMaximumHeight(110)
        self.snaps.itemDoubleClicked.connect(lambda _item: self.restore())
        lay.addWidget(self.snaps, 1)
        lay.addWidget(hbox(button('Save snapshot', lambda: self.s.take_snapshot()),
                           button('Restore', self.restore, tip='Load the selected snapshot as unsent changes')))

    def restore(self):
        row = self.snaps.currentRow()
        if row >= 0:
            self.s.restore_snapshot(row)

    def refresh(self, kinds):
        s = self.s
        p = s.profile
        self.pick_btn.setChecked(s.pick is not None)
        self.pick_btn.setText('Exit picking' if s.pick is not None else '+ Pick bits')
        if kinds & {'profile', 'groups'}:
            self.groups.clear()
            for g in p.groups:
                item = QtWidgets.QListWidgetItem('%s  ·  %d regs' % (g.name, len(g.addresses)))
                item.setToolTip(g.range_text())
                self.groups.addItem(item)
        if s.sel[0] == 'group':
            self.groups.setCurrentRow(s.sel[1])
        else:
            self.groups.clearSelection()
        if kinds & {'profile', 'links', 'names', 'layout'}:
            self.pf['proto'].setText('Classic, chip select' if p.protocol == m.CLASSIC else 'Chip address (CA)')
            groups = []
            for chip in p.chips:
                link = s.links.get(chip.link)
                name = link.name if link else chip.link
                if groups and groups[-1][0] == name:
                    groups[-1][1].append(chip.label)
                else:
                    groups.append((name, [chip.label]))
            self.pf['chips'].setText('\n'.join('%s → %s' % (' '.join(c), n) for n, c in groups))
            self.pf['regs'].setText('\n'.join(m.register_summary(p.registers)))
            nf = sum(len(r.fields) for r in p.registers)
            named = sum(1 for r in p.registers if r.name)
            self.pf['names'].setText('%d field names%s' % (nf, ', %d register names' % named if named else '')
                                     if nf or named else 'none yet — name registers as you learn them')
        if kinds & {'profile', 'watches'}:
            self.tree.clear()
            for w in p.watches:
                QtWidgets.QTreeWidgetItem(self.tree, [w.name + w.width_label(), ''])
            n_auto = sum(1 for w in p.watches if w.src == 'names')
            if n_auto:
                note = '%d found in field names like FLL_KP<0>…<3>.' % n_auto
                if p.skipped:
                    note += ' %d more names share a field with other signals or have gaps; pick those by hand.' % len(p.skipped)
                self.w_note.setToolTip('Not detected: ' + ', '.join(p.skipped) if p.skipped else '')
            elif p.watches:
                note = 'Picked by hand. Name bits like NAME<0>, NAME<1> and buses are found automatically.'
            else:
                note = 'None yet. A watch joins bits from any registers into one value.'
            self.w_note.setText(note)
            self.w_title.setText('WATCHES · %d' % len(p.watches) if p.watches else 'WATCHES')
        if kinds & {'profile', 'watches', 'values', 'chip', 'select'}:
            for n, w in enumerate(p.watches):
                item = self.tree.topLevelItem(n)
                if item is not None:
                    known, shown = s.watch_known(w), s.watch_shown(w)
                    item.setText(1, w.fmt(s.watch_raw(w)) if shown else '—')
                    item.setForeground(1, QtGui.QBrush(QtGui.QColor(INK if known else DIM_TEXT)))
                    item.setTextAlignment(1, Qt.AlignRight | Qt.AlignVCenter)
            if s.sel[0] == 'watch' and s.sel[1] < self.tree.topLevelItemCount():
                self.tree.setCurrentItem(self.tree.topLevelItem(s.sel[1]))
            else:
                self.tree.clearSelection()
        if kinds & {'profile', 'snapshots'}:
            self.snaps.clear()
            for snap in s.snapshots:
                self.snaps.addItem(snap['name'])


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
    def __init__(self, session, run):
        super().__init__()
        self.s = session
        self.run = run
        self.wi = None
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
        self.read_btn = button('Read', lambda: self.run(self.s.read_watch, self.wi))
        self.write_btn = button('Write', lambda: self.run(self.s.write_watch, self.wi), primary=True)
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
        lay.addWidget(label('Bits · most significant first · click to toggle', 'Muted'))
        self.bits = BitStrip()
        self.bits.clicked.connect(self._bit)
        lay.addWidget(self.bits)
        lay.addWidget(label('Range, most significant first', 'Muted'))
        self.range_text = label('', mono_pt=9, wrap=True, selectable=True)
        self.range_text.setStyleSheet('background:#FAF9F6; border:1px solid #DAD7CE; border-radius:6px; padding:8px 10px;')
        lay.addWidget(self.range_text)
        lay.addWidget(label('Registers it writes', 'Muted'))
        self.regs_box = QtWidgets.QVBoxLayout()
        self.regs_box.setSpacing(2)
        lay.addLayout(self.regs_box)
        self.reg_rows = []
        lay.addWidget(hbox(button('Edit bits', lambda: self.s.start_pick(edit=self.wi)), None,
                           button('Delete watch', self._delete, danger=True)))
        lay.addStretch(1)

    def show_watch(self, wi):
        s = self.s
        w = s.profile.watches[wi]
        key = (id(s.profile), wi, id(w))
        self.wi = wi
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
        if self.wi is None or self.wi >= len(s.profile.watches):
            return
        w = s.profile.watches[self.wi]
        k = s.chip
        raw = s.watch_raw(w)
        known = s.watch_known(w)
        shown = known or s.watch_shown(w)
        n, frac = w.width, w.frac
        online = s.online(k)
        pend = [i for i, _b in self.reg_rows if s.pending(k, i)]
        self.eyebrow.setText('WATCH · %s · %s' % ('%d+%d-BIT FIXED POINT' % (n - frac, frac) if frac else '%d-BIT' % n,
                                                 'FOUND IN FIELD NAMES' if w.src == 'names' else 'PICKED BY HAND'))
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
        self.range_text.setText(w.range_text())
        for i, btn in self.reg_rows:
            v = s.val[k][i]
            reg = s.reg(i)
            btn.setText('A%-4d %s   %s' % (reg.addr, '—' if v is None else '0b' + format(v, '0%db' % reg.width),
                                           'unsent' if s.pending(k, i) else 'not read' if v is None else
                                           'last known' if s.unconfirmed_mask(k, i) else 'in sync'))
            btn.setStyleSheet('color:%s;' % ORANGE_TEXT if s.pending(k, i) else '')

    def _typed(self):
        w = self.s.profile.watches[self.wi]
        # Retyping a last known value is a deliberate write, not a no-op.
        if self.s.watch_known(w) and self.edit.text().strip() == w.fmt(self.s.watch_raw(w)):
            return
        err = self.run(self.s.type_watch, self.wi, self.edit.text())
        set_prop(self.edit, 'bad', bool(err))

    def _step(self, d):
        w = self.s.profile.watches[self.wi]
        if not self.s.watch_known(w):
            self.s.say('Read this watch or type a complete value before stepping it.')
            return
        self.run(self.s.set_watch, self.wi, self.s.watch_raw(w) + d)

    def _bit(self, n):
        w = self.s.profile.watches[self.wi]
        items = [x for x in self.bits.items]
        kbits = [x for x in items if x['kind'] == 'bit']
        pos = kbits.index(items[n])
        kbit = w.width - 1 - pos
        self.run(self.s.toggle_watch_bit, self.wi, kbit)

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
        layout.addWidget(label('Register addresses · both ends included'))
        self.range_edit = QtWidgets.QLineEdit()
        self.range_edit.setPlaceholderText('A1-A16, A20, A25-A30')
        layout.addWidget(self.range_edit)
        layout.addWidget(label('Use register addresses, not old table row numbers.\n'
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
            group = m.validate_group(self.s.profile, m.RegisterGroup(self.name.text().strip(),
                                     m.parse_register_range(self.range_edit.text())))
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
        self.name = label('', wrap=True, mono_pt=13)
        self.range_text = label('', 'Muted', wrap=True, mono_pt=9)
        lay.addWidget(self.name)
        lay.addWidget(self.range_text)
        self.scope = QtWidgets.QCheckBox('Apply to all chips in this profile')
        self.scope.toggled.connect(self.update_values)
        lay.addWidget(self.scope)
        self.info = label('', wrap=True)
        lay.addWidget(self.info)
        self.read_btn = button('Read group', lambda: win.run(session.read_group, self.gi, self.scope.isChecked()))
        self.write_btn = button('Write group', lambda: win.run(session.write_group, self.gi, self.scope.isChecked()), primary=True)
        lay.addWidget(hbox(self.read_btn, self.write_btn))
        lay.addWidget(label('Write sends the current value of every writable register in this group. '
                            'Read-only and unset registers are skipped; other registers are untouched.', 'Muted', wrap=True))
        self.rows = QtWidgets.QTreeWidget()
        self.rows.setHeaderLabels(['Address', 'Value', 'State'])
        self.rows.setRootIsDecorated(False)
        self.rows.setMinimumHeight(180)
        self.rows.header().setSectionResizeMode(QtWidgets.QHeaderView.ResizeToContents)
        self.rows.itemDoubleClicked.connect(lambda item, _col: session.select_reg(item.data(0, Qt.UserRole)))
        lay.addWidget(self.rows)
        lay.addWidget(hbox(button('Edit range…', win.edit_group), None,
                           button('Delete group', win.delete_group, danger=True)))

    def show_group(self, gi):
        if gi != self.gi:
            self.scope.setChecked(False)
        self.gi = gi
        self.update_values()

    def update_values(self):
        if self.gi is None or self.gi >= len(self.s.profile.groups):
            return
        s, g = self.s, self.s.profile.groups[self.gi]
        self.name.setText(g.name)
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
        for a in g.addresses:
            i = s.profile.index(a)
            v = s.val[s.chip][i]
            state = ('read-only' if s.reg(i).ro else 'unsent' if s.pending(s.chip, i) else 'unset' if v is None else
                     'last known' if s.unconfirmed_mask(s.chip, i) else 'in sync')
            item = QtWidgets.QTreeWidgetItem(['A%d' % a, '—' if v is None else str(v), state])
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
        for r, (text, w) in enumerate((('Address', self.addr), ('Width (bits)', self.width), ('Name', self.name))):
            grid.addWidget(label(text, 'Muted'), r, 0)
            grid.addWidget(w, r, 1)
        grid.addWidget(self.ro, 3, 1)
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
