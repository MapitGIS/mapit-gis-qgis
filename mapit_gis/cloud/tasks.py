"""Running one step of a flow off QGIS's main thread.

A step is a function that makes its requests with net.send (which refuses the
main thread). It runs in a QgsTask; its result comes back on the main thread,
where the session keeps its state and the dock draws. Tasks are kept referenced
until they finish (QGIS issues 28531 and 37655).

**QGIS's task manager can lose a task** (read in QgsTaskManager, identical in
3.44, 4.2 and master; seen here as a task queued for ever with an idle pool).
The thread pool deletes a task's runnable once it has run (autoDelete), but the
manager keeps the pointer, and after calling the task's finished() it tidies up
with threadPool().tryTake(pointer) and deletes whatever it took. A task added
inside finished() gets a new runnable that can sit at the freed address, still
waiting in the pool's queue, and is taken and deleted: it never runs. So:

1. every task is added on the next turn of the event loop, never from inside
   another task's finished(), which closes the window for our own chains;
2. a task still queued after LOST_AFTER_MS while the pool has an idle thread
   was lost the same way through someone else's task: it is cancelled and added
   again, once. Its step never ran, so nothing was sent and nothing is repeated.
"""

LOST_AFTER_MS = 2000
_RETRIES = 1


class TaskRunner:
    def __init__(self):
        self._running = set()

    def run(self, description, step, on_done):
        """Run step() in a task; call on_done(value, error) on the main thread, once."""
        from qgis.PyQt.QtCore import QTimer

        QTimer.singleShot(0, lambda: self._add(description, step, on_done, _RETRIES))

    def _add(self, description, step, on_done, retries):
        from qgis.core import QgsApplication
        from qgis.PyQt.QtCore import QTimer

        task = _step_task_class()(description, step, on_done, self._running.discard)
        self._running.add(task)
        QgsApplication.taskManager().addTask(task)
        QTimer.singleShot(LOST_AFTER_MS, lambda: self._check(task, description, step, on_done, retries))

    def _check(self, task, description, step, on_done, retries):
        from qgis.core import QgsApplication, QgsTask
        from qgis.PyQt.QtCore import QTimer

        if task not in self._running:
            return  # finished
        pool = QgsApplication.taskManager().threadPool()
        if task.status() != QgsTask.TaskStatus.Queued:
            return  # running: it finishes in its own time
        if pool.activeThreadCount() >= pool.maxThreadCount():
            # Legitimately waiting for a thread: look again later.
            QTimer.singleShot(LOST_AFTER_MS, lambda: self._check(task, description, step, on_done, retries))
            return
        # Queued with a thread free: its runnable is gone. Its step never ran.
        task.abandon()
        self._running.discard(task)
        task.cancel()
        if retries > 0:
            QTimer.singleShot(0, lambda: self._add(description, step, on_done, retries - 1))
        else:
            from .. import net

            on_done(None, net.NetError(net.CANCELLED, "QGIS did not run the task"))

    def later(self, milliseconds, action):
        from qgis.PyQt.QtCore import QTimer

        QTimer.singleShot(milliseconds, action)


_CLASS = []


def _step_task_class():
    """Built on first use, so this module imports without QGIS."""
    if _CLASS:
        return _CLASS[0]
    from qgis.core import QgsTask

    class StepTask(QgsTask):
        def __init__(self, description, step, on_done, forget):
            super().__init__(description)
            self._step = step
            self._on_done = on_done
            self._forget = forget
            self._value = None
            self._error = None
            self._abandoned = False

        def abandon(self):
            """Never report: the runner has given up on this task and added another."""
            self._abandoned = True

        def run(self):
            if self._abandoned:
                return False
            try:
                self._value = self._step()
            except Exception as error:  # noqa: BLE001 (handed to the main thread, never raised in a task)
                self._error = error
            return True

        def finished(self, result):
            self._forget(self)
            if self._abandoned:
                return
            if not result and self._error is None:
                # Cancelled before it ran, by the person or by QGIS closing.
                from .. import net

                self._error = net.NetError(net.CANCELLED)
            self._on_done(self._value, self._error)

    _CLASS.append(StepTask)
    return StepTask
