-- Canva Service DB schema (migration version 1).
-- Verbatim from PLAN_CANVA_AUTO_INVITE_v7.md section 5.1 Canva Service DB.
-- Tables, indexes, and constraints only -- no business logic (stock math,
-- scheduler, reconcile) lives here. See app/db/connection.py and
-- app/db/migrate.py for the access/migration layer.

-- ---------------------------------------------------------------------
-- accounts: login identity + cookie/session state. One account can own
-- many teams (owner_email is intentionally NOT unique -- see plan note).
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS accounts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  label TEXT NOT NULL,
  owner_email TEXT,
  owner_name TEXT,

  storage_state TEXT NOT NULL,            -- encrypted CANVA_SECRET_KEY
  session_meta TEXT,                      -- UA/locale/timezone/viewport/captured_at/ip
  cookie_hash TEXT,                       -- hash of current storage_state after rotation
  sheet_cookie_hash TEXT,                 -- hash of last raw cookie read from Sheet; kept separate from cookie_hash
  session_status TEXT NOT NULL DEFAULT 'none',
  health TEXT NOT NULL DEFAULT 'unknown', -- ok|session_expired|need_session|captcha|suspended|unknown
  health_note TEXT,
  last_keepalive_at TEXT,

  sheet_row INTEGER,
  sheet_synced_at TEXT,
  enabled INTEGER NOT NULL DEFAULT 1,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP,
  updated_at TEXT
);

