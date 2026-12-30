CREATE TABLE relay_lines (
  number TEXT PRIMARY KEY NOT NULL,
  key TEXT NOT NULL UNIQUE,
  line_hash TEXT NOT NULL UNIQUE,
  issuer_hash TEXT UNIQUE
);
--> statement-breakpoint
CREATE TABLE relay_pairs (
  pair TEXT PRIMARY KEY NOT NULL,
  owner_hash TEXT NOT NULL,
  claim_hash TEXT NOT NULL,
  guest_hash TEXT,
  guest_key TEXT,
  proof TEXT,
  invite_expires INTEGER NOT NULL,
  expires INTEGER NOT NULL,
  revoked INTEGER NOT NULL DEFAULT 0,
  caller TEXT REFERENCES relay_lines(number),
  callee TEXT REFERENCES relay_lines(number),
  dialed INTEGER,
  ring_box TEXT,
  ring_digest TEXT
);
--> statement-breakpoint
CREATE INDEX relay_caller ON relay_pairs(caller, dialed) WHERE caller IS NOT NULL;
--> statement-breakpoint
CREATE INDEX relay_callee ON relay_pairs(callee, invite_expires)
  WHERE guest_hash IS NULL AND revoked=0;
--> statement-breakpoint
CREATE TABLE relay_mail (
  seq INTEGER PRIMARY KEY,
  pair TEXT NOT NULL REFERENCES relay_pairs(pair) ON DELETE CASCADE,
  recipient INTEGER NOT NULL,
  id TEXT NOT NULL,
  digest TEXT NOT NULL,
  box TEXT,
  expires INTEGER NOT NULL,
  acked INTEGER NOT NULL DEFAULT 0,
  UNIQUE(pair, id)
);
--> statement-breakpoint
CREATE INDEX relay_queue ON relay_mail(pair, recipient, seq) WHERE box IS NOT NULL;
--> statement-breakpoint
CREATE INDEX relay_expiry ON relay_mail(expires) WHERE box IS NOT NULL;
--> statement-breakpoint
CREATE INDEX relay_pair_expiry ON relay_pairs(expires);
