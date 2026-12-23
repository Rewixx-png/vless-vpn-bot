import asyncio
import multiprocessing
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

import psutil

from settings import BATCH_PROCESSOR_SETTINGS


@dataclass
class BatchResult:
    total: int
    success: int
    failed: int
    items: List[Dict[str, Any]]
    duration: float


class BatchProcessor:
    def __init__(
        self,
        worker_count: int = 16,
        progress_interval: float = 2.0,
        rate_limit: Optional[int] = None,
        max_concurrent_per_core: int = 4,
    ):
        cpu_count = multiprocessing.cpu_count() or 1
        self.worker_count = max(1, min(worker_count, cpu_count * max_concurrent_per_core))
        self.progress_interval = progress_interval
        self.rate_limit = rate_limit
        self._cancelled = False
        self.cpu_count = cpu_count
        self.item_timeout = float(BATCH_PROCESSOR_SETTINGS.get("item_timeout_sec", 60.0))

    async def process(
        self,
        items: List[Any],
        process_func: Callable[[Any], Any],
        on_progress: Optional[Callable[[int, int, int, int, int], Any]] = None,
        on_complete: Optional[Callable[[BatchResult], Any]] = None,
        collect_results: bool = True,
    ) -> BatchResult:
        start_time = time.time()
        total_items = len(items)
        if total_items == 0:
            res = BatchResult(total=0, success=0, failed=0, items=[], duration=0.0)
            if on_complete:
                try:
                    on_complete(res)
                except Exception:
                    pass
            return res

        queue: asyncio.Queue = asyncio.Queue(maxsize=max(16, self.worker_count * 2))
        stats: Dict[str, Any] = {
            "completed": 0,
            "success": 0,
            "failed": 0,
            "items": [],
        }

        async def producer():
            for idx, item in enumerate(items):
                if self._cancelled:
                    break
                await queue.put((idx, item))

        prod_task = asyncio.create_task(producer())

        async def worker():
            while not self._cancelled:
                if prod_task.done() and queue.empty():
                    break

                try:
                    idx, item = await asyncio.wait_for(queue.get(), timeout=0.5)
                except asyncio.TimeoutError:
                    continue

                try:
                    if self.rate_limit:
                        await asyncio.sleep(1.0 / self.rate_limit)

                    try:
                        success, result = await asyncio.wait_for(
                            process_func(item),
                            timeout=self.item_timeout,
                        )
                    except asyncio.TimeoutError:
                        success = False
                        result = "WATCHDOG_TIMEOUT"
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        success = False
                        result = f"Worker Error: {str(e)}"

                    stats["completed"] += 1
                    if success:
                        stats["success"] += 1
                    else:
                        stats["failed"] += 1

                    if collect_results:
                        stats["items"].append(
                            {
                                "idx": idx,
                                "item": item,
                                "success": success,
                                "result": result,
                            }
                        )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    stats["completed"] += 1
                    stats["failed"] += 1
                finally:
                    queue.task_done()

        progress_task = None
        if on_progress:

            async def progress_updater():
                while not self._cancelled and stats["completed"] < total_items:
                    try:
                        await asyncio.sleep(self.progress_interval)
                        if asyncio.iscoroutinefunction(on_progress):
                            await on_progress(
                                stats["completed"],
                                total_items,
                                stats["success"],
                                stats["failed"],
                                self.worker_count,
                            )
                        else:
                            on_progress(
                                stats["completed"],
                                total_items,
                                stats["success"],
                                stats["failed"],
                                self.worker_count,
                            )
                    except asyncio.CancelledError:
                        break
                    except Exception:
                        pass

            progress_task = asyncio.create_task(progress_updater())

        num_workers = min(self.worker_count, total_items)
        workers = [asyncio.create_task(worker()) for _ in range(num_workers)]

        await asyncio.gather(*workers, return_exceptions=True)

        if progress_task:
            progress_task.cancel()
            try:
                await progress_task
            except asyncio.CancelledError:
                pass

        if not prod_task.done():
            prod_task.cancel()
            try:
                await prod_task
            except asyncio.CancelledError:
                pass

        duration = time.time() - start_time
        result = BatchResult(
            total=total_items,
            success=stats["success"],
            failed=stats["failed"],
            items=stats["items"],
            duration=duration,
        )

        if on_complete:
            try:
                on_complete(result)
            except Exception:
                pass

        return result

    def cancel(self):
        self._cancelled = True


class SmartBatchProcessor(BatchProcessor):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.error_count = 0
        self.max_errors = 50


