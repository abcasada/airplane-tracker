-- Alerts for FAA-filed flights not yet on ADS-B (PLAN.md §10.1c). `filed_key` is the SWIM
-- flight an episode is about (set for live episodes of aircraft flying a filed plan too);
-- `adsb_seen_at` is when a live aircraft was first part of the episode (NULL: filed only).
ALTER TABLE alerts ADD COLUMN filed_key TEXT;
ALTER TABLE alerts ADD COLUMN adsb_seen_at REAL;
UPDATE alerts SET adsb_seen_at = started_at;
