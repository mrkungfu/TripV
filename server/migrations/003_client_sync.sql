-- Web client sync: lossless place round-trips, and a stable client_id on every item.

ALTER TABLE trip_places ADD COLUMN extra_json TEXT NOT NULL DEFAULT '{}';

-- Items saved without an id get the default the viewer already shows for them (L1, S1, E1, ...
-- by position), so the next full-config save matches these rows instead of replacing them.
UPDATE trip_legs SET client_id = r.cid
FROM (SELECT id, 'L' || ROW_NUMBER() OVER (PARTITION BY trip_id ORDER BY sort_order, dep_at) AS cid FROM trip_legs) AS r
WHERE r.id = trip_legs.id AND trip_legs.client_id IS NULL
  AND NOT EXISTS (SELECT 1 FROM trip_legs x WHERE x.trip_id = trip_legs.trip_id AND x.client_id = r.cid);

UPDATE trip_stays SET client_id = r.cid
FROM (SELECT id, 'S' || ROW_NUMBER() OVER (PARTITION BY trip_id ORDER BY sort_order, check_in_at) AS cid FROM trip_stays) AS r
WHERE r.id = trip_stays.id AND trip_stays.client_id IS NULL
  AND NOT EXISTS (SELECT 1 FROM trip_stays x WHERE x.trip_id = trip_stays.trip_id AND x.client_id = r.cid);

UPDATE trip_events SET client_id = r.cid
FROM (SELECT id, 'E' || ROW_NUMBER() OVER (PARTITION BY trip_id ORDER BY sort_order, start_at) AS cid FROM trip_events) AS r
WHERE r.id = trip_events.id AND trip_events.client_id IS NULL
  AND NOT EXISTS (SELECT 1 FROM trip_events x WHERE x.trip_id = trip_events.trip_id AND x.client_id = r.cid);
