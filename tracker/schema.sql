-- Civic fact tracker schema. Portable SQLite -> PostgreSQL.
-- Postgres notes: change "INTEGER PRIMARY KEY" to "BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY",
-- TEXT timestamps to TIMESTAMPTZ, and docs.extracted_text stays TEXT.
-- PRODUCT RULE: this database stores ONLY raw facts and provenance. There are intentionally no columns for
-- interpretation (no flags, scores, labels, "red flag" / pattern fields). The only human-authored layer is owner_flags.
-- Provenance on every fact row: source_system, source_url (+ anchor where available), retrieved_at, content_hash.

CREATE TABLE IF NOT EXISTS bodies (
  id INTEGER PRIMARY KEY,
  jurisdiction TEXT NOT NULL,            -- 'escambia' | 'pensacola'
  name TEXT NOT NULL,                    -- e.g. 'Board of County Commissioners', 'City Council'
  source_system TEXT NOT NULL,           -- 'civicclerk' | 'legistar'
  source_id TEXT NOT NULL,               -- category id (civicclerk) / BodyId (legistar)
  is_core INTEGER NOT NULL DEFAULT 0,    -- 1 = items/votes/documents are scraped for this body
  source_url TEXT,
  retrieved_at TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  UNIQUE (jurisdiction, source_system, source_id)
);

CREATE TABLE IF NOT EXISTS members (
  id INTEGER PRIMARY KEY,
  jurisdiction TEXT NOT NULL,
  full_name TEXT NOT NULL,
  name_key TEXT NOT NULL,                -- lowercase ascii, letters only; used for matching names across sources
  source_system TEXT,
  source_url TEXT,
  retrieved_at TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  UNIQUE (jurisdiction, name_key)
);

CREATE TABLE IF NOT EXISTS member_terms (
  id INTEGER PRIMARY KEY,
  member_id INTEGER NOT NULL REFERENCES members(id),
  body_id INTEGER REFERENCES bodies(id),
  jurisdiction TEXT NOT NULL,
  district TEXT,
  role TEXT,                             -- e.g. 'Commissioner', 'Chair'
  term_start TEXT,                       -- ISO date, NULL = unknown
  term_end TEXT,                         -- ISO date, NULL = unknown/ongoing
  basis TEXT NOT NULL,                   -- 'seed_research' (official page, see source_url) | 'observed_in_votes' (first/last vote seen)
  source_url TEXT,
  retrieved_at TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  UNIQUE (member_id, jurisdiction, basis, role, district)
);

CREATE TABLE IF NOT EXISTS meetings (
  id INTEGER PRIMARY KEY,
  body_id INTEGER NOT NULL REFERENCES bodies(id),
  jurisdiction TEXT NOT NULL,
  source_system TEXT NOT NULL,
  source_id TEXT NOT NULL,               -- civicclerk event id / legistar EventId
  agenda_source_id TEXT,                 -- civicclerk agendaId (key for Meetings/{id})
  title TEXT,
  meeting_date TEXT,                     -- local ISO date
  start_local TEXT,                      -- local wall-clock ISO datetime (CivicClerk labels it Z but it is local)
  location TEXT,
  video_url TEXT,
  source_url TEXT NOT NULL,              -- API record URL
  portal_url TEXT,                       -- human-facing page
  agenda_fetched_at TEXT,                -- when the item tree was last fetched
  retrieved_at TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  raw_path TEXT,                         -- gzip JSON of raw API response, relative to data dir
  UNIQUE (source_system, jurisdiction, source_id)
);
CREATE INDEX IF NOT EXISTS ix_meetings_date ON meetings(meeting_date);

