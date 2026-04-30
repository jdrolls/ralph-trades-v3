-- Add balance tracking columns to prop_farm_accounts
-- balance_updated_at: when current_balance was last manually updated
-- high_water_mark: highest balance recorded (auto-updated on PATCH /balance)

ALTER TABLE prop_farm_accounts
  ADD COLUMN IF NOT EXISTS balance_updated_at TIMESTAMP,
  ADD COLUMN IF NOT EXISTS high_water_mark DECIMAL(12,2);
