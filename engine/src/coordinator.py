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
import platform
import signal
import sys
import time
from multiprocessing import Process, Event
from pathlib import Path
from typing import List, Optional, Dict, Any

import structlog

# Add parent to path for imports
sys.path.insert(0, str(Path(__file__).parent.parent))

from src.thread_budget import (
    apply_thread_budget,
    budget_oversubscribed,
    combined_slot_count,
)
from src.config import (
    get_settings,
    resolve_box_sizing,
    is_sizing_env_override,
    _read_cgroup_v2_memory_current,
)
from src.utils.logging import configure_logging

# Load-bearing: apply after Settings (so engine/.env RALPH_BLAS_THREADS is
# visible) and BEFORE DataLoader (pandas/numpy/OpenBLAS). Fork children inherit
# an already-initialized BLAS pool; setting env after fork is too late.
apply_thread_budget(get_settings().ralph_blas_threads)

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
        # V5.1: Separate eval and PA discovery worker pools
        self.eval_workers: List[Process] = []
        self.pa_workers: List[Process] = []
        self.shutdown_event = Event()
        self.settings = get_settings()
        self.current_mode = "discovery"
        # V5.1: Per-mode worker targets
        self.target_eval = self.settings.ralph_eval_workers
        self.target_pa = self.settings.ralph_pa_workers
        self.target_discovery = n_workers  # Legacy, kept for backward compat
        self.target_refinement = 0

        # V3.5: Auto-robustness mode switching
        self.auto_robustness = True
        self.robustness_check_interval = 60  # seconds
        self.unvalidated_threshold = 5  # Switch to refinement when N winners pending
        self.last_robustness_check = time.time()

        # V5.1.3: Memory-aware scaling state
        self._memory_budget_bytes = int(self.settings.ralph_memory_budget_gb * 1024 * 1024 * 1024)
        self._high_watermark = self.settings.ralph_memory_high_watermark
        self._low_watermark = self.settings.ralph_memory_low_watermark
        self._low_watermark_sustained = 0  # consecutive checks below low watermark
        self._is_linux = platform.system() == "Linux"

    def read_mode_file(self) -> Dict[str, Any]:
        """Read the mode configuration file. V5.1: Supports eval/PA worker allocation."""
        try:
            if MODE_FILE.exists():
                with open(MODE_FILE, "r") as f:
                    return json.load(f)
        except Exception as e:
            log.warning("mode_file_read_error", error=str(e))

        # V5.1: Default mode with eval/PA split
        return {
            "eval_workers": self.settings.ralph_eval_workers,
            "pa_workers": self.settings.ralph_pa_workers,
            "refinement_workers": 0,
        }

    def _effective_worker_target(self, field: str, mode_key: str, mode_config: dict) -> int:
        """Resolve a worker-pool target with #1002 precedence: an explicit env override
        wins over a persisted mode.json count; otherwise mode.json (the live control
        surface) wins, falling back to the box-derived settings default."""
        if is_sizing_env_override(field):
            return getattr(self.settings, field)
        return mode_config.get(mode_key, getattr(self.settings, field))

    def start(self):
        """Spawn initial workers based on mode file. V5.1: Eval/PA split."""
        mode_config = self.read_mode_file()
        self.target_eval = self._effective_worker_target("ralph_eval_workers", "eval_workers", mode_config)
        self.target_pa = self._effective_worker_target("ralph_pa_workers", "pa_workers", mode_config)
        self.target_refinement = mode_config.get("refinement_workers", 0)
        # Legacy compat
        self.target_discovery = self.target_eval + self.target_pa
        self.auto_robustness = mode_config.get("auto_robustness", True)

        log.info(
            "coordinator_starting_v51",
            eval_workers=self.target_eval,
            pa_workers=self.target_pa,
            refinement_workers=self.target_refinement,
            pid=os.getpid(),
        )

        # V4.0.3: Reset any orphaned in_progress refinement records from previous run
        self._reset_stale_refinements(on_startup=True)

        # V5.1.3: Clean up stale optimizer states on startup
        self._cleanup_optimizer_states(on_startup=True)

        # V5.1: Spawn eval discovery workers
        for i in range(self.target_eval):
            self._spawn_eval_worker(i)

        # V5.1: Spawn PA discovery workers
        for i in range(self.target_pa):
            self._spawn_pa_worker(i)

        # Spawn refinement workers if configured
        for i in range(self.target_refinement):
            self._spawn_refinement_worker(i)

        log.info(
            "all_workers_started",
            eval=len(self.eval_workers),
            pa=len(self.pa_workers),
            refinement=len(self.refinement_workers),
        )

    def _spawn_eval_worker(self, worker_id: int):
        """V5.1: Spawn a single eval discovery worker."""
        p = Process(
            target=self._run_mode_worker,
            args=(worker_id, "eval", self.shutdown_event),
            name=f"ralph-eval-{worker_id}",
            daemon=False,
        )
        p.start()
        self.eval_workers.append(p)
        log.info("eval_worker_started", worker_id=worker_id, pid=p.pid)
        time.sleep(self.settings.ralph_worker_spawn_delay)

    def _spawn_pa_worker(self, worker_id: int):
        """V5.1: Spawn a single PA discovery worker."""
        p = Process(
            target=self._run_mode_worker,
            args=(worker_id, "pa", self.shutdown_event),
            name=f"ralph-pa-{worker_id}",
            daemon=False,
        )
        p.start()
        self.pa_workers.append(p)
        log.info("pa_worker_started", worker_id=worker_id, pid=p.pid)
        time.sleep(self.settings.ralph_worker_spawn_delay)

    def _spawn_discovery_worker(self, worker_id: int):
        """Legacy spawn — redirects to eval worker for backward compat."""
        self._spawn_eval_worker(worker_id)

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
        time.sleep(self.settings.ralph_worker_spawn_delay)

    @staticmethod
    def _run_mode_worker(worker_id: int, mode: str, shutdown_event: Event):
        """V5.1: Entry point for mode-specific discovery worker process."""
        apply_thread_budget()
        import asyncio

        # Reset inherited signal handlers from coordinator — workers must NOT
        # call coordinator.stop() on SIGTERM (which sets the shared shutdown_event,
        # killing ALL workers). Instead, workers use default SIGTERM (immediate exit).
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        signal.signal(signal.SIGTERM, signal.SIG_DFL)

        configure_logging()
        log = structlog.get_logger()
        log.info("mode_worker_initializing", worker_id=worker_id, mode=mode, pid=os.getpid())

        try:
            from src.main import RalphEngine

            engine = RalphEngine(mode=mode)
            engine.worker_id = worker_id
            engine.shutdown_event = shutdown_event

            log.info("mode_worker_running", worker_id=worker_id, mode=mode)
            asyncio.run(engine.run_loop())

        except Exception as e:
            log.error("mode_worker_crashed", worker_id=worker_id, mode=mode, error=str(e))
            raise
        finally:
            log.info("mode_worker_exiting", worker_id=worker_id, mode=mode)

    @staticmethod
    def _run_discovery_worker(worker_id: int, shutdown_event: Event):
        """Legacy entry point — defaults to eval mode."""
        WorkerCoordinator._run_mode_worker(worker_id, "eval", shutdown_event)

    @staticmethod
    def _run_refinement_worker(worker_id: int, shutdown_event: Event):
        """Entry point for refinement worker process."""
        apply_thread_budget()
        import asyncio

        # Reset inherited signal handlers (same reason as _run_mode_worker)
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        signal.signal(signal.SIGTERM, signal.SIG_DFL)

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
        """Check mode file and adjust worker counts if needed. V5.1: Eval/PA/Refinement pools."""
        mode_config = self.read_mode_file()
        new_eval = self._effective_worker_target("ralph_eval_workers", "eval_workers", mode_config)
        new_pa = self._effective_worker_target("ralph_pa_workers", "pa_workers", mode_config)
        new_refinement = mode_config.get("refinement_workers", 0)

        self.auto_robustness = mode_config.get("auto_robustness", True)

        # Check if config changed
        config_changed = (
            new_eval != self.target_eval
            or new_pa != self.target_pa
            or new_refinement != self.target_refinement
        )

        if config_changed:
            log.info(
                "worker_config_change_detected",
                old_eval=self.target_eval,
                new_eval=new_eval,
                old_pa=self.target_pa,
                new_pa=new_pa,
                old_refinement=self.target_refinement,
                new_refinement=new_refinement,
            )
            self.target_eval = new_eval
            self.target_pa = new_pa
            self.target_refinement = new_refinement
            self.target_discovery = new_eval + new_pa

        # Check alive counts to recover from crashes
        alive_eval = sum(1 for p in self.eval_workers if p.is_alive())
        alive_pa = sum(1 for p in self.pa_workers if p.is_alive())
        alive_refinement = sum(1 for p in self.refinement_workers if p.is_alive())

        needs_adjustment = (
            config_changed
            or alive_eval != self.target_eval
            or alive_pa != self.target_pa
            or alive_refinement != self.target_refinement
        )

        if not needs_adjustment:
            return

        if not config_changed and (
            alive_eval != self.target_eval
            or alive_pa != self.target_pa
            or alive_refinement != self.target_refinement
        ):
            log.warning(
                "dead_workers_detected_respawning",
                eval_alive=alive_eval,
                eval_target=self.target_eval,
                pa_alive=alive_pa,
                pa_target=self.target_pa,
                refinement_alive=alive_refinement,
                refinement_target=self.target_refinement,
            )

        # Adjust eval workers
        self._adjust_workers(
            self.eval_workers,
            self.target_eval,
            self._spawn_eval_worker,
            "eval",
        )

        # Adjust PA workers
        self._adjust_workers(
            self.pa_workers,
            self.target_pa,
            self._spawn_pa_worker,
            "pa",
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
            # Need to spawn more — track count before spawning so we can
            # capture the newly appended processes from worker_list
            pre_spawn_count = len(worker_list)
            for i in range(target_count - current_count):
                spawn_func(current_count + i)
            # Capture newly spawned workers (spawn_func appends to worker_list)
            newly_spawned = worker_list[pre_spawn_count:]
            log.info(
                f"{worker_type}_workers_spawned",
                added=target_count - current_count,
                new_pids=[p.pid for p in newly_spawned],
            )
            # Rebuild list: surviving old workers + newly spawned
            worker_list.clear()
            worker_list.extend([p for p in alive_workers if p.is_alive()])
            worker_list.extend(newly_spawned)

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
            # Rebuild list with remaining alive workers
            worker_list.clear()
            worker_list.extend([p for p in alive_workers if p.is_alive()])

        else:
            # Count matches target — just prune dead workers
            worker_list.clear()
            worker_list.extend(alive_workers)

    @property
    def all_workers(self) -> List[Process]:
        """Get all workers (eval + PA + legacy discovery + refinement)."""
        return self.eval_workers + self.pa_workers + self.discovery_workers + self.refinement_workers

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
        last_maintenance = time.time()
        last_memory_check = time.time()
        mode_check_interval = 10  # Check mode file every 10 seconds
        stale_check_interval = 1800  # Check for stale refinements every 30 minutes
        maintenance_interval = 600  # V5.1.3: Run maintenance every 10 minutes
        memory_check_interval = 60  # V5.1.3: Check memory pressure every 60 seconds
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

                # V5.1.3: Periodic maintenance (optimizer state cleanup)
                if time.time() - last_maintenance >= maintenance_interval:
                    self._cleanup_optimizer_states(on_startup=False)
                    last_maintenance = time.time()

                # V5.1.3: Memory-aware worker scaling
                if time.time() - last_memory_check >= memory_check_interval:
                    self._check_memory_pressure()
                    last_memory_check = time.time()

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
                            AND refinement_claimed_at < NOW() - INTERVAL '2 hours'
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

    # ========== V5.1.3: Self-Maintenance ==========

    def _cleanup_optimizer_states(self, on_startup: bool = False) -> int:
        """Clean up stale optimizer states from database.

        On startup: deletes ALL empty states (observation_count=0).
        Periodic: deletes empty states older than 1 hour.

        Returns number of records deleted.
        """
        try:
            from sqlalchemy import create_engine, text

            settings = get_settings()
            engine = create_engine(settings.database_url)
            with engine.connect() as conn:
                if on_startup:
                    result = conn.execute(
                        text("""
                            DELETE FROM optimizer_state
                            WHERE observation_count = 0
                            RETURNING id
                        """)
                    )
                else:
                    result = conn.execute(
                        text("""
                            DELETE FROM optimizer_state
                            WHERE observation_count = 0
                            AND last_updated < NOW() - INTERVAL '1 hour'
                            RETURNING id
                        """)
                    )
                deleted = len(result.fetchall())
                conn.commit()
                if deleted > 0:
                    log.info(
                        "optimizer_states_cleaned",
                        deleted=deleted,
                        on_startup=on_startup,
                    )
                return deleted
        except Exception as e:
            log.warning("optimizer_state_cleanup_failed", error=str(e))
            return 0

    # V5.1.3: Cgroup memory path for the engine service
    _CGROUP_MEMORY_PATH = "/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice/ralph-engine.service/memory.current"

    def _get_total_worker_rss_bytes(self) -> int:
        """Get actual memory usage for the engine service cgroup in bytes.

        Uses cgroup memory.current (the authoritative source that the OOM killer uses).
        This correctly accounts for shared COW pages across forked workers, unlike
        summing per-process VmRSS which double-counts shared pages.

        #1031: resolve the cgroup path UID-agnostically via #1002's /proc/self/cgroup
        walk (config._read_cgroup_v2_memory_current) so the reader works whether the
        engine runs as root (user@0) or a normal user (user@1000). Falls back to the
        legacy hardcoded UID-1000 path.

        Returns 0 on non-Linux or errors.
        """
        if not self._is_linux:
            return 0

        b, _src = _read_cgroup_v2_memory_current()
        if b > 0:
            return b

        # Legacy fallback — the pre-#1031 hardcoded UID-1000 engine-service path.
        try:
            with open(self._CGROUP_MEMORY_PATH) as f:
                return int(f.read().strip())
        except (FileNotFoundError, PermissionError, ValueError):
            return 0

    def _check_memory_pressure(self):
        """V5.1.3: Memory-aware worker scaling.

        If total worker RSS exceeds high watermark, terminate youngest worker.
        If below low watermark for 5+ consecutive checks, spawn a new worker
        (up to configured max).
        """
        if not self._is_linux:
            return

        rss_bytes = self._get_total_worker_rss_bytes()
        if rss_bytes == 0:
            return

        rss_gb = rss_bytes / (1024 ** 3)
        budget_gb = self._memory_budget_bytes / (1024 ** 3)
        usage_pct = rss_bytes / self._memory_budget_bytes

        # High watermark — shed load
        if usage_pct > self._high_watermark:
            # Find the largest pool to shed from (prefer PA since they use more memory)
            alive_pa = [p for p in self.pa_workers if p.is_alive()]
            alive_eval = [p for p in self.eval_workers if p.is_alive()]

            if len(alive_pa) > 1:
                victim = alive_pa[-1]
                victim_type = "pa"
                self.target_pa = max(1, self.target_pa - 1)
            elif len(alive_eval) > 1:
                victim = alive_eval[-1]
                victim_type = "eval"
                self.target_eval = max(1, self.target_eval - 1)
            else:
                log.warning("memory_pressure_but_minimum_workers", rss_gb=round(rss_gb, 1))
                return

            log.warning(
                "memory_pressure_shedding_worker",
                rss_gb=round(rss_gb, 1),
                budget_gb=round(budget_gb, 1),
                usage_pct=round(usage_pct * 100, 1),
                victim_pid=victim.pid,
                victim_type=victim_type,
                new_target_eval=self.target_eval,
                new_target_pa=self.target_pa,
            )
            victim.terminate()
            victim.join(timeout=10)
            if victim.is_alive():
                victim.kill()
            self._low_watermark_sustained = 0
            self.target_discovery = self.target_eval + self.target_pa
            # V5.1.4: Persist reduced target to mode.json so check_and_adjust_workers()
            # doesn't immediately respawn the shed worker on its next 10s poll.
            self._save_mode_file(requested_by="memory_pressure")
            return

        # Low watermark — can we add a worker?
        if usage_pct < self._low_watermark:
            self._low_watermark_sustained += 1
        else:
            self._low_watermark_sustained = 0

        # Require 5 consecutive checks below low watermark (5 minutes at 60s interval)
        if self._low_watermark_sustained >= 5:
            total_alive = sum(1 for p in self.all_workers if p.is_alive())
            max_workers = self.settings.ralph_workers
            if total_alive < max_workers:
                # Add to whichever pool is furthest below its default ratio
                eval_ratio = len([p for p in self.eval_workers if p.is_alive()]) / max(1, self.settings.ralph_eval_workers)
                pa_ratio = len([p for p in self.pa_workers if p.is_alive()]) / max(1, self.settings.ralph_pa_workers)

                if eval_ratio <= pa_ratio:
                    self.target_eval += 1
                    log.info(
                        "memory_headroom_adding_worker",
                        rss_gb=round(rss_gb, 1),
                        budget_gb=round(budget_gb, 1),
                        worker_type="eval",
                        new_target_eval=self.target_eval,
                    )
                else:
                    self.target_pa += 1
                    log.info(
                        "memory_headroom_adding_worker",
                        rss_gb=round(rss_gb, 1),
                        budget_gb=round(budget_gb, 1),
                        worker_type="pa",
                        new_target_pa=self.target_pa,
                    )
                self.target_discovery = self.target_eval + self.target_pa
                self._low_watermark_sustained = 0
                # V5.1.4: Persist increased target to mode.json
                self._save_mode_file(requested_by="memory_headroom")
        elif usage_pct >= self._low_watermark:
            # Log steady state periodically (every ~10 min based on call frequency)
            log.info(
                "memory_status",
                rss_gb=round(rss_gb, 1),
                budget_gb=round(budget_gb, 1),
                usage_pct=round(usage_pct * 100, 1),
                workers_alive=sum(1 for p in self.all_workers if p.is_alive()),
            )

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
        """V5.1: Auto-robustness mode switching respecting eval/PA/refinement pools.

        When auto_robustness is enabled and unvalidated winners exceed threshold,
        reallocate some discovery workers to refinement. Does NOT override manual
        dashboard allocations — only activates if refinement_workers is currently 0.
        """
        if not self.auto_robustness:
            return

        # Only check periodically
        if time.time() - self.last_robustness_check < self.robustness_check_interval:
            return

        self.last_robustness_check = time.time()

        # Don't auto-adjust if user already allocated refinement workers
        if self.target_refinement > 0:
            return

        unvalidated = self.check_unvalidated_winners()

        if unvalidated >= self.unvalidated_threshold:
            if self.current_mode != "refinement":
                # V5.1: Reduce each pool proportionally, give remainder to refinement
                total = self.target_eval + self.target_pa
                refinement_budget = max(4, total // 3)  # ~33% to refinement, min 4
                # Reduce PA first (more workers), then eval
                pa_reduce = min(self.target_pa - 1, refinement_budget)
                eval_reduce = min(self.target_eval - 1, refinement_budget - pa_reduce)
                new_eval = self.target_eval - eval_reduce
                new_pa = self.target_pa - pa_reduce
                new_refinement = eval_reduce + pa_reduce

                log.info(
                    "auto_switching_to_refinement_v51",
                    unvalidated_winners=unvalidated,
                    threshold=self.unvalidated_threshold,
                    eval=f"{self.target_eval}->{new_eval}",
                    pa=f"{self.target_pa}->{new_pa}",
                    refinement=f"0->{new_refinement}",
                )
                self.target_eval = new_eval
                self.target_pa = new_pa
                self.target_refinement = new_refinement
                self.target_discovery = new_eval + new_pa
                self.current_mode = "refinement"
                self._save_mode_file()

    def _save_mode_file(self, requested_by: str = "auto_robustness"):
        """Save current mode to file for external visibility. V5.1: eval/PA/refinement format."""
        from datetime import datetime

        MODE_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(MODE_FILE, "w") as f:
            json.dump(
                {
                    "eval_workers": self.target_eval,
                    "pa_workers": self.target_pa,
                    "refinement_workers": self.target_refinement,
                    "auto_robustness": self.auto_robustness,
                    "last_update": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                    "requested_by": requested_by,
                },
                f,
                indent=2,
            )

    def _rebalance_workers(self):
        """Rebalance workers after mode change. V5.1: Delegates to check_and_adjust_workers."""
        self.check_and_adjust_workers()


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
    settings = get_settings()
    applied = apply_thread_budget(settings.ralph_blas_threads)
    log.info(
        "thread_budget_applied",
        blas_threads=applied["blas_threads"],
        env=applied["env"],
    )
    # V5.2 (#1002): Derive box-aware defaults from the actual box resources.
    # Env worker overrides take precedence over persisted mode.json downstream; the
    # OOM-relevant memory budget always propagates because mode.json has no equivalent.
    _sizing = resolve_box_sizing(settings)
    settings.ralph_eval_workers = _sizing["ralph_eval_workers"]
    settings.ralph_pa_workers = _sizing["ralph_pa_workers"]
    settings.ralph_workers = _sizing["ralph_workers"]
    settings.ralph_memory_budget_gb = _sizing["ralph_memory_budget_gb"]
    log.info(
        "box_sizing_resolved",
        resolved_eval_workers=settings.ralph_eval_workers,
        resolved_pa_workers=settings.ralph_pa_workers,
        resolved_workers=settings.ralph_workers,
        resolved_memory_budget_gb=settings.ralph_memory_budget_gb,
        **_sizing["_meta"],
    )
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

    cpu_count = os.cpu_count() or 1
    slot_workers = n_workers
    if not args.single:
        try:
            mode_config = json.loads(MODE_FILE.read_text()) if MODE_FILE.exists() else {}
            slot_workers = max(
                n_workers,
                int(mode_config.get("eval_workers", settings.ralph_eval_workers))
                + int(mode_config.get("pa_workers", settings.ralph_pa_workers))
                + int(mode_config.get("refinement_workers", 0)),
            )
        except Exception:
            slot_workers = max(
                n_workers,
                settings.ralph_eval_workers + settings.ralph_pa_workers,
            )
    if budget_oversubscribed(cpu_count, slot_workers, applied["blas_threads"]):
        log.warning(
            "thread_budget_oversubscribed",
            cpu_count=cpu_count,
            workers=slot_workers,
            blas_threads=applied["blas_threads"],
            combined_slots=combined_slot_count(slot_workers, applied["blas_threads"]),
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
