-- migrate_add_winner_name.sql
-- Add 'name' column to winners table

ALTER TABLE winners ADD COLUMN IF NOT EXISTS name VARCHAR(255);
UPDATE winners SET name = 'Unknown Hero' WHERE name IS NULL;
