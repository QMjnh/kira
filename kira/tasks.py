"""Background tasks with progress, so long imports and syncs never block a request."""

from __future__ import annotations

import concurrent.futures
import threading
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import nullcontext
from http import HTTPStatus

from .errors import KiraError
from .logs import log
from .media import utc_now
from .winshell import keep_awake

MAX_FINISHED = 50
DOWNLOAD_WORKERS = 6


def ordered_parallel(
    items: Iterable,
    work: Callable,
    workers: int = DOWNLOAD_WORKERS,
    cancelled: threading.Event | None = None,
    discard: Callable | None = None,
) -> Iterator[tuple[object, object, BaseException | None]]:
    """Run ``work(item)`` on several threads; yield ``(item, result, error)`` in the original order.

    Only a small window runs ahead of the consumer, so a slow consumer (e.g. ingest) bounds how many
    downloads sit staged on disk, and cancelling stops new work from starting. Results that finish
    after the consumer stops are passed to ``discard`` so staged files are not left behind.
    """
    pending: list[tuple[object, concurrent.futures.Future]] = []
    iterator = iter(items)
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers, thread_name_prefix="kira-download") as pool:
        try:
            while True:
                while len(pending) < workers * 2 and not (cancelled and cancelled.is_set()):
                    item = next(iterator, StopIteration)
                    if item is StopIteration:
                        break
                    pending.append((item, pool.submit(work, item)))
                if not pending:
                    return
                item, future = pending.pop(0)
                try:
                    yield item, future.result(), None
                except Exception as exc:  # handed to the caller to report per item
                    yield item, None, exc
        finally:
            for _, future in pending:
                if not future.cancel() and discard:
                    try:
                        discard(future.result())
                    except Exception:  # the item already failed; nothing to clean up
                        pass


class Task:
    def __init__(self, kind: str, title: str) -> None:
        self.id = uuid.uuid4().hex[:12]
        self.kind = kind
        self.title = title
        self.state = "running"
        self.done = 0
        self.total = 0
        self.current = ""
        self.result: object = None
        self.error = ""
        self.started_at = utc_now()
        self.finished_at = ""
        self.cancelled = threading.Event()
        self.ended = threading.Event()

    def progress(self, done: int, total: int, current: str = "") -> None:
        self.done, self.total, self.current = done, total, current

    def view(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "title": self.title,
            "state": self.state,
            "done": self.done,
            "total": self.total,
            "current": self.current,
            "result": self.result,
            "error": self.error,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


class TaskRunner:
    """Runs one task of each kind at a time; starting a running kind returns the running task.

    A kind that works on something the user picked, such as a folder, lists itself in ``conflicts``.
    The running task may be about another folder, and its result would pass for this one's.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.tasks: dict[str, Task] = {}

    def start(
        self,
        kind: str,
        title: str,
        work: Callable[..., object],
        *,
        conflicts: tuple[str, ...] = (),
        prepare: Callable[[], object] | None = None,
        awake: bool = True,
    ) -> dict:
        with self.lock:
            for existing in self.tasks.values():
                if existing.kind in conflicts and existing.state == "running":
                    raise KiraError(HTTPStatus.CONFLICT, f"Already running: {existing.title}. Wait for it to finish.")
            for task in self.tasks.values():
                if task.kind == kind and task.state == "running":
                    return task.view()
            task = Task(kind, title)
            self.tasks[task.id] = task
            finished = [item for item in self.tasks.values() if item.state != "running"]
            for item in sorted(finished, key=lambda item: item.started_at)[:-MAX_FINISHED]:
                self.tasks.pop(item.id, None)
        if prepare is not None:
            try:
                prepared = prepare()
            except BaseException:
                with self.lock:
                    self.tasks.pop(task.id, None)
                task.state = "failed"
                task.finished_at = utc_now()
                task.ended.set()
                raise

            def target(running: Task) -> object:
                return work(running, prepared)
        else:
            target = work
        threading.Thread(target=self._run, args=(task, target, awake), name=f"kira-{kind}", daemon=True).start()
        return task.view()

    @staticmethod
    def _run(task: Task, work: Callable[[Task], object], awake: bool) -> None:
        try:
            with keep_awake() if awake else nullcontext():
                task.result = work(task)
            task.state = "cancelled" if task.cancelled.is_set() else "done"
        except KiraError as exc:
            task.state, task.error = "failed", exc.message
        except Exception as exc:  # surfaced to the user as the task error
            task.state, task.error = "failed", str(exc) or exc.__class__.__name__
            log.exception("%s failed", task.title)
        finally:
            # Never leave a dead worker marked running: it would block every later task of its kind.
            if task.state == "running":
                task.state, task.error = "failed", task.error or "Task stopped unexpectedly"
            task.finished_at = utc_now()
            task.ended.set()

    @property
    def busy(self) -> bool:
        return any(task.state == "running" for task in list(self.tasks.values()))

    def follow(self, started: dict, parent: Task) -> Task:
        """Wait inside ``parent`` for a task that ``start`` returned. Stopping ``parent`` stops it too."""
        task = self.tasks[started["id"]]
        while not task.ended.wait(0.2):
            if parent.cancelled.is_set():
                task.cancelled.set()
        return task

    def get(self, task_id: str) -> dict:
        task = self.tasks.get(task_id)
        if task is None:
            raise KiraError(HTTPStatus.NOT_FOUND, "Task not found")
        return task.view()

    def cancel(self, task_id: str) -> dict:
        task = self.tasks.get(task_id)
        if task is None:
            raise KiraError(HTTPStatus.NOT_FOUND, "Task not found")
        task.cancelled.set()
        return task.view()

    def cancel_all(self) -> None:
        for task in list(self.tasks.values()):
            task.cancelled.set()

    def list(self) -> list[dict]:
        with self.lock:
            tasks = list(self.tasks.values())
        return [task.view() for task in sorted(tasks, key=lambda item: item.started_at, reverse=True)]
