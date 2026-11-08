"""Use real font metrics when Qt's Windows offscreen plugin has no system fonts."""
import os
from PyQt5 import QtGui


def prepare_fonts(app):
    if not QtGui.QFontDatabase().families():
        font_dir = os.path.join(os.environ.get('WINDIR', 'C:/Windows'), 'Fonts')
        for filename in ('segoeui.ttf', 'segoeuib.ttf', 'consola.ttf', 'consolab.ttf'):
            path = os.path.join(font_dir, filename)
            if os.path.isfile(path):
                QtGui.QFontDatabase.addApplicationFont(path)
    app.setFont(QtGui.QFont('Segoe UI', 9))
