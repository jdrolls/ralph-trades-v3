import postgres from 'postgres';

const sql = postgres({
  host: '127.0.0.1',
  port: 5432,
  database: 'ralph',
  username: 'ralph',
  password: 'ralph',
});

async function resetDb() {
  console.log('Resetting database...');

  try {
    // 1. Create table if not exists
    await sql`
      CREATE TABLE IF NOT EXISTS global_stats (
        key VARCHAR PRIMARY KEY,
        value_int INTEGER,
        value_float FLOAT,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
      );
    `;
    console.log('Schema updated.');

    // 2. Truncate tables
    const tables = [
      'runs',
      'winners',
      'bandit_weights',
      'optimizer_state',
      'space_exhaustion',
      'regime_history',
      'global_stats'
    ];

    for (const table of tables) {
        try {
            await sql`TRUNCATE TABLE ${sql(table)} CASCADE`;
            console.log(`Truncated ${table}`);
        } catch (e) {
            console.log(`Could not truncate ${table} (maybe doesn't exist yet): ${e.message}`);
        }
    }

    // 3. Initialize Global Stat
    await sql`
      INSERT INTO global_stats (key, value_int) VALUES ('total_trials', 0)
      ON CONFLICT (key) DO UPDATE SET value_int = 0
    `;
    console.log('Initialized GlobalStat.');

  } catch (error) {
    console.error('Error:', error);
  } finally {
    await sql.end();
  }
}

resetDb();
