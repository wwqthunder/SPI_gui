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

from PyQt5 import QtCore, QtTest, QtWidgets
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
        exits = [win.rail.pick_btn, win.pick_panel.close_btn, win.pick_panel.cancel_btn, None]
        for exit_button in exits:
            win.set_view(1)
            QtTest.QTest.mouseClick(win.rail.pick_btn, QtCore.Qt.LeftButton)
            self.assertEqual(win.stack.currentIndex(), 0)
            self.assertIsNotNone(s.pick)
            self.assertTrue(win.rail.pick_btn.isChecked())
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
            self.assertFalse(win.rail.pick_btn.isChecked())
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
        self.assertEqual(self.win.rail.groups.count(), 1)
        self.assertIs(self.win.insp_stack.currentWidget(), self.win.group_insp)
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

    def test_check_for_updates_runs_off_the_gui_thread(self):
        import updater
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

    def test_application_quit_during_io_subprocess(self):
        code = textwrap.dedent('''
            import os, tempfile, time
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
            print('clean exit')
        ''')
        result = subprocess.run([sys.executable, '-c', code], cwd=ROOT, timeout=15,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('clean exit', result.stdout)


if __name__ == '__main__':
    unittest.main()