class CpuAdaptiveProcessor(BatchProcessor):
    def __init__(
        self,
        initial_workers: int = 10,
        min_workers: int = 4,
        max_workers: int = 24,
        target_cpu: float = 65.0,
        target_ram: float = 75.0,
    ):
        super().__init__(worker_count=max_workers)
        self.min_workers = max(1, int(min_workers))
        self.max_workers = max(self.min_workers, int(max_workers))
        self.target_cpu = float(target_cpu)
        self.target_ram = float(target_ram)
        self.current_concurrency = max(self.min_workers, min(int(initial_workers), self.max_workers))
        self.monitor_interval = float(BATCH_PROCESSOR_SETTINGS.get("monitor_interval_sec", 2.0))
        self.adaptive_item_timeout = float(
            BATCH_PROCESSOR_SETTINGS.get("adaptive_item_timeout_sec", 75.0)
        )
        self.ramp_small = int(BATCH_PROCESSOR_SETTINGS.get("ramp_step_small", 2))
        self.ramp_medium = int(BATCH_PROCESSOR_SETTINGS.get("ramp_step_medium", 4))
        self.ramp_large = int(BATCH_PROCESSOR_SETTINGS.get("ramp_step_large", 6))
        self.cpu_backoff = float(BATCH_PROCESSOR_SETTINGS.get("cpu_backoff_factor", 0.75))
        self.ram_backoff = float(BATCH_PROCESSOR_SETTINGS.get("ram_backoff_factor", 0.5))

    async def process(
        self,
        items: List[Any],
        process_func: Callable[[Any], Any],
        on_progress: Optional[Callable[[int, int, int, int, int], Any]] = None,
        on_complete: Optional[Callable[[BatchResult], Any]] = None,
        collect_results: bool = True,
    ) -> BatchResult:
        start_time = time.time()
        total_items = len(items)
        if total_items == 0:
            res = BatchResult(total=0, success=0, failed=0, items=[], duration=0.0)
            if on_complete:
                try:
                    on_complete(res)
                except Exception:
                    pass
            return res

        queue: asyncio.Queue = asyncio.Queue(maxsize=max(32, self.max_workers * 2))
        stats: Dict[str, Any] = {
            "completed": 0,
            "success": 0,
            "failed": 0,
            "items": [],
        }

        active_tasks_count = 0
        slot_cond = asyncio.Condition()

        # Prime psutil CPU baseline so the first sample isn't a bogus 0.0%.
        try:
            psutil.cpu_percent(interval=None)
        except Exception:
            pass

        async def producer():
            for idx, item in enumerate(items):
                if self._cancelled:
                    break
                await queue.put((idx, item))

        prod_task = asyncio.create_task(producer())

        async def worker():
            nonlocal active_tasks_count
            while not self._cancelled:
                if prod_task.done() and queue.empty():
                    break

                async with slot_cond:
                    while active_tasks_count >= self.current_concurrency and not self._cancelled:
                        if prod_task.done() and queue.empty():
                            return
                        try:
                            await asyncio.wait_for(slot_cond.wait(), timeout=0.5)
                        except asyncio.TimeoutError:
                            pass
                    if self._cancelled:
                        return
                    try:
                        idx, item = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        if prod_task.done():
                            return
                        idx = -1
                        item = None
                    else:
                        active_tasks_count += 1

                if idx == -1:
                    try:
                        idx, item = await asyncio.wait_for(queue.get(), timeout=0.5)
                    except asyncio.TimeoutError:
                        continue
                    async with slot_cond:
                        active_tasks_count += 1

                try:
                    success, result = await asyncio.wait_for(
                        process_func(item),
                        timeout=self.adaptive_item_timeout,
                    )
                    stats["completed"] += 1
                    if success:
                        stats["success"] += 1
                    else:
                        stats["failed"] += 1
                    if collect_results:
                        stats["items"].append(
                            {
                                "idx": idx,
                                "item": item,
                                "success": success,
                                "result": result,
                            }
                        )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    stats["completed"] += 1
                    stats["failed"] += 1
                finally:
                    queue.task_done()
                    async with slot_cond:
                        active_tasks_count = max(0, active_tasks_count - 1)
                        slot_cond.notify()

        async def monitor():
            while not self._cancelled and stats["completed"] < total_items:
                await asyncio.sleep(self.monitor_interval)
                try:
                    cpu_usage = psutil.cpu_percent(interval=None)
                    ram_usage = psutil.virtual_memory().percent
                    prev_conc = self.current_concurrency

                    if ram_usage >= self.target_ram:
                        self.current_concurrency = max(
                            self.min_workers,
                            int(self.current_concurrency * self.ram_backoff),
                        )
                    elif cpu_usage >= self.target_cpu:
                        self.current_concurrency = max(
                            self.min_workers,
                            int(self.current_concurrency * self.cpu_backoff),
                        )
                    else:
                        diff = self.target_cpu - cpu_usage
                        if diff > 40:
                            self.current_concurrency += self.ramp_large
                        elif diff > 20:
                            self.current_concurrency += self.ramp_medium
                        else:
                            self.current_concurrency += self.ramp_small

                    self.current_concurrency = max(
                        self.min_workers,
                        min(self.current_concurrency, self.max_workers),
                    )
                    if self.current_concurrency > prev_conc:
                        async with slot_cond:
                            slot_cond.notify_all()

                    if on_progress:
                        if asyncio.iscoroutinefunction(on_progress):
                            await on_progress(
                                stats["completed"],
                                total_items,
                                stats["success"],
                                stats["failed"],
                                self.current_concurrency,
                            )
                        else:
                            on_progress(
                                stats["completed"],
                                total_items,
                                stats["success"],
                                stats["failed"],
                                self.current_concurrency,
                            )
                except asyncio.CancelledError:
                    break
                except Exception:
                    pass

        monitor_task = asyncio.create_task(monitor())
        workers = [
            asyncio.create_task(worker())
            for _ in range(min(self.max_workers, total_items))
        ]

        global_timeout = max(300.0, total_items * 60.0)
        try:
            await asyncio.wait_for(
                asyncio.gather(*workers, return_exceptions=True),
                timeout=global_timeout,
            )
        except asyncio.TimeoutError:
            self._cancelled = True
            async with slot_cond:
                slot_cond.notify_all()
            for w in workers:
                if not w.done():
                    w.cancel()
            await asyncio.gather(*workers, return_exceptions=True)

        self._cancelled = True
        async with slot_cond:
            slot_cond.notify_all()

        monitor_task.cancel()
        try:
            await monitor_task
        except asyncio.CancelledError:
            pass

        if not prod_task.done():
            prod_task.cancel()
            try:
                await prod_task
            except asyncio.CancelledError:
                pass

        duration = time.time() - start_time
        res_obj = BatchResult(
            total=total_items,
            success=stats["success"],
            failed=stats["failed"],
            items=stats["items"],
            duration=duration,
        )

        if on_complete:
            try:
                on_complete(res_obj)
            except Exception:
                pass

        return res_obj
