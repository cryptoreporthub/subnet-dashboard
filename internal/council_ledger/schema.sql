-- Council ledger v1 (PR-A). Applied via store.migrate; STRICT + WAL at connection level.

CREATE TABLE IF NOT EXISTS schema_migrations (
  version INTEGER NOT NULL PRIMARY KEY,
  applied_at TEXT NOT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS build_attempts (
  attempt_id TEXT NOT NULL PRIMARY KEY,
  pick_date_utc TEXT NOT NULL,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  outcome TEXT NOT NULL DEFAULT 'started' CHECK (
    outcome IN ('started', 'committed', 'data_hold', 'error', 'refused_terminal', 'cancelled')
  ),
  error TEXT,
  feed_source_raw TEXT,
  snapshot_status TEXT,
  snapshot_degraded INTEGER NOT NULL DEFAULT 0
) STRICT;

CREATE TABLE IF NOT EXISTS builds (
  build_id TEXT NOT NULL PRIMARY KEY,
  attempt_id TEXT NOT NULL UNIQUE REFERENCES build_attempts (attempt_id),
  pick_date_utc TEXT NOT NULL,
  as_of TEXT NOT NULL,
  started_at TEXT NOT NULL,
  feed_source_raw TEXT,
  tradable_volume_floor REAL,
  coverage_threshold REAL NOT NULL DEFAULT 0.8,
  horizon_hours INTEGER NOT NULL DEFAULT 24,
  code_sha TEXT,
  scorer_digest TEXT,
  candidate_source TEXT,
  price_reference_source TEXT,
  weights_version TEXT,
  weights_applied_json TEXT
) STRICT;

CREATE TABLE IF NOT EXISTS daily_decisions (
  pick_date_utc TEXT NOT NULL,
  seq INTEGER NOT NULL,
  decision_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (
    kind IN ('published_long', 'model_hold', 'data_hold', 'scheduler_hold', 'retraction')
  ),
  build_id TEXT REFERENCES builds (build_id),
  netuid INTEGER,
  row_kind TEXT,
  confidence_raw REAL,
  confidence_pre_audit REAL,
  confidence_post_audit REAL,
  confidence_components_json TEXT,
  publish_gate REAL,
  blockers_json TEXT,
  red_team_json TEXT,
  judge_display_json TEXT,
  retraction_reason TEXT,
  retracted_at TEXT,
  PRIMARY KEY (pick_date_utc, seq),
  UNIQUE (decision_id)
) STRICT;

CREATE UNIQUE INDEX IF NOT EXISTS uq_daily_decision_terminal ON daily_decisions (pick_date_utc)
WHERE kind IN ('published_long', 'model_hold') AND retracted_at IS NULL;

-- extras only; derived fields live in daily_decisions columns
CREATE TABLE IF NOT EXISTS decision_display_blobs (
  pick_date_utc TEXT NOT NULL,
  seq INTEGER NOT NULL,
  payload_json TEXT NOT NULL CHECK (json_valid(payload_json)),
  PRIMARY KEY (pick_date_utc, seq),
  FOREIGN KEY (pick_date_utc, seq) REFERENCES daily_decisions (pick_date_utc, seq)
) STRICT;

CREATE TABLE IF NOT EXISTS predictions (
  prediction_id TEXT NOT NULL PRIMARY KEY,
  pick_date_utc TEXT NOT NULL,
  decision_seq INTEGER NOT NULL,
  netuid INTEGER NOT NULL CHECK (netuid > 0),
  kind TEXT NOT NULL,
  horizon_type TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('pending', 'resolved')),
  row_kind TEXT NOT NULL,
  horizon_days INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  retracted_at TEXT,
  FOREIGN KEY (pick_date_utc, decision_seq) REFERENCES daily_decisions (pick_date_utc, seq)
) STRICT;

CREATE UNIQUE INDEX IF NOT EXISTS uq_pred_day_primary ON predictions (pick_date_utc)
WHERE kind = 'primary' AND horizon_type = 'day' AND retracted_at IS NULL;

CREATE UNIQUE INDEX IF NOT EXISTS uq_pred_pending_nonday ON predictions (netuid, horizon_type, kind)
WHERE status = 'pending' AND horizon_type != 'day';

CREATE TABLE IF NOT EXISTS scored_rows (
  build_id TEXT NOT NULL REFERENCES builds (build_id),
  netuid INTEGER NOT NULL CHECK (netuid > 0),
  is_tradable INTEGER NOT NULL DEFAULT 1,
  expert_hype REAL,
  expert_flow REAL,
  expert_technical REAL,
  expert_social REAL,
  value_boost REAL,
  flow_boost REAL,
  size_tilt REAL,
  memory_adj REAL,
  pump_overlay_delta REAL,
  recovery_adj REAL,
  total_score REAL,
  net_direction TEXT,
  price_age_s REAL,
  volume_24h REAL,
  PRIMARY KEY (build_id, netuid)
) STRICT;

CREATE TABLE IF NOT EXISTS scored_row_inputs (
  build_id TEXT NOT NULL REFERENCES builds (build_id),
  netuid INTEGER NOT NULL,
  inputs_blob BLOB NOT NULL,
  PRIMARY KEY (build_id, netuid)
) STRICT;

CREATE TABLE IF NOT EXISTS scored_row_signals (
  build_id TEXT NOT NULL REFERENCES builds (build_id),
  netuid INTEGER NOT NULL,
  signal TEXT NOT NULL,
  impact REAL NOT NULL,
  PRIMARY KEY (build_id, netuid, signal)
) STRICT;

CREATE TABLE IF NOT EXISTS daily_outcomes (
  build_id TEXT NOT NULL REFERENCES builds (build_id),
  netuid INTEGER NOT NULL,
  horizon_days INTEGER NOT NULL,
  rule_version INTEGER NOT NULL,
  pick_date_utc TEXT NOT NULL,
  row_kind TEXT NOT NULL,
  entry_price REAL,
  entry_at TEXT,
  entry_source TEXT,
  entry_lag_s REAL,
  exit_price REAL,
  exit_at TEXT,
  exit_source TEXT,
  return_pct REAL,
  universe_median_low REAL,
  universe_median_high REAL,
  universe_median_return_all REAL,
  excess_return_low REAL,
  excess_return_high REAL,
  grade_status TEXT NOT NULL CHECK (
    grade_status IN ('hit', 'miss', 'undetermined', 'ungradeable')
  ),
  raw_up INTEGER,
  gradeable INTEGER NOT NULL DEFAULT 1,
  ungradeable_reason TEXT,
  PRIMARY KEY (build_id, netuid, horizon_days, rule_version)
) STRICT;

CREATE INDEX IF NOT EXISTS idx_daily_outcomes_pick_date ON daily_outcomes (pick_date_utc);

CREATE TABLE IF NOT EXISTS expert_ic (
  build_id TEXT NOT NULL REFERENCES builds (build_id),
  expert TEXT NOT NULL,
  horizon_days INTEGER NOT NULL,
  ic REAL NOT NULL,
  n INTEGER NOT NULL,
  PRIMARY KEY (build_id, expert, horizon_days)
) STRICT;

CREATE TABLE IF NOT EXISTS outbox_events (
  event_id TEXT NOT NULL PRIMARY KEY,
  pick_date_utc TEXT NOT NULL,
  kind TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  created_at TEXT NOT NULL,
  done_at TEXT,
  last_error TEXT
) STRICT;
