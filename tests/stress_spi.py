"""Repeatable simulated GUI soak: python tests/stress_spi.py --cycles 1000.

Checks write/read values, repeated reconnects, native Qt object counts, uncaught
exceptions and clean thread shutdown. Never opens NI or network devices.
"""
import argparse
import json
import os
import sys
import tempfile
import time
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ['QT_QPA_PLATFORM'] = 'offscreen'

from PyQt5 import QtCore, QtTest, QtWidgets
from qt_test_support import prepare_fonts
import SpiControl
import spi_model as m


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--cycles', type=int, default=1000)
    parser.add_argument('--groups', action='store_true', help='Exercise address-group read/write and picker exits')
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as folder:
        os.environ['SPICONTROL_INI'] = os.path.join(folder, 'settings.ini')
        app = QtWidgets.QApplication([])
        prepare_fonts(app)
        app.setStyleSheet(SpiControl.QSS)
        errors = []
        sys.excepthook = lambda t, v, tb: (errors.append(str(v)), traceback.print_exception(t, v, tb))
        QtWidgets.QMessageBox.critical = staticmethod(lambda *a: errors.append(a[-1]))
        win = SpiControl.MainWindow()
        win.s.load(m.Profile('soak', chips=[m.Chip('SS0'), m.Chip('SS1', ss=1)],
                             registers=[m.Register(a, 13) for a in range(1, 65)]))
        if args.groups:
            win.s.save_group('lower half', 'A1-A32')
            win.s.save_group('upper half', 'A33-A64')
        win.show()

        def wait():
            deadline = time.monotonic() + 10
            while win.runner.busy:
                if time.monotonic() > deadline:
                    raise RuntimeError('worker timeout')
                QtTest.QTest.qWait(1)
            app.sendPostedEvents(None, QtCore.QEvent.DeferredDelete)
            app.processEvents()
            if errors:
                raise AssertionError(errors)

        win.set_simulate(True)
        wait()
        win.toggle_link(win.links.get('ni'))
        wait()
        initial_widgets = len(win.findChildren(QtWidgets.QWidget))
        start = time.monotonic()
        try:
            for n in range(args.cycles):
                win.s.set_value(n % 64, n % 8192)
                gi = (n % 64) // 32
                if args.groups:
                    win.s.select_group(gi)
                    win.run(win.s.write_group, gi, True)
                else:
                    win.run(win.s.write_all)
                wait()
                if args.groups:
                    win.run(win.s.read_group, gi, True)
                else:
                    win.run(win.s.read_all)
                wait()
                assert win.s.chipv[0][n % 64] == n % 8192
                assert win.s.pending_count() == 0
                if n % 25 == 24:
                    if args.groups:
                        win.pick_btn.click()
                        win.s.pick_bit(1, 4)
                        win.pick_panel.close_btn.click()
                        assert win.s.pick is None
                    win.toggle_link(win.links.get('ni'))
                    wait()
                    win.toggle_link(win.links.get('ni'))
                    wait()
                if n % 100 == 99:
                    print(json.dumps({'cycles': n + 1, 'seconds': round(time.monotonic() - start, 2),
                                      'widgets': len(win.findChildren(QtWidgets.QWidget))}), flush=True)
            final_widgets = len(win.findChildren(QtWidgets.QWidget))
            assert final_widgets <= initial_widgets + 10, (initial_widgets, final_widgets)
            assert len(win.findChildren(QtCore.QThread)) == 1
        finally:
            win.s.dirty = False         # the groups made it "changed"; offscreen Qt cannot show the save question
            win.close()
            wait()
            assert win._closed and not win.runner.thread.isRunning()
        print(json.dumps({'result': 'PASS', 'cycles': args.cycles, 'errors': errors,
                          'groups': args.groups,
                          'initial_widgets': initial_widgets, 'final_widgets': final_widgets,
                          'seconds': round(time.monotonic() - start, 2)}))


if __name__ == '__main__':
    main()
