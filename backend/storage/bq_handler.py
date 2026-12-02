import os
import json
import uuid
import logging
from typing import List, Dict, Optional
from google.cloud import bigquery
from datetime import datetime

logger = logging.getLogger(__name__)


# ── THE REPLY RULE ───────────────────────────────────────────────────────────
#
#   Qualified  = promoted from the Master Universe. No outreach sent yet.
#   Contacted  = we emailed them, no genuine reply has come back yet.
#   Responded  = we emailed them AND they genuinely replied.
#
# An out-of-office autoresponder is not a reply: it leaves (or returns) the
# company in Contacted and only defers the follow-up reminder.
#
# Deliberately a module-level pure function rather than inline in the query loop,
# so the decision can be tested directly on every combination of inputs without a
# BigQuery connection. reconcile_reply_stages() is its only caller, which keeps
# one rule in one place.

def classify_reply_stage(status: str, has_reply: bool, emailed: bool,
                         moved_by: str = "", confirmed: bool = False):
    """Return (action, target_stage) for one company, or (None, None) to leave it.

    action is one of:
      "promote" - a real reply is on record and status has not caught up.
      "demote"  - no reply on record, and it is safe to correct automatically
                  because email-sync made the move (the machine correcting
                  itself) or the user has explicitly confirmed this company.
      "ask"     - no reply on record but a PERSON moved it, or nothing records
                  how it got there. Never moved silently: they may know the
                  founder rang instead of writing.

    Stages past Responded (Meeting / DD / Offer / Won / Lost) carry real work and
    are never returned here at all.
    """
    if status == "Contacted" and has_reply:
        return "promote", "Responded"
    if status == "Responded" and not has_reply:
        # No outreach ever sent means it should never have left Qualified.
        target = "Contacted" if emailed else "Qualified"
        if confirmed or moved_by == "email-sync":
            return "demote", target
        return "ask", target
    return None, None


