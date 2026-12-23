PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS repo (
  id INTEGER PRIMARY KEY,
  full_name TEXT NOT NULL UNIQUE,
  enabled INTEGER NOT NULL DEFAULT 0,
  risk TEXT NOT NULL DEFAULT 'normal' CHECK (risk IN ('low','normal','high')),
  max_active INTEGER NOT NULL DEFAULT 2,
  default_branch TEXT NOT NULL,
  paused TEXT,
  priority INTEGER NOT NULL DEFAULT 50,
  main_sha TEXT,
  main_ci TEXT,
  config_json TEXT NOT NULL DEFAULT '{}',
  synced_at INTEGER
);

CREATE TABLE IF NOT EXISTS goal (
  id INTEGER PRIMARY KEY,
  repo_id INTEGER REFERENCES repo(id),
  source TEXT NOT NULL,
  prompt TEXT NOT NULL,
  spec_path TEXT,
  result TEXT,
  rounds INTEGER NOT NULL DEFAULT 0,
  ctx_json TEXT NOT NULL DEFAULT '{}',
  state TEXT NOT NULL CHECK (state IN ('specifying','active','testing','done','parked')),
  created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS job (
  id INTEGER PRIMARY KEY,
  goal_id INTEGER REFERENCES goal(id),
  repo_id INTEGER NOT NULL REFERENCES repo(id),
  issue_number INTEGER,
  pr_number INTEGER,
  head_sha TEXT,
  title TEXT NOT NULL,
  body TEXT NOT NULL DEFAULT '',
  acceptance_json TEXT NOT NULL DEFAULT '[]',
  files_json TEXT NOT NULL DEFAULT '[]',
  branch TEXT,
  base_sha TEXT,
  ctx_json TEXT NOT NULL DEFAULT '{}',
  risk TEXT NOT NULL CHECK (risk IN ('low','normal','high')),
  priority INTEGER NOT NULL DEFAULT 50,
  state TEXT NOT NULL CHECK (state IN
    ('ready','building','verifying','reviewing','fixing','merging',
     'waiting','needs_decision','parked','done')),
  wait_reason TEXT,
  wake_at INTEGER,
  fix_rounds INTEGER NOT NULL DEFAULT 0,
  state_since INTEGER NOT NULL,
  UNIQUE (repo_id, issue_number)
);

CREATE TABLE IF NOT EXISTS job_dep (
  job_id INTEGER NOT NULL REFERENCES job(id),
  needs_job_id INTEGER NOT NULL REFERENCES job(id),
  PRIMARY KEY (job_id, needs_job_id)
);

CREATE TABLE IF NOT EXISTS attempt (
  id INTEGER PRIMARY KEY,
  job_id INTEGER REFERENCES job(id),
  goal_id INTEGER REFERENCES goal(id),
  role TEXT NOT NULL,
  provider TEXT NOT NULL,
  model TEXT NOT NULL,
  host TEXT NOT NULL,
  pid INTEGER,
  state TEXT NOT NULL CHECK (state IN ('starting','running','succeeded','failed','killed','lost')),
  fence INTEGER NOT NULL,
  lease_until INTEGER NOT NULL,
  first_event_at INTEGER,
  last_event_at INTEGER,
  input_tokens INTEGER NOT NULL DEFAULT 0,
  cached_tokens INTEGER NOT NULL DEFAULT 0,
  output_tokens INTEGER NOT NULL DEFAULT 0,
  error_class TEXT,
  result_json TEXT,
  log_path TEXT,
  started_at INTEGER NOT NULL,
  ended_at INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS one_live_attempt ON attempt(job_id)
  WHERE job_id IS NOT NULL AND state IN ('starting','running');
CREATE UNIQUE INDEX IF NOT EXISTS one_live_goal_attempt ON attempt(goal_id)
  WHERE goal_id IS NOT NULL AND state IN ('starting','running');

CREATE TABLE IF NOT EXISTS review (
  job_id INTEGER NOT NULL REFERENCES job(id),
  head_sha TEXT NOT NULL,
  base_sha TEXT NOT NULL,
  verdict TEXT NOT NULL CHECK (verdict IN ('pass','changes','error')),
  findings_json TEXT NOT NULL,
  attempt_id INTEGER NOT NULL REFERENCES attempt(id),
  PRIMARY KEY (job_id, head_sha)
);

CREATE TABLE IF NOT EXISTS policy_rule (
  id INTEGER PRIMARY KEY,
  category TEXT NOT NULL,
  repo_id INTEGER REFERENCES repo(id),
  match_json TEXT NOT NULL DEFAULT '{}',
  action TEXT NOT NULL CHECK (action IN ('decide','ask')),
  guidance TEXT NOT NULL,
  created_by TEXT NOT NULL,
  source_text TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('active','suspended','removed')),
  created_at INTEGER NOT NULL,
  used_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS decision (
  id INTEGER PRIMARY KEY,
  job_id INTEGER REFERENCES job(id),
  goal_id INTEGER REFERENCES goal(id),
  repo_id INTEGER REFERENCES repo(id),
  category TEXT NOT NULL,
  facts_json TEXT NOT NULL,
  rule_id INTEGER REFERENCES policy_rule(id),
  question TEXT NOT NULL,
  options_json TEXT NOT NULL,
  recommended TEXT NOT NULL,
  decided_by TEXT,
  answer TEXT,
  reason TEXT,
  asked_at INTEGER NOT NULL,
  delivered_at INTEGER,
  answered_at INTEGER
);

CREATE TABLE IF NOT EXISTS provider (
  name TEXT PRIMARY KEY,
  auth_mode TEXT NOT NULL CHECK (auth_mode IN ('plan','api')),
  breaker TEXT NOT NULL DEFAULT 'closed' CHECK (breaker IN ('closed','open','half_open')),
  open_until INTEGER,
  max_workers INTEGER NOT NULL,
  daily_token_cap INTEGER NOT NULL
);

-- One row for each paid API call: its worst case until the real cost is known.
CREATE TABLE IF NOT EXISTS api_spend (
  attempt_id INTEGER PRIMARY KEY REFERENCES attempt(id),
  at INTEGER NOT NULL,
  usd REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS event (
  id INTEGER PRIMARY KEY,
  at INTEGER NOT NULL,
  job_id INTEGER,
  attempt_id INTEGER,
  kind TEXT NOT NULL,
  data_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY,
  idem_key TEXT NOT NULL UNIQUE,
  target TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  tries INTEGER NOT NULL DEFAULT 0,
  next_try_at INTEGER NOT NULL,
  confirmed_at INTEGER
);

CREATE INDEX IF NOT EXISTS event_job ON event(job_id, id);
CREATE INDEX IF NOT EXISTS event_kind ON event(kind, at);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
