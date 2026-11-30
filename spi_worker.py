"""One serial IO worker. GUI state is published only after a job completes.

The worker receives a detached Session (no GUI subscribers). Backends belong to
this thread; the main thread reads only the last published metadata and values.
Cancellation is cooperative, between transfers. No QThread.terminate() or nested
GUI event loops are used.
"""
import threading
import traceback
from types import SimpleNamespace

from PyQt5 import QtCore


class _Worker(QtCore.QObject):
    done = QtCore.pyqtSignal(object)

    @QtCore.pyqtSlot(object)
    def execute(self, job):
        try:
            if job.scope == 'close':
                errors = []
                for link in job.session.links.all():
                    try:
                        link.disconnect()
                    except Exception as e:
                        errors.append(e)
                if errors:
                    raise errors[0]
            else:
                if job.scope != 'session':
                    job.session._check_cancel()
                target = (job.session if job.scope == 'session' else job.session.links
                          if job.scope == 'links' else job.session.links.get(job.scope))
                job.result = getattr(target, job.method)(*job.args)
        except Exception as e:
            job.error = e
            job.trace = traceback.format_exc()
        finally:
            self.done.emit(job)
            if getattr(job, 'stop_thread', False):
                self.thread().quit()


class IoRunner(QtCore.QObject):
    request = QtCore.pyqtSignal(object)
    finished = QtCore.pyqtSignal(object)
    progress = QtCore.pyqtSignal(str)       # status lines of the running job (queued to the GUI thread)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.busy = False
        self.cancel_event = None
        self.last_job = None
        self.thread = QtCore.QThread(self)
        self.worker = _Worker()
        self.worker.moveToThread(self.thread)
        self.thread.finished.connect(self.worker.deleteLater)
        self.request.connect(self.worker.execute, QtCore.Qt.QueuedConnection)
        self.worker.done.connect(self._done, QtCore.Qt.QueuedConnection)
        self.thread.start()

    def submit(self, session, scope, method, args=(), callback=None):
        if self.busy or not self.thread.isRunning():
            raise RuntimeError('An SPI operation is already running or the window is closing.')
        event = threading.Event()
        job = SimpleNamespace(session=session.fork_for_io(event), scope=scope, method=method,
                              args=args, callback=callback, result=None, error=None, trace='')
        job.session.on_status = self.progress.emit
        self.cancel_event = event
        self.last_job = job
        self.busy = True
        self.request.emit(job)

    @QtCore.pyqtSlot(object)
    def _done(self, job):
        self.busy = False
        self.cancel_event = None
        self.finished.emit(job)

    def cancel(self):
        if self.cancel_event is not None:
            self.cancel_event.set()

    def shutdown(self):
        if self.busy:
            raise RuntimeError('Wait for the active transfer before stopping the IO thread.')
        self.thread.quit()
        self.thread.wait()

    def application_quitting(self):
        """Also handle QApplication.quit(), which can bypass the window close event.

        Queue cleanup behind the in-flight job on the same thread. The GUI loop
        may already be stopping, so do not depend on a GUI completion callback.
        """
        if not self.thread.isRunning():
            return
        self.cancel()
        if self.last_job is not None:
            self.request.emit(SimpleNamespace(session=self.last_job.session, scope='close', method='',
                                              args=(), result=None, error=None, trace='', callback=None,
                                              stop_thread=True))
        else:
            self.thread.quit()
        self.thread.wait()
