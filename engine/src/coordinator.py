#!/usr/bin/env python3
"""
Ralph Trades V3.10.0 - Parallel Worker Coordinator with Dynamic Mode Switching

Spawns and manages multiple discovery and refinement workers using multiprocessing.
Each worker runs an independent RalphEngine instance, sharing state
through the PostgreSQL database.

V3.10: Preloads all instrument data BEFORE spawning workers.
       Workers inherit pre-populated cache via fork's copy-on-write (COW).
       This avoids the memory spike of each worker loading independently.

Supports dynamic mode switching via state/mode.json:
- discovery: All workers run discovery loop (default)
- refinement: Split workers between discovery and refinement

Usage:
    python3 -m src.coordinator              # Default 16 workers
    python3 -m src.coordinator --workers 3  # Custom worker count
    python3 -m src.coordinator --single     # Single worker (debugging)
"""

import argparse
import json
import os
import signal
import sys
import time
from multiprocessing import Process, Event
from pathlib import Path
from typing import List, Optional, Dict, Any

import structlog

# Add parent to path for imports
sys.path.insert(0, str(Path(__file__).parent.parent))

from src.config import get_settings
from src.utils.logging import configure_logging
from src.data.loader import DataLoader

log = structlog.get_logger()

# Mode file path
MODE_FILE = Path(__file__).parent.parent / "state" / "mode.json"