CREATE TABLE IF NOT EXISTS agenda_items (
  id INTEGER PRIMARY KEY,
  meeting_id INTEGER NOT NULL REFERENCES meetings(id),
  source_system TEXT NOT NULL,
  source_id TEXT NOT NULL,
  parent_source_id TEXT,
  item_number TEXT,
  file_number TEXT,                      -- legislative file / resolution / ordinance number if provided
  title TEXT,
  description TEXT,
  fiscal_impact_text TEXT,               -- verbatim 'fiscalImpactSummary' from source when present
  minutes_text TEXT,                     -- verbatim minutes text for the item when source provides it (HTML stripped)
  sort_order INTEGER,
  depth INTEGER,
  is_section INTEGER,
  source_url TEXT NOT NULL,
  anchor TEXT,                           -- e.g. 'item:13958' inside the meeting record
  portal_url TEXT,
  retrieved_at TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  UNIQUE (source_system, meeting_id, source_id)
);
CREATE INDEX IF NOT EXISTS ix_items_meeting ON agenda_items(meeting_id);

CREATE TABLE IF NOT EXISTS documents (
  id INTEGER PRIMARY KEY,
  jurisdiction TEXT NOT NULL,
  meeting_id INTEGER REFERENCES meetings(id),
  agenda_item_id INTEGER REFERENCES agenda_items(id),
  doc_type TEXT NOT NULL,                -- agenda | agenda_packet | minutes | attachment | budget_book | other
  title TEXT,
  source_system TEXT NOT NULL,
  source_key TEXT NOT NULL,              -- stable id (fileId / attachment id / url path)
  url TEXT NOT NULL,                     -- direct download URL (stable; signed URLs are NOT stored)
  portal_url TEXT,                       -- human-facing proof link
  mime_type TEXT,
  size_bytes INTEGER,
  local_path TEXT,                       -- relative to data dir; NULL = not downloaded (metadata only)
  sha256 TEXT,
  page_count INTEGER,
  extracted_text TEXT,                   -- raw pdftotext output; pages separated by form feed (\f)
  text_extracted_at TEXT,
  fiscal_year INTEGER,                   -- budget books only (fiscal year ending year)
  doc_status TEXT,                       -- budget books: adopted | proposed | community_partners | other (as named by source)
  published_at TEXT,
  retrieved_at TEXT NOT NULL,
  content_hash TEXT NOT NULL,            -- sha256 of file bytes when downloaded, else of metadata
  UNIQUE (source_system, jurisdiction, source_key)
);
CREATE INDEX IF NOT EXISTS ix_docs_meeting ON documents(meeting_id);

CREATE TABLE IF NOT EXISTS votes (
  id INTEGER PRIMARY KEY,
  agenda_item_id INTEGER NOT NULL REFERENCES agenda_items(id),
  meeting_id INTEGER NOT NULL REFERENCES meetings(id),
  seq INTEGER NOT NULL DEFAULT 0,        -- motion order within the item
  motion_text TEXT,
  moved_by TEXT,
  seconded_by TEXT,
  result_raw TEXT,                       -- source's own result field/code, unmodified
  yes_count INTEGER, no_count INTEGER, abstain_count INTEGER, absent_count INTEGER,
  source_system TEXT NOT NULL,
  source_url TEXT NOT NULL,
  anchor TEXT,
  extraction_method TEXT NOT NULL,       -- 'civicclerk_structured' | 'legistar_structured' (Phase 2 adds 'minutes_text_parse', etc.)
  confidence TEXT NOT NULL,              -- 'source_structured' for API data; Phase 2 uses its own values
  retrieved_at TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  UNIQUE (agenda_item_id, seq, extraction_method)
);