-- ---------------------------------------------------------------------
-- teams: the sellable resource (Canva Team/Workspace). external_team_id
-- is the stable identity when P0 can read it; falls back to
-- (account_id, normalized_team_name) with identity_quality='fallback'
-- at the application layer (plan 5.1, prose -- no separate column needed,
-- callers encode fallback by leaving external_team_id NULL).
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS teams (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  account_id INTEGER NOT NULL REFERENCES accounts(id),

  external_team_id TEXT,                  -- stable Canva Team/Workspace/Org ID if P0 can read it
  team_name TEXT NOT NULL,
  plan_name TEXT,
  pool TEXT NOT NULL DEFAULT 'canva_default',

  capacity_detected INTEGER,
  capacity_override INTEGER,

  members_count INTEGER NOT NULL DEFAULT 0,
  pending_count INTEGER NOT NULL DEFAULT 0,
  members_snapshot TEXT,                  -- email/hash per policy
  pending_snapshot TEXT,

  profile_synced_at TEXT,
  sheet_enabled INTEGER NOT NULL DEFAULT 0, -- "Bật" column from Sheet
  ops_paused INTEGER NOT NULL DEFAULT 0,    -- emergency runtime flag from Admin UI; not synced to Sheet
  baseline_members_snapshot TEXT,           -- normalized member hashes at last enable-for-sale
  baseline_captured_at TEXT,
  health TEXT NOT NULL DEFAULT 'unknown',
  health_note TEXT,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP,
  updated_at TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_team_external
ON teams(external_team_id)
WHERE external_team_id IS NOT NULL;

-- ---------------------------------------------------------------------
-- member_allowlist: per-team allowlist of emails (hashed), from plan 5.1
-- (defined alongside teams, not one of the 8 tables the task named by
-- shorthand, but part of section 5.1 verbatim so included here).
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS member_allowlist (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  team_id INTEGER NOT NULL REFERENCES teams(id),
  email_key TEXT NOT NULL,                 -- HMAC/hash of normalized email, matched without storing plaintext
  note TEXT,
  enabled INTEGER NOT NULL DEFAULT 1,
  sheet_row INTEGER,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP,
  updated_at TEXT,
  UNIQUE(team_id, email_key)
);

-- ---------------------------------------------------------------------
-- order_reservations: durable entitlement inventory keyed by order_code,
-- authoritative from the first Service accept. Can also hold a
-- "released" cancel tombstone created before first accept (service_
-- accepted_at/accepted_revision NULL in that case) to close the order_code
-- permanently via the PK.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS order_reservations (
  order_code TEXT PRIMARY KEY,
  pool TEXT NOT NULL,
  team_id INTEGER REFERENCES teams(id),

  hold_state TEXT NOT NULL,                -- held|fulfilled|released
  hold_reason TEXT NOT NULL,               -- active|waiting_capacity|awaiting_email|expired_choice|review_pending|refund_pending|cancelled_before_accept

  -- NULL only for a cancel tombstone created before first accept.
  service_accepted_at TEXT,
  accepted_revision INTEGER,
  waiting_since TEXT,
  hold_deadline_at TEXT,
  fulfilled_at TEXT,
  released_at TEXT,
  release_reason TEXT,
  cancel_requested INTEGER NOT NULL DEFAULT 0,
  subscription_days INTEGER,               -- optional membership duration in days counted from joined_at (NULL = unlimited)
  membership_expires_at TEXT,              -- UTC ISO-8601 when membership expires and user is auto-kicked

  created_at TEXT DEFAULT CURRENT_TIMESTAMP,
  updated_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_order_reservation_pool_hold
ON order_reservations(pool, hold_state, service_accepted_at);

-- ---------------------------------------------------------------------
-- invites: per-attempt lifecycle for an order_code. Many attempts can
-- exist per order_code; order_reservations (above) is the inventory
-- authority, invites is the operational/audit trail of each attempt.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS invites (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  order_code TEXT NOT NULL,
  attempt INTEGER NOT NULL,
  invite_round INTEGER,                    -- NULL until invite is verified sent; normally 1..3, >3 is anomaly evidence only
  candidate_round INTEGER,                 -- persisted before click_intent so crash recovery need not re-derive it
  email TEXT NOT NULL,
  pool TEXT NOT NULL,

  team_id INTEGER REFERENCES teams(id),    -- snapshot/audit of the team for this attempt; inventory authority is order_reservations.team_id
  status TEXT NOT NULL,
  wait_reason TEXT,                        -- waiting_capacity|...
  failure_reason TEXT,                     -- already_member|email_active|...
  policy_violation TEXT,                   -- NULL normally; e.g. round_limit_breach if an impossible side-effect happened anyway

  first_invited_at TEXT,                   -- set when invite_round=1 is actually sent; copied to later rounds
  failed_at TEXT,
  invited_at TEXT,
  expires_at TEXT,
  joined_at TEXT,
  subscription_days INTEGER,               -- optional membership duration in days counted from joined_at (NULL = unlimited)
  membership_expires_at TEXT,              -- UTC ISO-8601 when membership expires and user is auto-kicked
  vanished_at TEXT,
  review_started_at TEXT,
  closed_at TEXT,

  worker_attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  user_ref TEXT,

  -- crash-safe browser side-effect bookkeeping
  operation_kind TEXT,                     -- invite|revoke|scan|null
  operation_started_at TEXT,
  click_intent_at TEXT,                    -- committed AFTER fresh-scan, BEFORE clicking Invite
  lease_until TEXT,
  worker_id TEXT,
  last_reconcile_at TEXT,

  created_at TEXT DEFAULT CURRENT_TIMESTAMP,
  updated_at TEXT,

  UNIQUE(order_code, attempt)
);

CREATE INDEX IF NOT EXISTS idx_invites_status ON invites(status, expires_at);
CREATE INDEX IF NOT EXISTS idx_invites_team_status ON invites(team_id, status);
CREATE INDEX IF NOT EXISTS idx_invites_order_round ON invites(order_code, invite_round);

-- An order has at most one side-effect-active attempt at a time.
CREATE UNIQUE INDEX IF NOT EXISTS uq_active_attempt_order
ON invites(order_code)
WHERE status IN ('queued','inviting','invited','revoking','vanished');

-- An email has at most one running invite per pool.
CREATE UNIQUE INDEX IF NOT EXISTS uq_active_email_pool
ON invites(pool, email)
WHERE status IN ('queued','inviting','invited','revoking','vanished');

-- A live membership in a pool cannot be sold a second time.
CREATE UNIQUE INDEX IF NOT EXISTS uq_joined_email_pool
ON invites(pool, email)
WHERE status='joined';

-- An order cannot have two attempts carrying the same real invite_round.
CREATE UNIQUE INDEX IF NOT EXISTS uq_order_invite_round
ON invites(order_code, invite_round)
WHERE invite_round IS NOT NULL;

-- ---------------------------------------------------------------------
-- inventory_meta: single-row revision counter guarding against snapshot
-- races. Any transaction that changes sellable inventory/hold must bump
-- revision in the SAME transaction (see bump_inventory_revision() in
-- app/db/connection.py). Business rule for *when* to bump is out of scope.
-- # TODO(P2): wire bump calls into reservation/invite state transitions.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS inventory_meta (
  id INTEGER PRIMARY KEY CHECK(id=1),
  revision INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO inventory_meta(id, revision) VALUES (1, 0);

-- ---------------------------------------------------------------------
-- events: outbox for Bot<->Service sync. seq is the monotonic cursor the
-- plan's pull protocol advances over; delivered_at/next_try_at/tries are
-- the webhook delivery/retry columns. The global bot_ack_seq purge cursor
-- (plan 4.8) and retention/purge job are business logic.
-- # TODO(P2): bot_ack_seq cursor storage + retention purge job.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id TEXT UNIQUE NOT NULL,
  type TEXT NOT NULL,
  payload TEXT NOT NULL,
  delivered_at TEXT,
  next_try_at TEXT,
  tries INTEGER NOT NULL DEFAULT 0,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

-- ---------------------------------------------------------------------
-- audit: free-form audit trail. No FK constraints (plan's SQL omits them
-- here on purpose -- audit rows should outlive the rows they reference).
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  invite_id INTEGER,
  account_id INTEGER,
  team_id INTEGER,
  kind TEXT,
  detail TEXT,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

-- ---------------------------------------------------------------------
-- api_nonces: durable HMAC replay-protection backing (hmac_auth.py itself
-- only checks timestamp skew + signature; nonce storage is the caller's
-- job -- this table is that store). expires_at drives cleanup_expired_
-- nonces() in app/db/connection.py.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS api_nonces (
  nonce TEXT PRIMARY KEY,
  expires_at TEXT NOT NULL
);

-- ---------------------------------------------------------------------
-- event_cursor: single-row global ack cursor (plan 4.8). bot_ack_seq is
-- the highest seq the Bot has acked; purge_acked() in app/service/
-- outbox.py may delete events with seq <= bot_ack_seq once they are also
-- past retention. Migration version 2 (see app/db/migrate.py).
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS event_cursor (id INTEGER PRIMARY KEY CHECK(id=1), bot_ack_seq INTEGER NOT NULL DEFAULT 0);
INSERT OR IGNORE INTO event_cursor(id, bot_ack_seq) VALUES (1, 0);


-- ---------------------------------------------------------------------
-- team_members: persistent per-team roster & historical join timestamps
-- populated from Canva's findbrandmembersv2 + findbrandmembershipevents.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS team_members (
  team_id INTEGER NOT NULL,
  email TEXT NOT NULL,
  user_id TEXT,
  display_name TEXT,
  role TEXT,
  joined_at TEXT,
  first_seen_at TEXT,
  is_initial INTEGER DEFAULT 0,
  order_code TEXT,
  subscription_days INTEGER,
  membership_expires_at TEXT,
  customer_name TEXT,  -- admin-entered label for who this seat belongs to; never sent to Canva
  last_active_at TEXT, -- last Canva activity in this team (brand user report); NOT a join date
  joined_at_manual INTEGER NOT NULL DEFAULT 0, -- 1 = joined_at typed by an admin; scans keep it
  updated_at TEXT,
  PRIMARY KEY (team_id, email)
);

CREATE INDEX IF NOT EXISTS idx_team_members_expires
ON team_members(membership_expires_at)
WHERE membership_expires_at IS NOT NULL;