class WorkerCoordinator:
    """
    Manages N parallel discovery and refinement workers.

    Each worker is a separate process running RalphEngine.run_loop() or
    RalphEngine.run_refinement_loop().

    Workers communicate through the shared PostgreSQL database:
    - Bandit weights are synced every 100 runs
    - Optimizer states are saved on checkpoint
    - Winners are deduplicated via database constraints

    Supports dynamic mode switching via state/mode.json:
    - Monitors mode file every 10 seconds
    - Adjusts worker counts without full restart
    - Gracefully transitions between discovery and refinement modes
    """

    def __init__(self, n_workers: int = 16):
        """
        Initialize the coordinator.

        Args:
            n_workers: Number of parallel workers to spawn (initial)
        """
        self.n_workers = n_workers
        self.discovery_workers: List[Process] = []
        self.refinement_workers: List[Process] = []
        self.shutdown_event = Event()
        self.settings = get_settings()
        self.current_mode = "discovery"
        self.target_discovery = n_workers
        self.target_refinement = 0

        # V3.5: Auto-robustness mode switching
        self.auto_robustness = True
        self.robustness_check_interval = 60  # seconds
        self.unvalidated_threshold = 5  # Switch to refinement when N winners pending
        self.last_robustness_check = time.time()

    def read_mode_file(self) -> Dict[str, Any]:
        """Read the mode configuration file."""
        try:
            if MODE_FILE.exists():
                with open(MODE_FILE, "r") as f:
                    return json.load(f)
        except Exception as e:
            log.warning("mode_file_read_error", error=str(e))

        # Default mode
        return {
            "mode": "discovery",
            "discovery_workers": self.n_workers,
            "refinement_workers": 0,
        }

    def start(self):
        """Spawn initial workers based on mode file."""
        mode_config = self.read_mode_file()
        self.current_mode = mode_config.get("mode", "discovery")
        self.target_discovery = mode_config.get("discovery_workers", self.n_workers)
        self.target_refinement = mode_config.get("refinement_workers", 0)
        # V3.14.3: Read auto_robustness from mode file to respect manual override
        self.auto_robustness = mode_config.get("auto_robustness", True)

        log.info(
            "coordinator_starting",
            mode=self.current_mode,
            discovery_workers=self.target_discovery,
            refinement_workers=self.target_refinement,
            pid=os.getpid(),
        )

        # V4.0.3: Reset any orphaned in_progress refinement records from previous run
        self._reset_stale_refinements(on_startup=True)

        # Spawn discovery workers
        for i in range(self.target_discovery):
            self._spawn_discovery_worker(i)

        # Spawn refinement workers if in refinement mode
        for i in range(self.target_refinement):
            self._spawn_refinement_worker(i)

        log.info(
            "all_workers_started",
            discovery=len(self.discovery_workers),
            refinement=len(self.refinement_workers),
        )

    def _spawn_discovery_worker(self, worker_id: int):
        """Spawn a single discovery worker."""
        p = Process(
            target=self._run_discovery_worker,
            args=(worker_id, self.shutdown_event),
            name=f"ralph-discovery-{worker_id}",
            daemon=False,
        )
        p.start()
        self.discovery_workers.append(p)
        log.info("discovery_worker_started", worker_id=worker_id, pid=p.pid)
        time.sleep(0.5)  # Stagger starts

    def _spawn_refinement_worker(self, worker_id: int):
        """Spawn a single refinement worker."""
        p = Process(
            target=self._run_refinement_worker,
            args=(worker_id, self.shutdown_event),
            name=f"ralph-refinement-{worker_id}",
            daemon=False,
        )
        p.start()
        self.refinement_workers.append(p)
        log.info("refinement_worker_started", worker_id=worker_id, pid=p.pid)
        time.sleep(0.5)

    @staticmethod
    def _run_discovery_worker(worker_id: int, shutdown_event: Event):
        """Entry point for discovery worker process."""
        import asyncio

        configure_logging()
        log = structlog.get_logger()
        log.info("discovery_worker_initializing", worker_id=worker_id, pid=os.getpid())

        try:
            from src.main import RalphEngine

            engine = RalphEngine()
            engine.worker_id = worker_id
            engine.shutdown_event = shutdown_event

            log.info("discovery_worker_running", worker_id=worker_id)
            asyncio.run(engine.run_loop())

        except Exception as e:
            log.error("discovery_worker_crashed", worker_id=worker_id, error=str(e))
            raise
        finally:
            log.info("discovery_worker_exiting", worker_id=worker_id)

    @staticmethod
    def _run_refinement_worker(worker_id: int, shutdown_event: Event):
        """Entry point for refinement worker process."""
        import asyncio

        configure_logging()
        log = structlog.get_logger()
        log.info("refinement_worker_initializing", worker_id=worker_id, pid=os.getpid())

        try:
            from src.main import RalphEngine

            engine = RalphEngine()
            engine.worker_id = worker_id
            engine.shutdown_event = shutdown_event

            log.info("refinement_worker_running", worker_id=worker_id)
            asyncio.run(engine.run_refinement_loop())

        except Exception as e:
            log.error("refinement_worker_crashed", worker_id=worker_id, error=str(e))
            raise
        finally:
            log.info("refinement_worker_exiting", worker_id=worker_id)

    def check_and_adjust_workers(self):
        """Check mode file and adjust worker counts if needed."""
        mode_config = self.read_mode_file()
        new_mode = mode_config.get("mode", "discovery")
        new_discovery = mode_config.get("discovery_workers", self.n_workers)
        new_refinement = mode_config.get("refinement_workers", 0)

        # V3.14.3: Read auto_robustness from mode file to respect manual override
        self.auto_robustness = mode_config.get("auto_robustness", True)

        # Check if mode config changed
        mode_changed = (
            new_mode != self.current_mode
            or new_discovery != self.target_discovery
            or new_refinement != self.target_refinement
        )

        if mode_changed:
            log.info(
                "mode_change_detected",
                old_mode=self.current_mode,
                new_mode=new_mode,
                old_discovery=self.target_discovery,
                new_discovery=new_discovery,
                old_refinement=self.target_refinement,
                new_refinement=new_refinement,
            )
            self.current_mode = new_mode
            self.target_discovery = new_discovery
            self.target_refinement = new_refinement

        # V3.16: Always check alive counts to recover from crashes
        # Even if mode.json hasn't changed, workers may have died
        alive_discovery = sum(1 for p in self.discovery_workers if p.is_alive())
        alive_refinement = sum(1 for p in self.refinement_workers if p.is_alive())

        needs_adjustment = (
            mode_changed
            or alive_discovery != self.target_discovery
            or alive_refinement != self.target_refinement
        )

        if not needs_adjustment:
            return

        if not mode_changed and (
            alive_discovery != self.target_discovery
            or alive_refinement != self.target_refinement
        ):
            log.warning(
                "dead_workers_detected_respawning",
                discovery_alive=alive_discovery,
                discovery_target=self.target_discovery,
                refinement_alive=alive_refinement,
                refinement_target=self.target_refinement,
            )

        # Adjust discovery workers
        self._adjust_workers(
            self.discovery_workers,
            self.target_discovery,
            self._spawn_discovery_worker,
            "discovery",
        )

        # Adjust refinement workers
        self._adjust_workers(
            self.refinement_workers,
            self.target_refinement,
            self._spawn_refinement_worker,
            "refinement",
        )

    def _adjust_workers(
        self,
        worker_list: List[Process],
        target_count: int,
        spawn_func,
        worker_type: str,
    ):
        """Adjust worker count to target, spawning or terminating as needed."""
        # Remove dead workers first
        alive_workers = [p for p in worker_list if p.is_alive()]
        current_count = len(alive_workers)

        if current_count < target_count:
            # Need to spawn more
            for i in range(target_count - current_count):
                spawn_func(current_count + i)
            log.info(
                f"{worker_type}_workers_spawned", added=target_count - current_count
            )

        elif current_count > target_count:
            # Need to terminate some (gracefully)
            to_remove = current_count - target_count
            for _ in range(to_remove):
                if alive_workers:
                    p = alive_workers.pop()
                    log.info(f"{worker_type}_worker_stopping", pid=p.pid)
                    p.terminate()
                    p.join(timeout=10)
                    if p.is_alive():
                        p.kill()
            log.info(f"{worker_type}_workers_reduced", removed=to_remove)

        # Update the list
        worker_list.clear()
        worker_list.extend([p for p in alive_workers if p.is_alive()])

    @property
    def all_workers(self) -> List[Process]:
        """Get all workers (discovery + refinement)."""
        return self.discovery_workers + self.refinement_workers

    def stop(self):
        """Graceful shutdown of all workers."""
        log.info("coordinator_stopping")
        self.shutdown_event.set()

        # Wait for all workers to finish gracefully
        all_workers = self.all_workers
        for i, p in enumerate(all_workers):
            log.info("waiting_for_worker", worker_id=i, pid=p.pid)
            p.join(timeout=30)

            if p.is_alive():
                log.warning("worker_timeout_terminating", worker_id=i)
                p.terminate()
                p.join(timeout=5)

                if p.is_alive():
                    log.error("worker_kill", worker_id=i)
                    p.kill()

        log.info(
            "coordinator_stopped",
            discovery_stopped=len(self.discovery_workers),
            refinement_stopped=len(self.refinement_workers),
        )

    def wait(self):
        """Wait for all workers and periodically check for mode changes."""
        last_mode_check = time.time()
        last_stale_check = time.time()
        mode_check_interval = 10  # Check mode file every 10 seconds
        stale_check_interval = 1800  # Check for stale refinements every 30 minutes
        # V3.16: Track reported dead workers to avoid log spam
        reported_dead: set = set()

        try:
            while True:
                all_workers = self.all_workers
                if not any(p.is_alive() for p in all_workers):
                    break

                # Periodically check for mode changes + crash recovery
                if time.time() - last_mode_check >= mode_check_interval:
                    self.check_and_adjust_workers()
                    # V3.5: Auto-robustness mode switching
                    self.auto_adjust_mode()
                    last_mode_check = time.time()

                # V4.0.3: Periodically reset stale in_progress refinements
                if time.time() - last_stale_check >= stale_check_interval:
                    self._reset_stale_refinements(on_startup=False)
                    last_stale_check = time.time()

                time.sleep(1)

                # Check for crashed workers and log (once per worker)
                for i, p in enumerate(all_workers):
                    if (
                        not p.is_alive()
                        and p.exitcode != 0
                        and p.pid not in reported_dead
                    ):
                        log.warning(
                            "worker_exited_abnormally",
                            worker_id=i,
                            exitcode=p.exitcode,
                            pid=p.pid,
                        )
                        reported_dead.add(p.pid)

        except KeyboardInterrupt:
            log.info("keyboard_interrupt_received")
            self.stop()

    def status(self) -> dict:
        """Get status of all workers."""
        discovery_status = [
            {
                "id": i,
                "type": "discovery",
                "pid": p.pid,
                "alive": p.is_alive(),
                "exitcode": p.exitcode,
            }
            for i, p in enumerate(self.discovery_workers)
        ]
        refinement_status = [
            {
                "id": i,
                "type": "refinement",
                "pid": p.pid,
                "alive": p.is_alive(),
                "exitcode": p.exitcode,
            }
            for i, p in enumerate(self.refinement_workers)
        ]
        return {
            "mode": self.current_mode,
            "workers": discovery_status + refinement_status,
            "discovery_count": len(self.discovery_workers),
            "refinement_count": len(self.refinement_workers),
            "total": len(self.all_workers),
            "alive": sum(1 for p in self.all_workers if p.is_alive()),
        }

    # ========== V4.0.3: Stale Refinement Cleanup ==========

    def _reset_stale_refinements(self, on_startup: bool = False) -> int:
        """Reset refinement records stuck in 'in_progress' back to 'pending'.

        On startup: resets ALL in_progress (they're orphans from previous run).
        Periodic: resets only records stuck for >4 hours (worker crash recovery).

        Returns number of records reset.
        """
        try:
            from sqlalchemy import create_engine, text

            settings = get_settings()
            engine = create_engine(settings.database_url)
            with engine.connect() as conn:
                if on_startup:
                    result = conn.execute(
                        text("""
                            UPDATE winners
                            SET refinement_status = 'pending'
                            WHERE refinement_status = 'in_progress'
                            RETURNING id
                        """)
                    )
                else:
                    result = conn.execute(
                        text("""
                            UPDATE winners
                            SET refinement_status = 'pending'
                            WHERE refinement_status = 'in_progress'
                            AND refinement_claimed_at < NOW() - INTERVAL '4 hours'
                            RETURNING id
                        """)
                    )
                reset_count = len(result.fetchall())
                conn.commit()
                if reset_count > 0:
                    log.info(
                        "stale_refinements_reset",
                        count=reset_count,
                        on_startup=on_startup,
                    )
                return reset_count
        except Exception as e:
            log.warning("stale_refinement_reset_failed", error=str(e))
            return 0

    # ========== V3.5: Auto-Robustness Mode Switching ==========

    def check_unvalidated_winners(self) -> int:
        """Count winners without robustness validation."""
        try:
            from src.config import get_settings
            from sqlalchemy import create_engine, text

            settings = get_settings()
            engine = create_engine(settings.database_url)
            with engine.connect() as conn:
                result = conn.execute(
                    text("""
                    SELECT COUNT(*) FROM winners 
                    WHERE robustness_validated = FALSE 
                    AND created_at > NOW() - INTERVAL '7 days'
                """)
                )
                return result.scalar() or 0
        except Exception as e:
            log.warning("failed_to_check_unvalidated_winners", error=str(e))
            return 0

    def auto_adjust_mode(self):
        """Automatically switch between discovery and refinement modes."""
        if not self.auto_robustness:
            return

        # Only check periodically
        if time.time() - self.last_robustness_check < self.robustness_check_interval:
            return

        self.last_robustness_check = time.time()
        unvalidated = self.check_unvalidated_winners()

        if unvalidated >= self.unvalidated_threshold:
            if self.current_mode != "refinement":
                log.info(
                    "auto_switching_to_refinement",
                    unvalidated_winners=unvalidated,
                    threshold=self.unvalidated_threshold,
                )
                # Keep 2 discovery workers, rest on refinement
                self.target_discovery = min(2, self.n_workers)
                self.target_refinement = self.n_workers - self.target_discovery
                self.current_mode = "refinement"
                self._save_mode_file()
                self._rebalance_workers()
        else:
            if self.current_mode != "discovery":
                log.info("auto_switching_to_discovery", unvalidated_winners=unvalidated)
                self.target_discovery = self.n_workers
                self.target_refinement = 0
                self.current_mode = "discovery"
                self._save_mode_file()
                self._rebalance_workers()

    def _save_mode_file(self):
        """Save current mode to file for external visibility."""
        from datetime import datetime

        MODE_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(MODE_FILE, "w") as f:
            json.dump(
                {
                    "mode": self.current_mode,
                    "discovery_workers": self.target_discovery,
                    "refinement_workers": self.target_refinement,
                    "auto_robustness": self.auto_robustness,
                    "updated_at": datetime.now().isoformat(),
                },
                f,
                indent=2,
            )

    def _rebalance_workers(self):
        """Rebalance workers after mode change."""
        # Adjust discovery workers
        self._adjust_workers(
            self.discovery_workers,
            self.target_discovery,
            self._spawn_discovery_worker,
            "discovery",
        )
        # Adjust refinement workers
        self._adjust_workers(
            self.refinement_workers,
            self.target_refinement,
            self._spawn_refinement_worker,
            "refinement",
        )


def main():
    """Main entry point for the coordinator."""
    parser = argparse.ArgumentParser(
        description="Ralph Trades V3.10.0 Parallel Worker Coordinator with Mode Switching"
    )
    parser.add_argument(
        "--workers",
        "-w",
        type=int,
        default=None,
        help="Number of parallel workers (default: from config or 16)",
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
        "ralph_coordinator_v3.10.0",
        workers=n_workers,
        tiered_eval=settings.ralph_tiered_eval,
        loop_sleep_ms=settings.ralph_loop_sleep_ms,
        mode_file=str(MODE_FILE),
    )

    # V3.10: Preload all instruments BEFORE spawning workers
    # This uses fork's copy-on-write (COW) to share memory across all workers
    # Workers will inherit the pre-populated DataLoader._global_cache
    log.info("preloading_data_before_fork", note="workers will inherit via COW")
    try:
        data_loader = DataLoader(preload=True)
        cache_stats = DataLoader.get_cache_stats()
        log.info(
            "preload_complete_ready_to_fork",
            instruments=cache_stats["instruments_cached"],
            memory_mb=cache_stats["memory_mb"],
        )
    except Exception as e:
        log.warning("preload_failed_continuing_without", error=str(e))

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