CREATE TABLE IF NOT EXISTS member_votes (
  id INTEGER PRIMARY KEY,
  vote_id INTEGER NOT NULL REFERENCES votes(id),
  member_id INTEGER REFERENCES members(id),
  member_name_raw TEXT NOT NULL,         -- name exactly as the source printed it
  position TEXT NOT NULL,                -- yes | no | abstain | absent | other (source's value in position_raw)
  position_raw TEXT,
  source_url TEXT NOT NULL,
  anchor TEXT,
  extraction_method TEXT NOT NULL,
  confidence TEXT NOT NULL,
  retrieved_at TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  UNIQUE (vote_id, member_name_raw, position)
);
CREATE INDEX IF NOT EXISTS ix_mv_member ON member_votes(member_id);

CREATE TABLE IF NOT EXISTS budget_lines (
  id INTEGER PRIMARY KEY,
  jurisdiction TEXT NOT NULL,
  fiscal_year INTEGER NOT NULL,          -- year in which the fiscal year ENDS (FY2026-27 -> 2027)
  version TEXT NOT NULL,                 -- 'adopted' | 'proposed' | 'actual' (from the source dataset's own type/name)
  dataset_name TEXT,                     -- source's label, e.g. '2026-27 Adopted'
  account_type TEXT NOT NULL,            -- 'revenue' | 'expense'
  breakdown TEXT NOT NULL,               -- 'Departments' | 'Funds'
  level INTEGER NOT NULL,                -- depth in the breakdown tree (0 = top)
  level_name TEXT,                       -- e.g. Departments / Division / Cost Center / Budget Unit
  path TEXT NOT NULL,                    -- ' > ' joined names from top to this line
  fund TEXT,                             -- fund name when breakdown = Funds (level 1 = individual fund)
  department TEXT,                       -- top-level department when breakdown = Departments
  line_name TEXT NOT NULL,
  account_codes TEXT,                    -- JSON list from source
  amount_cents INTEGER NOT NULL,         -- exact; source reports values x100
  source_system TEXT NOT NULL,
  source_url TEXT NOT NULL,              -- transparency portal link
  source_ref TEXT NOT NULL,              -- 'dataset:DSID node:NODE' (OpenGov ids) to reproduce via API; report id is inside source_url
  data_updated_at TEXT,                  -- source's own dataset timestamp
  retrieved_at TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  UNIQUE (jurisdiction, source_system, breakdown, account_type, source_ref)
);
CREATE INDEX IF NOT EXISTS ix_budget_fy ON budget_lines(jurisdiction, fiscal_year, version);

-- OWNER-ONLY. Entirely human-authored; scrapers never write here.
CREATE TABLE IF NOT EXISTS owner_flags (
  id INTEGER PRIMARY KEY,
  entity_type TEXT NOT NULL,             -- meeting | agenda_item | vote | member | budget_line | document | other
  entity_id INTEGER,
  note TEXT NOT NULL,                    -- owner's own words
  link_url TEXT,
  created_by TEXT NOT NULL DEFAULT 'owner',
  created_at TEXT NOT NULL,
  updated_at TEXT
);

CREATE TABLE IF NOT EXISTS scrape_runs (
  id INTEGER PRIMARY KEY,
  source TEXT NOT NULL,
  args TEXT,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  status TEXT NOT NULL,                  -- running | ok | partial | failed
  counts_json TEXT,
  errors_json TEXT
);

-- Convenience view: where the source published the same fiscal-year/version more than once (re-uploaded datasets),
-- return only the most recently updated dataset. Raw rows for every dataset stay in budget_lines.
CREATE VIEW IF NOT EXISTS budget_datasets_latest AS
SELECT jurisdiction, fiscal_year, version, ds FROM (
  SELECT jurisdiction, fiscal_year, version, substr(source_ref, 9, 36) AS ds,
         ROW_NUMBER() OVER (PARTITION BY jurisdiction, fiscal_year, version
                            ORDER BY MAX(data_updated_at) DESC, substr(source_ref, 9, 36)) AS rn
  FROM budget_lines GROUP BY jurisdiction, fiscal_year, version, substr(source_ref, 9, 36)
) WHERE rn = 1;

CREATE VIEW IF NOT EXISTS budget_lines_latest AS
SELECT b.* FROM budget_lines b
JOIN budget_datasets_latest d ON d.jurisdiction=b.jurisdiction AND d.fiscal_year=b.fiscal_year
 AND d.version=b.version AND d.ds=substr(b.source_ref, 9, 36);

-- ===================== PHASE 2: vote extraction from minutes text =====================
-- Facts only. 'status' says whether the validators passed (confirmed) or not (unconfirmed / needs_review);
-- it is not a judgement about the vote. Every row points at document id + page + char offsets + verbatim quote.
CREATE TABLE IF NOT EXISTS extracted_votes (
  id INTEGER PRIMARY KEY,
  jurisdiction TEXT NOT NULL,
  meeting_id INTEGER NOT NULL REFERENCES meetings(id),
  document_id INTEGER NOT NULL REFERENCES documents(id),
  seq INTEGER NOT NULL,                  -- order of the motion inside the document
  page INTEGER NOT NULL,                 -- 1-based PDF page (form feeds in documents.extracted_text)
  char_start INTEGER NOT NULL,           -- offsets into documents.extracted_text of the verbatim quote
  char_end INTEGER NOT NULL,
  quote TEXT NOT NULL,                   -- verbatim text of the motion block (Motion .. Disposition / vote lines)
  quote_sha256 TEXT NOT NULL,
  item_text TEXT,                        -- verbatim text of the minutes item the motion belongs to (first ~500 chars)
  item_char_start INTEGER, item_char_end INTEGER,
  motion_text TEXT, moved_by_raw TEXT, seconded_by_raw TEXT,
  disposition_raw TEXT,                  -- verbatim disposition / result sentence
  result_raw TEXT,                       -- first word(s) of the disposition as printed (Carried, Failed, ...)
  stated_yes INTEGER, stated_no INTEGER, -- tally printed in the minutes, NULL if 'unanimously'
  status TEXT NOT NULL,                  -- confirmed | unconfirmed | needs_review
  status_reasons TEXT NOT NULL DEFAULT '[]',  -- JSON list of validator messages when not confirmed
  extraction_method TEXT NOT NULL,       -- rule_bcc_v1 | rule_pensacola_v1 | llm_gemini | llm_ollama
  model TEXT,
  source_url TEXT NOT NULL,              -- documents.url + '#page=N'
  structured_vote_id INTEGER REFERENCES votes(id),  -- matching CivicClerk structured vote, if one exists
  structured_check TEXT,                 -- agree | disagree | NULL (no structured counterpart)
  structured_detail TEXT,
  extracted_at TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  UNIQUE (document_id, char_start, extraction_method)
);
CREATE INDEX IF NOT EXISTS ix_ev_meeting ON extracted_votes(meeting_id);

CREATE TABLE IF NOT EXISTS extracted_member_votes (
  id INTEGER PRIMARY KEY,
  extracted_vote_id INTEGER NOT NULL REFERENCES extracted_votes(id),
  member_id INTEGER REFERENCES members(id),
  member_name_raw TEXT NOT NULL,         -- as printed (surname in dispositions, full name in header/vote lists)
  member_full_name TEXT,                 -- from the Present/Absent header of the same minutes
  district TEXT,
  position TEXT NOT NULL,                -- yes | no | abstain | absent  (absent = out, left, not yet there, or not present)
  basis TEXT NOT NULL,                   -- named_in_disposition | present_header_unanimous | present_header_remainder | not_in_present_header | named_in_vote_list
  basis_detail TEXT,                     -- e.g. temporarily_out, left_meeting
  support_start INTEGER, support_end INTEGER,  -- offsets of the text that supports this row (disposition or header block)
  support_quote TEXT,
  source_url TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  UNIQUE (extracted_vote_id, member_name_raw)
);
CREATE INDEX IF NOT EXISTS ix_emv_member ON extracted_member_votes(member_id);

-- Audit of every LLM call made by the fallback (none are made unless a provider is configured).
CREATE TABLE IF NOT EXISTS llm_calls (
  id INTEGER PRIMARY KEY,
  extracted_vote_id INTEGER REFERENCES extracted_votes(id),
  provider TEXT NOT NULL, model TEXT,
  prompt_sha256 TEXT NOT NULL, response_text TEXT,
  accepted INTEGER NOT NULL, reject_reasons TEXT,
  called_at TEXT NOT NULL
);

-- ===================== PHASE 3: budget facts =====================
-- Facts and plain arithmetic only: no flags, labels, scores or judgements. 'stage' is the source's own word
-- (proposed | adopted | actual | budget_unlabeled when the OpenGov dataset is just called 'Budget').

-- OpenGov budget_lines normalised into one hierarchy. Each OpenGov 'breakdown' is its own tree, so a line has either
-- department/division/program/unit (Departments), or fund_category/fund_type/fund (Funds), or category levels.
-- Trees are never mixed, so Funds totals and Departments totals can be compared like-for-like per fund type.
CREATE TABLE IF NOT EXISTS budget_entries (
  id INTEGER PRIMARY KEY,
  budget_line_id INTEGER NOT NULL UNIQUE REFERENCES budget_lines(id),
  jurisdiction TEXT NOT NULL,
  fiscal_year INTEGER NOT NULL,          -- year the fiscal year ENDS (FY2026-27 -> 2027)
  stage TEXT NOT NULL,
  stage_source TEXT,                     -- the OpenGov dataset name the stage was read from
  account_type TEXT NOT NULL,            -- expense | revenue
  tree TEXT NOT NULL,                    -- departments | funds | categories
  node_level INTEGER NOT NULL,
  node_level_name TEXT,                  -- source's own level label (Division, Cost Center, Fund Type, ...)
  name TEXT NOT NULL,
  path TEXT NOT NULL,
  department TEXT, division TEXT, program TEXT, unit TEXT,   -- tree = departments (program = level 2, unit = level 3+)
  fund_category TEXT, fund_type TEXT, fund TEXT,             -- tree = funds
  amount_cents INTEGER NOT NULL,
  dataset_id TEXT NOT NULL,
  source_url TEXT NOT NULL,
  source_ref TEXT NOT NULL,
  retrieved_at TEXT NOT NULL,
  content_hash TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_be_key ON budget_entries(jurisdiction, stage, account_type, tree, path, fiscal_year);

-- Every figure read from a budget-book PDF by the deterministic parser, with document id, page and verbatim line.
CREATE TABLE IF NOT EXISTS budget_book_figures (
  id INTEGER PRIMARY KEY,
  document_id INTEGER NOT NULL REFERENCES documents(id),
  jurisdiction TEXT NOT NULL,
  page INTEGER NOT NULL,                 -- 1-based PDF page
  table_kind TEXT NOT NULL,              -- budget_summary | sources_uses | appropriations_by_fund | cost_summary | narrative_total
  section TEXT,                          -- heading inside the table as printed (e.g. 'BUDGET SUMMARY', 'Departments')
  row_name TEXT NOT NULL,                -- as printed
  entity TEXT NOT NULL,                  -- row_name without trailing ' - Fund NNN' / ':'
  fund_no TEXT,
  fiscal_year INTEGER NOT NULL,          -- year the column's fiscal year ENDS
  stage TEXT,                            -- column's own word: adopted | proposed | actual | prior_year_as_stated ...
  measure TEXT NOT NULL DEFAULT 'total', -- total | appropriations | revenues
  column_header TEXT,                     -- header text the column was matched to
  amount_cents INTEGER NOT NULL,
  fte REAL, printed_pct REAL,            -- cost_summary only, as printed
  is_total_row INTEGER NOT NULL DEFAULT 0,
  char_start INTEGER NOT NULL, char_end INTEGER NOT NULL,   -- offsets of the verbatim line(s) in documents.extracted_text
  snippet TEXT NOT NULL,                 -- verbatim text
  status TEXT NOT NULL,                  -- confirmed | unconfirmed
  text_source TEXT NOT NULL DEFAULT 'pdf_text',  -- 'pdf_text' (text layer) | 'ocr' (picture page read by local OCR)
  status_reasons TEXT NOT NULL DEFAULT '[]',
  notes TEXT NOT NULL DEFAULT '[]',      -- facts about the check (e.g. rows sum differs from the printed total by N cents of rounding)
  source_url TEXT NOT NULL,              -- document link + '#page=N'
  extracted_at TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  UNIQUE (document_id, char_start, fiscal_year, stage, measure, column_header)
);
CREATE INDEX IF NOT EXISTS ix_bbf_key ON budget_book_figures(jurisdiction, fiscal_year, table_kind, entity);

-- Explicit, owner-editable mapping for renamed / reorganised entities. Nothing is matched fuzzily: if two names are not
-- equal after punctuation/case normalisation and not listed here, they stay unmatched.
CREATE TABLE IF NOT EXISTS budget_name_map (
  id INTEGER PRIMARY KEY,
  jurisdiction TEXT NOT NULL,
  scope TEXT NOT NULL,                   -- 'opengov_dept' | 'opengov_fund' | 'book_vs_opengov'
  name_from TEXT NOT NULL, name_to TEXT NOT NULL,
  from_fiscal_year INTEGER, to_fiscal_year INTEGER,   -- NULL = any year
  evidence TEXT NOT NULL,                -- where the equivalence comes from
  owner_confirmed INTEGER NOT NULL DEFAULT 0,
  UNIQUE (jurisdiction, scope, name_from, name_to)
);

-- OpenGov vs budget book: both values and both sources stored side by side. 'equal' / 'differs' is a comparison of the two numbers only.
CREATE TABLE IF NOT EXISTS budget_crosscheck (
  id INTEGER PRIMARY KEY,
  jurisdiction TEXT NOT NULL,
  fiscal_year INTEGER NOT NULL,
  stage TEXT NOT NULL,
  subject_kind TEXT NOT NULL,            -- countywide_total | department | fund
  subject TEXT NOT NULL,
  match_basis TEXT NOT NULL,             -- table_total | normalized_name_equal | mapping_table
  book_figure_id INTEGER NOT NULL REFERENCES budget_book_figures(id),
  book_amount_cents INTEGER NOT NULL,
  opengov_entry_ids TEXT NOT NULL,       -- JSON list of budget_entries ids summed / matched
  opengov_description TEXT NOT NULL,     -- e.g. 'sum of 34 level-0 Departments entries (expense)' or the entry path
  opengov_amount_cents INTEGER NOT NULL,
  difference_cents INTEGER NOT NULL,     -- opengov - book
  result TEXT NOT NULL,                  -- equal | differs  (a comparison of the two numbers only)
  book_url TEXT NOT NULL, opengov_url TEXT NOT NULL,
  computed_at TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  UNIQUE (book_figure_id, subject_kind, opengov_description)
);

-- Year-over-year arithmetic. prior = same entity, same stage, previous fiscal year (same source family only).
CREATE TABLE IF NOT EXISTS budget_yoy (
  id INTEGER PRIMARY KEY,
  basis TEXT NOT NULL,                   -- opengov | budget_book
  jurisdiction TEXT NOT NULL,
  fiscal_year INTEGER NOT NULL, prior_fiscal_year INTEGER NOT NULL,
  stage TEXT NOT NULL,
  account_type TEXT,                     -- opengov only
  tree TEXT, level INTEGER,              -- opengov only
  kind TEXT NOT NULL,                    -- opengov_entry | book_<table_kind>
  name TEXT NOT NULL,
  path TEXT NOT NULL,                    -- identity key (opengov path / book entity)
  match_basis TEXT NOT NULL,             -- same_path | normalized_name_equal | mapping_table
  current_amount_cents INTEGER NOT NULL,
  prior_amount_cents INTEGER NOT NULL,
  change_cents INTEGER NOT NULL,         -- current - prior
  change_pct REAL,                       -- change / prior * 100; NULL when prior = 0
  current_ref TEXT NOT NULL, prior_ref TEXT NOT NULL,         -- 'budget_entries:ID' / 'budget_book_figures:ID'
  current_url TEXT NOT NULL, prior_url TEXT NOT NULL,
  computed_at TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  UNIQUE (basis, jurisdiction, fiscal_year, stage, kind, account_type, tree, path)
);
CREATE INDEX IF NOT EXISTS ix_yoy_fy ON budget_yoy(jurisdiction, fiscal_year, stage);

-- ---------------------------------------------------------------- Pensacola budget books (Phase 3b)
-- Text of picture-only book pages read by a local OCR engine (cached; the figures read from it are marked text_source='ocr').
CREATE TABLE IF NOT EXISTS document_ocr_pages (
  document_id INTEGER NOT NULL REFERENCES documents(id),
  page INTEGER NOT NULL,
  pdf_sha256 TEXT NOT NULL,
  engine TEXT NOT NULL,
  text TEXT NOT NULL,
  ocr_at TEXT NOT NULL,
  PRIMARY KEY (document_id, page, pdf_sha256)
);
