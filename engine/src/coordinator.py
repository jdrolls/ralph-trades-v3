#!/usr/bin/env python3
"""
Ralph Trades V3.4.3 - Parallel Worker Coordinator

Spawns and manages multiple discovery workers using multiprocessing.
Each worker runs an independent RalphEngine instance, sharing state
through the PostgreSQL database.

Usage:
    python3 -m src.coordinator              # Default 5 workers
    python3 -m src.coordinator --workers 3  # Custom worker count
    python3 -m src.coordinator --single     # Single worker (debugging)
"""

import argparse
import os
import signal
import sys
import time
from multiprocessing import Process, Event
from pathlib import Path
from typing import List, Optional

import structlog

# Add parent to path for imports
sys.path.insert(0, str(Path(__file__).parent.parent))

from src.config import get_settings
from src.utils.logging import configure_logging

log = structlog.get_logger()


class WorkerCoordinator:
    """
    Manages N parallel discovery workers.

    Each worker is a separate process running RalphEngine.run_loop().
    Workers communicate through the shared PostgreSQL database:
    - Bandit weights are synced every 100 runs
    - Optimizer states are saved on checkpoint
    - Winners are deduplicated via database constraints

    Graceful shutdown is handled via multiprocessing.Event.
    """

    def __init__(self, n_workers: int = 5):
        """
        Initialize the coordinator.

        Args:
            n_workers: Number of parallel workers to spawn
        """
        self.n_workers = n_workers
        self.workers: List[Process] = []
        self.shutdown_event = Event()
        self.settings = get_settings()

    def start(self):
        """Spawn all workers."""
        log.info(
            "coordinator_starting",
            n_workers=self.n_workers,
            pid=os.getpid(),
        )

        for i in range(self.n_workers):
            p = Process(
                target=self._run_worker,
                args=(i, self.shutdown_event),
                name=f"ralph-worker-{i}",
                daemon=False,  # Workers should complete gracefully
            )
            p.start()
            self.workers.append(p)
            log.info("worker_started", worker_id=i, pid=p.pid)

            # Stagger worker starts to avoid DB connection thundering herd
            time.sleep(0.5)

        log.info("all_workers_started", count=len(self.workers))

    @staticmethod
    def _run_worker(worker_id: int, shutdown_event: Event):
        """
        Entry point for each worker process.

        Args:
            worker_id: Unique identifier for this worker (0-N)
            shutdown_event: Shared event for coordinated shutdown
        """
        import asyncio

        # Configure logging for this worker
        configure_logging()
        log = structlog.get_logger()

        log.info("worker_initializing", worker_id=worker_id, pid=os.getpid())

        try:
            # Import RalphEngine here to avoid shared state issues
            from src.main import RalphEngine

            engine = RalphEngine()
            engine.worker_id = worker_id
            engine.shutdown_event = shutdown_event

            log.info("worker_running", worker_id=worker_id)
            asyncio.run(engine.run_loop())

        except Exception as e:
            log.error("worker_crashed", worker_id=worker_id, error=str(e))
            raise
        finally:
            log.info("worker_exiting", worker_id=worker_id)

    def stop(self):
        """Graceful shutdown of all workers."""
        log.info("coordinator_stopping")
        self.shutdown_event.set()

        # Wait for workers to finish gracefully
        for i, p in enumerate(self.workers):
            log.info("waiting_for_worker", worker_id=i, pid=p.pid)
            p.join(timeout=30)

            if p.is_alive():
                log.warning("worker_timeout_terminating", worker_id=i)
                p.terminate()
                p.join(timeout=5)

                if p.is_alive():
                    log.error("worker_kill", worker_id=i)
                    p.kill()

        log.info("coordinator_stopped", workers_stopped=len(self.workers))

    def wait(self):
        """Wait for all workers to complete."""
        try:
            while any(p.is_alive() for p in self.workers):
                time.sleep(1)

                # Check for crashed workers and log
                for i, p in enumerate(self.workers):
                    if not p.is_alive() and p.exitcode != 0:
                        log.warning(
                            "worker_exited_abnormally",
                            worker_id=i,
                            exitcode=p.exitcode,
                        )

        except KeyboardInterrupt:
            log.info("keyboard_interrupt_received")
            self.stop()

    def status(self) -> dict:
        """Get status of all workers."""
        return {
            "workers": [
                {
                    "id": i,
                    "pid": p.pid,
                    "alive": p.is_alive(),
                    "exitcode": p.exitcode,
                }
                for i, p in enumerate(self.workers)
            ],
            "total": len(self.workers),
            "alive": sum(1 for p in self.workers if p.is_alive()),
        }


def main():
    """Main entry point for the coordinator."""
    parser = argparse.ArgumentParser(
        description="Ralph Trades V3.4.3 Parallel Worker Coordinator"
    )
    parser.add_argument(
        "--workers",
        "-w",
        type=int,
        default=None,
        help="Number of parallel workers (default: from config or 5)",
    )
    parser.add_argument(
        "--single",
        "-s",
        action="store_true",
        help="Run single worker (for debugging)",
    )
    args = parser.parse_args()

    # Configure logging
    configure_logging()

    # Determine worker count
    settings = get_settings()
    if args.single:
        n_workers = 1
    elif args.workers is not None:
        n_workers = args.workers
    else:
        n_workers = settings.ralph_workers

    log.info(
        "ralph_coordinator_v3.4.3",
        workers=n_workers,
        tiered_eval=settings.ralph_tiered_eval,
        loop_sleep_ms=settings.ralph_loop_sleep_ms,
    )

    coordinator = WorkerCoordinator(n_workers=n_workers)

    # Set up signal handlers for graceful shutdown
    def handle_signal(signum, frame):
        log.info("signal_received", signal=signum)
        coordinator.stop()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    # Start workers and wait
    coordinator.start()
    coordinator.wait()

    log.info("coordinator_exiting")


if __name__ == "__main__":
    main()
