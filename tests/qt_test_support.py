"""Use real font metrics when Qt's Windows offscreen plugin has no system fonts.

Importing this also sends SPI Control's automatic value backups to a temporary folder,
so test windows never write into the user's own backups."""
import atexit
import os
import shutil
import tempfile

from PyQt5 import QtGui

if not os.environ.get('SPICONTROL_BACKUPS'):
    _BACKUPS = tempfile.mkdtemp(prefix='spicontrol-backups-')
    os.environ['SPICONTROL_BACKUPS'] = _BACKUPS
    atexit.register(shutil.rmtree, _BACKUPS, True)


def prepare_fonts(app):
    if not QtGui.QFontDatabase().families():
        font_dir = os.path.join(os.environ.get('WINDIR', 'C:/Windows'), 'Fonts')
        for filename in ('segoeui.ttf', 'segoeuib.ttf', 'consola.ttf', 'consolab.ttf'):
            path = os.path.join(font_dir, filename)
            if os.path.isfile(path):
                QtGui.QFontDatabase.addApplicationFont(path)
    app.setFont(QtGui.QFont('Segoe UI', 9))
