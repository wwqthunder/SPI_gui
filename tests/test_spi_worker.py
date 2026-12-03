"""GUI/worker fault tests: real Qt event loop, no hardware or network."""
import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import subprocess
import textwrap
from types import SimpleNamespace
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt5 import QtCore, QtGui, QtTest, QtWidgets
import SpiControl
import spi_model as m
from spi_links import LinkError
from spi_worker import _Worker

APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
from qt_test_support import prepare_fonts
prepare_fonts(APP)
APP.setStyleSheet(SpiControl.QSS)


def until(condition, seconds=5):
    end = time.monotonic() + seconds
    while not condition():
        if time.monotonic() >= end:
            raise AssertionError('Timed out waiting for worker/GUI state')
        QtTest.QTest.qWait(1)
    APP.processEvents()


def tree_items(win):
    """(kind, text) of every row of the groups-and-presets tree, in order."""
    out = []
    it = QtWidgets.QTreeWidgetItemIterator(win.rail.tree)
    while it.value() is not None:
        out.append((it.value().data(0, QtCore.Qt.UserRole)[0], it.value().text(0)))
        it += 1
    return out


class WorkerGui(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        env = patch.dict(os.environ, SPICONTROL_INI=os.path.join(self.folder.name, 'settings.ini'))
        env.start()
        self.addCleanup(env.stop)
        self.errors, self.dialogs = [], []
        hook = patch.object(sys, 'excepthook', lambda typ, err, tb: self.errors.append(err))
        hook.start()
        self.addCleanup(hook.stop)
        dialogs = patch.object(QtWidgets.QMessageBox, 'critical', lambda *a: self.dialogs.append(a[-1]))
        dialogs.start()
        self.addCleanup(dialogs.stop)
        self.win = SpiControl.MainWindow()
        self.win.s.load(m.Profile('worker', chips=[m.Chip('SS0')],
                                 registers=[m.Register(a, 5) for a in range(1, 5)],
                                 watches=[m.Watch('bits', [(1, 0), (2, 1)])]))
        self.win.show()
        self.win.set_simulate(True)
        self.idle()
        self.win.toggle_link(self.win.links.get('ni'))
        self.idle()

    def idle(self):
        until(lambda: not self.win.runner.busy)

    def tearDown(self):
        self.win.s.dirty = False            # no real "save the layout?" box (offscreen Qt cannot show one)
        self.win.close()
        until(lambda: self.win._closed)
        self.assertFalse(self.win.runner.thread.isRunning())
        self.assertEqual(self.errors, [])

    def slow_reads(self):
        backend = self.win.links.get('ni').backend
        read = backend.read
        entered = threading.Event()
        calls = []
        def slow(chip, reg, protocol):
            calls.append((reg.addr, threading.get_ident()))
            entered.set()
            time.sleep(0.04)
            return read(chip, reg, protocol)
        backend.read = slow
        return entered, calls

    def test_ui_heartbeat_and_thread_ownership(self):
        entered, calls = self.slow_reads()
        main_ident = threading.get_ident()
        observed = []
        self.win.s.subscribe(lambda kinds: observed.append(threading.get_ident()))
        ticks = []
        timer = QtCore.QTimer()
        timer.timeout.connect(lambda: ticks.append(1))
        timer.start(5)
        self.win.run(self.win.s.read_all)
        self.assertTrue(self.win.runner.busy)
        until(entered.is_set)
        self.assertEqual(self.win.s.chipv[0], [None] * 4)
        self.idle()
        timer.stop()
        self.assertGreater(len(ticks), 5)
        self.assertEqual([a for a, _ in calls], [1, 2, 3, 4])
        self.assertEqual(len(set(t for _, t in calls)), 1)
        self.assertTrue(all(t != main_ident for _, t in calls))
        self.assertTrue(observed and all(t == main_ident for t in observed))
        self.assertTrue(all(v is not None for v in self.win.s.chipv[0]))

    def test_cancel_blocks_new_jobs_and_preserves_completed_read(self):
        entered, calls = self.slow_reads()
        self.win.run(self.win.s.read_all)
        until(entered.is_set)
        old_profile = self.win.s.profile
        self.assertFalse(self.win.open_path(os.path.join(ROOT, 'tests', 'fixtures', '1020.csv')))
        self.win.run(self.win.s.read_all)  # no concurrent/queued duplicate batch
        self.win.cancel_btn.click()
        self.idle()
        self.assertEqual(len(calls), 1)
        self.assertIs(self.win.s.profile, old_profile)
        self.assertIsNotNone(self.win.s.chipv[0][0])
        self.assertEqual(self.win.s.chipv[0][1:], [None] * 3)
        self.assertIn('Stopped between transfers', self.win.s.status)

    def test_cancel_before_auto_write_retains_the_typed_edit(self):
        event = threading.Event()
        event.set()
        detached = self.win.s.fork_for_io(event)
        detached.auto = True
        job = SimpleNamespace(session=detached, scope='session', method='type_value', args=(0, '17'),
                              error=None, result=None, trace='')
        # Cancellation is already set: this exercises the boundary before any hardware call.
        _Worker().execute(job)
        self.assertIsInstance(job.error, m.OperationCancelled)
        self.assertEqual(detached.val[0][0], 17)
        self.assertTrue(detached.pending(0, 0))

    def test_close_during_transfer_waits_and_cleans_up(self):
        entered, calls = self.slow_reads()
        self.win.run(self.win.s.read_all)
        until(entered.is_set)
        self.win.close()
        self.assertFalse(self.win._closed)
        self.assertTrue(self.win.runner.thread.isRunning())
        until(lambda: self.win._closed)
        self.assertEqual(len(calls), 1)
        self.assertFalse(self.win.links.get('ni').connected)
        self.assertFalse(self.win.runner.thread.isRunning())

    def test_failed_auto_write_can_reconnect_and_retry(self):
        backend = self.win.links.get('ni').backend
        self.win.s.set_auto(True)
        with patch.object(backend, 'write', side_effect=LinkError('injected unplug')), contextlib.redirect_stderr(io.StringIO()):
            self.win.run(self.win.s.type_value, 0, '17')
            self.idle()
        self.assertEqual(len(self.dialogs), 1)
        self.assertFalse(self.win.s.online(0))
        self.assertTrue(self.win.s.pending(0, 0))
        self.assertEqual(self.win.s.val[0][0], 17)
        self.win.toggle_link(self.win.links.get('ni'))
        self.idle()
        self.win.run(self.win.s.write_all)
        self.idle()
        self.assertEqual(backend.mem[(0, None, 1)], 17)
        self.assertEqual(self.win.s.pending_count(), 0)

    def test_watch_unknown_and_picker_repeated_edits(self):
        s = self.win.s
        s.select_watch(0)
        self.assertEqual(self.win.watch_insp.big.text(), '—')
        self.assertEqual(self.win.watch_insp.status.text(), 'Not read yet')
        for n in range(50):
            s.start_pick()
            s.pick_bit(1, 4)
            s.pick_bit(2, 1)
            s.pick_point()
            s.pick_bit(3, 0)
            s.pick_rename('picked')
            self.win.pick_panel._save()
            watch = s.profile.watches[-1]
            self.assertEqual((watch.bits, watch.frac), ([(3, 0), (2, 1), (1, 4)], 1))
            s.type_watch(len(s.profile.watches) - 1, '2.5')
            self.assertEqual(s.watch_raw(watch), 5)
            s.start_pick(len(s.profile.watches) - 1)
            s.pick_drop(2)
            s.save_pick()
            self.assertEqual(s.profile.watches[-1].frac, 0)
            s.delete_watch(len(s.profile.watches) - 1)
            APP.sendPostedEvents(None, QtCore.QEvent.DeferredDelete)
        self.assertEqual(len(s.profile.watches), 1)

    def test_invalid_profile_and_failed_save_leave_state_intact(self):
        path = os.path.join(self.folder.name, 'empty.json')
        with open(path, 'w') as f:
            json.dump({'registers': []}, f)
        old = self.win.s.profile
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(self.win.open_path(path))
        self.assertIs(self.win.s.profile, old)
        previous_path = self.win.settings.value('last_path')
        with patch.object(QtWidgets.QFileDialog, 'getSaveFileName', return_value=(path, '')), \
                patch.object(m, 'save_profile', side_effect=PermissionError('denied')):
            self.win.save_profile_dialog()
        self.assertNotIn('Saved profile', self.win.s.status)
        self.assertEqual(self.win.settings.value('last_path'), previous_path)

    def test_picker_exit_buttons_and_escape_leave_values_unchanged(self):
        win, s = self.win, self.win.s
        win.resize(1280, 720)
        before = [list(row) for row in s.val]
        exits = [win.pick_btn, win.pick_panel.close_btn, win.pick_panel.cancel_btn, None]
        for exit_button in exits:
            win.set_view(1)
            QtTest.QTest.mouseClick(win.pick_btn, QtCore.Qt.LeftButton)
            self.assertEqual(win.stack.currentIndex(), 0)
            self.assertIsNotNone(s.pick)
            self.assertTrue(win.pick_btn.isChecked())
            self.assertFalse(win.insp_stack.isVisible())
            for a in range(1, 5):
                for b in range(5):
                    s.pick_bit(a, b)
            APP.processEvents()
            self.assertLessEqual(win.width(), 1280)
            top = win.pick_panel.close_btn.mapTo(win.insp_scroll.viewport(), QtCore.QPoint(0, 0))
            self.assertTrue(win.insp_scroll.viewport().rect().contains(
                QtCore.QRect(top, win.pick_panel.close_btn.size())))
            self.assertGreater(win.pick_panel.title.width(), 20)
            self.assertGreaterEqual(win.pick_panel.close_btn.width(), 28)
            self.assertGreaterEqual(win.pick_panel.close_btn.height(), 28)
            if exit_button is None:
                win.activateWindow()
                win.pick_panel.name.setFocus()
                QtTest.QTest.keyClick(win.pick_panel.name, QtCore.Qt.Key_Escape)
            else:
                QtTest.QTest.mouseClick(exit_button, QtCore.Qt.LeftButton)
            APP.processEvents()
            self.assertIsNone(s.pick)
            self.assertFalse(win.pick_btn.isChecked())
            self.assertTrue(win.insp_stack.isVisible())
            self.assertFalse(win.exit_pick_action.isEnabled())
        self.assertEqual(s.val, before)
        self.assertEqual(len(s.profile.watches), 1)
        s.profile.watches[0].name = 'long_watch_name_' * 10
        s.start_pick(0)
        APP.processEvents()
        top = win.pick_panel.close_btn.mapTo(win.insp_scroll.viewport(), QtCore.QPoint(0, 0))
        self.assertTrue(win.insp_scroll.viewport().rect().contains(
            QtCore.QRect(top, win.pick_panel.close_btn.size())))
        win.pick_panel.close_btn.click()
        self.assertIsNone(s.pick)

    def test_group_dialog_validation_cancel_and_save(self):
        from spi_panels import RegisterGroupDialog
        s = self.win.s
        dialog = RegisterGroupDialog(s, self.win)
        dialog.name.setText('PLL')
        dialog.range_edit.setText('A1-A5')
        self.assertFalse(dialog.save_btn.isEnabled())
        self.assertIn('A5', dialog.preview.text())
        dialog.range_edit.setText('A2-A4')
        self.assertTrue(dialog.save_btn.isEnabled())
        dialog.reject()
        self.assertEqual(s.profile.groups, [])
        dialog.deleteLater()
        dialog = RegisterGroupDialog(s, self.win)
        dialog.name.setText('PLL')
        dialog.range_edit.setText('A2-A4')
        dialog.save_btn.click()
        self.assertEqual(s.profile.groups, [m.RegisterGroup('PLL', [2, 3, 4])])
        self.assertEqual([k for k, _t in tree_items(self.win)], ['all', 'group'])
        self.assertEqual(self.win.rail.page(), 'groups')
        self.assertTrue(self.win.group_insp.isVisible())
        self.assertTrue(self.win.read_group_action.isEnabled())
        dialog.deleteLater()

    def test_group_io_uses_worker_and_menu_respects_busy_state(self):
        win, s = self.win, self.win.s
        s.save_group('PLL', 'A2-A4')
        entered, calls = self.slow_reads()
        win.read_group_action.trigger()
        until(entered.is_set)
        win.read_group_action.trigger()                     # ignored while the batch runs
        QtTest.QTest.keyClick(win, QtCore.Qt.Key_F6)        # the shortcut is swallowed too
        self.assertTrue(win.centralWidget().isEnabled())    # but nothing greys out
        self.idle()
        self.assertEqual([a for a, _ in calls], [2, 3, 4])
        self.assertTrue(all(t != threading.get_ident() for _, t in calls))
        self.assertIsNone(s.val[0][0])
        self.assertTrue(win.read_group_action.isEnabled())
        self.assertFalse(win.exit_pick_action.isEnabled())
        backend = win.links.get('ni').backend
        with patch.object(backend, 'write', wraps=backend.write) as write:
            win.write_group_action.trigger()
            self.idle()
            self.assertEqual([c[0][1].addr for c in write.call_args_list], [2, 3, 4])
        s.select_reg(0)
        self.assertFalse(win.read_group_action.isEnabled())

    def test_group_scope_resets_for_new_profile(self):
        s = self.win.s
        profile = m.Profile('two chips', chips=[m.Chip('SS0'), m.Chip('SS1', ss=1)],
                            registers=[m.Register(1, 5)], groups=[m.RegisterGroup('all', [1])])
        s.load(profile)
        s.select_group(0)
        self.win.group_insp.scope.setChecked(True)
        self.assertIn('2 chips', self.win.group_insp.info.text())
        s.load(m.profile_from_dict(m.profile_to_dict(profile)))
        s.select_group(0)
        self.assertFalse(self.win.group_insp.scope.isChecked())
        self.assertIn('1 chip', self.win.group_insp.info.text())

    def test_header_distinguishes_offline_partial_online_and_simulation(self):
        win = self.win
        self.assertEqual(win.header.property('connectionState'), 'simulation')
        self.assertIn('SIMULATED ONLINE', win.ni_status.text())
        win.toggle_link(win.links.get('ni'))
        self.idle()
        self.assertIn('SIMULATOR OFFLINE', win.ni_status.text())
        win.set_simulate(False)
        self.idle()
        self.assertEqual(win.header.property('connectionState'), 'offline')
        self.assertIn('NOT CONNECTED', win.ni_status.text())
        # Fake only link metadata; no real device is opened or queried.
        win.s.load(m.Profile('two links', chips=[m.Chip('SS0'), m.Chip('SS1', 'pico:#1', 1)],
                            registers=[m.Register(1, 5)]))
        ni = win.links.get('ni')
        with patch.object(ni, 'connected', True):
            win.s.emit('links')
            self.assertEqual(win.header.property('connectionState'), 'partial')
            self.assertIn('CONNECTED', win.ni_status.text())
            pico = win.links.get('pico:#1')
            with patch.object(pico, 'connected', True):
                win.s.emit('links')
                self.assertEqual(win.header.property('connectionState'), 'online')
        win.s.emit('links')

    def test_repeated_jobs_use_one_thread_without_stale_writes(self):
        thread = self.win.runner.thread
        for n in range(40):
            self.win.s.set_value(0, n % 32)
            self.win.run(self.win.s.write_all)
            self.idle()
            self.win.run(self.win.s.read_all)
            self.idle()
            self.assertEqual(self.win.s.chipv[0][0], n % 32)
            self.assertEqual(self.win.s.pending_count(), 0)
            self.assertIs(self.win.runner.thread, thread)
        self.assertEqual(len(self.win.findChildren(QtCore.QThread)), 1)

    def test_auto_write_keeps_focus_and_blocks_input_while_busy(self):
        win, s = self.win, self.win.s
        win.run(s.read_all)
        self.idle()
        win.activateWindow()
        win.tiles.setFocus()
        win.auto_btn.click()
        self.idle()
        win.tiles.setFocus()
        bit = win.tiles.geo[0]['bits'][-1]            # A1 bit 0
        before = s.val[0][0] or 0
        QtTest.QTest.mouseClick(win.tiles, QtCore.Qt.LeftButton, QtCore.Qt.NoModifier, bit[1].center())
        self.assertTrue(win.runner.busy)
        # A second click before the write is published is swallowed, not queued or lost halfway.
        QtTest.QTest.mouseClick(win.tiles, QtCore.Qt.LeftButton, QtCore.Qt.NoModifier, bit[1].center())
        self.assertTrue(win.centralWidget().isEnabled())
        self.idle()
        self.assertEqual(s.chipv[0][0], before ^ 1)
        self.assertIs(APP.focusWidget(), win.tiles)
        QtTest.QTest.keyClick(APP.focusWidget(), QtCore.Qt.Key_Right)
        self.assertEqual(s.sel, ('reg', 1))

    def test_release_during_transfer_reaches_a_repeating_button(self):
        # A held [+] repeats until released; a release swallowed during a transfer left it repeating.
        from spi_widgets import Stepper
        step = Stepper(100)
        self.addCleanup(step.deleteLater)
        step.show()
        blocker = SpiControl.InputBlocker(step)
        QtTest.QTest.mousePress(step.plus, QtCore.Qt.LeftButton)
        self.assertTrue(step.plus.isDown())
        APP.installEventFilter(blocker)
        try:
            QtTest.QTest.mouseRelease(step.plus, QtCore.Qt.LeftButton)
            QtTest.QTest.mousePress(step.minus, QtCore.Qt.LeftButton)     # new presses stay ignored
        finally:
            APP.removeEventFilter(blocker)
        self.assertFalse(step.plus.isDown())
        self.assertFalse(step.minus.isDown())
        SpiControl.set_prop(step.edit, 'bad', True)
        step.setValue(5)                                    # a refresh from outside clears the red frame
        self.assertFalse(step.edit.property('bad'))

    def test_edit_layout_adds_moves_and_deletes_registers(self):
        win, s = self.win, self.win.s
        win.run(s.read_all)
        self.idle()
        before = list(s.val[0])
        win.edit_action.trigger()
        self.assertTrue(win.tiles.editing)
        self.assertIs(win.insp_stack.currentWidget(), win.layout_insp)
        bit = win.tiles.geo[1]['bits'][-1]
        QtTest.QTest.mouseClick(win.tiles, QtCore.Qt.LeftButton, QtCore.Qt.NoModifier, bit[1].center())
        self.assertEqual(s.sel, ('reg', 1))                 # a click selects; the value stays
        self.assertEqual(s.val[0], before)
        QtTest.QTest.mouseClick(win.tiles, QtCore.Qt.LeftButton, QtCore.Qt.NoModifier, win.tiles.add_rect.center())
        self.assertEqual([r.addr for r in s.profile.registers], [1, 2, 3, 4, 5])
        self.assertEqual(s.sel, ('reg', 4))
        self.assertIn('•', win.prof_label.text())           # unsaved layout
        insp = win.layout_insp
        insp.addr.setText('A9')
        insp.addr.editingFinished.emit()
        self.assertEqual(s.profile.registers[4].addr, 9)
        insp.width._set(8)
        self.assertEqual(s.profile.registers[4].width, 8)
        insp.addr.setText('A1')                             # taken: refused, marked red
        insp.addr.editingFinished.emit()
        self.assertTrue(insp.addr.property('bad'))
        self.assertEqual(s.profile.registers[4].addr, 9)
        insp._add_field()
        self.assertEqual(s.profile.registers[4].fields[0].width, 8)
        insp.rows[0]['name'].setText('DAC<7:0>')
        insp.rows[0]['vmax'].setText('1.2')
        insp.rows[0]['name'].editingFinished.emit()
        f = s.profile.registers[4].fields[0]
        self.assertEqual((f.name, f.vmax), ('DAC<7:0>', 1.2))
        with patch.object(QtWidgets.QMessageBox, 'question', return_value=QtWidgets.QMessageBox.Yes):
            win.delete_register(4)
        self.assertEqual([r.addr for r in s.profile.registers], [1, 2, 3, 4])
        self.assertEqual(s.val[0], before)                  # values stayed with their registers
        win.edit_action.trigger()
        self.assertFalse(win.tiles.editing)
        self.assertIs(win.insp_stack.currentWidget(), win.reg_insp)
        with patch.object(win, '_confirm_discard', return_value=False) as ask:
            win.close()                                     # unsaved layout: asked, and kept open
        ask.assert_called_once()
        self.assertFalse(win._closing)
        s.dirty = False

    def test_profile_dialog_adds_a_chip_on_a_pico(self):
        win, s = self.win, self.win.s
        dialog = SpiControl.ProfileDialog(s, win.links, win)
        self.addCleanup(dialog.deleteLater)
        dialog._new_chip()
        dialog.rows[-1]['link'].setCurrentText('Pico #7')
        dialog.name.setText('two chips')
        dialog._save()
        self.assertEqual(dialog.result(), QtWidgets.QDialog.Accepted)
        self.assertEqual([(c.label, c.link, c.ss) for c in s.profile.chips], [('SS0', 'ni', 0), ('SS1', 'pico:#7', 1)])
        self.assertEqual(s.profile.name, 'two chips')
        self.assertEqual(len(win.chip_group.buttons()), 2)
        s.dirty = False

    def test_find_copy_and_paste(self):
        win, s = self.win, self.win.s
        win.run(s.read_all)
        self.idle()
        win.find_edit.setText('A3')
        win.find_edit.returnPressed.emit()
        self.assertEqual(s.sel, ('reg', 2))
        win.find('bits')
        self.assertEqual(s.sel, ('watch', 0))
        win.find('no-such-name')
        self.assertIn('Nothing matches', s.status)
        s.select_reg(0)
        win.copy_action.trigger()
        self.assertEqual(APP.clipboard().text(), str(s.val[0][0]))
        APP.clipboard().setText('3\n4\n')
        win.paste_action.trigger()
        self.assertEqual(s.val[0][:2], [3, 4])
        self.assertTrue(s.pending(0, 1))

    @staticmethod
    def find(menu, text):
        for a in menu.actions():
            if a.text() == text:
                return a
            if a.menu() is not None:
                hit = WorkerGui.find(a.menu(), text)
                if hit is not None:
                    return hit
        return None

    def test_right_click_menus(self):
        win, s, find = self.win, self.win.s, self.find
        win.run(s.read_all)
        self.idle()
        menu = win.register_menu(1)
        self.addCleanup(menu.deleteLater)
        self.assertEqual(s.sel, ('reg', 1))
        for text in ('Read', 'Write', 'Copy value', 'Paste values', 'Fill down…', 'Background colour',
                     'Insert register after', 'Delete register…', 'Edit layout', 'Profile and chips…'):
            self.assertIsNotNone(find(menu, text), text)
        colours = find(menu, 'Background colour').menu()
        default = colours.actions()[0]
        self.assertEqual((default.text(), default.isEnabled(), default.isChecked()), ('Default', True, True))
        s.set_value(1, 1)                                   # unsent: the colour still fills the tile
        find(colours, 'Blue').trigger()
        self.assertEqual(s.profile.registers[1].color, '#BCD3F2')
        self.assertIn('•', win.prof_label.text())
        with patch.object(QtWidgets.QColorDialog, 'getColor', return_value=QtGui.QColor('#203040')):
            find(colours, 'Custom…').trigger()               # dark: the tile text turns light
        self.assertEqual(s.profile.registers[1].color, '#203040')
        win.tiles.repaint()
        win.bitsmap.repaint()
        find(colours, 'Default').trigger()
        self.assertEqual(s.profile.registers[1].color, '')
        with patch.object(QtWidgets.QInputDialog, 'getText', return_value=('A4', True)):
            find(menu, 'Fill down…').trigger()
        self.assertEqual(s.val[0][2:], [s.val[0][1]] * 2)
        empty = win.register_menu(-1)
        self.addCleanup(empty.deleteLater)
        self.assertIsNotNone(find(empty, 'Add register'))
        s.save_group('g', 'A1-A2')
        group = win.group_menu(0)
        self.addCleanup(group.deleteLater)
        self.assertIsNotNone(find(group, 'Read selected group'))
        find(group, 'Select its registers').trigger()
        self.assertEqual((s.sel, s.multi), (('regs', 0), [0, 1]))
        win.set_view(2)                                             # a watch is a tile of the Variables view
        watch = win.var_menu(next(j for j, w in enumerate(win.vargrid.vars) if w.name == 'bits'))
        self.addCleanup(watch.deleteLater)
        for text in ('Edit bits', 'Rename…', 'Reverse bit order', 'Delete variable…'):
            self.assertIsNotNone(find(watch, text), text)
        win.set_view(0)
        # a real right-click on a tile asks for the menu of that register
        with patch.object(win, 'show_menu') as shown:
            pos = win.tiles.geo[3]['rect'].center()
            QtWidgets.QApplication.sendEvent(win.tiles, QtGui.QContextMenuEvent(
                QtGui.QContextMenuEvent.Mouse, pos, win.tiles.mapToGlobal(pos)))
        self.assertTrue(shown.call_args[0][0].actions()[0].text().startswith('A4'))
        shown.call_args[0][0].deleteLater()

    def test_box_selection_and_changing_several_registers(self):
        win, s, find, tiles = self.win, self.win.s, self.find, self.win.tiles
        win.run(s.read_all)
        self.idle()
        c = [g['rect'].center() for g in tiles.geo]
        ctrl, left = QtCore.Qt.ControlModifier, QtCore.Qt.LeftButton
        QtTest.QTest.mousePress(tiles, left, ctrl, c[0])            # Ctrl+drag draws a box over tiles
        QtWidgets.QApplication.sendEvent(tiles, QtGui.QMouseEvent(
            QtCore.QEvent.MouseMove, QtCore.QPointF(c[2]), QtCore.Qt.NoButton, left, ctrl))
        self.assertTrue(tiles.band.isVisible())
        QtTest.QTest.mouseRelease(tiles, left, ctrl, c[2])
        self.assertEqual(s.sel[0], 'regs')
        self.assertTrue({0, 2} <= set(s.multi))
        s.select_reg(0)
        QtTest.QTest.mouseClick(tiles, left, ctrl, c[2])            # Ctrl+click adds one
        self.assertEqual(s.multi, [0, 2])
        QtTest.QTest.mouseClick(tiles, left, QtCore.Qt.ShiftModifier, c[3])     # Shift+click: a run from A3
        self.assertEqual(s.multi, [2, 3])
        self.assertTrue(win.sel_bar.isVisible())
        before = list(s.val[0])
        win.sel_bar.value.setText('7')
        win.sel_bar._set_all()
        self.assertEqual(s.val[0], before[:2] + [7, 7])             # values only, no bit flipped elsewhere
        menu = win.register_menu(2)
        self.addCleanup(menu.deleteLater)
        for text in ('Read selected', 'Write selected', 'Set all to…', 'Create group', 'Background colour',
                     'Width…', 'Read-only'):
            self.assertIsNotNone(find(menu, text), text)
        find(find(menu, 'Background colour').menu(), 'Green').trigger()
        self.assertEqual([r.color for r in s.profile.registers], ['', '', '#BFE3B4', '#BFE3B4'])
        find(menu, 'Read-only').trigger()
        self.assertEqual([r.ro for r in s.profile.registers], [False, False, True, True])
        self.assertEqual(s.multi, [2, 3])
        find(menu, 'Create group').trigger()                        # right away, named after the range
        self.assertEqual((s.profile.groups[-1].name, s.profile.groups[-1].addresses), ('A3-A4', [3, 4]))
        self.assertEqual(s.sel, ('group', len(s.profile.groups) - 1))
        win.group_insp.name.setText('bias')                         # renamed in the group inspector
        win.group_insp.name.editingFinished.emit()
        self.assertEqual(s.profile.groups[-1].name, 'bias')
        self.assertEqual(tree_items(win)[-1][1].split()[0], 'bias')
        s.select_regs([0, 1])
        win.sel_bar.group_name.setText('pll')                       # or with a name, from the bar
        win.sel_bar._create_group()
        self.assertEqual((s.profile.groups[-1].name, s.profile.groups[-1].addresses), ('pll', [1, 2]))
        s.select_regs([0, 1])
        win.new_group()                                             # Ctrl+G on a selection
        self.assertEqual(s.profile.groups[-1].name, 'A1-A2')
        tiles.setFocus()
        QtTest.QTest.keyClick(tiles, QtCore.Qt.Key_A, ctrl)           # Ctrl+A: everything
        self.assertEqual(s.multi, [0, 1, 2, 3])
        QtTest.QTest.keyClick(tiles, QtCore.Qt.Key_Escape)            # Esc keeps only the first
        self.assertEqual((s.sel, s.multi), (('reg', 0), []))
        s.dirty = False

    def test_no_closing_while_an_update_is_installed(self):
        win = self.win
        win._installing = True
        with patch.object(QtWidgets.QMessageBox, 'information') as told:
            win.close()
        told.assert_called_once()
        self.assertFalse(win._closing)
        self.assertTrue(win.isVisible())
        with patch.object(QtWidgets.QMessageBox, 'information'):
            win._update_finished(True)                              # done: closing works again
        self.assertFalse(win._installing)
        win._closing = True                                         # an answer after closing is dropped
        with patch.object(QtWidgets.QMessageBox, 'question') as asked:
            win._update_checked(True, False)
        asked.assert_not_called()
        win._closing = False

    def test_unsent_colour_is_a_setting(self):
        win, s = self.win, self.win.s
        s.set_value(0, 3)
        win.set_unsent_color('#D9F2D6')
        self.assertEqual(win.tiles.unsent_soft, '#D9F2D6')
        self.assertNotEqual(win.tiles.unsent, SpiControl.ORANGE_SOFT)
        self.assertIn(win.tiles.unsent, win.legend.text())
        self.assertEqual(win.settings.value('unsent_color'), '#D9F2D6')
        win.tiles.repaint()
        win._fill_unsent_menu()
        checked = [a.text() for a in win.unsent_menu.actions() if a.isChecked()]
        self.assertEqual(checked, ['Green'])
        win.set_unsent_color(SpiControl.ORANGE_SOFT)
        self.assertEqual(win.tiles.unsent, '#C8671F')                 # the default keeps its orange

    def test_check_for_updates_runs_off_the_gui_thread(self):
        import updater
        with patch.object(updater, 'check_update') as check, \
                patch.object(QtWidgets.QMessageBox, 'information') as info:
            self.win.check_updates(silent=True)                     # a uv / pip install: nothing at start-up
            self.win.check_updates(silent=False)
        self.assertFalse(check.called)
        self.assertIn('uv tool upgrade spicontrol', info.call_args[0][2])
        bundle = patch.object(updater, 'in_bundle', return_value=True)
        bundle.start()
        self.addCleanup(bundle.stop)
        with patch.object(updater, 'check_update', return_value=False), \
                patch.object(QtWidgets.QMessageBox, 'information') as info:
            self.win.check_updates(silent=False)
            until(lambda: info.called)
        self.assertFalse(self.win._updating)
        with patch.object(updater, 'check_update', return_value=True), \
                patch.object(updater, 'update_main', return_value=True), \
                patch.object(QtWidgets.QMessageBox, 'question', return_value=QtWidgets.QMessageBox.Yes), \
                patch.object(QtWidgets.QMessageBox, 'information') as info:
            self.win.check_updates()
            until(lambda: info.called)
        self.assertIn('restart', self.win.s.status)
        self.assertFalse(self.win._updating)

    def test_last_known_values_in_group_and_watch_inspectors(self):
        win, s = self.win, self.win.s
        win.run(s.read_all)
        self.idle()
        s.save_group('g', 'A1-A2')
        ni = win.links.get('ni')
        for _ in range(2):                                  # drop and reconnect: values are last known
            win.toggle_link(ni)
            self.idle()
        s.select_group(0)
        self.assertFalse(win.group_insp.write_btn.isEnabled())     # nothing confirmed to send
        self.assertEqual(win.group_insp.rows.topLevelItem(0).text(2), 'last known')
        # Retyping the last known watch value is a deliberate write, not ignored as unchanged.
        s.select_watch(0)
        w = s.profile.watches[0]
        shown = w.fmt(s.watch_raw(w))
        win.watch_insp.edit.setText(shown)
        win.watch_insp._typed()
        self.assertEqual(s.pending_count(), 2)
        win.run(s.write_all)
        self.idle()
        self.assertTrue(s.watch_known(w))
        self.assertEqual(w.fmt(s.watch_raw(w)), shown)

    def test_dropped_link_keeps_last_known_values_dimmed(self):
        win, s = self.win, self.win.s
        win.run(s.read_all)
        self.idle()
        known = list(s.val[0])
        s.set_value(1, 7)
        win.toggle_link(win.links.get('ni'))
        self.idle()
        self.assertEqual(s.val[0][0], known[0])           # still shown
        self.assertIsNone(s.chipv[0][0])
        self.assertEqual(s.unconfirmed_mask(0, 0), 31)
        self.assertEqual(s.pending_count(), 1)             # only the real edit waits
        win.toggle_link(win.links.get('ni'))
        self.idle()
        s.select_reg(0)
        self.assertIn('Last known', win.reg_insp.status.text())
        win.run(s.write_all)
        self.idle()
        self.assertEqual(s.chipv[0][1], 7)
        self.assertIsNone(s.chipv[0][0])                   # a last known value is not resent
        win.run(s.read_all)
        self.idle()
        self.assertEqual(s.unconfirmed_mask(0, 0), 0)

    def test_variable_view_splits_joins_and_edits(self):
        win, s, find = self.win, self.win.s, self.find
        s.load(m.profile_from_dict({
            'name': 'vars', 'chips': [{'label': 'SS0'}],
            'registers': [{'addr': 1, 'width': 8, 'fields': [{'name': 'KP<3:0>', 'lo': 0, 'width': 4},
                                                              {'name': 'EN', 'lo': 4}]},
                          {'addr': 2, 'width': 5, 'fields': [{'name': 'FCW<4:0>', 'lo': 0, 'width': 5}]},
                          {'addr': 3, 'width': 5, 'fields': [{'name': 'FCW<9:5>', 'lo': 0, 'width': 5}]},
                          {'addr': 4, 'width': 5}]}))
        win.set_view(2)
        grid = win.vargrid
        self.assertEqual([w.name for w in grid.vars], ['EN', 'KP<3:0>', 'FCW', 'A4'])
        self.assertTrue(win.vars_btn.isChecked())
        win.run(s.read_all)
        self.idle()
        left, ctrl = QtCore.Qt.LeftButton, QtCore.Qt.ControlModifier
        en = grid.geo[0]['bits'][0][1].center()
        before = s.val[0][0]
        QtTest.QTest.mouseClick(grid, left, QtCore.Qt.NoModifier, en)          # a bit of a split field
        self.assertEqual(s.val[0][0], before ^ 0b10000)
        self.assertEqual(s.sel, ('var', 0))
        self.assertIs(win.insp_stack.currentWidget(), win.watch_insp)
        self.assertEqual(win.watch_insp.eyebrow.text(), 'FIELD · 1-BIT')
        QtTest.QTest.mouseClick(grid, left, QtCore.Qt.NoModifier, grid.geo[2]['value'].center())
        self.assertTrue(grid.editor.isVisible())                                # the joined bus, typed at once
        grid.editor.setText('1000')
        QtTest.QTest.keyClick(grid.editor, QtCore.Qt.Key_Return)
        self.assertEqual((s.val[0][1], s.val[0][2]), (1000 & 31, 1000 >> 5))
        self.assertEqual(s.sel[0], 'watch')
        QtTest.QTest.mouseClick(grid, left, ctrl, grid.geo[0]['rect'].center())
        QtTest.QTest.mouseClick(grid, left, ctrl, grid.geo[3]['rect'].center())
        self.assertEqual(s.sel, ('vars', 0))
        self.assertEqual([w.name for w in s.multi_vars], ['FCW', 'EN', 'A4'])        # in click order
        self.assertTrue(win.sel_bar.isVisible())
        self.assertTrue(win.sel_bar.eyebrow.text().startswith('3 VARIABLES · FCW, EN, A4'))
        self.assertTrue(win.sel_bar.join_btn.isVisible())
        menu = win.var_menu(0)
        self.addCleanup(menu.deleteLater)
        for text in ('Read selected', 'All bits 1', 'Create group'):
            self.assertIsNotNone(find(menu, text), text)
        s.select_vars([grid.vars[0], grid.vars[3]])
        find(win.var_menu(0), 'All bits 1').trigger()
        self.assertEqual((s.val[0][0] >> 4 & 1, s.val[0][3]), (1, 31))
        win.new_group()                                                         # Ctrl+G: a group of bits
        g = s.profile.groups[-1]
        self.assertEqual((g.addresses, g.masks), ([1, 4], {1: 0b10000}))
        self.assertIn('some bits', tree_items(win)[-1][1])
        win.set_editing(True)                                                   # layout editing: register view
        self.assertEqual(win.stack.currentIndex(), 0)
        win.set_view(2)
        self.assertFalse(win.editing)
        grid.setFocus()
        s.select_var(grid.vars[1])
        s.set_step(grid.vars[1], 3, False)
        start = s.watch_raw(grid.vars[1])
        QtTest.QTest.keyClick(grid, QtCore.Qt.Key_Plus)                          # + steps the variable
        self.assertEqual(s.watch_raw(grid.vars[1]), min(15, start + 3))

    def test_group_bits_presets_and_backups(self):
        win, s, find = self.win, self.win.s, self.find
        win.run(s.read_all)
        self.idle()
        s.save_group('flags', 'A1[0], A3')
        gi = len(s.profile.groups) - 1
        self.assertEqual(win.rail.page(), 'groups')
        QtTest.QTest.mouseClick(win.group_insp.ones_btn, QtCore.Qt.LeftButton)
        self.assertEqual((s.val[0][0] & 1, s.val[0][2]), (1, 31))
        self.assertEqual(win.group_insp.rows.topLevelItem(0).text(0), 'A1[0]')
        win.save_preset()                                       # the selected group
        self.assertEqual(s.profile.presets[0].scope, 'flags')
        self.assertEqual([k for k, _t in tree_items(win)], ['all', 'group', 'preset'])      # under its group
        QtTest.QTest.mouseClick(win.group_insp.zeros_btn, QtCore.Qt.LeftButton)
        self.assertEqual(s.val[0][2], 0)
        folder = os.environ['SPICONTROL_BACKUPS']
        before = set(os.listdir(folder))
        menu = win.preset_menu(0)
        self.addCleanup(menu.deleteLater)
        find(menu, 'Load and write').trigger()                  # backs up, loads and writes in the worker
        self.idle()
        self.assertEqual(s.val[0][2], 31)
        self.assertEqual(s.pending_count(), 0)
        self.assertEqual(win.links.get('ni').backend.mem[(0, None, 3)], 31)
        new = set(os.listdir(folder)) - before
        self.assertEqual(len(new), 1)
        self.assertTrue(next(iter(new)).startswith('worker_'))
        first = win.backup('again')
        self.assertEqual(win.backup('and again'), first)        # nothing changed since: no new file
        self.assertEqual(len(set(os.listdir(folder)) - before), 2)
        self.assertTrue(win._update_title() is None and win.prof_label.text().endswith('•'))

    def test_lookup_table_sweep_progress_and_write_check(self):
        win, s = self.win, self.win.s
        columns, rows = m.read_table_text('deg,A,B\n0,1,2\n90,3,4\n')
        s.save_lookup('phase', columns, rows, {'A': 'A3', 'B': 'A4'})
        self.assertEqual(win.rail.page(), 'tables')
        self.assertTrue(win.lookup_insp.isVisible())
        self.assertEqual(win.lookup_insp.table.rowCount(), 2)
        win.lookup_insp.value.setText('80')
        win.lookup_insp._find()
        win.lookup_insp._apply()
        self.assertEqual((s.val[0][2], s.val[0][3]), (3, 4))
        self.assertIn('row 2', win.lookup_insp.info.text())
        statuses = []
        win.runner.progress.connect(statuses.append)
        a1 = s.resolve_name('A1')
        win.run(s.sweep, a1, 0, 3, 1, 1, s.resolve_name('A2'), 'keep', '')
        self.idle()
        self.assertTrue(any(t.startswith('Sweep A1 · 4 of 4') for t in statuses), statuses)
        self.assertIn('Sweep A1 · 4 steps', s.status)
        self.assertEqual(win.links.get('ni').backend.mem[(0, None, 1)], 3)
        win.set_verify(False)
        self.assertFalse(win.settings.value('verify', type=bool) or win.readback_btn.isChecked())
        win.readback_btn.click()                                    # the header switch
        self.assertTrue(s.verify and win.verify_action.isChecked() and win.settings.value('verify', type=bool))
        backend = win.links.get('ni').backend
        write = backend.write
        backend.write = lambda chip, reg, value, protocol: write(chip, reg, value ^ 1, protocol)
        s.set_value(0, 4)
        win.run(s.write_all)
        self.idle()
        self.assertEqual(self.dialogs, [])                          # read back once: no retry, no error
        self.assertEqual((s.chipv[0][0], s.val[0][0]), (5, 5))     # the tile shows what came back
        backend.write = write

    def test_settings_files_apply_in_order_with_auto_write(self):
        win, s = self.win, self.win.s
        paths = []
        for n, text in enumerate(('A1, 5\nA2, 6\n', 'A2, 7\n', 'A9, 1\n', 'A3, 1\n')):
            paths.append(os.path.join(self.folder.name, 'step%d.csv' % n))
            with open(paths[-1], 'w') as f:
                f.write(text)
        s.set_auto(True)
        with patch.object(QtWidgets.QFileDialog, 'getOpenFileNames', return_value=(paths, '')), \
                patch.object(QtWidgets.QMessageBox, 'warning') as warned:
            win.apply_settings_dialog()
            self.idle()
            until(lambda: warned.called)
        mem = win.links.get('ni').backend.mem
        self.assertEqual((mem[(0, None, 1)], mem[(0, None, 2)]), (5, 7))     # the second file came later
        self.assertIn('A9: unknown name', warned.call_args[0][2])
        self.assertNotEqual(s.val[0][2], 1)                                   # the fourth never ran
        s.set_auto(False)

    def test_tile_read_write_buttons_and_keys(self):
        win, s, tiles = self.win, self.win.s, self.win.tiles
        left, none = QtCore.Qt.LeftButton, QtCore.Qt.NoModifier
        backend = win.links.get('ni').backend
        reads, read = [], backend.read
        backend.read = lambda chip, reg, protocol: (reads.append(reg.addr), read(chip, reg, protocol))[1]
        s.select_reg(0)
        self.assertFalse(tiles.shows_actions(2))                    # hidden until hovered or selected
        QtWidgets.QApplication.sendEvent(tiles, QtGui.QMouseEvent(            # hover (no button)
            QtCore.QEvent.MouseMove, QtCore.QPointF(tiles.geo[2]['rect'].center()), QtCore.Qt.NoButton,
            QtCore.Qt.NoButton, none))
        self.assertTrue(tiles.shows_actions(2))
        QtTest.QTest.mouseClick(tiles, left, none, tiles.geo[2]['read'].center())
        self.idle()
        self.assertEqual((reads, s.sel), ([3], ('reg', 2)))
        s.set_value(2, 9)
        QtTest.QTest.mouseClick(tiles, left, none, tiles.geo[2]['write'].center())
        self.idle()
        self.assertEqual(backend.mem[(0, None, 3)], 9)
        self.assertIn('Write A3 (W)', tiles.tip(tiles.geo[2]['write'].center()))
        tiles.setFocus()
        s.set_value(2, 4)
        QtTest.QTest.keyClick(tiles, QtCore.Qt.Key_W)                 # W writes the selection
        self.idle()
        self.assertEqual(backend.mem[(0, None, 3)], 4)
        QtTest.QTest.keyClick(tiles, QtCore.Qt.Key_R)                 # R reads it
        self.idle()
        self.assertEqual(reads[-1], 3)
        s.select_regs([0, 1])
        QtTest.QTest.keyClick(tiles, QtCore.Qt.Key_R)
        self.idle()
        self.assertEqual(reads[-2:], [1, 2])
        win.set_view(2)                                              # the same on variable tiles
        grid = win.vargrid
        j = next(n for n, w in enumerate(grid.vars) if w.name == 'bits')
        s.select_var(grid.vars[j])
        self.assertTrue(grid.shows_actions(j))
        QtTest.QTest.mouseClick(grid, left, none, grid.geo[j]['read'].center())
        self.idle()
        self.assertEqual(reads[-2:], [2, 1])                         # its registers, most significant first
        win.set_view(0)

    @staticmethod
    def wheel(widget, up=True, ctrl=False, pos=QtCore.QPointF(5, 5)):
        e = QtGui.QWheelEvent(pos, pos, QtCore.QPoint(0, 0), QtCore.QPoint(0, 120 if up else -120), QtCore.Qt.NoButton,
                              QtCore.Qt.ControlModifier if ctrl else QtCore.Qt.NoModifier, QtCore.Qt.NoScrollPhase, False)
        e.ignore()                              # as from the mouse: Qt passes an ignored event on to the parents
        QtWidgets.QApplication.sendEvent(widget, e)

    def test_wheel_never_scrolls_the_page_while_editing(self):
        win, s, tiles = self.win, self.win.s, self.win.tiles
        s.load(m.Profile('tall', chips=[m.Chip('SS0')], registers=[m.Register(a, 5) for a in range(1, 121)]))
        win.resize(900, 500)
        QtTest.QTest.qWait(30)
        bar = win.tiles_scroll.verticalScrollBar()
        self.assertGreater(bar.maximum(), 0)                         # the page can scroll
        bar.setValue(bar.maximum() // 2)
        i = next(n for n, g in enumerate(tiles.geo) if tiles.visibleRegion().contains(g['rect']))
        s.set_value(i, 10)
        tiles.open_editor(i)
        before = bar.value()
        self.wheel(tiles.editor)                                     # over the editor
        self.assertEqual((s.val[0][i], bar.value()), (11, before))   # one step, and the page stays
        self.wheel(tiles, up=False, pos=QtCore.QPointF(tiles.geo[i]['rect'].bottomRight()) + QtCore.QPointF(2, 2))
        self.assertEqual((s.val[0][i], bar.value()), (10, before))   # elsewhere over the tiles too
        tiles.close_editor()
        self.wheel(tiles, up=False)                                  # not editing: the wheel scrolls again
        self.assertNotEqual(bar.value(), before)

    def test_wheel_in_the_value_editor(self):
        win, s, tiles = self.win, self.win.s, self.win.tiles
        s.set_value(1, 10)
        tiles.open_editor(1)
        self.wheel(tiles.editor)
        self.assertEqual((tiles.editor.text(), s.val[0][1]), ('11', 11))
        self.wheel(tiles.editor, up=False, ctrl=True)               # Ctrl: ten steps
        self.assertEqual(s.val[0][1], 1)
        self.wheel(tiles.editor, up=False, ctrl=True)               # stops at 0
        self.assertEqual(s.val[0][1], 0)
        self.assertTrue(tiles.editor.isVisible())                   # the editor stays open
        tiles.close_editor()
        s.set_auto(True)                                            # with Auto-write each step is written
        tiles.open_editor(1)
        self.wheel(tiles.editor)
        self.idle()
        self.assertEqual(win.links.get('ni').backend.mem[(0, None, 2)], 1)
        s.set_auto(False)
        tiles.close_editor()
        win.set_view(2)                                             # a variable steps by its own step
        grid = win.vargrid
        j = next(n for n, w in enumerate(grid.vars) if w.name == 'A3')
        s.set_var(grid.vars[j], 30)
        s.set_step(grid.vars[j], 4, True)
        grid.open_editor(j)
        self.wheel(grid.editor)
        self.assertEqual(s.watch_raw(grid.vars[j]), 2)              # 30 + 4 wraps around in 5 bits
        grid.close_editor()
        win.set_view(0)

    def test_right_panel_pages(self):
        win, s, rail = self.win, self.win.s, self.win.rail
        self.assertEqual(rail.page(), 'groups')
        self.assertEqual(list(rail.tabs), ['groups', 'tables', 'details', 'log'])
        tabs = [rail.tabs[k] for k in rail.tabs]                    # four tabs still fit the panel
        self.assertLessEqual(tabs[-1].geometry().right(), tabs[-1].parentWidget().width())
        self.assertFalse(win.sel_bar.isVisible())
        tiles = win.tiles
        QtTest.QTest.mouseClick(tiles, QtCore.Qt.LeftButton, QtCore.Qt.NoModifier, tiles.geo[2]['rect'].center())
        self.assertEqual(rail.page(), 'groups')                     # a plain click keeps the page
        QtTest.QTest.mouseDClick(tiles, QtCore.Qt.LeftButton, QtCore.Qt.NoModifier, tiles.geo[2]['rect'].center())
        self.assertEqual(rail.page(), 'details')                    # a double-click shows the details
        self.assertIs(win.insp_stack.currentWidget(), win.reg_insp)
        self.assertFalse(tiles.editor.isVisible())
        rail.show_page('tables')
        win.set_editing(True)                                       # the layout editor is on Details
        self.assertEqual(rail.page(), 'details')
        self.assertIs(win.insp_stack.currentWidget(), win.layout_insp)
        win.set_editing(False)
        self.assertEqual(rail.page(), 'tables')                     # and the page comes back
        rail.show_page('groups')
        self.assertTrue(rail.all_panel.isVisible())                 # All registers, with its own presets
        self.assertIn('all registers', rail.save_title.text())
        win.run(s.read_all)
        self.idle()
        rail.save_name.setText('baseline')
        rail._save()
        self.assertTrue(rail.preset_panel.isVisible())              # the new preset is selected
        self.assertEqual(rail.p_name.text(), 'baseline')
        self.assertEqual(tree_items(win)[:2], [('all', 'All registers'), ('preset', 'baseline')])
        rail.p_name.setText('base')                                 # renamed in place
        rail.p_name.editingFinished.emit()
        self.assertEqual(s.profile.presets[0].name, 'base')
        self.assertEqual(rail.tabs['groups'].text(), 'Groups')
        self.assertIn('exactly', rail.p_diff.text())
        rail.p_load.click()                                         # load, change in the array, save back
        self.assertTrue(rail.tree.currentItem().font(0).bold())    # the preset loaded last
        s.set_value(0, (s.val[0][0] + 1) % 32)
        self.assertIn('1 register in the array differ', rail.p_diff.text())
        rail.p_update.click()
        self.assertIn('exactly', rail.p_diff.text())
        self.assertEqual(s.profile.presets[0].values['SS0'][1][0], s.val[0][0])
        # a Read button on every group row (and on All registers)
        s.save_group('pair', 'A2-A3')
        self.assertEqual(len(rail.read_buttons), 2)
        reads = []
        win.links.get('ni').backend.read = lambda chip, reg, protocol: reads.append(reg.addr) or 0
        rail.read_buttons[1].click()
        self.idle()
        self.assertEqual(reads, [2, 3])
        # the group panel stays while tiles are picked, and takes them in
        s.select_reg(3)
        self.assertTrue(win.group_insp.isVisible())
        add = next(b for b in win.group_insp.findChildren(QtWidgets.QPushButton) if b.text() == 'Add selected')
        add.click()
        self.assertEqual(s.profile.groups[-1].range_text(), 'A2-A4')
        s.select_regs([0, 1])
        self.assertTrue(win.sel_bar.isVisible())
        self.assertFalse(win.sel_bar.width_btn.isVisible())         # layout buttons only in Edit layout
        win.sel_bar._keep_first()
        self.assertEqual(s.sel, ('reg', 0))
        self.assertFalse(win.sel_bar.isVisible())
        s.select_regs([0, 1])
        win.new_group()                                             # a new group shows its page
        self.assertEqual(rail.page(), 'groups')
        self.assertTrue(win.group_insp.name.hasFocus() or not win.isActiveWindow())
        self.assertIn('worker', win.prof_label.toolTip() + win.prof_label.text())
        self.assertIn('A1–A4 · 5-bit', win.prof_label.toolTip())

    def test_application_quit_during_io_subprocess(self):
        code = textwrap.dedent('''
            import os, sys, tempfile, time
            sys.path.insert(0, os.getcwd())     # an embedded Python (._pth) leaves the folder out
            os.environ['QT_QPA_PLATFORM'] = 'offscreen'
            os.environ['SPICONTROL_INI'] = os.path.join(tempfile.mkdtemp(), 'quit.ini')
            from PyQt5 import QtCore, QtWidgets
            import SpiControl
            app = QtWidgets.QApplication([])
            win = SpiControl.MainWindow()
            win.links.set_simulate(True)
            link = win.links.get('ni')
            link.connect()
            closed = []
            original = link.backend.read
            def read(*args):
                time.sleep(0.1)
                return original(*args)
            link.backend.read = read
            link.backend.close = lambda: closed.append(True)
            win.show()
            win.run(win.s.read_all)
            QtCore.QTimer.singleShot(20, app.quit)
            app.exec_()
            assert not win.runner.thread.isRunning()
            assert closed
            SpiControl.teardown(app, win)       # as main() does: a fixed order, no crash at exit
            print('clean exit')
        ''')
        result = subprocess.run([sys.executable, '-c', code], cwd=ROOT, timeout=15,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('clean exit', result.stdout)


if __name__ == '__main__':
    unittest.main()
