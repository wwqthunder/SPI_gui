"""Use real font metrics when Qt's Windows offscreen plugin has no system fonts.

Importing this also sends SPI Control's automatic value backups to a temporary folder,
so test windows never write into the user's own backups."""
import atexit
import os
import shutil
import tempfile

from PyQt5 import QtGui

for _name in ('SPICONTROL_BACKUPS', 'SPICONTROL_LOGS'):          # backups and the transfer log
    if not os.environ.get(_name):
        _folder = tempfile.mkdtemp(prefix='spicontrol-%s-' % _name[11:].lower())
        os.environ[_name] = _folder
        atexit.register(shutil.rmtree, _folder, True)


def prepare_fonts(app):
    if not QtGui.QFontDatabase().families():
        font_dir = os.path.join(os.environ.get('WINDIR', 'C:/Windows'), 'Fonts')
        for filename in ('segoeui.ttf', 'segoeuib.ttf', 'consola.ttf', 'consolab.ttf'):
            path = os.path.join(font_dir, filename)
            if os.path.isfile(path):
                QtGui.QFontDatabase.addApplicationFont(path)
    app.setFont(QtGui.QFont('Segoe UI', 9))