class BigQueryHandler:
    """
    Handles read/write operations to Google BigQuery for the targets database.
    """
    def __init__(self, project_id: str, dataset_id: str = "averroes_deal_flow"):
        self.project_id = project_id
        self.dataset_id = dataset_id
        self.table_id = f"{self.project_id}.{self.dataset_id}.targets"
        self.activity_table_id = f"{self.project_id}.{self.dataset_id}.activity_log"
        self.config_table_id = f"{self.project_id}.{self.dataset_id}.qualification_config"

        self.init_error = None
        try:
            self.client = bigquery.Client(project=project_id)
            self._ensure_expanded_schema()
            self._ensure_activity_table()
            self._ensure_config_table()
        except Exception as e:
            logger.warning(f"BigQuery Client could not be initialized: {e}")
            self.init_error = str(e)
            self.client = None

    # New columns to add to the targets table (PitchBook expanded schema)
    EXPANDED_COLUMNS = [
        ("contact_title", "STRING"), ("contact_phone", "STRING"),
        ("hq_email", "STRING"), ("hq_phone", "STRING"),
        ("hq_location", "STRING"), ("hq_city", "STRING"), ("hq_country", "STRING"),
        ("employees", "INT64"), ("year_founded", "INT64"),
        ("keywords", "STRING"), ("verticals", "STRING"),
        ("industry_group", "STRING"), ("industry_code", "STRING"),
        ("emerging_spaces", "STRING"), ("business_status", "STRING"),
        ("financing_status", "STRING"), ("total_raised_m", "FLOAT64"),
        ("revenue_m", "FLOAT64"), ("net_income_m", "FLOAT64"),
        ("enterprise_value_m", "FLOAT64"), ("revenue_growth_pct", "FLOAT64"),
        ("valuation_estimate_m", "FLOAT64"), ("last_valuation_m", "FLOAT64"),
        ("last_valuation_date", "STRING"), ("active_investors", "STRING"),
        ("num_active_investors", "INT64"), ("former_investors", "STRING"),
        ("last_financing_date", "STRING"), ("last_financing_size_m", "FLOAT64"),
        ("last_financing_valuation_m", "FLOAT64"), ("last_financing_type", "STRING"),
        ("first_financing_date", "STRING"), ("first_financing_size_m", "FLOAT64"),
        ("pitchbook_growth_rate", "FLOAT64"), ("growth_rate_percentile", "INT64"),
        ("web_visitors", "INT64"), ("opportunity_score", "INT64"),
        ("success_probability", "INT64"), ("ma_probability", "INT64"),
        ("predicted_exit_type", "STRING"), ("total_patents", "INT64"),
        ("competitors", "STRING"), ("also_known_as", "STRING"),
        ("legal_name", "STRING"), ("registration_number", "STRING"),
        ("financing_note", "STRING"),
        ("size_bucket", "STRING"),
        # Companies House financial data
        ("ch_company_number", "STRING"),
        ("ch_official_name", "STRING"),
        ("ch_status", "STRING"),
        ("ch_incorporated_date", "STRING"),
        ("ch_sic_codes", "STRING"),
        ("revenue_y1", "FLOAT64"), ("revenue_y1_date", "STRING"),
        ("revenue_y2", "FLOAT64"), ("revenue_y2_date", "STRING"),
        ("revenue_y3", "FLOAT64"), ("revenue_y3_date", "STRING"),
        ("profit_y1", "FLOAT64"), ("profit_y1_date", "STRING"),
        ("profit_y2", "FLOAT64"), ("profit_y3", "FLOAT64"),
        ("total_assets_y1", "FLOAT64"),
        ("net_assets_y1", "FLOAT64"),
        ("cash_y1", "FLOAT64"),
        ("employees_ch", "INT64"),
        ("filing_type", "STRING"),
        ("ch_match_confidence", "STRING"),
        # Deal-team ownership + triage (see docs/Averroes_Deal_Pipeline_Process.pdf).
        # ONE owner field on purpose: it changes hands from Ishu to the assigned
        # associate on loop-in, so per-person open-call counts derive from it
        # directly and there is never a second copy of "who has this".
        # Out-of-office: the first day the recipient said they are back, read
        # from their autoresponder. Drives the follow-up reminder override.
        # Stored as a plain YYYY-MM-DD string, like the other date columns here.
        # First entry into Responded (they replied). Backfilled from
        # last_reply_at by the stage rename migration.
        ("responded_at", "TIMESTAMP"),
        ("ooo_until", "STRING"),
        ("ooo_note", "STRING"),
        # Escape hatch for the reply rule. Normally the email log decides who is
        # in Responded, but a founder can reply by phone or from an address we do
        # not track. When the reconciler is about to demote such a company the UI
        # asks, and a "keep it" answer stamps these two columns. From then on the
        # email-log rule skips the company permanently, so the human answer is
        # never re-litigated on the next nightly run.
        ("reply_exempt_at", "TIMESTAMP"),
        ("reply_exempt_by", "STRING"),
        # WHO last set the stage: 'human' or 'machine' (Ishu, 24 Oct 2026: "a
        # human action supersedes everything"). Stamped by update_company_status
        # from created_by; automations read it and never move a human-placed row.
        ("stage_set_by", "STRING"),
        # What the email chain taught us (services/thread_signals): codenames
        # ("Project Rise"), advisers on the thread, and a booked call.
        ("aliases", "STRING"),
        ("meeting_scheduled_at", "TIMESTAMP"),
        ("meeting_invite_title", "STRING"),
        # Did the outreach actually reach a human? 'delivered' = an outbound
        # message for this company exists in the mailbox and nothing bounced.
        # 'bounced' = the address is dead. 'not_sent' = SMTP reported success but
        # nothing was filed in Sent, so the send silently failed.
        ("delivery_status", "STRING"),
        ("delivery_checked_at", "TIMESTAMP"),
        ("delivery_note", "STRING"),
        # The dead address, kept on the record after being cleared from
        # contact_email so the contact waterfall never re-suggests it.
        ("bounced_email", "STRING"),
        # The contact SmartFill originally found, preserved the FIRST time a
        # pre-send edit replaces it (contact adoption). Stamped once, never
        # overwritten - like the per-stage timestamps - so however many times
        # the POC changes hands, the first-found person is never lost.
        ("original_contact_name", "STRING"),
        ("original_contact_email", "STRING"),
        # Nurture -> Assignment ready is ISHU'S CLICK ("Ready to assign"), never
        # a heuristic acting alone. Stamped here; cleared to send it back.
        ("assignment_ready_at", "TIMESTAMP"),
        # WHY a company was parked (track kill/later): a fixed 2-3 word bucket
        # from PARK_REASONS plus optional free-text detail, filled by the
        # person parking it. Cleared when the company returns to live tracks.
        ("park_reason", "STRING"),
        ("park_reason_detail", "STRING"),
        # Identity guard verdict from the last enrichment: 'confirmed' (two
        # anchors agreed), 'unverified' (not enough overlap to say), or
        # 'mismatch' (the research found a DIFFERENT same-named company and
        # its fields were refused). Note holds the matched/conflicting anchors.
        ("identity_status", "STRING"),
        ("identity_note", "STRING"),
        # Cached news list for the profile's NEWS section: JSON
        # [{title, source, date, url}], refreshed only by the button (each
        # refresh is one grounded call), never auto-fetched.
        ("news_items", "STRING"),
        ("news_refreshed_at", "TIMESTAMP"),
        ("owner", "STRING"),
        # 'A' = high fit, goes to Bea via the Thursday session.
        # 'B' = low/moderate fit or too early, associate call via Wednesday.
        # 'kill' = closed out. Blank = not yet triaged by Ishu.
        ("track", "STRING"),
        ("triaged_at", "TIMESTAMP"),
        ("ch_notes", "STRING"),
        ("ch_pdf_path", "STRING"),
        # Averroes fit scoring
        ("averroes_fit_score", "FLOAT64"),
        ("score_employee_growth", "FLOAT64"),
        ("score_revenue_growth", "FLOAT64"),
        ("score_revenue_size", "FLOAT64"),
        ("score_business_fit", "FLOAT64"),
        ("score_market_sentiment", "FLOAT64"),
        ("score_details", "STRING"),
        ("revenue_band", "STRING"),
        ("revenue_estimate_m", "FLOAT64"),
        ("revenue_source", "STRING"),
        ("revenue_confidence", "STRING"),
        ("gross_profit_y1", "FLOAT64"),
        ("gross_profit_y2", "FLOAT64"),
        ("last_smartfill_at", "TIMESTAMP"),
        # Why the company failed the hard filters (shown on hover in the UI)
        ("unfit_reason", "STRING"),
        # Persisted outreach draft (review-and-send flow)
        ("outreach_draft_subject", "STRING"),
        ("outreach_draft_body", "STRING"),
        ("outreach_draft_to", "STRING"),
        ("outreach_drafted_at", "TIMESTAMP"),
        ("outreach_sent_at", "TIMESTAMP"),
        # Email reply intelligence (from the Gmail sync)
        ("last_reply_at", "TIMESTAMP"),
        ("reply_classification", "STRING"),
        # Responded-stage action buckets: what the reply means for us, combining
        # our fit data with what the founder actually said. Set on sync.
        ("action_bucket", "STRING"),
        ("action_rationale", "STRING"),
        ("action_follow_up_date", "STRING"),
        ("action_set_at", "TIMESTAMP"),
        ("action_reply_subject", "STRING"),
        ("action_reply_body", "STRING"),
        # IC memo one-pager (JSON) for Responded-or-later companies
        ("ic_memo", "STRING"),
        ("ic_memo_at", "TIMESTAMP"),
        # Companies House registry intelligence
        ("ch_psc_summary", "STRING"),
        ("ch_ownership_verified", "STRING"),
        ("ch_charges_count", "INT64"),
        ("ch_charges_summary", "STRING"),
        ("ch_last_share_allotment", "STRING"),
        ("ch_accounts_next_due", "STRING"),
        # Inven export fields (local growth metrics feed the fit score)
        ("revenue_cagr_3yr_pct", "FLOAT64"),
        ("employee_growth_1yr_pct", "FLOAT64"),
        ("employee_growth_3yr_pct", "FLOAT64"),
        ("ebitda_margin_pct", "FLOAT64"),
        ("directors", "STRING"),
        ("company_linkedin", "STRING"),
        # Raw investor/owner lists from Inven (feed the investor miner)
        ("investors_raw", "STRING"),
        ("current_owners", "STRING"),
        # Smart Upload: source columns with no schema match, kept as JSON so
        # nothing a user uploads is ever lost
        ("extra_data", "STRING"),
        # Soft delete: hidden from the Master Universe VIEW only. The row and
        # every field stay in BigQuery forever (auditable, restorable).
        ("hidden_at", "TIMESTAMP"), ("hidden_by", "STRING"),
        # Contact waterfall v4: WHO the stored contact_email actually belongs to
        # and which rung produced it. Not a duplicate of contact_email — these
        # are separate facts about it, and the outreach greeting depends on
        # them (write to a colleague by their own name; write to a shared
        # inbox using the founder's name).
        ("contact_email_kind", "STRING"),    # founder | colleague | generic
        ("contact_email_name", "STRING"),    # who the To: belongs to, '' if shared
        ("contact_email_source", "STRING"),  # provenance + confidence, shown on the card
        # CH v4: distress flags, filing intelligence, cap table, watch job
        ("ch_accounts_overdue", "BOOL"),
        ("ch_insolvency_summary", "STRING"),
        ("ch_last_resolution", "STRING"),
        ("ch_accounts_regime", "STRING"),
        ("ch_cap_table", "STRING"),
        ("ch_cap_table_date", "STRING"),
        ("ch_founder_pct", "FLOAT64"),
        ("ch_watched_at", "STRING"),
        # Full multi-year financial history from CH filings (JSON) — feeds the
        # profile's revenue chart, employee chart and multi-year P&L table
        ("ch_history", "STRING"),
        # CH max-extraction v6: SH01 allottees (newest investors) and officer
        # appointment networks (fund partners / serial angels on the board)
        ("ch_allottees", "STRING"),
        ("ch_officer_network", "STRING"),
        # Funding ladder (services/funding_ladder.py): every SH01 allotment
        # read from the filing text - shares, price paid, money raised,
        # implied post-money - as one JSON ledger, extended incrementally.
        # And the charges register in full (lender, created, satisfied), not
        # only the one-line summary, so the card can say who is lending now.
        ("ch_funding_rounds", "STRING"),
        ("ch_charges", "STRING"),
        # THE SEED (28 Sep 2026, Realta): the website and description a row was
        # INGESTED with, never overwritten by enrichment. The identity guard
        # anchors on the seed, so a wrong-company website written before the
        # guard existed cannot vouch for itself; the audit flags any row whose
        # live website domain differs from its seed.
        ("seed_website", "STRING"), ("seed_description", "STRING"),
        # Stage timeline: when the company entered its CURRENT stage (drives
        # kanban sorting + stale flag), plus permanent first-entry timestamps
        # per stage (never overwritten — the Contacted date survives later moves)
        ("stage_entered_at", "TIMESTAMP"),
        ("qualified_at", "TIMESTAMP"),
        ("contacted_at", "TIMESTAMP"),
        ("meeting_at", "TIMESTAMP"),
        ("dd_at", "TIMESTAMP"),
        ("offer_at", "TIMESTAMP"),
        ("won_at", "TIMESTAMP"),
        ("lost_at", "TIMESTAMP"),
    ]

    # Map stage name → its permanent first-entry timestamp column
    STAGE_TIMESTAMP_COLS = {
        "Qualified": "qualified_at",
        # 'Contacted' = we emailed them. contacted_at has ALWAYS been stamped at
        # send time, so this column already matched this meaning before the
        # status value was renamed from 'Engaged'.
        "Contacted": "contacted_at",
        # 'Responded' = they replied. Previously stored as 'Contacted', which is
        # why the UI had to translate it on the way out.
        "Responded": "responded_at",
        "Meeting": "meeting_at",
        "DD": "dd_at",
        "Offer": "offer_at",
        "Won": "won_at",
        "Lost": "lost_at",
    }

    def _ensure_expanded_schema(self):
        """Add new columns to the BQ targets table if they don't exist yet. Idempotent."""
        if not self.client:
            return
        try:
            table = self.client.get_table(self.table_id)
            existing_cols = {f.name for f in table.schema}
            new_fields = []
            for col_name, col_type in self.EXPANDED_COLUMNS:
                if col_name not in existing_cols:
                    new_fields.append(bigquery.SchemaField(col_name, col_type, mode="NULLABLE"))
            if new_fields:
                table.schema = list(table.schema) + new_fields
                self.client.update_table(table, ["schema"])
                logger.info(f"BQ schema expanded: added {len(new_fields)} new columns")
            else:
                logger.info("BQ schema already up to date")
        except Exception as e:
            logger.warning(f"Schema expansion check failed (non-fatal): {e}")

    # ── Activity log table ─────────────────────────────────────────────────────
    def _ensure_activity_table(self):
        """Create the activity_log table if it doesn't exist. Idempotent."""
        if not self.client:
            return
        try:
            self.client.get_table(self.activity_table_id)
            logger.info("Activity log table already exists")
        except Exception:
            schema = [
                bigquery.SchemaField("id", "STRING", mode="REQUIRED"),
                bigquery.SchemaField("company_name", "STRING", mode="REQUIRED"),
                bigquery.SchemaField("action_type", "STRING"),  # status_change, note, outreach_sent
                bigquery.SchemaField("old_status", "STRING"),
                bigquery.SchemaField("new_status", "STRING"),
                bigquery.SchemaField("note_text", "STRING"),
                bigquery.SchemaField("created_by", "STRING"),
                bigquery.SchemaField("created_at", "TIMESTAMP"),
            ]
            table = bigquery.Table(self.activity_table_id, schema=schema)
            self.client.create_table(table)
            logger.info("Created activity_log table in BigQuery")

    # ── Qualification config table ────────────────────────────────────────────────

    DEFAULT_CRITERIA = {
        "geography": {
            "label": "Geography",
            "description": "Company must be headquartered in one of these regions",
            "regions": ["UK", "Ireland", "United Kingdom", "Great Britain",
                        "London", "Dublin", "Edinburgh", "Manchester",
                        "Birmingham", "Belfast", "Glasgow", "Bristol",
                        "Leeds", "Cardiff", "Cork", "Galway", "Limerick"],
            "country_codes": ["uk", "gb", "ie", "england", "scotland", "wales", "northern ireland"],
        },
        "industry": {
            "label": "Industry / Sector",
            "description": "Company must be technology or tech-related",
            "keywords": [
                "software", "saas", "platform", "cloud", "paas", "iaas",
                "tech", "technology", "digital", "ai", "artificial intelligence",
                "machine learning", "data", "analytics", "automation",
                "cyber", "fintech", "healthtech", "edtech", "insurtech",
                "proptech", "regtech", "legaltech", "martech", "adtech",
                "devops", "api", "iot", "blockchain", "robotics",
                "it services", "managed services", "hosting",
                "e-commerce platform", "marketplace platform",
            ],
        },
        "focus": "B2B SaaS / Software / High-Margin Tech-Enabled Services / Industrial Tech",
        "target_ebitda": "£15-40M equity cheques, majority or significant minority. Revenue £5-40M (core £8-20M), EBITDA ~£3-15M.",
    }

    def _ensure_config_table(self):
        """Create the qualification_config table if it doesn't exist. Seed with defaults."""
        if not self.client:
            return
        try:
            self.client.get_table(self.config_table_id)
            logger.info("Qualification config table already exists")
        except Exception:
            schema = [
                bigquery.SchemaField("id", "STRING", mode="REQUIRED"),
                bigquery.SchemaField("criteria_json", "STRING"),
                bigquery.SchemaField("updated_by", "STRING"),
                bigquery.SchemaField("updated_at", "TIMESTAMP"),
                bigquery.SchemaField("version", "INT64"),
            ]
            table = bigquery.Table(self.config_table_id, schema=schema)
            self.client.create_table(table)
            logger.info("Created qualification_config table in BigQuery")
            # Seed with default criteria
            self._save_criteria(self.DEFAULT_CRITERIA, "System (initial seed)", version=1)

    def get_criteria(self) -> dict:
        """Get the latest qualification criteria from BQ. Falls back to defaults."""
        if not self.client:
            return self.DEFAULT_CRITERIA
        try:
            query = f"SELECT criteria_json, updated_by, updated_at, version FROM `{self.config_table_id}` ORDER BY version DESC LIMIT 1"
            rows = list(self.client.query(query).result())
            if rows:
                import json
                return json.loads(rows[0].criteria_json)
            return self.DEFAULT_CRITERIA
        except Exception as e:
            logger.warning(f"Failed to read criteria from BQ: {e}")
            return self.DEFAULT_CRITERIA

    def get_criteria_meta(self) -> dict:
        """Get criteria + metadata (who updated, when, version)."""
        if not self.client:
            return {"criteria": self.DEFAULT_CRITERIA, "updated_by": "System", "updated_at": None, "version": 0}
        try:
            query = f"SELECT criteria_json, updated_by, updated_at, version FROM `{self.config_table_id}` ORDER BY version DESC LIMIT 1"
            rows = list(self.client.query(query).result())
            if rows:
                import json
                row = rows[0]
                return {
                    "criteria": json.loads(row.criteria_json),
                    "updated_by": row.updated_by,
                    "updated_at": row.updated_at.isoformat() if row.updated_at else None,
                    "version": row.version,
                }
            return {"criteria": self.DEFAULT_CRITERIA, "updated_by": "System", "updated_at": None, "version": 0}
        except Exception as e:
            logger.warning(f"Failed to read criteria meta: {e}")
            return {"criteria": self.DEFAULT_CRITERIA, "updated_by": "System", "updated_at": None, "version": 0}

    def save_criteria(self, criteria: dict, updated_by: str = "Ishu Ratna") -> bool:
        """Save new criteria to BQ as a new version."""
        meta = self.get_criteria_meta()
        new_version = meta.get("version", 0) + 1
        return self._save_criteria(criteria, updated_by, new_version)

    def _save_criteria(self, criteria: dict, updated_by: str, version: int) -> bool:
        if not self.client:
            return False
        try:
            import json
            query = f"""
                INSERT INTO `{self.config_table_id}` (id, criteria_json, updated_by, updated_at, version)
                VALUES (@id, @criteria_json, @updated_by, CURRENT_TIMESTAMP(), @version)
            """
            self.client.query(query, job_config=bigquery.QueryJobConfig(
                query_parameters=[
                    bigquery.ScalarQueryParameter("id", "STRING", str(uuid.uuid4())),
                    bigquery.ScalarQueryParameter("criteria_json", "STRING", json.dumps(criteria)),
                    bigquery.ScalarQueryParameter("updated_by", "STRING", updated_by),
                    bigquery.ScalarQueryParameter("version", "INT64", version),
                ]
            )).result()
            return True
        except Exception as e:
            logger.error(f"Failed to save criteria: {e}")
            return False

    # ── Deal lifecycle: status updates ──────────────────────────────────────────

    # Valid deal stages in pipeline order
    # Deal stages. 'Contacted' = we emailed them; 'Responded' = they replied.
    # There is no 'Engaged': it was the old name for Contacted and means nothing
    # anywhere in the product. See /admin/stage-rename for the migration.
    DEAL_STAGES = ["Scraped", "Uploaded", "Not a Fit", "Qualified", "Contacted",
                   "Responded", "Meeting", "DD", "Offer", "Won", "Lost"]
    ACTIVE_PIPELINE_STAGES = ("Qualified", "Contacted", "Responded", "Meeting", "DD", "Offer")

    # Stages that record REAL WORK already done: an email actually sent, a reply
    # actually received, a meeting actually held, a decision actually taken.
    # Enrichment (SmartFill / SmartEnrich) exists to improve what we KNOW about
    # a company. It must never move one backwards out of one of these, because
    # the qualifier only reads the record, has no idea an email was ever sent,
    # and would happily return "Qualified" for a company we are mid-conversation
    # with. That is exactly what happened to FoundIt! (10 Sep 2026): a SmartFill
    # re-run to attach its Companies House number silently reset a Responded
    # company to Qualified, reset stage_entered_at, and logged nothing.
    #
    # 'Not a Fit' is NOT protected: it is a verdict, not work, and re-running
    # enrichment on a rejected company in order to re-judge it is the point.
    WORK_DONE_STAGES = ("Contacted", "Responded", "Meeting", "DD", "Offer", "Won", "Lost")

    # ── THE REPLY RULE ───────────────────────────────────────────────────────
    #
    #   Qualified  = promoted from the Master Universe. No outreach sent yet.
    #   Contacted  = we emailed them, no genuine reply has come back yet.
    #   Responded  = we emailed them AND they genuinely replied.
    #
    # An out-of-office autoresponder is NOT a reply, so it leaves (or returns)
    # the company in Contacted and only defers the follow-up reminder.
    #
    # "Genuinely replied" has exactly ONE definition, below, and every caller
    # must use it. It previously had two — the Pipeline column counted
    # status='Responded' while the Responded page counted any inbound message in
    # email_log, including autoresponders — so the two could never reconcile.
    # Anything downstream of Responded (Meeting / DD / Offer / Won / Lost) is a
    # human decision with real work behind it and is never touched by this rule.

    # Inbound messages that are NOT a reply from a human. Both are machine
    # generated, both arrive right after we write, both are ABOUT our message
    # rather than an answer to it — and each has its own consequence:
    #   out_of_office -> the address is good, the person is away. Stay Contacted,
    #                    defer the reminder (ooo_detect.py).
    #   bounce        -> the address is dead. Back to Qualified, clear the
    #                    address, find a new contact (delivery_check.py).
    # Neither may ever count as a reply. A bounce counting as one was a real bug:
    # it is inbound and not an autoresponder, so it promoted the company to
    # Responded on the strength of a mailer-daemon message.
    #   unconfirmed_link -> a known adviser wrote a NEW chain naming neither
    #                    the company nor its codename (thread_signals); it is
    #                    filed against the one company they are known for and
    #                    flagged for a person. Not evidence of a reply until
    #                    confirmed.
    NON_REPLY_CLASSES = ("out_of_office", "bounce", "unconfirmed_link")

    def _genuine_reply_sql(self, entity_type: str = "company") -> str:
        """The one definition of 'they replied'. Returns a subquery yielding one
        row per entity that has at least one real inbound message.

        Kept as a single fragment rather than repeated inline so a change to the
        rule cannot land on one page and miss another. `entity_type` lets the
        investor loop use the SAME predicate (14 Sep 2026) instead of a copy.
        """
        assert entity_type in ("company", "investor")
        log = f"{self.project_id}.{self.dataset_id}.email_log"
        excluded = ", ".join(f"'{c}'" for c in self.NON_REPLY_CLASSES)
        return f"""
            SELECT entity_name,
                   COUNTIF(direction = 'sent')     AS sent_count,
                   COUNTIF(direction = 'received'
                           AND IFNULL(classification, '') NOT IN ({excluded})) AS recv_count,
                   MAX(sent_at) AS last_msg_at,
                   MAX(IF(direction = 'received'
                          AND IFNULL(classification, '') NOT IN ({excluded}),
                          sent_at, NULL)) AS last_reply_at,
                   ARRAY_AGG(direction ORDER BY sent_at DESC LIMIT 1)[SAFE_OFFSET(0)] AS last_direction
            FROM `{log}`
            WHERE entity_type = '{entity_type}'
            GROUP BY entity_name
        """

    # Actors that are code, not people. Any other created_by is a person (a
    # drag on the board, a stage picker, a terminal call made on Ishu's say).
    MACHINE_ACTORS = ("email-sync", "reply-rule", "delivery-check", "granola-sync", "smartfill",
                      "smartenrich", "quick-research", "add-by-number", "identity-repair",
                      "identity-guard", "outreach-send", "followup-run", "contact-sync",
                      "email-docs", "investor-gate", "thread-backfill", "migration", "system")

    @classmethod
    def stage_actor_kind(cls, created_by: str) -> str:
        return "machine" if (created_by or "").strip().lower() in cls.MACHINE_ACTORS else "human"

    def update_company_status(self, company_name: str, new_status: str, created_by: str = "Ishu Ratna") -> bool:
        """Update a company's status and log the change in activity_log.
        Stamps stage_set_by = human|machine from created_by: the ONE place the
        distinction is written, so every automation can honour it."""
        if not self.client:
            return False
        if new_status not in self.DEAL_STAGES:
            logger.error(f"Invalid status: {new_status}")
            return False

        try:
            # Get current status
            q = f"SELECT status FROM `{self.table_id}` WHERE name = @name LIMIT 1"
            job = self.client.query(q, job_config=bigquery.QueryJobConfig(
                query_parameters=[bigquery.ScalarQueryParameter("name", "STRING", company_name)]
            ))
            rows = list(job.result())
            old_status = rows[0].status if rows else "Unknown"

            # Update status + stage timeline in targets table:
            #  - stage_entered_at: reset whenever the stage actually changes
            #  - per-stage column: stamped on FIRST entry only, preserved forever
            set_clauses = [
                "status = @new_status",
                "stage_entered_at = CASE WHEN IFNULL(status, '') != @new_status THEN CURRENT_TIMESTAMP() ELSE stage_entered_at END",
                "stage_set_by = @set_by",
            ]
            stage_col = self.STAGE_TIMESTAMP_COLS.get(new_status)
            if stage_col:
                set_clauses.append(f"{stage_col} = IFNULL({stage_col}, CURRENT_TIMESTAMP())")
            update_q = f"UPDATE `{self.table_id}` SET {', '.join(set_clauses)} WHERE name = @name"
            self.client.query(update_q, job_config=bigquery.QueryJobConfig(
                query_parameters=[
                    bigquery.ScalarQueryParameter("new_status", "STRING", new_status),
                    bigquery.ScalarQueryParameter("name", "STRING", company_name),
                    bigquery.ScalarQueryParameter("set_by", "STRING", self.stage_actor_kind(created_by)),
                ]
            )).result()

            # Log the status change
            self._log_activity(company_name, "status_change", created_by,
                               old_status=old_status, new_status=new_status,
                               note_text=f"Status changed from {old_status} to {new_status}")
            return True
        except Exception as e:
            logger.error(f"Failed to update status for {company_name}: {e}")
            return False

    # Worst-case grounded (Google Search) Gemini calls per operation type.
    # The shared daily budget guarantees we NEVER cross the free 1,500/day tier.
    # smartfill/smartenrich +1 (Jul 2026): the contact-finder retry ladder can
    # fire one extra grounded search when the first pass finds no email.
    GROUNDING_WEIGHTS = {"smartfill": 4, "smartenrich": 3, "investorfill": 1, "newslookup": 1, "icmemo": 1}

    def count_smartfills_today(self) -> int:
        """How many SmartFill/SmartEnrich runs have been logged today (UTC)."""
        if not self.client:
            return 0
        query = f"""SELECT COUNT(*) AS n FROM `{self.activity_table_id}`
                    WHERE action_type IN ('smartfill', 'smartenrich', 'smartfill_gated') AND DATE(created_at) = CURRENT_DATE()"""
        try:
            rows = list(self.client.query(query).result())
            return int(rows[0].n) if rows else 0
        except Exception as e:
            logger.error(f"Failed to count today's smartfills: {e}")
            return 0

    def grounded_calls_used_today(self) -> int:
        """
        Worst-case grounded search calls consumed today across ALL AI operations
        (SmartFill ×3, SmartEnrich ×2, InvestorFill ×1). Conservative by design:
        assumes every run used its maximum, so the free tier can never be crossed.
        """
        if not self.client:
            return 0
        query = f"""SELECT action_type, COUNT(*) AS n FROM `{self.activity_table_id}`
                    WHERE action_type IN ('smartfill', 'smartenrich', 'investorfill', 'newslookup')
                      AND DATE(created_at) = CURRENT_DATE()
                    GROUP BY action_type"""
        try:
            total = 0
            for row in self.client.query(query).result():
                total += self.GROUNDING_WEIGHTS.get(row.action_type, 3) * int(row.n)
            return total
        except Exception as e:
            logger.error(f"Failed to count grounded calls: {e}")
            return 0

    def log_smartfill(self, company_name: str, kind: str = "smartfill") -> bool:
        """Record a SmartFill/SmartEnrich run in the activity log (feeds the daily cap counter)."""
        return self._log_activity(company_name, kind, "system", note_text=f"{kind} run")

    def _ensure_email_log_table(self):
        """Create the email_log table if missing. Called lazily on first sync.
        Existence is remembered per process: the pipeline and universe reads
        join this table on every page load and must not pay a metadata call
        each time."""
        table_id = f"{self.project_id}.{self.dataset_id}.email_log"
        if getattr(self, "_email_log_ok", False):
            return table_id
        try:
            self.client.get_table(table_id)
        except Exception:
            schema = [bigquery.SchemaField(n, t) for n, t in [
                ("message_id", "STRING"), ("thread_id", "STRING"), ("direction", "STRING"),
                ("counterparty_email", "STRING"), ("counterparty_name", "STRING"),
                ("entity_type", "STRING"), ("entity_name", "STRING"),
                ("subject", "STRING"), ("snippet", "STRING"),
                ("classification", "STRING"), ("summary", "STRING"),
                ("sent_at", "TIMESTAMP"), ("synced_at", "TIMESTAMP"),
            ]]
            self.client.create_table(bigquery.Table(table_id, schema=schema))
            logger.info("Created email_log table")
        self._email_log_ok = True
        return table_id

    def get_logged_message_ids(self) -> set:
        """Message-IDs already in the log (dedup for re-syncs)."""
        if not self.client:
            return set()
        table_id = self._ensure_email_log_table()
        try:
            rows = self.client.query(f"SELECT message_id FROM `{table_id}`").result()
            return {r.message_id for r in rows}
        except Exception as e:
            logger.error(f"Failed to load logged message ids: {e}")
            return set()

    def save_email_log(self, entries: List[Dict]) -> int:
        """DML-insert new email log entries. Returns inserted count."""
        if not self.client or not entries:
            return 0
        table_id = self._ensure_email_log_table()
        inserted = 0
        for e in entries:
            q = f"""INSERT INTO `{table_id}`
                (message_id, thread_id, direction, counterparty_email, counterparty_name,
                 entity_type, entity_name, subject, snippet, classification, summary, sent_at, synced_at)
                VALUES (@mid, @tid, @dir, @cemail, @cname, @etype, @ename, @subj, @snip, @cls, @summ, @sent, CURRENT_TIMESTAMP())"""
            params = [
                bigquery.ScalarQueryParameter("mid", "STRING", e.get("message_id") or ""),
                bigquery.ScalarQueryParameter("tid", "STRING", e.get("thread_id") or ""),
                bigquery.ScalarQueryParameter("dir", "STRING", e.get("direction") or ""),
                bigquery.ScalarQueryParameter("cemail", "STRING", e.get("counterparty_email") or ""),
                bigquery.ScalarQueryParameter("cname", "STRING", e.get("counterparty_name") or ""),
                bigquery.ScalarQueryParameter("etype", "STRING", e.get("entity_type") or ""),
                bigquery.ScalarQueryParameter("ename", "STRING", e.get("entity_name") or ""),
                bigquery.ScalarQueryParameter("subj", "STRING", e.get("subject") or ""),
                bigquery.ScalarQueryParameter("snip", "STRING", e.get("snippet") or ""),
                bigquery.ScalarQueryParameter("cls", "STRING", e.get("classification") or ""),
                bigquery.ScalarQueryParameter("summ", "STRING", e.get("summary") or ""),
                bigquery.ScalarQueryParameter("sent", "TIMESTAMP", e.get("sent_at")),
            ]
            try:
                self.client.query(q, job_config=bigquery.QueryJobConfig(query_parameters=params)).result()
                inserted += 1
            except Exception as ex:
                logger.error(f"Email log insert failed: {ex}")
        return inserted

    def add_activity_note(self, company_name: str, note_text: str, created_by: str = "Ishu Ratna") -> bool:
        """Add a note to a company's activity log."""
        if not self.client or not note_text.strip():
            return False
        return self._log_activity(company_name, "note", created_by, note_text=note_text)

    def get_activity_log(self, company_name: str, limit: int = 50) -> List[Dict]:
        """Get the activity log for a company, most recent first."""
        if not self.client:
            return []
        query = f"""
            SELECT id, company_name, action_type, old_status, new_status,
                   note_text, created_by, created_at
            FROM `{self.activity_table_id}`
            WHERE company_name = @name
            ORDER BY created_at DESC
            LIMIT {limit}
        """
        job_config = bigquery.QueryJobConfig(
            query_parameters=[bigquery.ScalarQueryParameter("name", "STRING", company_name)]
        )
        try:
            job = self.client.query(query, job_config=job_config)
            results = []
            for row in job.result():
                entry = dict(row)
                if entry.get("created_at"):
                    entry["created_at"] = entry["created_at"].isoformat()
                results.append(entry)
            return results
        except Exception as e:
            logger.error(f"Failed to get activity log for {company_name}: {e}")
            return []

    def _log_activity(self, company_name: str, action_type: str, created_by: str,
                      old_status: str = "", new_status: str = "", note_text: str = "",
                      event_time: str = None) -> bool:
        """
        Insert a row into the activity_log table.
        event_time: ISO timestamp of when the event ACTUALLY happened (e.g. when
        an email was received) — defaults to now for real-time events.
        """
        try:
            ts_expr = "@event_time" if event_time else "CURRENT_TIMESTAMP()"
            query = f"""
                INSERT INTO `{self.activity_table_id}`
                (id, company_name, action_type, old_status, new_status, note_text, created_by, created_at)
                VALUES (@id, @company_name, @action_type, @old_status, @new_status, @note_text, @created_by, {ts_expr})
            """
            params = [
                bigquery.ScalarQueryParameter("id", "STRING", str(uuid.uuid4())),
                bigquery.ScalarQueryParameter("company_name", "STRING", company_name),
                bigquery.ScalarQueryParameter("action_type", "STRING", action_type),
                bigquery.ScalarQueryParameter("old_status", "STRING", old_status),
                bigquery.ScalarQueryParameter("new_status", "STRING", new_status),
                bigquery.ScalarQueryParameter("note_text", "STRING", note_text),
                bigquery.ScalarQueryParameter("created_by", "STRING", created_by),
            ]
            if event_time:
                params.append(bigquery.ScalarQueryParameter("event_time", "TIMESTAMP", event_time))
            self.client.query(query, job_config=bigquery.QueryJobConfig(query_parameters=params)).result()
            return True
        except Exception as e:
            logger.error(f"Failed to log activity for {company_name}: {e}")
            return False

    # Fields that should NEVER be overwritten by a merge (they're set by SmartFill or are identity fields)
    PROTECTED_FIELDS = {"company_id", "name", "ingested_at", "match_score", "status"}

    def save_targets(self, companies: List[Dict]) -> bool:
        """
        Smart-dedup insert: new companies are INSERTed, existing companies get
        empty/null fields filled in from the incoming data (merge, never overwrite).
        """
        if not self.client or not companies:
            return False

        # 1. Fetch existing names
        try:
            query = f"SELECT DISTINCT name FROM `{self.table_id}`"
            query_job = self.client.query(query)
            existing_names = {row.name for row in query_job.result()}
        except Exception:
            existing_names = set()

        rows_to_insert = []
        rows_to_merge = []
        for c in companies:
            name = c.get("name", "").strip()
            if not name:
                continue
            if name in existing_names:
                # A re-upload of a known company still carries its source
                # website/description: fill the seed if the row has none.
                rows_to_merge.append({**c, "seed_website": c.get("website") or "",
                                      "seed_description": c.get("description") or ""})
                continue

            def safe_float(val, default=0.0):
                if val is None or val == "" or val == "nan":
                    return default
                try:
                    return float(val)
                except (ValueError, TypeError):
                    return default

            def safe_int(val, default=None):
                if val is None or val == "" or str(val).strip() == "":
                    return default
                try:
                    return int(float(val))
                except (ValueError, TypeError):
                    return default

            row = {
                "company_id": str(uuid.uuid4()),
                "name": name,
                "website": c.get("website", "") or "",
                "sector": c.get("sector", "") or "",
                "region": c.get("region", "") or "",
                "ownership": c.get("ownership", "") or "",
                "description": c.get("description", "") or "",
                "match_score": safe_float(c.get("match_score"), 0.0),
                "status": c.get("status", "Scraped") or "Scraped",
                "source": c.get("source", "Manual") or "Manual",
                "contact_name": c.get("contact_name") or "",
                "contact_email": c.get("contact_email") or "",
                "linkedin_url": c.get("linkedin_url") or "",
                "growth_signals": bool(c.get("growth_signals", False)),
                "estimated_ebitda": safe_float(c.get("estimated_ebitda"), 0.0),
                "ingested_at": datetime.utcnow().isoformat(),
                "seed_website": c.get("website", "") or "",
                "seed_description": c.get("description", "") or "",
                # ── Expanded PitchBook fields ──
                "contact_title": c.get("contact_title") or "",
                "contact_phone": c.get("contact_phone") or "",
                "hq_email": c.get("hq_email") or "",
                "hq_phone": c.get("hq_phone") or "",
                "hq_location": c.get("hq_location") or "",
                "hq_city": c.get("hq_city") or "",
                "hq_country": c.get("hq_country") or "",
                "employees": safe_int(c.get("employees")),
                "year_founded": safe_int(c.get("year_founded")),
                "keywords": c.get("keywords") or "",
                "verticals": c.get("verticals") or "",
                "industry_group": c.get("industry_group") or "",
                "industry_code": c.get("industry_code") or "",
                "emerging_spaces": c.get("emerging_spaces") or "",
                "business_status": c.get("business_status") or "",
                "financing_status": c.get("financing_status") or "",
                "total_raised_m": safe_float(c.get("total_raised_m")),
                "revenue_m": safe_float(c.get("revenue_m")),
                "net_income_m": safe_float(c.get("net_income_m")),
                "enterprise_value_m": safe_float(c.get("enterprise_value_m")),
                "revenue_growth_pct": safe_float(c.get("revenue_growth_pct")),
                "valuation_estimate_m": safe_float(c.get("valuation_estimate_m")),
                "last_valuation_m": safe_float(c.get("last_valuation_m")),
                "last_valuation_date": c.get("last_valuation_date") or "",
                "active_investors": c.get("active_investors") or "",
                "num_active_investors": safe_int(c.get("num_active_investors")),
                "former_investors": c.get("former_investors") or "",
                "last_financing_date": c.get("last_financing_date") or "",
                "last_financing_size_m": safe_float(c.get("last_financing_size_m")),
                "last_financing_valuation_m": safe_float(c.get("last_financing_valuation_m")),
                "last_financing_type": c.get("last_financing_type") or "",
                "first_financing_date": c.get("first_financing_date") or "",
                "first_financing_size_m": safe_float(c.get("first_financing_size_m")),
                "pitchbook_growth_rate": safe_float(c.get("pitchbook_growth_rate")),
                "growth_rate_percentile": safe_int(c.get("growth_rate_percentile")),
                "web_visitors": safe_int(c.get("web_visitors")),
                "opportunity_score": safe_int(c.get("opportunity_score")),
                "success_probability": safe_int(c.get("success_probability")),
                "ma_probability": safe_int(c.get("ma_probability")),
                "predicted_exit_type": c.get("predicted_exit_type") or "",
                "total_patents": safe_int(c.get("total_patents")),
                "competitors": c.get("competitors") or "",
                "also_known_as": c.get("also_known_as") or "",
                "legal_name": c.get("legal_name") or "",
                "registration_number": c.get("registration_number") or "",
                "financing_note": c.get("financing_note") or "",
                # ── Filed-financial fields (CH convention, raw GBP) — used by
                # Inven uploads which arrive with actual revenue/assets ──
                "revenue_y1": safe_float(c.get("revenue_y1"), None),
                "revenue_y1_date": c.get("revenue_y1_date") or "",
                "revenue_y2": safe_float(c.get("revenue_y2"), None),
                "revenue_y2_date": c.get("revenue_y2_date") or "",
                "revenue_y3": safe_float(c.get("revenue_y3"), None),
                "revenue_y3_date": c.get("revenue_y3_date") or "",
                "total_assets_y1": safe_float(c.get("total_assets_y1"), None),
                # ── Inven growth/identity fields ──
                "revenue_cagr_3yr_pct": safe_float(c.get("revenue_cagr_3yr_pct"), None),
                "employee_growth_1yr_pct": safe_float(c.get("employee_growth_1yr_pct"), None),
                "employee_growth_3yr_pct": safe_float(c.get("employee_growth_3yr_pct"), None),
                "ebitda_margin_pct": safe_float(c.get("ebitda_margin_pct"), None),
                "directors": c.get("directors") or "",
                "company_linkedin": c.get("company_linkedin") or "",
                "investors_raw": c.get("investors_raw") or "",
                "current_owners": c.get("current_owners") or "",
            }
            rows_to_insert.append(row)
            existing_names.add(name)

        if not rows_to_insert:
            logger.info("No new unique targets to insert.")
            return True

        # Use DML INSERT instead of streaming to avoid streaming buffer lock
        # Process in batches of 50 to stay within BQ query size limits
        batch_size = 50
        total_inserted = 0
        for i in range(0, len(rows_to_insert), batch_size):
            batch = rows_to_insert[i:i + batch_size]
            values_clauses = []
            params = []
            for idx, row in enumerate(batch):
                prefix = f"r{idx}"
                placeholders = ", ".join([
                    f"@{prefix}_cid", f"@{prefix}_name", f"@{prefix}_website",
                    f"@{prefix}_sector", f"@{prefix}_region", f"@{prefix}_ownership",
                    f"@{prefix}_desc", f"@{prefix}_score", f"@{prefix}_status",
                    f"@{prefix}_source", f"@{prefix}_contact", f"@{prefix}_email",
                    f"@{prefix}_linkedin", f"@{prefix}_growth", f"@{prefix}_ebitda",
                    f"@{prefix}_ts",
                    f"@{prefix}_contact_title", f"@{prefix}_contact_phone",
                    f"@{prefix}_hq_email", f"@{prefix}_hq_phone",
                    f"@{prefix}_hq_location", f"@{prefix}_hq_city", f"@{prefix}_hq_country",
                    f"@{prefix}_employees", f"@{prefix}_year_founded",
                    f"@{prefix}_keywords", f"@{prefix}_verticals",
                    f"@{prefix}_industry_group", f"@{prefix}_industry_code",
                    f"@{prefix}_emerging_spaces", f"@{prefix}_business_status",
                    f"@{prefix}_financing_status", f"@{prefix}_total_raised_m",
                    f"@{prefix}_revenue_m", f"@{prefix}_net_income_m",
                    f"@{prefix}_enterprise_value_m", f"@{prefix}_revenue_growth_pct",
                    f"@{prefix}_valuation_estimate_m", f"@{prefix}_last_valuation_m",
                    f"@{prefix}_last_valuation_date", f"@{prefix}_active_investors",
                    f"@{prefix}_num_active_investors", f"@{prefix}_former_investors",
                    f"@{prefix}_last_financing_date", f"@{prefix}_last_financing_size_m",
                    f"@{prefix}_last_financing_valuation_m", f"@{prefix}_last_financing_type",
                    f"@{prefix}_first_financing_date", f"@{prefix}_first_financing_size_m",
                    f"@{prefix}_pitchbook_growth_rate", f"@{prefix}_growth_rate_percentile",
                    f"@{prefix}_web_visitors", f"@{prefix}_opportunity_score",
                    f"@{prefix}_success_probability", f"@{prefix}_ma_probability",
                    f"@{prefix}_predicted_exit_type", f"@{prefix}_total_patents",
                    f"@{prefix}_competitors", f"@{prefix}_also_known_as",
                    f"@{prefix}_legal_name", f"@{prefix}_registration_number",
                    f"@{prefix}_financing_note",
                    f"@{prefix}_revenue_y1", f"@{prefix}_revenue_y1_date",
                    f"@{prefix}_revenue_y2", f"@{prefix}_revenue_y2_date",
                    f"@{prefix}_revenue_y3", f"@{prefix}_revenue_y3_date",
                    f"@{prefix}_total_assets_y1",
                    f"@{prefix}_revenue_cagr_3yr_pct", f"@{prefix}_employee_growth_1yr_pct",
                    f"@{prefix}_employee_growth_3yr_pct", f"@{prefix}_ebitda_margin_pct",
                    f"@{prefix}_directors", f"@{prefix}_company_linkedin",
                    f"@{prefix}_investors_raw", f"@{prefix}_current_owners",
                ])
                values_clauses.append(f"({placeholders})")
                params.extend([
                    bigquery.ScalarQueryParameter(f"{prefix}_cid", "STRING", row["company_id"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_name", "STRING", row["name"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_website", "STRING", row["website"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_sector", "STRING", row["sector"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_region", "STRING", row["region"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_ownership", "STRING", row["ownership"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_desc", "STRING", row["description"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_score", "FLOAT64", row["match_score"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_status", "STRING", row["status"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_source", "STRING", row["source"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_contact", "STRING", row["contact_name"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_email", "STRING", row["contact_email"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_linkedin", "STRING", row["linkedin_url"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_growth", "BOOL", row["growth_signals"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_ebitda", "FLOAT64", row["estimated_ebitda"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_ts", "STRING", row["ingested_at"]),
                    # ── Expanded fields ──
                    bigquery.ScalarQueryParameter(f"{prefix}_contact_title", "STRING", row["contact_title"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_contact_phone", "STRING", row["contact_phone"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_hq_email", "STRING", row["hq_email"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_hq_phone", "STRING", row["hq_phone"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_hq_location", "STRING", row["hq_location"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_hq_city", "STRING", row["hq_city"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_hq_country", "STRING", row["hq_country"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_employees", "INT64", row["employees"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_year_founded", "INT64", row["year_founded"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_keywords", "STRING", row["keywords"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_verticals", "STRING", row["verticals"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_industry_group", "STRING", row["industry_group"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_industry_code", "STRING", row["industry_code"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_emerging_spaces", "STRING", row["emerging_spaces"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_business_status", "STRING", row["business_status"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_financing_status", "STRING", row["financing_status"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_total_raised_m", "FLOAT64", row["total_raised_m"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_revenue_m", "FLOAT64", row["revenue_m"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_net_income_m", "FLOAT64", row["net_income_m"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_enterprise_value_m", "FLOAT64", row["enterprise_value_m"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_revenue_growth_pct", "FLOAT64", row["revenue_growth_pct"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_valuation_estimate_m", "FLOAT64", row["valuation_estimate_m"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_last_valuation_m", "FLOAT64", row["last_valuation_m"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_last_valuation_date", "STRING", row["last_valuation_date"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_active_investors", "STRING", row["active_investors"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_num_active_investors", "INT64", row["num_active_investors"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_former_investors", "STRING", row["former_investors"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_last_financing_date", "STRING", row["last_financing_date"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_last_financing_size_m", "FLOAT64", row["last_financing_size_m"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_last_financing_valuation_m", "FLOAT64", row["last_financing_valuation_m"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_last_financing_type", "STRING", row["last_financing_type"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_first_financing_date", "STRING", row["first_financing_date"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_first_financing_size_m", "FLOAT64", row["first_financing_size_m"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_pitchbook_growth_rate", "FLOAT64", row["pitchbook_growth_rate"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_growth_rate_percentile", "INT64", row["growth_rate_percentile"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_web_visitors", "INT64", row["web_visitors"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_opportunity_score", "INT64", row["opportunity_score"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_success_probability", "INT64", row["success_probability"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_ma_probability", "INT64", row["ma_probability"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_predicted_exit_type", "STRING", row["predicted_exit_type"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_total_patents", "INT64", row["total_patents"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_competitors", "STRING", row["competitors"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_also_known_as", "STRING", row["also_known_as"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_legal_name", "STRING", row["legal_name"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_registration_number", "STRING", row["registration_number"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_financing_note", "STRING", row["financing_note"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_revenue_y1", "FLOAT64", row["revenue_y1"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_revenue_y1_date", "STRING", row["revenue_y1_date"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_revenue_y2", "FLOAT64", row["revenue_y2"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_revenue_y2_date", "STRING", row["revenue_y2_date"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_revenue_y3", "FLOAT64", row["revenue_y3"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_revenue_y3_date", "STRING", row["revenue_y3_date"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_total_assets_y1", "FLOAT64", row["total_assets_y1"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_revenue_cagr_3yr_pct", "FLOAT64", row["revenue_cagr_3yr_pct"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_employee_growth_1yr_pct", "FLOAT64", row["employee_growth_1yr_pct"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_employee_growth_3yr_pct", "FLOAT64", row["employee_growth_3yr_pct"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_ebitda_margin_pct", "FLOAT64", row["ebitda_margin_pct"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_directors", "STRING", row["directors"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_company_linkedin", "STRING", row["company_linkedin"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_investors_raw", "STRING", row["investors_raw"]),
                    bigquery.ScalarQueryParameter(f"{prefix}_current_owners", "STRING", row["current_owners"]),
                ])

            insert_query = f"""
                INSERT INTO `{self.table_id}`
                (company_id, name, website, sector, region, ownership, description,
                 match_score, status, source, contact_name, contact_email, linkedin_url,
                 growth_signals, estimated_ebitda, ingested_at,
                 contact_title, contact_phone, hq_email, hq_phone,
                 hq_location, hq_city, hq_country,
                 employees, year_founded, keywords, verticals,
                 industry_group, industry_code, emerging_spaces, business_status,
                 financing_status, total_raised_m, revenue_m, net_income_m,
                 enterprise_value_m, revenue_growth_pct,
                 valuation_estimate_m, last_valuation_m, last_valuation_date,
                 active_investors, num_active_investors, former_investors,
                 last_financing_date, last_financing_size_m, last_financing_valuation_m,
                 last_financing_type, first_financing_date, first_financing_size_m,
                 pitchbook_growth_rate, growth_rate_percentile, web_visitors,
                 opportunity_score, success_probability, ma_probability,
                 predicted_exit_type, total_patents, competitors,
                 also_known_as, legal_name, registration_number, financing_note,
                 revenue_y1, revenue_y1_date, revenue_y2, revenue_y2_date,
                 revenue_y3, revenue_y3_date, total_assets_y1,
                 revenue_cagr_3yr_pct, employee_growth_1yr_pct,
                 employee_growth_3yr_pct, ebitda_margin_pct,
                 directors, company_linkedin, investors_raw, current_owners)
                VALUES {', '.join(values_clauses)}
            """
            job_config = bigquery.QueryJobConfig(query_parameters=params)
            try:
                job = self.client.query(insert_query, job_config=job_config)
                job.result()
                total_inserted += len(batch)
            except Exception as e:
                logger.error(f"DML INSERT batch failed: {e}")
                return False

        logger.info(f"Successfully inserted {total_inserted} unique rows into BigQuery via DML.")

        # ── Phase 2: Merge new data into existing duplicates ──
        if rows_to_merge:
            merged_count = self._merge_duplicates(rows_to_merge)
            logger.info(f"Smart-merge: updated {merged_count} existing records with new field data.")

        return True

    def _merge_duplicates(self, companies: List[Dict]) -> int:
        """
        For each duplicate company, fill in fields that are currently empty/null
        in BQ with values from the incoming data. Never overwrite non-empty fields.
        Protected fields (match_score, status, company_id, ingested_at) are never touched.
        """
        # All mergeable field names and their BQ types
        MERGE_FIELDS = [
            ("website", "STRING"), ("seed_website", "STRING"), ("seed_description", "STRING"),
            ("sector", "STRING"), ("region", "STRING"),
            ("ownership", "STRING"), ("description", "STRING"),
            ("source", "STRING"), ("contact_name", "STRING"), ("contact_email", "STRING"),
            ("linkedin_url", "STRING"),
            ("estimated_ebitda", "FLOAT64"),
            ("contact_title", "STRING"), ("contact_phone", "STRING"),
            ("hq_email", "STRING"), ("hq_phone", "STRING"),
            ("hq_location", "STRING"), ("hq_city", "STRING"), ("hq_country", "STRING"),
            ("employees", "INT64"), ("year_founded", "INT64"),
            ("keywords", "STRING"), ("verticals", "STRING"),
            ("industry_group", "STRING"), ("industry_code", "STRING"),
            ("emerging_spaces", "STRING"), ("business_status", "STRING"),
            ("financing_status", "STRING"), ("total_raised_m", "FLOAT64"),
            ("revenue_m", "FLOAT64"), ("net_income_m", "FLOAT64"),
            ("enterprise_value_m", "FLOAT64"), ("revenue_growth_pct", "FLOAT64"),
            ("valuation_estimate_m", "FLOAT64"), ("last_valuation_m", "FLOAT64"),
            ("last_valuation_date", "STRING"), ("active_investors", "STRING"),
            ("num_active_investors", "INT64"), ("former_investors", "STRING"),
            ("last_financing_date", "STRING"), ("last_financing_size_m", "FLOAT64"),
            ("last_financing_valuation_m", "FLOAT64"), ("last_financing_type", "STRING"),
            ("first_financing_date", "STRING"), ("first_financing_size_m", "FLOAT64"),
            ("pitchbook_growth_rate", "FLOAT64"), ("growth_rate_percentile", "INT64"),
            ("web_visitors", "INT64"), ("opportunity_score", "INT64"),
            ("success_probability", "INT64"), ("ma_probability", "INT64"),
            ("predicted_exit_type", "STRING"), ("total_patents", "INT64"),
            ("competitors", "STRING"), ("also_known_as", "STRING"),
            ("legal_name", "STRING"), ("registration_number", "STRING"),
            ("financing_note", "STRING"),
            ("directors", "STRING"), ("company_linkedin", "STRING"),
            ("investors_raw", "STRING"), ("current_owners", "STRING"),
            ("revenue_cagr_3yr_pct", "FLOAT64"), ("employee_growth_1yr_pct", "FLOAT64"),
            ("employee_growth_3yr_pct", "FLOAT64"), ("ebitda_margin_pct", "FLOAT64"),
        ]

        merged = 0
        for c in companies:
            name = c.get("name", "").strip()
            if not name:
                continue

            # Build SET clauses: only update fields where existing is empty/null AND incoming has data
            set_clauses = []
            params = [bigquery.ScalarQueryParameter("merge_name", "STRING", name)]

            for field_name, field_type in MERGE_FIELDS:
                val = c.get(field_name)
                # Skip if incoming value is empty/None/zero
                if val is None or val == "" or val == 0 or val == 0.0:
                    continue

                param_name = f"m_{field_name}"

                # For STRING fields: update if existing is NULL or empty string
                if field_type == "STRING":
                    set_clauses.append(
                        f"{field_name} = CASE WHEN ({field_name} IS NULL OR {field_name} = '') THEN @{param_name} ELSE {field_name} END"
                    )
                    params.append(bigquery.ScalarQueryParameter(param_name, "STRING", str(val)))
                # For numeric fields: update if existing is NULL or 0
                elif field_type == "FLOAT64":
                    try:
                        float_val = float(val)
                    except (ValueError, TypeError):
                        continue
                    if float_val == 0.0:
                        continue
                    set_clauses.append(
                        f"{field_name} = CASE WHEN ({field_name} IS NULL OR {field_name} = 0.0) THEN @{param_name} ELSE {field_name} END"
                    )
                    params.append(bigquery.ScalarQueryParameter(param_name, "FLOAT64", float_val))
                elif field_type == "INT64":
                    try:
                        int_val = int(float(val))
                    except (ValueError, TypeError):
                        continue
                    if int_val == 0:
                        continue
                    set_clauses.append(
                        f"{field_name} = CASE WHEN ({field_name} IS NULL OR {field_name} = 0) THEN @{param_name} ELSE {field_name} END"
                    )
                    params.append(bigquery.ScalarQueryParameter(param_name, "INT64", int_val))

            if not set_clauses:
                continue

            update_query = f"""
                UPDATE `{self.table_id}`
                SET {', '.join(set_clauses)}
                WHERE name = @merge_name
            """
            job_config = bigquery.QueryJobConfig(query_parameters=params)
            try:
                job = self.client.query(update_query, job_config=job_config)
                job.result()
                merged += 1
            except Exception as e:
                logger.warning(f"Smart-merge failed for '{name}': {e}")

        return merged

    # ── How many emails have WE sent this company? Derived from email_log,
    # never stored (doctrine 1). The sync files every outbound message from
    # Gmail's All Mail, the tool's own sends included, so this counts a
    # follow-up Ishu typed in his inbox exactly like one sent from the card.
    # `outreach_sent_at` on the row cannot: only the tool's send path stamps
    # it. Served on every pipeline/universe/profile row as `sent_count` and
    # `last_sent_at`, so the Follow up button, the card clock and the reminder
    # queue all read the same fact (Ishu, 24 Sep 2026: follow up only once).
    def _sent_agg_sql(self, entity_type: str = "company") -> str:
        # first_sent_snippet: the opening of our FIRST email, so a follow-up
        # can address whoever that email addressed ("Hi team," to a shared
        # inbox), never a name guessed from the row (28 Sep 2026: "Hi Careers,").
        return f"""(SELECT entity_name, COUNT(*) AS sent_count, MAX(sent_at) AS last_sent_at,
                           ARRAY_AGG(snippet ORDER BY sent_at ASC LIMIT 1)[SAFE_OFFSET(0)] AS first_sent_snippet
                    FROM `{self._ensure_email_log_table()}`
                    WHERE entity_type = '{entity_type}' AND direction = 'sent'
                    GROUP BY entity_name)"""

    _SENT_COLS = ("IFNULL(s.sent_count, 0) AS sent_count, CAST(s.last_sent_at AS STRING) AS last_sent_at, "
                  "s.first_sent_snippet")

    def get_pipeline(self) -> List[Dict]:
        if not self.client:
            return []
        query = f"""
            SELECT t.*, {self._SENT_COLS}
            FROM `{self.table_id}` t
            LEFT JOIN {self._sent_agg_sql()} s ON s.entity_name = t.name
            WHERE t.status IN ('Qualified', 'Contacted', 'Responded', 'Meeting', 'DD', 'Offer')
            ORDER BY t.name ASC
        """
        return self._run_query(query)

    def get_universe(self) -> List[Dict]:
        if not self.client:
            return []
        query = f"""
            SELECT * FROM `{self.table_id}`
            ORDER BY ingested_at DESC
        """
        return self._run_query(query)

    # Heavy blob columns excluded from the SLIM universe (list views never
    # display them; profiles fetch the full row via get_company_full). At 13k
    # rows SELECT * OOM-killed the container (503) and the response blew past
    # transfer limits.
    _SLIM_DROP = (
        "ch_history", "ch_cap_table", "ch_officer_network", "ch_allottees", "ch_funding_rounds", "ch_charges",
        "ic_memo", "score_details", "extra_data", "outreach_draft_body", "seed_description",
        "action_reply_body", "action_rationale", "ch_charges_summary",
        "ch_insolvency_summary",
    )
    # Long text columns kept but truncated for list display (full in profile)
    _SLIM_TRUNC = {
        "description": 600, "investors_raw": 400, "current_owners": 300,
        "keywords": 300, "ch_psc_summary": 300, "competitors": 200,
        "also_known_as": 200,
    }

    def get_universe_slim(self, include_hidden: bool = False) -> List[Dict]:
        """All rows, list-view columns only: ~10x smaller than SELECT *.
        Soft-deleted (hidden) rows are excluded from the view by default but
        REMAIN in BigQuery; include_hidden=True returns them for review."""
        if not self.client:
            return []
        drop = ", ".join(self._SLIM_DROP + tuple(self._SLIM_TRUNC.keys()))
        trunc = ", ".join(f"SUBSTR({c}, 1, {n}) AS {c}" for c, n in self._SLIM_TRUNC.items())
        where = "" if include_hidden else "WHERE t.hidden_at IS NULL"
        query = f"""
            SELECT t.* EXCEPT({drop}), {trunc}, {self._SENT_COLS}
            FROM `{self.table_id}` t
            LEFT JOIN {self._sent_agg_sql()} s ON s.entity_name = t.name
            {where}
            ORDER BY t.ingested_at DESC
        """
        return self._run_query(query)

    # ── Deal-team ownership + triage ─────────────────────────────────────────
    # See docs/Averroes_Deal_Pipeline_Process.pdf. Both setters live here so
    # every page that changes an owner or a track goes through the same write,
    # rather than each page issuing its own SQL.

    OWNERS = ("Bea", "Ishu", "Issam", "Marianna")
    # Stored track values. DISPLAY names differ and that is deliberate: the UI
    # says "Pass to Bea" (A), "Pass to Issam/Marianna" (B), "Not interested"
    # (kill) and "Talk later" (later). The stored values are never renamed —
    # renaming a stored value while live code writes it is how the stage-rename
    # migration corrupted 18 rows (see CLAUDE.md 2a).
    #   later = warm but not now. Parked silently (no reminders), then
    #   resurfaces on the Responded page for a fresh decision 6 months after
    #   triaged_at — DERIVED from the timestamp at read time, no cron, no
    #   second copy of the fact.
    TRACKS = ("A", "B", "kill", "later")

    # WHY a company was parked - the fixed 2-3 word buckets Ishu picks from
    # when clicking Talk later / Not interested (agreed 27 Aug 2026). One
    # shared list for both: the track already says WHICH section it is in.
    PARK_REASONS = (
        "Too early", "Fundraising instead", "Bad timing", "In another process",
        "Revisit next year", "Not selling", "Too small", "Too large",
        "Sector mismatch", "Weak financials", "Valuation gap", "Unresponsive",
        "Founder concerns", "Chose another buyer", "Other",
    )

    def set_assignment_ready(self, name: str, on: bool = True, by: str = "Ishu Ratna") -> bool:
        """Move a Responded company between Nurture and Assignment ready."""
        if not self.client:
            return False
        job = self.client.query(
            f"""UPDATE `{self.table_id}` SET
                    assignment_ready_at = {"CURRENT_TIMESTAMP()" if on else "NULL"}
                WHERE LOWER(name) = LOWER(@name)""",
            job_config=bigquery.QueryJobConfig(query_parameters=[
                bigquery.ScalarQueryParameter("name", "STRING", name)]))
        job.result()
        self.add_activity_note(
            name,
            "Marked ready to assign: the conversation has matured and needs a routing decision."
            if on else "Moved back to Nurture: the conversation needs more time before routing.",
            created_by=by)
        return int(job.num_dml_affected_rows or 0) > 0

    def set_owner(self, name: str, owner: str) -> bool:
        """Assign who is managing a company. One field, and it changes hands
        on loop-in, so per-person open counts derive straight from it.

        Validation runs BEFORE the client check on purpose: a bad value is a
        bad value whether or not BigQuery is reachable, and the caller should
        hear about it either way rather than getting a silent False.
        """
        owner = (owner or "").strip()
        if owner and owner not in self.OWNERS:
            raise ValueError(f"Unknown owner '{owner}'. Expected one of {', '.join(self.OWNERS)} or blank to clear.")
        if not self.client:
            return False
        job = self.client.query(
            f"UPDATE `{self.table_id}` SET owner = @owner WHERE LOWER(name) = LOWER(@name)",
            job_config=bigquery.QueryJobConfig(query_parameters=[
                bigquery.ScalarQueryParameter("owner", "STRING", owner),
                bigquery.ScalarQueryParameter("name", "STRING", name),
            ]))
        job.result()
        return int(job.num_dml_affected_rows or 0) > 0

    def set_track(self, name: str, track: str, owner: str = None,
                  reason: str = None, reason_detail: str = None) -> bool:
        """Record Ishu's triage decision. triaged_at stamps when the DECISION
        was made (event time, not processing time), and is refreshed on a
        re-triage because the current decision is what matters operationally.
        `owner` is optional so triage-and-assign is a single write.

        PARK REASONS travel with the SAME write: a park (kill/later) stores
        the bucket + optional detail, and any move to a live track (or a
        clear) wipes them - a reason describes the CURRENT parking, never a
        past one.

        All values are validated BEFORE the client check, so a typo raises
        rather than silently returning False.
        """
        track = (track or "").strip()
        if track and track not in self.TRACKS:
            raise ValueError(f"Unknown track '{track}'. Expected one of {', '.join(self.TRACKS)} or blank to clear.")
        if owner is not None:
            owner = (owner or "").strip()
            if owner and owner not in self.OWNERS:
                raise ValueError(f"Unknown owner '{owner}'. Expected one of {', '.join(self.OWNERS)} or blank to clear.")
        parked = track in ("kill", "later")
        reason = (reason or "").strip()
        if parked and reason and reason not in self.PARK_REASONS:
            raise ValueError(f"Unknown park reason '{reason}'. Expected one of {', '.join(self.PARK_REASONS)}.")
        if not self.client:
            return False
        sets = ["track = @track",
                "triaged_at = CASE WHEN @track != '' THEN CURRENT_TIMESTAMP() ELSE NULL END",
                "park_reason = @p_reason", "park_reason_detail = @p_detail"]
        params = [bigquery.ScalarQueryParameter("track", "STRING", track),
                  bigquery.ScalarQueryParameter("p_reason", "STRING", reason if parked else ""),
                  bigquery.ScalarQueryParameter("p_detail", "STRING",
                                                (reason_detail or "").strip()[:600] if parked else ""),
                  bigquery.ScalarQueryParameter("name", "STRING", name)]
        if owner is not None:
            sets.append("owner = @owner")
            params.append(bigquery.ScalarQueryParameter("owner", "STRING", owner))
        job = self.client.query(
            f"UPDATE `{self.table_id}` SET {', '.join(sets)} WHERE LOWER(name) = LOWER(@name)",
            job_config=bigquery.QueryJobConfig(query_parameters=params))
        job.result()
        return int(job.num_dml_affected_rows or 0) > 0

    def get_responded(self) -> List[Dict]:
        """The Responded page: every company sitting at Responded or beyond.

        DRIVEN BY STATUS, not by the email log. That is the whole point — the
        Pipeline's Responded column counts status, so if this page selected on a
        different condition the two numbers could never agree, which is exactly
        the bug that put companies on this page that the board did not show and
        vice versa. The reconciler keeps status honest; this page then renders
        whatever status says, so the counts reconcile by construction.

        The email counts are still DERIVED from email_log rather than stored on
        the company: email_log already holds that fact and a second copy would be
        one more thing to keep in sync. sent_count says how far down the sequence
        we are; last_direction says whether the ball is with them or with us. A
        company kept in Responded by a human answer has no logged reply, so its
        counts come back zero and null rather than the row disappearing.
        """
        if not self.client:
            return []
        try:
            return self._run_query(f"""
                WITH agg AS ({self._genuine_reply_sql()})
                SELECT t.name, t.status, t.sector, t.website, t.contact_name, t.contact_email,
                       t.averroes_fit_score, t.revenue_band, t.revenue_estimate_m,
                       t.size_bucket, t.action_bucket, t.unfit_reason,
                       t.owner, t.track, CAST(t.triaged_at AS STRING) AS triaged_at,
                       t.park_reason, t.park_reason_detail,
                       CAST(t.assignment_ready_at AS STRING) AS assignment_ready_at,
                       CAST(t.reply_exempt_at AS STRING) AS reply_exempt_at,
                       t.reply_exempt_by,
                       IFNULL(a.sent_count, 0) AS sent_count,
                       IFNULL(a.recv_count, 0) AS recv_count,
                       a.last_direction,
                       CAST(a.last_msg_at AS STRING)   AS last_msg_at,
                       CAST(a.last_reply_at AS STRING) AS last_reply_at,
                       TIMESTAMP_DIFF(CURRENT_TIMESTAMP(), a.last_reply_at, DAY) AS days_since_reply
                FROM `{self.table_id}` t
                LEFT JOIN agg a ON a.entity_name = t.name
                WHERE t.status IN ('Responded', 'Meeting', 'DD', 'Offer')
                  AND t.hidden_at IS NULL
                  AND IFNULL(t.source, '') != 'Internal Test'
                ORDER BY a.last_reply_at DESC NULLS LAST, t.name
            """)
        except Exception as e:
            logger.error(f"get_responded failed: {e}")
            return []

    def get_received_log(self, limit: int = 5000, entity_type: str = "company") -> List[Dict]:
        """Every inbound company message already in email_log.

        subject and snippet are stored, so an out-of-office that was logged
        BEFORE detection existed can be re-read from here — no mailbox access,
        no re-sync, no cost. This is what makes a retro pass possible.
        """
        if not self.client:
            return []
        log = f"{self.project_id}.{self.dataset_id}.email_log"
        try:
            return self._run_query(f"""
                SELECT message_id, entity_name, subject, snippet,
                       IFNULL(counterparty_email, '') AS counterparty_email,
                       IFNULL(classification, '') AS classification,
                       CAST(sent_at AS STRING) AS sent_at
                FROM `{log}`
                WHERE entity_type = @etype AND direction = 'received'
                ORDER BY sent_at DESC
                LIMIT {max(1, int(limit))}
            """, params=[bigquery.ScalarQueryParameter("etype", "STRING", entity_type)])
        except Exception as e:
            logger.error(f"get_received_log failed: {e}")
            return []

    def mark_emails_classification(self, message_ids: List[str], classification: str) -> int:
        """Batch-set classification on logged messages. One statement, not one
        per row, so a backfill over thousands of rows stays cheap."""
        if not self.client or not message_ids:
            return 0
        log = f"{self.project_id}.{self.dataset_id}.email_log"
        job = self.client.query(
            f"UPDATE `{log}` SET classification = @cls WHERE message_id IN UNNEST(@ids)",
            job_config=bigquery.QueryJobConfig(query_parameters=[
                bigquery.ScalarQueryParameter("cls", "STRING", classification),
                bigquery.ArrayQueryParameter("ids", "STRING", message_ids),
            ]))
        job.result()
        return int(job.num_dml_affected_rows or 0)

    def genuine_reply_names(self) -> set:
        """Companies with at least one inbound that is NOT an autoresponder.

        Built on the shared predicate rather than its own copy of the WHERE
        clause, so it cannot drift from what the reply rule considers a reply.
        """
        if not self.client:
            return set()
        try:
            rows = self.client.query(f"""
                SELECT entity_name FROM ({self._genuine_reply_sql()})
                WHERE recv_count > 0
            """).result()
            return {r.entity_name for r in rows}
        except Exception as e:
            logger.error(f"genuine_reply_names failed: {e}")
            return set()

    def prior_sends_to(self, address: str) -> Dict:
        """How many times we have ever emailed this ADDRESS, across every
        company row: {"count", "last_sent"}. Feeds the repeat blocker
        (outreach_service.repeat_outreach_block).

        Two sources, because each alone has a blind spot. email_log is the
        mailbox's own record (the sync files every outbound message from All
        Mail), so it sees sends made from an inbox and sends made under
        another row's name, but only after the next sync. The targets row is
        stamped by the send itself, so it covers the hours before that sync.
        A row pulled back by the delivery check has its stamp cleared, so a
        send that never left is not counted."""
        addr = (address or "").strip().lower()
        if not addr or "@" not in addr:
            return {"count": 0, "last_sent": ""}
        log = f"{self.project_id}.{self.dataset_id}.email_log"
        # Straight to the client, NOT _run_query: that helper swallows errors
        # and returns [], which here would read as "never emailed" and wave
        # the send through. A failed check must raise so the send is refused.
        job = self.client.query(f"""
            SELECT
              (SELECT COUNT(*) FROM `{log}`
                WHERE direction = 'sent' AND LOWER(counterparty_email) = @a) AS logged,
              (SELECT CAST(MAX(sent_at) AS STRING) FROM `{log}`
                WHERE direction = 'sent' AND LOWER(counterparty_email) = @a) AS last_logged,
              (SELECT COUNT(*) FROM `{self.table_id}`
                WHERE outreach_sent_at IS NOT NULL AND LOWER(outreach_draft_to) = @a
                  AND IFNULL(source, '') != 'Internal Test') AS stamped,
              (SELECT CAST(MAX(outreach_sent_at) AS STRING) FROM `{self.table_id}`
                WHERE outreach_sent_at IS NOT NULL AND LOWER(outreach_draft_to) = @a
                  AND IFNULL(source, '') != 'Internal Test') AS last_stamped
        """, job_config=bigquery.QueryJobConfig(
            query_parameters=[bigquery.ScalarQueryParameter("a", "STRING", addr)]))
        rows = [dict(x) for x in job.result()]
        if not rows:
            raise RuntimeError("repeat check returned no row")
        r = rows[0]
        logged, stamped = int(r.get("logged") or 0), int(r.get("stamped") or 0)
        return {"count": max(logged, stamped),
                "last_sent": max(str(r.get("last_logged") or ""), str(r.get("last_stamped") or ""))}

    def pull_back_undelivered(self, name: str, reason: str, dead_address: str = "",
                              kind: str = "bounced") -> bool:
        """Return a company to Qualified because the outreach never reached anyone.

        Called for a bounce (the address is dead) and for a send that never
        appeared in the mailbox (SMTP said fine, nothing was filed). Both mean the
        same thing operationally: nobody read our email, so the company is not
        'Contacted' — it is waiting to be contacted.

        Everything premised on the send is cleared so the Outreach button resets
        and the company re-enters the queue properly:
          * outreach_sent_at   -> NULL   (otherwise it looks emailed forever, and
                                          the reply rule would send it to
                                          Contacted rather than Qualified)
          * contacted_at       -> NULL   (first-entry stamps are normally
                                          permanent, but this entry never happened)
          * contact_email      -> NULL on a bounce, moved to bounced_email so the
                                  contact waterfall cannot re-suggest a dead box
        """
        if not self.client:
            return False
        clear_contact = bool(dead_address)
        sets = [
            "status = 'Qualified'",
            "stage_set_by = 'machine'",
            "stage_entered_at = CURRENT_TIMESTAMP()",
            "outreach_sent_at = NULL",
            "contacted_at = NULL",
            "delivery_status = @kind",
            "delivery_checked_at = CURRENT_TIMESTAMP()",
            "delivery_note = @reason",
        ]
        params = [
            bigquery.ScalarQueryParameter("kind", "STRING", kind),
            bigquery.ScalarQueryParameter("reason", "STRING", reason[:500]),
            bigquery.ScalarQueryParameter("name", "STRING", name),
        ]
        if clear_contact:
            sets += ["bounced_email = @dead", "contact_email = NULL",
                     "outreach_draft_to = NULL"]
            params.append(bigquery.ScalarQueryParameter("dead", "STRING", dead_address))
        try:
            self.client.query(
                f"UPDATE `{self.table_id}` SET {', '.join(sets)} WHERE name = @name",
                job_config=bigquery.QueryJobConfig(query_parameters=params)).result()
            # Both rows, always. The note explains it to a human; the
            # status_change makes the move visible to reconciliation. Writing
            # status without a status_change is what created rows no
            # reconciliation could reason about.
            self._log_activity(name, "status_change", "delivery-check",
                               old_status="Contacted", new_status="Qualified")
            self.add_activity_note(
                name,
                (f"Outreach bounced: {reason}. Address {dead_address} cleared and kept on record; "
                 f"back to Qualified so a new contact can be found."
                 if clear_contact else
                 f"Outreach never reached the mailbox: {reason}. Back to Qualified to be re-sent."),
                created_by="delivery-check")
            return True
        except Exception as e:
            logger.warning(f"pull_back_undelivered failed for {name}: {e}")
            return False

    def latest_send_times(self) -> Dict[str, str]:
        """Company -> timestamp of our NEWEST outbound email, from email_log.

        Exists for the delivery check's supersede rule (the Cezanne HR bug,
        28 Aug 2026): a bounce only invalidates the send it bounced against.
        If we re-sent AFTER the bounce (usually to a fixed address), the old
        bounce is stale history - the new send is judged on its own fate."""
        if not self.client:
            return {}
        try:
            return {r["entity_name"]: r["last_sent"] for r in self._run_query(
                f"""SELECT entity_name, CAST(MAX(sent_at) AS STRING) AS last_sent
                    FROM `{self.project_id}.{self.dataset_id}.email_log`
                    WHERE entity_type = 'company' AND direction = 'sent'
                    GROUP BY entity_name""")}
        except Exception as e:
            logger.warning(f"latest_send_times failed: {e}")
            return {}

    def mark_delivered(self, names: List[str]) -> int:
        """Record that an outbound message for these companies is in the mailbox.
        Positive evidence, so a later check does not re-examine them from scratch."""
        if not self.client or not names:
            return 0
        job = self.client.query(
            f"""UPDATE `{self.table_id}`
                SET delivery_status = 'delivered', delivery_checked_at = CURRENT_TIMESTAMP()
                WHERE name IN UNNEST(@names)
                  AND IFNULL(delivery_status, '') != 'delivered'""",
            job_config=bigquery.QueryJobConfig(query_parameters=[
                bigquery.ArrayQueryParameter("names", "STRING", names)]))
        job.result()
        return int(job.num_dml_affected_rows or 0)

    def unverified_sends(self, window_days: int = 30, grace_hours: int = 12) -> List[Dict]:
        """Companies in Contacted whose outbound email is NOWHERE in the mailbox.

        The sync reads Gmail's All Mail, which includes Sent, so a company we
        emailed must have a direction='sent' row in email_log. If it has none, the
        SMTP call reported success but nothing was filed, and nobody received it.

        TWO GUARDS, both essential, because a false positive throws a live
        conversation back to Qualified:

          window_days — only consider sends INSIDE the period the sync has
            actually scanned. A company emailed 60 days ago has no sent row after
            a 30-day sync simply because nothing looked that far back. Without
            this guard a shallow sync would demote the entire back catalogue.

          grace_hours — ignore very recent sends. Gmail does not file a message in
            Sent instantly, and the sync may run seconds after the send.
        """
        if not self.client:
            return []
        log = f"{self.project_id}.{self.dataset_id}.email_log"
        try:
            return self._run_query(f"""
                WITH sent AS (
                    SELECT DISTINCT entity_name FROM `{log}`
                    WHERE entity_type = 'company' AND direction = 'sent'
                )
                SELECT t.name, CAST(t.outreach_sent_at AS STRING) AS outreach_sent_at,
                       IFNULL(t.contact_email, '') AS contact_email
                FROM `{self.table_id}` t
                LEFT JOIN sent s ON s.entity_name = t.name
                WHERE t.status = 'Contacted'
                  AND t.outreach_sent_at IS NOT NULL
                  AND s.entity_name IS NULL
                  AND t.hidden_at IS NULL
                  AND IFNULL(t.source, '') != 'Internal Test'
                  AND t.outreach_sent_at >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL {int(window_days)} DAY)
                  AND t.outreach_sent_at <= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL {int(grace_hours)} HOUR)
                ORDER BY t.outreach_sent_at
            """)
        except Exception as e:
            logger.error(f"unverified_sends failed: {e}")
            return []

    # ── Email documents: attachments founders send us ───────────────────────
    # Files live in GCS; THIS table is the single source of truth about what
    # exists, where it is, and what the AI read in it. Dedupe key is
    # (message_id, filename): the same email re-synced must never file twice.

    def _ensure_email_docs_table(self) -> str:
        table_id = f"{self.project_id}.{self.dataset_id}.email_documents"
        try:
            self.client.get_table(table_id)
        except Exception:
            schema = [bigquery.SchemaField(n, t) for n, t in [
                ("company_name", "STRING"), ("filename", "STRING"),
                ("gcs_path", "STRING"), ("content_type", "STRING"),
                ("content_sha256", "STRING"),
                ("size_bytes", "INT64"), ("message_id", "STRING"),
                ("email_subject", "STRING"), ("sender_email", "STRING"),
                ("received_at", "TIMESTAMP"), ("saved_at", "TIMESTAMP"),
                ("ai_summary", "STRING"), ("ai_updates", "STRING"),
                ("pending_updates", "STRING"), ("pending_resolved_at", "TIMESTAMP"),
                ("read_error", "STRING"),
            ]]
            self.client.create_table(bigquery.Table(table_id, schema=schema))
            logger.info("Created email_documents table")
        # Document SmartFill (7 Sep 2026): conflicts awaiting Ishu's confirmation
        # live on the document row - a fact about the document, not a second
        # copy of company state. Older tables gain the columns in place.
        if not getattr(self, "_email_docs_cols_ok", False):
            try:
                self.client.query(f"""ALTER TABLE `{table_id}`
                    ADD COLUMN IF NOT EXISTS pending_updates STRING,
                    ADD COLUMN IF NOT EXISTS pending_resolved_at TIMESTAMP,
                    ADD COLUMN IF NOT EXISTS read_error STRING""").result()
            except Exception as e:
                logger.warning(f"email_documents column check: {e}")
            self._email_docs_cols_ok = True
        return table_id

    def email_doc_exists(self, message_id: str, filename: str) -> bool:
        if not self.client:
            return False
        t = self._ensure_email_docs_table()
        try:
            rows = list(self.client.query(
                f"SELECT 1 FROM `{t}` WHERE message_id = @m AND filename = @f LIMIT 1",
                job_config=bigquery.QueryJobConfig(query_parameters=[
                    bigquery.ScalarQueryParameter("m", "STRING", message_id),
                    bigquery.ScalarQueryParameter("f", "STRING", filename),
                ])).result())
            return bool(rows)
        except Exception:
            return False

    def email_doc_hash_exists(self, company_name: str, sha256: str) -> bool:
        """Identical bytes already filed for this company? The cost guard that
        stops a thread's repeated signature logo filing (and being AI-read)
        once per email."""
        if not self.client or not sha256:
            return False
        t = self._ensure_email_docs_table()
        try:
            rows = list(self.client.query(
                f"SELECT 1 FROM `{t}` WHERE company_name = @c AND content_sha256 = @s LIMIT 1",
                job_config=bigquery.QueryJobConfig(query_parameters=[
                    bigquery.ScalarQueryParameter("c", "STRING", company_name),
                    bigquery.ScalarQueryParameter("s", "STRING", sha256),
                ])).result())
            return bool(rows)
        except Exception:
            return False

    def save_email_doc(self, meta: Dict) -> bool:
        if not self.client:
            return False
        t = self._ensure_email_docs_table()
        try:
            self.client.query(f"""
                INSERT INTO `{t}` (company_name, filename, gcs_path, content_type, content_sha256,
                                   size_bytes, message_id, email_subject, sender_email,
                                   received_at, saved_at, ai_summary, ai_updates, pending_updates, read_error)
                VALUES (@c, @f, @g, @ct, @sha, @sz, @m, @subj, @from, @recv, CURRENT_TIMESTAMP(), @sum, @upd, @pend, @rerr)
            """, job_config=bigquery.QueryJobConfig(query_parameters=[
                bigquery.ScalarQueryParameter("pend", "STRING", meta.get("pending_updates") or ""),
                bigquery.ScalarQueryParameter("rerr", "STRING", meta.get("read_error") or ""),
                bigquery.ScalarQueryParameter("c", "STRING", meta.get("company_name") or ""),
                bigquery.ScalarQueryParameter("f", "STRING", meta.get("filename") or ""),
                bigquery.ScalarQueryParameter("g", "STRING", meta.get("gcs_path") or ""),
                bigquery.ScalarQueryParameter("ct", "STRING", meta.get("content_type") or ""),
                bigquery.ScalarQueryParameter("sha", "STRING", meta.get("content_sha256") or ""),
                bigquery.ScalarQueryParameter("sz", "INT64", int(meta.get("size_bytes") or 0)),
                bigquery.ScalarQueryParameter("m", "STRING", meta.get("message_id") or ""),
                bigquery.ScalarQueryParameter("subj", "STRING", meta.get("email_subject") or ""),
                bigquery.ScalarQueryParameter("from", "STRING", meta.get("sender_email") or ""),
                bigquery.ScalarQueryParameter("recv", "TIMESTAMP", meta.get("received_at")),
                bigquery.ScalarQueryParameter("sum", "STRING", meta.get("ai_summary") or ""),
                bigquery.ScalarQueryParameter("upd", "STRING", meta.get("ai_updates") or ""),
            ])).result()
            return True
        except Exception as e:
            logger.error(f"save_email_doc failed for {meta.get('filename')}: {e}")
            return False

    def get_email_docs(self, company_name: str) -> List[Dict]:
        if not self.client:
            return []
        t = self._ensure_email_docs_table()
        try:
            return self._run_query(f"""
                SELECT filename, gcs_path, content_type, size_bytes,
                       email_subject, sender_email,
                       CAST(received_at AS STRING) AS received_at,
                       ai_summary, ai_updates,
                       IFNULL(pending_updates, '') AS pending_updates,
                       CAST(pending_resolved_at AS STRING) AS pending_resolved_at,
                       IFNULL(read_error, '') AS read_error
                FROM `{t}` WHERE company_name = @c
                ORDER BY received_at DESC
            """, params=[bigquery.ScalarQueryParameter("c", "STRING", company_name)])
        except Exception as e:
            logger.error(f"get_email_docs failed for {company_name}: {e}")
            return []

    def get_email_doc(self, company_name: str, gcs_path: str) -> Optional[Dict]:
        docs = [d for d in self.get_email_docs(company_name) if d.get("gcs_path") == gcs_path]
        return docs[0] if docs else None

    def resolve_email_doc_pending(self, gcs_path: str, decisions: Dict) -> bool:
        """Close the review on one document: pending_updates becomes the record
        of what was accepted/declined and pending_resolved_at is stamped, so
        the profile stops asking and the decision is auditable."""
        if not self.client:
            return False
        t = self._ensure_email_docs_table()
        try:
            self.client.query(f"""
                UPDATE `{t}` SET pending_updates = @d, pending_resolved_at = CURRENT_TIMESTAMP()
                WHERE gcs_path = @g
            """, job_config=bigquery.QueryJobConfig(query_parameters=[
                bigquery.ScalarQueryParameter("d", "STRING", json.dumps(decisions)),
                bigquery.ScalarQueryParameter("g", "STRING", gcs_path),
            ])).result()
            return True
        except Exception as e:
            logger.error(f"resolve_email_doc_pending failed for {gcs_path}: {e}")
            return False

    # ── company_financials: multi-year, multi-metric store ─────────────────────
    # One row per (company, period_end, metric, segment). Sources: Companies
    # House filings, founder documents (Document SmartFill), imports. The
    # legacy revenue_y1..y3 etc. columns on targets are a PROJECTION of the
    # latest three actual years (services/doc_smartfill.project_to_columns),
    # rewritten after every change here, never edited independently.

    def _ensure_financials_table(self) -> str:
        table_id = f"{self.project_id}.{self.dataset_id}.company_financials"
        if getattr(self, "_fin_table_ok", False):
            return table_id
        try:
            self.client.get_table(table_id)
        except Exception:
            schema = [bigquery.SchemaField(n, t) for n, t in [
                ("company_name", "STRING"), ("period_end", "STRING"),
                ("metric", "STRING"), ("segment", "STRING"),
                ("value", "FLOAT64"), ("unit", "STRING"), ("basis", "STRING"),
                ("source", "STRING"), ("evidence", "STRING"),
                ("recorded_at", "TIMESTAMP"), ("recorded_by", "STRING"),
            ]]
            self.client.create_table(bigquery.Table(table_id, schema=schema))
            logger.info("Created company_financials table")
        self._fin_table_ok = True
        return table_id

    def get_financials(self, company_name: str) -> List[Dict]:
        if not self.client:
            return []
        t = self._ensure_financials_table()
        try:
            return self._run_query(f"""
                SELECT period_end, metric, IFNULL(segment, '') AS segment, value, unit, basis,
                       source, evidence, CAST(recorded_at AS STRING) AS recorded_at
                FROM `{t}` WHERE company_name = @c
                ORDER BY period_end DESC, metric, segment
            """, params=[bigquery.ScalarQueryParameter("c", "STRING", company_name)])
        except Exception as e:
            logger.error(f"get_financials failed for {company_name}: {e}")
            return []

    def upsert_financials(self, company_name: str, cells: List[Dict], source: str,
                          recorded_by: str = "system") -> int:
        """MERGE cells into the store on (company, period_end, metric, segment).
        A cell's own 'source' wins over the call-level one. Returns cells written."""
        if not self.client or not cells:
            return 0
        t = self._ensure_financials_table()
        rows, params = [], []
        for i, c in enumerate(cells):
            rows.append(f"(@c, @p{i}, @m{i}, @s{i}, @v{i}, @u{i}, @b{i}, @src{i}, @e{i})")
            params += [
                bigquery.ScalarQueryParameter(f"p{i}", "STRING", c["period_end"]),
                bigquery.ScalarQueryParameter(f"m{i}", "STRING", c["metric"]),
                bigquery.ScalarQueryParameter(f"s{i}", "STRING", c.get("segment") or ""),
                bigquery.ScalarQueryParameter(f"v{i}", "FLOAT64", float(c["value"])),
                bigquery.ScalarQueryParameter(f"u{i}", "STRING", c.get("unit") or "GBP"),
                bigquery.ScalarQueryParameter(f"b{i}", "STRING", c.get("basis") or "actual"),
                bigquery.ScalarQueryParameter(f"src{i}", "STRING", c.get("source") or source),
                bigquery.ScalarQueryParameter(f"e{i}", "STRING", (c.get("evidence") or "")[:500]),
            ]
        params += [bigquery.ScalarQueryParameter("c", "STRING", company_name),
                   bigquery.ScalarQueryParameter("by", "STRING", recorded_by)]
        query = f"""
            MERGE `{t}` T
            USING (SELECT * FROM UNNEST([STRUCT<company_name STRING, period_end STRING, metric STRING,
                   segment STRING, value FLOAT64, unit STRING, basis STRING, source STRING, evidence STRING>
                   {', '.join(rows)}])) S
            ON T.company_name = S.company_name AND T.period_end = S.period_end
               AND T.metric = S.metric AND IFNULL(T.segment, '') = S.segment
            WHEN MATCHED THEN UPDATE SET value = S.value, unit = S.unit, basis = S.basis,
                 source = S.source, evidence = S.evidence, recorded_at = CURRENT_TIMESTAMP(), recorded_by = @by
            WHEN NOT MATCHED THEN INSERT (company_name, period_end, metric, segment, value, unit, basis,
                 source, evidence, recorded_at, recorded_by)
                 VALUES (S.company_name, S.period_end, S.metric, S.segment, S.value, S.unit, S.basis,
                 S.source, S.evidence, CURRENT_TIMESTAMP(), @by)
        """
        self.client.query(query, job_config=bigquery.QueryJobConfig(query_parameters=params)).result()
        return len(cells)

    def ensure_financials_seeded(self, company_row: Dict) -> List[Dict]:
        """First touch of a company: copy its legacy y1..y3 figures into the
        store (source = Companies House when a CH number is on the row), so a
        document adds to what we hold instead of appearing to replace it.
        Returns the store's rows for the company afterwards."""
        from services.doc_smartfill import cells_from_record
        name = company_row.get("name")
        rows = self.get_financials(name)
        src = "Companies House" if company_row.get("ch_company_number") else "Record (import)"
        cells = cells_from_record(company_row, src)
        # FILL-ONLY top-up, every read: a (period, metric) the store already
        # holds is never touched; only figures on the record with no cell yet
        # are added. This is how an older Companies House year (ch_history
        # goes back six years, the y-columns three) or a Gain "FY2025" revenue
        # uploaded AFTER the first seed reaches the year columns (17 Sep 2026).
        # Costs nothing when there is nothing to add: no write is issued.
        held = {(r["period_end"], r["metric"], r.get("segment") or "") for r in rows}
        new = [c for c in cells if (c["period_end"], c["metric"], "") not in held]
        if new:
            try:
                self.upsert_financials(name, new, src, recorded_by="seed")
                rows = self.get_financials(name)
            except Exception as e:
                logger.warning(f"financials seed failed for {name}: {e}")
        return rows

    def project_financials(self, company_name: str) -> Dict:
        """Rewrite the legacy columns from the store. Returns the column map."""
        from services.doc_smartfill import project_to_columns, COLUMN_TYPES
        cells = self.get_financials(company_name)
        writes = project_to_columns(cells)
        if not self.client:
            return writes
        sets, params = [], []
        for i, (col, val) in enumerate(writes.items()):
            t = COLUMN_TYPES.get(col, "FLOAT64")
            sets.append(f"{col} = @v{i}")
            params.append(bigquery.ScalarQueryParameter(
                f"v{i}", t, None if val is None else (str(val) if t == "STRING" else float(val))))
        params.append(bigquery.ScalarQueryParameter("name", "STRING", company_name))
        self.client.query(f"UPDATE `{self.table_id}` SET {', '.join(sets)} WHERE name = @name",
                          job_config=bigquery.QueryJobConfig(query_parameters=params)).result()
        return writes

    # ── sync_runs: the record of every email sync, so a browser whose
    #    connection dropped mid-run can still learn how the run ended ─────────
    def _ensure_sync_runs_table(self) -> str:
        t = f"{self.project_id}.{self.dataset_id}.sync_runs"
        if getattr(self, "_sync_runs_ok", False):
            return t
        try:
            self.client.get_table(t)
        except Exception:
            self.client.create_table(bigquery.Table(t, schema=[bigquery.SchemaField(n, ty) for n, ty in [
                ("started_at", "TIMESTAMP"), ("finished_at", "TIMESTAMP"), ("ok", "BOOL"),
                ("message", "STRING"), ("result_json", "STRING"), ("days", "INT64"), ("deep", "BOOL")]]))
        self._sync_runs_ok = True
        return t

    def record_sync_run(self, started_at, ok: bool, message: str, result: Optional[Dict],
                        days: int, deep: bool) -> None:
        if not self.client:
            return
        try:
            t = self._ensure_sync_runs_table()
            self.client.query(f"""INSERT INTO `{t}` (started_at, finished_at, ok, message, result_json, days, deep)
                                  VALUES (@s, CURRENT_TIMESTAMP(), @ok, @m, @r, @d, @deep)""",
                              job_config=bigquery.QueryJobConfig(query_parameters=[
                                  bigquery.ScalarQueryParameter("s", "TIMESTAMP", started_at),
                                  bigquery.ScalarQueryParameter("ok", "BOOL", ok),
                                  bigquery.ScalarQueryParameter("m", "STRING", (message or "")[:4000]),
                                  bigquery.ScalarQueryParameter("r", "STRING", json.dumps(result, default=str)[:60000] if result else ""),
                                  bigquery.ScalarQueryParameter("d", "INT64", int(days)),
                                  bigquery.ScalarQueryParameter("deep", "BOOL", bool(deep))])).result()
        except Exception as e:
            logger.warning(f"record_sync_run failed: {e}")

    def last_sync_run(self) -> Optional[Dict]:
        if not self.client:
            return None
        try:
            rows = self._run_query(f"""SELECT CAST(started_at AS STRING) AS started_at, CAST(finished_at AS STRING) AS finished_at,
                                              ok, message, days, deep
                                       FROM `{self._ensure_sync_runs_table()}` ORDER BY started_at DESC LIMIT 1""")
            return rows[0] if rows else None
        except Exception as e:
            logger.warning(f"last_sync_run failed: {e}")
            return None

    # ── Call notes (Granola meetings matched to a company) ───────────────────
    # One row per (granola_id, company). The note text is a COPY of what
    # Granola holds, keyed by Granola's id and stamped with Granola's
    # updated_at, so a re-sync refreshes it in place and never duplicates it.
    # The meeting time is the EVENT time (doctrine 3), never the sync time.

    def _ensure_call_notes_table(self) -> str:
        t = f"{self.project_id}.{self.dataset_id}.call_notes"
        if getattr(self, "_call_notes_ok", False):
            return t
        try:
            self.client.get_table(t)
        except Exception:
            self.client.create_table(bigquery.Table(t, schema=[bigquery.SchemaField(n, ty) for n, ty in [
                ("granola_id", "STRING"), ("entity_type", "STRING"), ("entity_name", "STRING"),
                ("title", "STRING"), ("meeting_at", "TIMESTAMP"), ("participants", "STRING"),
                ("body", "STRING"), ("web_url", "STRING"), ("owner_email", "STRING"),
                ("match_confidence", "STRING"), ("match_evidence", "STRING"),
                ("granola_updated_at", "TIMESTAMP"), ("synced_at", "TIMESTAMP"),
            ]]))
            logger.info("Created call_notes table")
        self._call_notes_ok = True
        return t

    def call_note_versions(self) -> Dict[str, str]:
        """granola_id -> granola_updated_at (ISO) for every stored note, so the
        sync skips a note that has not changed since we copied it."""
        if not self.client:
            return {}
        t = self._ensure_call_notes_table()
        rows = self._run_query(f"""SELECT granola_id, CAST(MAX(granola_updated_at) AS STRING) AS u
                                   FROM `{t}` GROUP BY granola_id""")
        return {r["granola_id"]: (r.get("u") or "") for r in rows}

    def upsert_call_note(self, note: Dict) -> bool:
        """MERGE on (granola_id, entity_name). `note` keys mirror the columns."""
        if not self.client:
            return False
        t = self._ensure_call_notes_table()
        try:
            self.client.query(f"""
                MERGE `{t}` T
                USING (SELECT @gid AS granola_id, @ename AS entity_name) S
                ON T.granola_id = S.granola_id AND T.entity_name = S.entity_name
                WHEN MATCHED THEN UPDATE SET
                    title = @title, meeting_at = @mat, participants = @parts, body = @body,
                    web_url = @url, owner_email = @owner, match_confidence = @conf,
                    match_evidence = @ev, granola_updated_at = @gupd, synced_at = CURRENT_TIMESTAMP()
                WHEN NOT MATCHED THEN INSERT
                    (granola_id, entity_type, entity_name, title, meeting_at, participants, body,
                     web_url, owner_email, match_confidence, match_evidence, granola_updated_at, synced_at)
                VALUES (@gid, @etype, @ename, @title, @mat, @parts, @body, @url, @owner, @conf, @ev,
                        @gupd, CURRENT_TIMESTAMP())
            """, job_config=bigquery.QueryJobConfig(query_parameters=[
                bigquery.ScalarQueryParameter("gid", "STRING", note["granola_id"]),
                bigquery.ScalarQueryParameter("etype", "STRING", note.get("entity_type") or "company"),
                bigquery.ScalarQueryParameter("ename", "STRING", note["entity_name"]),
                bigquery.ScalarQueryParameter("title", "STRING", (note.get("title") or "")[:1000]),
                bigquery.ScalarQueryParameter("mat", "TIMESTAMP", note.get("meeting_at")),
                bigquery.ScalarQueryParameter("parts", "STRING", (note.get("participants") or "")[:4000]),
                bigquery.ScalarQueryParameter("body", "STRING", (note.get("body") or "")[:200000]),
                bigquery.ScalarQueryParameter("url", "STRING", note.get("web_url") or ""),
                bigquery.ScalarQueryParameter("owner", "STRING", note.get("owner_email") or ""),
                bigquery.ScalarQueryParameter("conf", "STRING", note.get("match_confidence") or ""),
                bigquery.ScalarQueryParameter("ev", "STRING", (note.get("match_evidence") or "")[:1000]),
                bigquery.ScalarQueryParameter("gupd", "TIMESTAMP", note.get("granola_updated_at")),
            ])).result()
            return True
        except Exception as e:
            logger.error(f"upsert_call_note failed for {note.get('granola_id')}: {e}")
            return False

    def get_call_notes(self, entity_name: str, entity_type: str = "company") -> List[Dict]:
        if not self.client:
            return []
        t = self._ensure_call_notes_table()
        return self._run_query(f"""
            SELECT granola_id, title, CAST(meeting_at AS STRING) AS meeting_at, participants, body,
                   web_url, owner_email, match_confidence, match_evidence,
                   CAST(synced_at AS STRING) AS synced_at
            FROM `{t}` WHERE entity_type = @t AND LOWER(entity_name) = LOWER(@n)
            ORDER BY meeting_at DESC
        """, params=[bigquery.ScalarQueryParameter("t", "STRING", entity_type),
                     bigquery.ScalarQueryParameter("n", "STRING", entity_name)])

    # ── Aliases: codenames and advisers learnt from email ───────────────────
    def alias_index(self) -> Dict:
        """{codenames: {codename_lower -> company}, advisers: {email -> [companies]},
        entities: {company -> entry}} for the sync's fourth matching rung.
        Read once per sync from the rows that hold aliases (a handful)."""
        from services.thread_signals import parse_aliases
        if not self.client:
            return {}
        rows = self._run_query(f"""
            SELECT name, status, aliases, IFNULL(source, '') AS source
            FROM `{self.table_id}` WHERE aliases IS NOT NULL AND aliases != ''""")
        idx = {"codenames": {}, "advisers": {}, "entities": {}}
        for r in rows:
            a = parse_aliases(r.get("aliases"))
            idx["entities"][r["name"]] = {"type": "company", "name": r["name"], "status": r.get("status"),
                                          "is_test": r.get("source") == "Internal Test", "stored_cls": ""}
            for c in a["codenames"]:
                idx["codenames"][c.lower()] = r["name"]
            for e in a["advisers"]:
                idx["advisers"].setdefault(e.lower(), [])
                if r["name"] not in idx["advisers"][e.lower()]:
                    idx["advisers"][e.lower()].append(r["name"])
        return idx

    def learn_aliases(self, company_name: str, codenames=(), advisers=(), created_by: str = "email-sync") -> bool:
        """Union new codenames/advisers into the row's aliases. Returns True
        when something new was stored (and notes it on the card)."""
        from services.thread_signals import merge_aliases
        if not self.client:
            return False
        row = self._run_query(f"SELECT aliases FROM `{self.table_id}` WHERE name = @n LIMIT 1",
                              params=[bigquery.ScalarQueryParameter("n", "STRING", company_name)])
        current = row[0].get("aliases") if row else None
        merged, changed = merge_aliases(current, codenames, advisers)
        if not changed:
            return False
        self.client.query(f"UPDATE `{self.table_id}` SET aliases = @a WHERE name = @n",
                          job_config=bigquery.QueryJobConfig(query_parameters=[
                              bigquery.ScalarQueryParameter("a", "STRING", json.dumps(merged)),
                              bigquery.ScalarQueryParameter("n", "STRING", company_name)])).result()
        bits = []
        if codenames:
            bits.append("codename " + ", ".join(codenames))
        if advisers:
            bits.append("adviser " + ", ".join(advisers))
        self.add_activity_note(company_name, "Learnt from the email chain: " + "; ".join(bits), created_by=created_by)
        return True

    def stamp_meeting_invite(self, company_name: str, start, title: str, status: str, created_by: str = "email-sync") -> bool:
        """A calendar invite in the company's chain: the call is BOOKED (or
        cancelled). Stamps the row, never the stage."""
        if not self.client:
            return False
        if status == "cancelled":
            q = f"UPDATE `{self.table_id}` SET meeting_scheduled_at = NULL, meeting_invite_title = @t WHERE name = @n"
            params = [bigquery.ScalarQueryParameter("t", "STRING", f"Cancelled: {title or ''}"[:300]),
                      bigquery.ScalarQueryParameter("n", "STRING", company_name)]
        else:
            q = f"UPDATE `{self.table_id}` SET meeting_scheduled_at = @s, meeting_invite_title = @t WHERE name = @n"
            params = [bigquery.ScalarQueryParameter("s", "TIMESTAMP", start),
                      bigquery.ScalarQueryParameter("t", "STRING", (title or "")[:300]),
                      bigquery.ScalarQueryParameter("n", "STRING", company_name)]
        self.client.query(q, job_config=bigquery.QueryJobConfig(query_parameters=params)).result()
        when = start.strftime("%d %b %Y %H:%M") if start else "date not stated"
        self.add_activity_note(company_name,
                               ("Call cancelled: " if status == "cancelled" else "Call booked: ")
                               + f"{title or 'meeting'} ({when})", created_by=created_by)
        return True

    def call_note_candidates(self) -> List[Dict]:
        """Every company a call could belong to: Responded and later (Ishu,
        15 Oct 2026: 'responded companies with which I have had calls').
        Slim columns only; the matcher needs name, domains and status."""
        if not self.client:
            return []
        return self._run_query(f"""
            SELECT name, IFNULL(website, '') AS website, IFNULL(contact_email, '') AS contact_email,
                   IFNULL(status, '') AS status, IFNULL(track, '') AS track,
                   IFNULL(stage_set_by, '') AS stage_set_by, IFNULL(aliases, '') AS aliases
            FROM `{self.table_id}`
            WHERE status IN ('Responded', 'Meeting', 'DD', 'Offer', 'Won', 'Lost')
              AND IFNULL(source, '') != 'Internal Test'
        """)

    def get_message_id_entity_map(self) -> Dict[str, Dict]:
        """Every real logged Message-ID -> its entity, for thread matching in
        the sync. Synthetic dedup ids (no '<' prefix) are excluded: they never
        appear in a real reply's References header, so mapping them would only
        bloat the dict."""
        if not self.client:
            return {}
        log = f"{self.project_id}.{self.dataset_id}.email_log"
        try:
            rows = self.client.query(f"""
                SELECT message_id, entity_type, entity_name FROM `{log}`
                WHERE message_id LIKE '<%' AND IFNULL(entity_name, '') != ''
            """).result()
            return {r.message_id: {"type": r.entity_type, "name": r.entity_name}
                    for r in rows}
        except Exception as e:
            logger.error(f"get_message_id_entity_map failed: {e}")
            return {}

    def get_thread_ids(self, company_name: str, entity_type: str = "company") -> Dict:
        """The Message-IDs of the email thread with a company, for reply headers.

        Returns {"in_reply_to": newest id, "references": chronological ids}.
        Both empty when no thread exists.

        Only REAL Message-IDs are returned (they start with '<'): when a mailbox
        message had no Message-ID header the sync stores a synthetic fallback id
        for dedup, and putting a synthetic id into an In-Reply-To header would
        actively corrupt threading rather than merely miss it.
        """
        if not self.client:
            return {"in_reply_to": "", "references": ""}
        log = f"{self.project_id}.{self.dataset_id}.email_log"
        try:
            rows = self._run_query(f"""
                SELECT message_id FROM `{log}`
                WHERE entity_type = @etype AND entity_name = @name
                  AND message_id LIKE '<%'
                ORDER BY sent_at ASC
            """, params=[bigquery.ScalarQueryParameter("name", "STRING", company_name),
                         bigquery.ScalarQueryParameter("etype", "STRING", entity_type)])
        except Exception as e:
            logger.warning(f"get_thread_ids failed for {company_name}: {e}")
            return {"in_reply_to": "", "references": ""}
        ids = [r["message_id"] for r in rows if r.get("message_id")]
        if not ids:
            return {"in_reply_to": "", "references": ""}
        # References carries the chain, oldest first. Capped: RFC 5322 header
        # length limits are real, and old ids beyond the root add nothing.
        refs = ids[:1] + ids[-7:] if len(ids) > 8 else ids
        return {"in_reply_to": ids[-1], "references": " ".join(dict.fromkeys(refs))}

    def set_reply_exempt(self, name: str, by: str = "Ishu Ratna", on: bool = True) -> bool:
        """Pin (or unpin) a company against the email-log reply rule.

        Set when the user answers "keep it in Responded" to the confirmation
        prompt: they know something the mailbox does not, e.g. the founder rang
        instead of replying. Recorded with who said so and when, so the decision
        is auditable rather than an invisible exception.
        """
        if not self.client:
            return False
        job = self.client.query(
            f"""UPDATE `{self.table_id}` SET
                    reply_exempt_at = {"CURRENT_TIMESTAMP()" if on else "NULL"},
                    reply_exempt_by = {"@by" if on else "NULL"}
                WHERE LOWER(name) = LOWER(@name)""",
            job_config=bigquery.QueryJobConfig(query_parameters=[
                bigquery.ScalarQueryParameter("by", "STRING", by or "Ishu Ratna"),
                bigquery.ScalarQueryParameter("name", "STRING", name),
            ]))
        job.result()
        if on:
            self.add_activity_note(
                name, f"Kept in Responded by {by}: confirmed a genuine reply exists even though "
                      f"none is on record in the email log. The reply rule will skip this company.",
                created_by=by)
        return int(job.num_dml_affected_rows or 0) > 0

    def reconcile_reply_stages(self, dry_run: bool = False,
                              confirm_names: Optional[List[str]] = None) -> Dict:
        """Make status match the reply rule, in BOTH directions.

            emailed + genuine reply     -> Responded
            emailed + no genuine reply  -> Contacted

        Returns {"promote": [...], "demote": [...], "needs_confirmation": [...]}.

        WHY THIS REPLACED reconcile_unreplied_contacted: the old version could
        only demote a company whose move into Responded had an activity_log entry
        created_by 'email-sync'. In production 20 of 21 wrong rows had NO activity
        entry at all, because they were moved by the raw-SQL stage-rename
        migration, which logged nothing. The JOIN silently excluded exactly the
        rows that needed fixing, so the preview came back empty while the board
        stayed wrong. Auditing intent through the activity log was the mistake:
        the log records what happened, not what is true now. Truth comes from
        email_log, and a human who disagrees says so explicitly via
        reply_exempt_at.

        THREE OUTCOMES, not two:
          * promote   — a real reply exists and status has not caught up. Safe and
                        automatic: evidence is present.
          * demote    — no reply on record and email-sync put it there. Safe and
                        automatic: the machine is correcting the machine.
          * needs_confirmation — no reply on record but a HUMAN moved it, or
                        nothing records how it got there. Never silently
                        demoted; returned for the UI to ask about. Pass those
                        names back in confirm_names to demote them, or call
                        set_reply_exempt to keep them.

        Never touches Meeting / DD / Offer / Won / Lost: those carry real work and
        are only ever changed by a person. Internal Test is excluded, and so is
        any company already stamped reply_exempt_at.
        """
        empty = {"promote": [], "demote": [], "needs_confirmation": []}
        if not self.client:
            return empty
        confirmed = {n.strip().lower() for n in (confirm_names or []) if n and n.strip()}
        try:
            rows = list(self.client.query(f"""
                WITH agg AS ({self._genuine_reply_sql()}),
                -- Who last put this company into Responded, if anyone recorded it.
                -- Used ONLY to decide automatic vs ask-first, never to decide
                -- whether the row is wrong.
                last_move AS (
                    SELECT company_name, created_by
                    FROM (
                        SELECT company_name, created_by,
                               ROW_NUMBER() OVER (PARTITION BY company_name
                                                  ORDER BY created_at DESC) AS rn
                        FROM `{self.activity_table_id}`
                        WHERE action_type = 'status_change' AND new_status = 'Responded'
                    ) WHERE rn = 1
                )
                SELECT t.name, t.status,
                       IFNULL(a.recv_count, 0) AS recv_count,
                       t.outreach_sent_at IS NOT NULL AS emailed,
                       IFNULL(m.created_by, '') AS moved_by,
                       CAST(t.last_reply_at AS STRING) AS last_reply_at
                FROM `{self.table_id}` t
                LEFT JOIN agg a ON a.entity_name = t.name
                LEFT JOIN last_move m ON m.company_name = t.name
                WHERE t.status IN ('Contacted', 'Responded')
                  AND t.hidden_at IS NULL
                  AND t.reply_exempt_at IS NULL
                  AND IFNULL(t.source, '') != 'Internal Test'
            """).result())
        except Exception as e:
            logger.error(f"reconcile_reply_stages query failed: {e}")
            return empty

        buckets = {"promote": [], "demote": [], "ask": []}
        for r in rows:
            has_reply = int(r.recv_count or 0) > 0
            action, target = classify_reply_stage(
                r.status, has_reply, bool(r.emailed),
                moved_by=r.moved_by or "",
                confirmed=r.name.strip().lower() in confirmed)
            if not action:
                continue
            buckets[action].append({
                "name": r.name, "from": r.status, "to": target,
                "moved_by": r.moved_by or "(no record)",
                "reason": (f"{r.recv_count} genuine repl(y/ies) on record" if action == "promote"
                           else "no genuine reply in the email log"),
                "last_reply_at": r.last_reply_at,
            })
        promote, demote, ask = buckets["promote"], buckets["demote"], buckets["ask"]

        if dry_run:
            return {"promote": promote, "demote": demote, "needs_confirmation": ask}

        for item in promote:
            try:
                self.update_company_status(item["name"], "Responded", created_by="reply-rule")
                self.add_activity_note(
                    item["name"],
                    f"Advanced to Responded: {item['reason']}.", created_by="reply-rule")
            except Exception as e:
                logger.warning(f"Promote failed for {item['name']}: {e}")
        for item in demote:
            try:
                # Clear everything premised on a reply existing. Left in place
                # these keep the company looking answered: a reply chip on the
                # card, an action bucket, a suggested reply drafted from a
                # message that is not there.
                self.client.query(
                    f"""UPDATE `{self.table_id}` SET
                            last_reply_at = NULL, reply_classification = NULL,
                            action_bucket = NULL, action_rationale = NULL,
                            action_follow_up_date = NULL, action_set_at = NULL,
                            action_reply_subject = NULL, action_reply_body = NULL
                        WHERE name = @name""",
                    job_config=bigquery.QueryJobConfig(query_parameters=[
                        bigquery.ScalarQueryParameter("name", "STRING", item["name"]),
                    ])).result()
                self.update_company_status(item["name"], item["to"], created_by="reply-rule")
                self.add_activity_note(
                    item["name"],
                    f"Moved back to {item['to']}: no genuine reply from this company exists in "
                    f"the email log. An out-of-office autoresponder does not count as a reply.",
                    created_by="reply-rule")
            except Exception as e:
                logger.warning(f"Demote failed for {item['name']}: {e}")
        return {"promote": promote, "demote": demote, "needs_confirmation": ask}

    def hide_companies(self, names: List[str], by: str = "") -> int:
        """SOFT delete: stamp hidden_at so the row drops out of the Master
        Universe view. Nothing is deleted from BigQuery."""
        if not self.client or not names:
            return 0
        job = self.client.query(
            f"""UPDATE `{self.table_id}`
                SET hidden_at = CURRENT_TIMESTAMP(), hidden_by = @by
                WHERE name IN UNNEST(@names) AND hidden_at IS NULL""",
            job_config=bigquery.QueryJobConfig(query_parameters=[
                bigquery.ArrayQueryParameter("names", "STRING", names),
                bigquery.ScalarQueryParameter("by", "STRING", by or "user"),
            ]))
        job.result()
        return int(job.num_dml_affected_rows or 0)

    def unhide_companies(self, names: List[str]) -> int:
        """Restore soft-deleted rows to the view."""
        if not self.client or not names:
            return 0
        job = self.client.query(
            f"""UPDATE `{self.table_id}`
                SET hidden_at = NULL, hidden_by = NULL
                WHERE name IN UNNEST(@names)""",
            job_config=bigquery.QueryJobConfig(query_parameters=[
                bigquery.ArrayQueryParameter("names", "STRING", names),
            ]))
        job.result()
        return int(job.num_dml_affected_rows or 0)

    def hidden_count(self) -> int:
        if not self.client:
            return 0
        try:
            rows = list(self.client.query(
                f"SELECT COUNT(*) AS n FROM `{self.table_id}` WHERE hidden_at IS NOT NULL").result())
            return int(rows[0].n) if rows else 0
        except Exception:
            return 0

    def get_company_full(self, name: str) -> Optional[Dict]:
        """One company, every column (profile depth on demand)."""
        if not self.client:
            return None
        query = f"""SELECT t.*, {self._SENT_COLS} FROM `{self.table_id}` t
                    LEFT JOIN {self._sent_agg_sql()} s ON s.entity_name = t.name
                    WHERE LOWER(t.name) = LOWER(@name) LIMIT 1"""
        rows = self._run_query(query, [bigquery.ScalarQueryParameter("name", "STRING", name)])
        return rows[0] if rows else None

    def update_company_enrichment(self, company_name: str, enrichment_data: Dict) -> bool:
        if not self.client:
            return False
        contact_name = enrichment_data.get('contact_name', '')
        contact_email = enrichment_data.get('contact_email', '')
        linkedin_url = enrichment_data.get('linkedin_url', '')
        query = f"""
            UPDATE `{self.table_id}`
            SET 
                contact_name = @contact_name,
                contact_email = @contact_email,
                linkedin_url = @linkedin_url,
                status = 'Under Review'
            WHERE name = @name
        """
        job_config = bigquery.QueryJobConfig(
            query_parameters=[
                bigquery.ScalarQueryParameter("contact_name", "STRING", contact_name),
                bigquery.ScalarQueryParameter("contact_email", "STRING", contact_email),
                bigquery.ScalarQueryParameter("linkedin_url", "STRING", linkedin_url),
                bigquery.ScalarQueryParameter("name", "STRING", company_name)
            ]
        )
        try:
            query_job = self.client.query(query, job_config=job_config)
            query_job.result()
            return True
        except Exception as e:
            logger.error(f"Failed to update company in BigQuery: {e}")
            return False

    def get_unenriched_targets(self) -> List[Dict]:
        query = f"""
            SELECT name, website, sector, region FROM `{self.table_id}`
            WHERE (contact_name IS NULL OR contact_name = '')
               OR (contact_email IS NULL OR contact_email = '')
            LIMIT 50
        """
        return self._run_query(query)

    def _run_query(self, query: str, params: Optional[List] = None) -> List[Dict]:
        try:
            job_config = bigquery.QueryJobConfig(query_parameters=params) if params else None
            query_job = self.client.query(query, job_config=job_config)
            results = query_job.result()
            companies = []
            for row in results:
                c = dict(row)
                if 'ingested_at' in c and c['ingested_at']:
                    c['ingested_at'] = c['ingested_at'].isoformat()
                companies.append(c)
            return companies
        except Exception as e:
            logger.error(f"BigQuery Query Failed: {e}")
            return []

    # ── AI Source Agent registry ─────────────────────────────────────────────

    @property
    def sources_table_id(self) -> str:
        return f"{self.project_id}.{self.dataset_id}.ai_sources"

    _SOURCES_SCHEMA = [
        ("url", "STRING"), ("label", "STRING"), ("status", "STRING"),
        ("kind", "STRING"),  # 'companies' (deal targets) or 'investors' (LPs)
        ("added_at", "TIMESTAMP"), ("last_refreshed_at", "TIMESTAMP"),
        ("last_count", "INT64"), ("total_added", "INT64"),
    ]

    def _ensure_sources_table(self):
        try:
            table = self.client.get_table(self.sources_table_id)
            existing = {f.name for f in table.schema}
            missing = [(n, t) for n, t in self._SOURCES_SCHEMA if n not in existing]
            if missing:
                table.schema = list(table.schema) + [bigquery.SchemaField(n, t) for n, t in missing]
                self.client.update_table(table, ["schema"])
        except Exception:
            schema = [bigquery.SchemaField(n, t) for n, t in self._SOURCES_SCHEMA]
            self.client.create_table(bigquery.Table(self.sources_table_id, schema=schema))
            logger.info("Created ai_sources table in BigQuery")
        return self.sources_table_id

    def list_ai_sources(self, kind: str = ""):
        if not self.client:
            return []
        t = self._ensure_sources_table()
        where = "WHERE IFNULL(kind, 'companies') = @kind" if kind else ""
        rows = [dict(r) for r in self.client.query(
            f"SELECT url, label, status, IFNULL(kind, 'companies') AS kind, "
            f"CAST(added_at AS STRING) AS added_at, "
            f"CAST(last_refreshed_at AS STRING) AS last_refreshed_at, last_count, total_added "
            f"FROM `{t}` {where} ORDER BY added_at DESC",
            job_config=bigquery.QueryJobConfig(query_parameters=[
                bigquery.ScalarQueryParameter("kind", "STRING", kind)]) if kind else None).result()]
        return rows

    def upsert_ai_source(self, url: str, label: str, kind: str = "companies"):
        t = self._ensure_sources_table()
        self.client.query(
            f"""MERGE `{t}` T USING (SELECT @url AS url) S ON T.url = S.url
                WHEN MATCHED THEN UPDATE SET label = @label, kind = @kind
                WHEN NOT MATCHED THEN INSERT (url, label, status, kind, added_at, last_count, total_added)
                VALUES (@url, @label, 'active', @kind, CURRENT_TIMESTAMP(), 0, 0)""",
            job_config=bigquery.QueryJobConfig(query_parameters=[
                bigquery.ScalarQueryParameter("url", "STRING", url),
                bigquery.ScalarQueryParameter("label", "STRING", label),
                bigquery.ScalarQueryParameter("kind", "STRING", kind or "companies")])).result()

    def stamp_ai_source(self, url: str, found: int, added: int):
        t = self._ensure_sources_table()
        self.client.query(
            f"""UPDATE `{t}` SET last_refreshed_at = CURRENT_TIMESTAMP(),
                last_count = @found, total_added = IFNULL(total_added, 0) + @added
                WHERE url = @url""",
            job_config=bigquery.QueryJobConfig(query_parameters=[
                bigquery.ScalarQueryParameter("found", "INT64", found),
                bigquery.ScalarQueryParameter("added", "INT64", added),
                bigquery.ScalarQueryParameter("url", "STRING", url)])).result()
