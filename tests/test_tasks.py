from __future__ import annotations

import threading
import time
import unittest

from kira.errors import KiraError
from kira.tasks import TaskRunner, ordered_parallel


class TaskRunnerTests(unittest.TestCase):
    def test_prepare_reserves_the_slot_and_releases_it_on_error(self) -> None:
        runner = TaskRunner()
        in_prepare, release, done = threading.Event(), threading.Event(), threading.Event()
        prepared = []

        def slow_prepare() -> str:
            in_prepare.set()
            release.wait(5)
            prepared.append("first")
            return "shoot-1"

        def second_prepare() -> str:
            prepared.append("second")
            return "shoot-2"

        first = threading.Thread(
            target=lambda: runner.start(
                "import",
                "Import first",
                lambda task, value: done.set() or value,
                conflicts=("import",),
                prepare=slow_prepare,
                awake=False,
            )
        )
        first.start()
        self.assertTrue(in_prepare.wait(5))
        with self.assertRaises(KiraError) as refused:
            runner.start(
                "import",
                "Import second",
                lambda task, value: value,
                conflicts=("import",),
                prepare=second_prepare,
                awake=False,
            )
        self.assertEqual(refused.exception.status, 409)
        self.assertEqual(prepared, [])
        release.set()
        first.join(5)
        self.assertTrue(done.wait(5))
        for task in list(runner.tasks.values()):
            self.assertTrue(task.ended.wait(5))

        with self.assertRaisesRegex(KiraError, "bad shoot"):
            runner.start(
                "import",
                "Import bad",
                lambda task, value: value,
                conflicts=("import",),
                prepare=lambda: (_ for _ in ()).throw(KiraError(400, "bad shoot")),
                awake=False,
            )
        started = runner.start(
            "import",
            "Import after error",
            lambda task, value: value,
            conflicts=("import",),
            prepare=lambda: "shoot-3",
            awake=False,
        )
        self.assertTrue(runner.tasks[started["id"]].ended.wait(5))
        self.assertEqual(runner.get(started["id"])["result"], "shoot-3")


class OrderedParallelTests(unittest.TestCase):
    def test_runs_concurrently_but_yields_in_order_with_per_item_errors(self) -> None:
        running, peak, lock = 0, 0, threading.Lock()

        def work(value: int) -> int:
            nonlocal running, peak
            with lock:
                running += 1
                peak = max(peak, running)
            time.sleep(0.05 if value % 2 else 0.01)
            with lock:
                running -= 1
            if value == 3:
                raise OSError("network down")
            return value * 10

        started = time.monotonic()
        results = list(ordered_parallel(range(12), work, workers=4))
        self.assertLess(time.monotonic() - started, 12 * 0.03)
        self.assertGreater(peak, 1)
        self.assertLessEqual(peak, 4)
        self.assertEqual([item for item, _, _ in results], list(range(12)))
        self.assertIsInstance(results[3][2], OSError)
        self.assertEqual([result for item, result, _ in results if item != 3], [v * 10 for v in range(12) if v != 3])

    def test_stopping_early_discards_finished_work_and_starts_nothing_new(self) -> None:
        cancelled, started, discarded = threading.Event(), [], []

        def work(value: int) -> int:
            started.append(value)
            time.sleep(0.02)
            return value

        downloads = ordered_parallel(range(100), work, workers=2, cancelled=cancelled, discard=discarded.append)
        for item, _, _ in downloads:
            if item == 1:
                cancelled.set()
                downloads.close()
        self.assertLess(len(started), 10)
        self.assertEqual(sorted(discarded + [0, 1]), sorted(started))


if __name__ == "__main__":
    unittest.main()
