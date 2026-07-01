"""
V5.1.4: One-time migration to prune bloated optimizer_state pickles.

Run with engine STOPPED to avoid race conditions:
    ssh ralph-discovery "systemctl --user stop ralph-engine"
    ssh ralph-discovery "cd ~/live/ralph-trades-v3/engine && .venv/bin/python ../scripts/prune_optimizer_states.py"
    ssh ralph-discovery "systemctl --user start ralph-engine"

Processes each row individually to avoid OOM on 252 MB+ pickles.
Rows that fail to deserialize are deleted (worker will rebuild from runs).
"""

import os
import sys
import pickle

import psycopg2

# Target: keep best 20% + most recent 80% up to 100 total
PRUNE_THRESHOLD = 100


def prune_pickle(state_bytes: bytes) -> bytes:
    """Deserialize, prune Xi/yi, rebuild optimizer, re-serialize."""
    from skopt import Optimizer
    from skopt.space import Real, Integer, Categorical

    state = pickle.loads(state_bytes)
    optimizer = state["optimizer"]

    if not hasattr(optimizer, "Xi") or not optimizer.Xi:
        return state_bytes

    n_points = len(optimizer.Xi)
    if n_points <= PRUNE_THRESHOLD:
        return state_bytes

    Xi = list(optimizer.Xi)
    yi = list(optimizer.yi)

    # Keep top 20% by score (yi negated — lower is better)
    n_best = max(1, PRUNE_THRESHOLD // 5)
    n_recent = PRUNE_THRESHOLD - n_best

    score_order = sorted(range(n_points), key=lambda i: yi[i])
    best_indices = set(score_order[:n_best])

    recent_candidates = [i for i in range(n_points - 1, -1, -1) if i not in best_indices]
    recent_indices = set(recent_candidates[:n_recent])

    keep_indices = sorted(best_indices | recent_indices)
    Xi_pruned = [Xi[i] for i in keep_indices]
    yi_pruned = [yi[i] for i in keep_indices]

    # Detect acquisition function from saved optimizer
    acq_func = getattr(optimizer, "acq_func", "EI")
    acq_func_kwargs = getattr(optimizer, "acq_func_kwargs", None)

    new_optimizer = Optimizer(
        dimensions=optimizer.space.dimensions,
        base_estimator="GP",
        acq_func=acq_func,
        acq_func_kwargs=acq_func_kwargs,
        n_initial_points=0,
        random_state=42,
    )
    new_optimizer.tell(Xi_pruned, yi_pruned)

    state["optimizer"] = new_optimizer
    return pickle.dumps(state)


def main():
    db_url = os.environ.get("DATABASE_URL", "postgresql://ralph:ralph@localhost:5432/ralph")

    # Parse connection params from URL
    # Format: postgresql://user:pass@host:port/dbname
    parts = db_url.replace("postgresql://", "").split("@")
    user_pass = parts[0].split(":")
    host_port_db = parts[1].split("/")
    host_port = host_port_db[0].split(":")

    conn = psycopg2.connect(
        host=host_port[0],
        port=int(host_port[1]) if len(host_port) > 1 else 5432,
        user=user_pass[0],
        password=user_pass[1],
        dbname=host_port_db[1],
    )
    conn.autocommit = False
    cur = conn.cursor()

    # Get all rows with their pickle sizes
    cur.execute("""
        SELECT id, strategy_type_id, instrument_id, mode, observation_count,
               length(model_pickle) as pickle_bytes
        FROM optimizer_state
        WHERE model_pickle IS NOT NULL
        ORDER BY length(model_pickle) DESC
    """)
    rows = cur.fetchall()

    print(f"Found {len(rows)} optimizer states to process")

    total_before = 0
    total_after = 0
    pruned = 0
    deleted = 0
    skipped = 0

    for row_id, strat, inst, mode, obs_count, pickle_bytes in rows:
        pickle_mb = (pickle_bytes or 0) / (1024 * 1024)
        total_before += pickle_bytes or 0

        if pickle_bytes and pickle_bytes < 5 * 1024 * 1024:  # Skip under 5 MB
            total_after += pickle_bytes
            skipped += 1
            continue

        print(f"  Processing id={row_id} {strat}/{inst}/{mode} obs={obs_count} size={pickle_mb:.1f} MB ... ", end="", flush=True)

        try:
            # Fetch the actual pickle
            cur.execute("SELECT model_pickle FROM optimizer_state WHERE id = %s", (row_id,))
            (pickle_data,) = cur.fetchone()

            if pickle_data is None:
                print("NULL pickle, skipping")
                skipped += 1
                continue

            # Convert memoryview to bytes if needed
            if isinstance(pickle_data, memoryview):
                pickle_data = bytes(pickle_data)

            new_pickle = prune_pickle(pickle_data)
            new_size = len(new_pickle)
            total_after += new_size

            cur.execute(
                "UPDATE optimizer_state SET model_pickle = %s WHERE id = %s",
                (psycopg2.Binary(new_pickle), row_id),
            )
            conn.commit()

            new_mb = new_size / (1024 * 1024)
            print(f"pruned {pickle_mb:.1f} MB -> {new_mb:.1f} MB ({(1 - new_mb/pickle_mb)*100:.0f}% reduction)")
            pruned += 1

        except Exception as e:
            conn.rollback()
            print(f"FAILED: {e}")
            # Delete corrupt/unloadable rows — worker will rebuild from runs
            try:
                cur.execute("DELETE FROM optimizer_state WHERE id = %s", (row_id,))
                conn.commit()
                print(f"    Deleted row id={row_id} (will rebuild from runs)")
                deleted += 1
            except Exception as e2:
                conn.rollback()
                print(f"    Failed to delete: {e2}")

    cur.close()
    conn.close()

    total_before_mb = total_before / (1024 * 1024)
    total_after_mb = total_after / (1024 * 1024)
    print(f"\nDone: {pruned} pruned, {deleted} deleted, {skipped} skipped (< 5 MB)")
    print(f"Total size: {total_before_mb:.0f} MB -> {total_after_mb:.0f} MB ({(1 - total_after_mb/total_before_mb)*100:.0f}% reduction)")


if __name__ == "__main__":
    main()
