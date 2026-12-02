"""
Outreach Service
Generates personalised PE/growth capital outreach emails using Gemini AI.
Uses company data already saved in BQ (from SmartFill) - no extra Google Search calls.
"""
import os
import re
import json
import smtplib
import logging
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from typing import Dict, Optional
from datetime import datetime
from ai import gemini_client as _gemini_client

logger = logging.getLogger(__name__)

# ── Sender config (env vars on Cloud Run) ──────────────────────────────────────
SENDER_EMAIL = os.getenv("OUTREACH_EMAIL", "beatrice@averroescapital.com")
SENDER_NAME = os.getenv("OUTREACH_NAME", "Beatrice Carrara")
SMTP_PASSWORD = os.getenv("OUTREACH_SMTP_PASSWORD", "")  # Gmail App Password


# Portfolio proof points - real Averroes investments, referenced in outreach.
# Keep factual and plain; the prompt forbids hype around them.
PORTFOLIO_PROOF = (
    "Averroes has backed companies including Glowday and Journey. "
    "Both have grown strongly since we invested, with our capital and "
    "hands-on operating support."
)


def find_news_hook(company_name: str, website: str = "") -> str:
    """
    One grounded Gemini search for a SPECIFIC, RECENT signal about the company
    (last ~60 days): product launch, award, senior hire, customer win, funding.
    Returns a short factual sentence or "" - never invents.
    Costs 1 grounded call; the caller enforces the daily budget.
    """
    api_key = _gemini_client.credential()
    if not api_key or not company_name:
        return ""
    try:
        from google import genai
        from google.genai.types import GenerateContentConfig, GoogleSearch, Tool

        client = _gemini_client.make_client()
        prompt = f"""Search for recent news (last 60 days) about the company "{company_name}"{f' ({website})' if website else ''}.

Look for ONE specific, verifiable item a private equity partner could naturally
mention when writing to the founder: a product launch, award, notable customer,
senior hire, partnership, or funding announcement.

Return ONLY valid JSON: {{"found": true/false, "hook": "one plain factual sentence with the specific item and rough timing, or empty", "source": "publication/site name or empty"}}

Rules: only items you actually found via search about THIS company. If nothing
specific and recent, return found=false. Never guess."""
        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
            config=GenerateContentConfig(tools=[Tool(google_search=GoogleSearch())], temperature=0.2),
        )
        text = (response.text or "").strip()
        if text.startswith("```"):
            text = text.split("\n", 1)[1].rsplit("```", 1)[0].strip()
        start, end = text.find("{"), text.rfind("}")
        result = json.loads(text[start:end + 1]) if start != -1 else {}
        if result.get("found") and result.get("hook"):
            hook = result["hook"].strip()
            src = (result.get("source") or "").strip()
            logger.info(f"[Outreach] News hook for '{company_name}': {hook[:80]}")
            return f"{hook}" + (f" (via {src})" if src else "")
        return ""
    except Exception as e:
        logger.warning(f"[Outreach] News lookup failed for '{company_name}': {e}")
        return ""


# Words that are never a person's first name. A contact name built from an
# inbox ("careers@", "complaints@", "info@") or a role must never open an
# email. Shared by the first email and the follow-up (28 Sep / 12 Oct 2026:
# "Hi Careers," and "Hi Complaints," both went out).
GENERIC_GREETING_WORDS = {
    "careers", "career", "jobs", "hr", "info", "hello", "hi", "team", "sales", "support",
    "admin", "contact", "enquiries", "enquiry", "inquiries", "office", "mail", "press",
    "marketing", "legal", "accounts", "finance", "help", "service", "services", "customer",
    "partnerships", "partners", "general", "reception", "recruitment", "talent", "founders",
    "founder", "ceo", "cto", "cfo", "director", "management", "business", "company", "the",
    "complaints", "complaint", "feedback", "billing", "invoices", "orders", "bookings",
    "privacy", "security", "compliance", "dpo", "webmaster", "postmaster", "noreply", "no-reply",
    "customerservice", "customercare", "helpdesk", "it", "tech", "dev", "developers", "api",
}

_NOT_A_FIRST_NAME = {"you", "there", "all", "everyone", "sir", "madam", "prof", "professor", "dr", "mr",
                     "mrs", "ms", "miss", "unknown", "none", "null", "test", "user", "owner", "hey", "hiya"}


def plausible_first_name(first: str, email: str = "") -> bool:
    """Is this word safe to open an email with? Letters only, not an inbox or
    role word, not a title, and not the local part of the address itself.
    PURE."""
    f = (first or "").strip().strip(".")
    if not re.fullmatch(r"[A-Za-z][A-Za-z'\-]{1,24}", f):
        return False
    low = f.lower()
    if low in GENERIC_GREETING_WORDS or low in _NOT_A_FIRST_NAME:
        return False
    local = (email or "").split("@")[0].lower()
    if local and (low == local or low == local.replace(".", "").replace("-", "").replace("_", "")):
        return False
    return True


def _greeting_for(company_data: Dict) -> tuple:
    """Who this email opens by name, given who the To: actually belongs to.

    The contact waterfall does not always land on the founder, so the greeting
    follows the recipient, not the record:
      colleague     greet the colleague by their OWN name (writing "Hi Sarah"
                    to Tom is the fastest way to get deleted)
      shared inbox  greet the FOUNDER by name (info@ is read by someone whose
                    job is to pass it on, and the email is for the founder)
      founder       greet the founder, as before
      nobody named  no name at all, "Hello,"
    Returns (first_name_or_blank, instruction_for_the_model).
    """
    contact_name = (company_data.get("contact_name") or "").strip()
    kind = (company_data.get("contact_email_kind") or "").strip()
    recipient = (company_data.get("contact_email_name") or "").strip()

    if kind == "colleague":
        first = recipient.split()[0] if recipient else ""
    else:
        first = contact_name.split()[0] if contact_name else ""
    # An inbox word is not a person. "Complaints" and "Careers" were row
    # contact names (adopted from the address) and opened real emails.
    if first and not plausible_first_name(first, company_data.get("contact_email") or ""):
        first = ""

    if not first:
        if kind == "generic":
            return "", '"Hi team," on its own line. The address is a shared inbox and no person is named, so do NOT invent one.'
        return "", '"Hello," on its own line. No name is known, so do NOT invent one.'
    return first, f'"Hi {first}," on its own line.'


def _recipient_note(company_data: Dict) -> str:
    """One line telling the model who is on the other end of the To: field."""
    kind = (company_data.get("contact_email_kind") or "").strip()
    recipient = (company_data.get("contact_email_name") or "").strip()
    founder = (company_data.get("contact_name") or "").strip()
    if kind == "colleague":
        who = recipient or "a person who works there"
        return (f"{who}, who works at the company but is NOT the founder. "
                f"Write to them directly and warmly. Do not ask them to forward "
                f"anything and do not mention the founder by name.")
    if kind == "generic":
        return ("the company's shared enquiries inbox, so whoever reads it will "
                f"pass it on. Address it to {founder or 'the founder'}.")
    return f"{founder or 'the founder'} directly."


_GREETING_LINE = re.compile(r"^\s*\[?\s*(hi|hello|hey|dear|good\s+(?:morning|afternoon|evening))\s+([^,\n\[\]]{1,40}?)\s*,", re.I)


def first_email_greeting(snippet: str) -> str:
    """The greeting line our first email opened with, from its logged snippet.
    PURE. "Hi team, [I wanted to ..." -> "Hi team,". '' when the snippet does
    not start with a greeting (a name would then be a guess)."""
    m = _GREETING_LINE.match(snippet or "")
    if not m:
        return ""
    word, who = m.group(1), m.group(2).strip()
    word = word[:1].upper() + word[1:].lower()
    if word.lower().startswith("good"):
        word = " ".join(w.capitalize() for w in word.split())
    # A mirrored name is still a name: "Hi eamonn," (ChannelSight, 2 Nov
    # 2026) is capitalised, hyphens and apostrophes kept ("Jean-François").
    if who and who[:1].islower() and who.lower() != "team":
        who = who[:1].upper() + who[1:]
    return f"{word} {who},"


def followup_greeting(company_data: Dict) -> str:
    """Who the follow-up opens to. THE RULE (28 Sep 2026, after "Hi Careers,"
    went to careers@affiliatesquared.com): a follow-up addresses whoever the
    FIRST email addressed, read from that email's logged opening. Only when
    no first email is on record does the row's contact name apply, and then
    never a generic word (an inbox name is not a person). Otherwise "Hello,"."""
    g = first_email_greeting(company_data.get("first_sent_snippet") or "")
    if g:
        return g
    first, _ = _greeting_for(company_data)   # already refuses inbox words and titles
    if first:
        return f"Hi {first},"
    return "Hi team," if (company_data.get("contact_email_kind") or "") == "generic" else "Hello,"


def draft_followup_email(company_data: Dict) -> Dict[str, str]:
    """The 14-day follow-up. A fixed template, zero AI calls.

    Wording approved by Ishu (18 Aug 2026, revised 22 Sep 2026). Deliberately NOT model-generated:
    the first email carries the personalisation, and a follow-up that suddenly
    knows new things about the company reads as automated. A short, identical,
    human nudge is the point.

    Replies in the SAME THREAD: the subject is "Re:" plus the original subject,
    so the first email sits directly underneath and the founder needs no
    context. Ends with "Best," and the sender's first name; send_email appends
    the full signature block beneath it.
    """
    greeting = followup_greeting(company_data)
    # The body names the company the way a person would: "PureCyber stood
    # out to us", not "PureCyber Limited stood out to us" (bulk run QA,
    # 2 Nov 2026). The legal suffix is dropped from the sentence only; the
    # row name and the subject line are untouched.
    import re as _re
    company = _re.sub(r"\s+(limited|ltd\.?|plc|llp|llc|inc\.?)$", "",
                      (company_data.get("name") or "your company").strip(), flags=_re.I).strip() or "your company"

    original_subject = (company_data.get("outreach_draft_subject") or "").strip()
    if original_subject:
        subject = original_subject if original_subject.lower().startswith("re:") \
            else f"Re: {original_subject}"
    else:
        subject = f"Re: Averroes Capital, {company}"   # a follow-up is always a reply (repeat blocker)

    # Wording revised by Ishu, 22 Sep 2026: "follow up on", "private equity",
    # and a first-name sign-off ("Best,\nBeatrice") above the appended
    # signature block. The name is SIG_FIRST_NAME (SIGNATURE_FIRST_NAME env,
    # the name Bea goes by rather than the first token of her legal name), so
    # a mailbox change is an env change, never a code edit.
    first_name_sender = SIG_FIRST_NAME
    # "a couple of weeks ago" is only true after about ten days; a follow-up
    # sent a week after the first email (the 2 Nov 2026 bulk run went back
    # over everything since 10 Oct, regardless of age) says "last week".
    when = "a couple of weeks ago"
    sent_at = company_data.get("last_sent_at") or company_data.get("outreach_sent_at")
    if sent_at:
        try:
            from datetime import datetime as _dt, timezone as _tz
            s_at = _dt.fromisoformat(str(sent_at).replace("Z", "+00:00"))
            if s_at.tzinfo is None:
                s_at = s_at.replace(tzinfo=_tz.utc)
            if (_dt.now(_tz.utc) - s_at).days < 10:
                when = "last week"
        except Exception:
            pass
    body = (
        f"{greeting}\n\n"
        f"I wanted to follow up on my note from {when}. I know how "
        "busy things get, so no concern at all if it slipped past.\n\n"
        "In short, we are Averroes Capital, a private equity investor in UK software "
        f"companies, and {company} stood out to us. I would love to hear how you "
        "think about the business and where it is heading.\n\n"
        "If now is not the right time, that is completely understood. I would be "
        "glad to stay in touch either way.\n\n"
        f"Best,\n{first_name_sender}".rstrip()
    )
    return {"to": company_data.get("contact_email", ""), "subject": subject,
            "body": body, "company": company_data.get("name", "")}


def draft_outreach_email(company_data: Dict, news_hook: str = "") -> Dict[str, str]:
    """
    Use Gemini to draft a personalised outreach email from stored BQ data,
    plus an optional recent-news hook (found separately - see find_news_hook).
    Returns: {"subject": "...", "body": "...", "to": "..."}
    """
    api_key = _gemini_client.credential()
    if not api_key:
        return _fallback_template(company_data)

    name = company_data.get("name", "")
    contact_name = company_data.get("contact_name", "")
    contact_email = company_data.get("contact_email", "")
    description = company_data.get("description", "")
    sector = company_data.get("sector", "")
    region = company_data.get("region", "")
    website = company_data.get("website", "")
    ownership = company_data.get("ownership", "")
    employees = company_data.get("employees", "")
    revenue_m = company_data.get("revenue_m", "")
    year_founded = company_data.get("year_founded", "")
    keywords = company_data.get("keywords", "")
    financing_status = company_data.get("financing_status", "")

    # Build context block from BQ data
    context_parts = []
    if description:
        context_parts.append(f"Description: {description}")
    if sector:
        context_parts.append(f"Sector: {sector}")
    if region:
        context_parts.append(f"Region: {region}")
    if ownership:
        context_parts.append(f"Ownership: {ownership}")
    if employees:
        context_parts.append(f"Employees: {employees}")
    if revenue_m:
        context_parts.append(f"Revenue: £{revenue_m}M")
    if year_founded:
        context_parts.append(f"Founded: {year_founded}")
    if keywords:
        context_parts.append(f"Keywords: {keywords}")
    if financing_status:
        context_parts.append(f"Financing: {financing_status}")
    if website:
        context_parts.append(f"Website: {website}")

    company_context = "\n".join(context_parts) if context_parts else f"Company: {name}"

    first_name, greeting_instruction = _greeting_for(company_data)

    # Data richness decides the mode: with substance we personalise;
    # with a thin record we write a shorter, plainer note and fake nothing.
    rich_signals = sum(bool(x) for x in [description, sector, keywords, year_founded, employees, financing_status])
    thin_data = rich_signals < 2

    length_rule = (
        "90-115 words. You know little about this company, so keep the follow + "
        "conviction paragraph (structure item 4) to one honest sentence and lean "
        "on who Averroes is."
        if thin_data else
        "120-160 words. Spend the extra length on the follow + conviction "
        "paragraph (structure item 4): specificity there is what separates this "
        "email from every other investor's."
    )

    prompt = f"""
    You are Beatrice Carrara, Partner at Averroes Capital, a London-based growth equity
    investor focused on founder-led technology businesses. Averroes typically gets involved
    where a company has a proven product and is looking at the next stage of growth.

    Write an outreach email to {contact_name or 'the founder'} at {name}. You are writing as
    yourself, an experienced investor a founder would want to hear from, not as a marketer.

    WHO IS RECEIVING IT: {_recipient_note(company_data)}
    Whoever opens it, the email itself never changes: same structure, same
    substance, no ask. Only the greeting follows the recipient.

    COMPANY NAME: the record name above may be a legal or registry name. Everywhere the
    company appears in the email, including the subject line, use the natural name a person
    would say out loud. Strip legal suffixes and registry noise (Ltd, Limited, PLC, LLP,
    Inc, Corp, Co., GmbH, and similar) and fix shouty registry casing: "FIDO TECH LTD"
    becomes "Fido Tech". Keep genuine brand styling when it is clearly the brand (e.g.
    "iPlato" stays "iPlato"). Use your judgement; never write the legal suffix in the email.

    WHAT WE KNOW ABOUT THE COMPANY (do not use anything beyond this):
    {company_context}

    {f'RECENT SIGNAL (verified, you may use it in structure item 4): {news_hook}' if news_hook else 'RECENT SIGNAL: none found. Do NOT invent one; ground item 4 in the company data instead.'}

    EMAIL STRUCTURE (follow this exact order and paragraphing; vary the
    wording naturally where noted, never the order):

    1. GREETING, use exactly this: {greeting_instruction}
    2. PLEASANTRY, own line: "Hope you are having a great day." (light
       variations fine: "Hope your week is going well.")
    3. WHO I AM, own paragraph, comes BEFORE anything about their company:
       "I am a Partner at Averroes Capital, a London-based growth equity
       investor focused on founder-led technology businesses. We typically
       get involved where a company has a proven product and is looking at
       the next stage of growth."
    4. DISCOVERY + CONVICTION, own paragraph, STRICTLY 2 sentences, both
       written from Averroes' point of view as an investor watching the
       space, never as someone explaining the company to its own founder.
       Sentence one, the discovery: "We came across {name} and were impressed
       by <something SPECIFIC to this company: their approach, a product
       choice, how they serve a market, a customer they won>." Whenever the
       company data or the recent signal holds ANY specific detail, you MUST
       name it here; "impressed by what you are building" is allowed ONLY
       when the record is genuinely empty. Frame it as what impressed us,
       not as a description of their business back to its founder.
       NEVER claim to have been following, watching or tracking the company
       for weeks, months or "some time": we have not, and a founder can tell.
       Sentence two, our conviction, always in this shape: "We believe
       <the problem they solve> is a big pain point for <who suffers it> and
       the opportunity in solving it is huge." State it as our belief (we
       believe / we think), tied to why an investor cares: big market, real
       pain, underserved.
       Example of the move: "We came across BookingX and were impressed by
       the way you give hotels direct-channel pricing tools. We believe
       hotels losing direct bookings to OTAs is a big pain point and the
       opportunity in solving it is huge."
       Ground everything in the data or the recent signal. If the data is
       thin, keep this to one honest sentence.
    5. PORTFOLIO PROOF, own paragraph: "At Averroes, we have backed similar
       companies such as Journey and Glowday, and helped them scale with
       hands-on operational support alongside capital." (Use only these
       facts. NEVER invent fund sizes, AUM figures, or any numbers.)
    6. HUMILITY + OPEN DOOR, own paragraph. There is NO ask in this email
       beyond an open invitation to a dialogue. Nothing about calls,
       meetings, documents, numbers or details: "I appreciate this may not
       be a priority right now, but we would love to start a dialogue, hear
       more about your ambitions for the future, and get to introduce you to
       Averroes." (Vary the wording lightly and naturally; the substance
       never changes: start a dialogue, their ambitions, introduce Averroes.
       No timing pressure anywhere, so a founder never has to say no just
       because of timing.)
    7. CLOSING LINE, own line: "Look forward to hearing from you."
    8. SIGN-OFF: end the body with exactly "Best," on its own line and NOTHING
       after it. Do not write a name. The full signature (Maria Beatrice
       Carrara, Partner, phone, email) is appended automatically on send.

    LENGTH & OPENING: {length_rule}

    HOW A REAL PE PARTNER WRITES (follow all of these):
    - Plain English. Write like you talk. Short, common words: help, build, grow, run, talk.
      If a sentence needs reading twice, rewrite it.
    - Plain, confident, understated. Short sentences. One idea per sentence.
    - Tone: warm, low-pressure, genuinely curious. You are opening a relationship,
      not making an offer. No urgency tricks anywhere.
    - State a reason for writing that is true: their profile fits what we invest in.
    - Sign off exactly as "Best," alone, per structure item 9. Never add a name.

    HARD RULES (the email fails review if it breaks any of these):
    1. NEVER invent facts, numbers, achievements or "news" about the company. If the data
       doesn't say it, the email doesn't say it.
    2. NEVER quote their financial figures back at them (revenue, headcount, funding).
       citing a founder's own numbers in a cold email reads as surveillance, not diligence.
       Use the data only to inform what you choose to say.
    3. Banned phrases and patterns: "I hope this email finds you well",
       "I couldn't help but notice", "I was impressed by", "exciting journey", "resonated",
       "cutting-edge", "revolutionary", "game-changing", "reach out" (as a noun or verb),
       "touch base", "synergies". No exclamation marks. No lists of three adjectives.
    3a. NO em dashes or hyphens used as pauses, anywhere. Not in the subject, not in the
       body. Use a comma, a full stop, or start a new sentence instead.
    3b. No business jargon. Banned words: "leverage", "utilise"/"utilize", "ecosystem",
       "value creation", "deploy capital", "proprietary", "best-in-class", "world-class",
       "streamline", "scalable", "robust", "holistic", "strategic fit", "unlock".
       Say the plain version: "use" not "leverage", "grow" not "scale up the business".
    4. No flattery that isn't earned by a specific data point. Respect reads better than praise.
    5. Subject line: specific and quiet, like a person wrote it (e.g. "Averroes Capital, {name}"
       or a plain reference to their space). Never clickbait, never "Quick question".
    6. Do NOT include email headers (To/From/Date), and never mention databases, research
       tools, or how you found them.
    7. NEVER mention a meeting, call, or calendar in any form in this first email.
       No "20-minute call", no "set up a call", no "next couple of weeks". Also NEVER
       ask for company details, financials, metrics, decks or documents. Requests for
       an overview come later, only after the founder shows interest (they will likely
       want an NDA first). The ONLY invitation in this email is the open door in
       structure item 6.

    VARIETY: Do not follow a template. Vary the opening line, sentence rhythm and structure
    from other emails you might write. Two founders comparing notes should not see the same
    skeleton. The compliment-positioning-CTA formula is a template; avoid it.

    Return ONLY valid JSON with exactly these keys:
    {{"subject": "email subject line", "body": "full email body text"}}

    The body should use \\n for line breaks between paragraphs.
    """

    try:
        from google import genai
        from google.genai.types import GenerateContentConfig

        client = _gemini_client.make_client()

        # No Google Search - just Gemini with the data we already have.
        # Higher temperature for structural variety between drafts.
        # Two attempts: transient errors (rate limits, empty responses) were
        # silently producing fallback-template drafts that read short and vague.
        import time as _time
        last_err = None
        for attempt in range(2):
            try:
                response = client.models.generate_content(
                    model="gemini-2.5-flash",
                    contents=prompt,
                    config=GenerateContentConfig(temperature=1.0),
                )
                text = (response.text or "").strip()
                if not text:
                    raise ValueError("empty response")
                if text.startswith("```"):
                    text = text.split("\n", 1)[1].rsplit("```", 1)[0].strip()
                result = json.loads(text)
                if not result.get("body"):
                    raise ValueError("no body in response")
                return {
                    "subject": result.get("subject", f"Averroes Capital, {name}"),
                    "body": result.get("body", ""),
                    "to": contact_email or "",
                    "contact_name": contact_name or "",
                    "company": name,
                }
            except Exception as e:
                last_err = e
                logger.warning(f"Outreach draft attempt {attempt + 1} failed for {name}: {e}")
                _time.sleep(2)
        logger.error(f"Outreach draft generation failed for {name} after retries: {last_err}")
        return _fallback_template(company_data)
    except Exception as e:
        logger.error(f"Outreach draft generation failed for {name}: {e}")
        return _fallback_template(company_data)


# ── Investor (LP) outreach: structure v3 ─────────────────────────────────────
# Per Ishu (11 Sep 2026), replacing v2. v2 was a good letter and the wrong
# instrument: it explained the firm in full before anyone had agreed to talk.
# The email is not the pitch. Its ONLY job is to open a door that a human
# touchpoint then walks through, so the six rules are:
#
#   1. VERY SHORT and personal. Not a corporate pitch. Four short paragraphs,
#      under 120 words of house copy. If it reads like a brochure, it is wrong.
#   2. Brief intro, then the GCC EXPANSION, which is the actual reason we are
#      writing to this person now and the only news in the email.
#   3. TAILORED BY AUDIENCE. A wealthy individual and a family office do not
#      hear the same sentence: an individual joins deals personally, a family
#      office co-invests alongside its own direct programme.
#   4. Addressed to the DECISION MAKER (a principal, a CIO, a head of
#      investments). `lp_recipient_warning` flags it when the stored contact
#      is plainly not one, so the sender can fix it before pressing send.
#   5. NO corporate profile, no attachment, no deck, and no offer to send one.
#      Fuller information goes out only after they reply. This is why v2's
#      "I can send a short note on Averroes first" is gone.
#   6. The ask is to CONNECT: a coffee, or a short call. Not a meeting agenda,
#      not diligence, not documents.
#
# ZERO em dashes or en dashes anywhere. Structure changes happen HERE only.

# Read as ONE sentence with the role line: "I look after investor relations at
# Averroes Capital, a technology investor based in London backing software
# companies in the UK and Ireland." Two short sentences here read like a form.
# The cheque size. The single most useful concrete fact in the email: it tells
# an investor in one clause whether we are worth ten minutes, and it is NOT a
# performance claim, so it carries no regulatory weight. Change it HERE.
# NOTE: ai/lp_priority.py still ranks on GBP 250K-2M pending Ishu's
# confirmation of the wider band (see the discovery doc). If he settles on a
# different range, these two must move together.
# Where we are. Two cities, because "based in London and Riyadh" is the whole
# credibility of a Gulf approach in five words: it says we are not flying in
# once and disappearing.
AVERROES_LP_BASE = "based in London and Riyadh"

# Paragraph 1, after the name and title.
# "on each deal" restores the deal-by-deal fact in three words, which is what
# tells an investor this is not a blind fund commitment.
AVERROES_LP_WHO = (
    "We buy and back software companies in the UK and Ireland, alongside a small group of investors "
    "who come in with us on each deal.")

# Paragraph 2. THE REASON FOR WRITING, and the part every earlier version was
# missing. v3.0 said "we are expanding our investor base in the Gulf", which is
# a fact about us and gives the reader nothing. This says what is actually
# happening: exits coming, more UK companies to buy, so the investor pool is
# growing. That is news, and news is what earns a reply.
# Tightened from Ishu's draft: "are now looking to acquire" became "are
# acquiring" (we either are or we are not), and "further expanding our GCC
# investor pool for fundraising" became "widening our investor group in the
# Gulf", because expanding an investor pool is self-evidently for fundraising.
AVERROES_LP_WHY_NOW = (
    "With promising exits lined up for next year, we are acquiring more UK companies and widening "
    "our investor group in the Gulf.")

# Paragraph 3. The ask: a coffee in either city, or a named fifteen minutes.
# "I can share more then" is what keeps rule 5 honest, the fuller picture is
# the reward for a conversation, not an attachment on a cold email.
# FINAL, Ishu's own wording (11 Sep 2026). "If this sounds interesting to you"
# is his: it keeps the ask low pressure and lets the reader opt in rather than
# be asked for time they have not agreed to give. Two cities, and a named
# fifteen minutes as the easier alternative. No offer to send anything, which
# is rule 5: the fuller picture is the reward for a conversation.
AVERROES_LP_ASK = (
    "If this sounds interesting to you, could we catch up over a coffee, in London or Riyadh? "
    "If fifteen minutes on a call is easier, just let me know.")

# Titles that indicate the person can actually decide, and titles that mean we
# are writing to the wrong desk. Rule 4 (target the decision maker) is about
# WHO, so it belongs in the draft, not in the sender's memory.
_LP_DECISION_TITLES = (
    "chief investment", "cio", "head of investment", "head of private", "managing partner",
    "general partner", "partner", "principal", "founder", "chairman", "chair", "president",
    "chief executive", "ceo", "managing director", "board member", "trustee", "owner",
    "family principal", "head of direct", "investment director", "portfolio manager",
)
_LP_GATEKEEPER_TITLES = (
    "assistant", "secretary", "receptionist", "office manager", "intern", "analyst",
    "associate", "coordinator", "administrator", "marketing", "hr", "recruit",
    "compliance", "operations", "accountant", "bookkeep", "support", "info", "enquir",
)


def lp_recipient_warning(investor: Dict) -> str:
    """Rule 4: say so when we are about to write to the wrong person, or send
    the wrong email entirely.

    Returned on the draft rather than enforced, because a gatekeeper is
    sometimes the only way in and that is the sender's call to make. What must
    never happen is sending to the wrong desk, or the wrong content, WITHOUT
    noticing.
    """
    email = (investor.get("contact_email") or "").strip().lower()
    title = (investor.get("contact_title") or "").strip().lower()
    name = (investor.get("contact_name") or "").strip()

    # FIRST: is this even the right email? The v3 copy is written for the Gulf
    # ("a coffee in London or Riyadh"), and the UK/Europe and mandate-only
    # variants are not written yet (TBU). Inviting a Zurich family office for
    # coffee in Riyadh is a worse mistake than writing to a gatekeeper.
    try:
        from ai.investor_gate import qualify_investor
        strategy = qualify_investor(investor).get("email_strategy")
    except Exception:
        strategy = None
    if strategy == "uk_eu":
        return ("This is a UK or European investor, and the only email written so far is the Gulf "
                "one (it offers a coffee in London or Riyadh). Edit it before sending, or wait for "
                "the UK and Europe version.")
    if strategy == "mandate_only":
        return ("This investor qualifies on their UK or European MANDATE, not on where they sit, so "
                "the Gulf email does not fit. Edit it before sending, or wait for that version.")

    if not name and not email:
        return "No contact on file yet. Run InvestorFill to find the principal before sending."
    local = email.split("@", 1)[0] if "@" in email else ""
    if local in ("info", "contact", "hello", "enquiries", "enquiry", "general", "admin", "office", "mail"):
        return ("This is a general enquiries address, not a person. It will reach a gatekeeper: "
                "worth finding the principal or the CIO first.")
    if title:
        if any(t in title for t in _LP_DECISION_TITLES):
            return ""
        if any(t in title for t in _LP_GATEKEEPER_TITLES):
            return (f"'{investor.get('contact_title')}' is unlikely to decide. Aim for the principal, "
                    f"the CIO or the head of investments.")
        return ""
    if not name:
        return "We have an address but no named person. Confirm who this reaches before sending."
    return "No title on file, so we cannot tell whether this person decides. Worth a check."


def _lp_role_line(prof: Dict) -> str:
    """"I am Ellie, Director of Investor Relations at Averroes Capital, based in
    London and Riyadh."

    Name and title come from the MAILBOX that actually sends, never from a
    constant, so the email can never claim to be from someone it is not. Set
    INVESTOR_OUTREACH_NAME and INVESTOR_SIGNATURE_TITLE on Cloud Run (TBU #166)
    and this line becomes hers; until then it is Bea's, and says Partner.
    """
    who = (prof.get("name") or prof.get("sig_name") or "").strip()
    first = who.split()[0] if who else ""
    title = (prof.get("sig_title") or "").strip()
    if not title:
        title = "Partner" if prof.get("fallback") else "Director of Investor Relations"
    if first:
        return f"I am {first}, {title} at Averroes Capital, {AVERROES_LP_BASE}."
    return f"I am writing from Averroes Capital, {AVERROES_LP_BASE}."


def draft_lp_outreach_email(investor: Dict) -> Dict[str, str]:
    """Draft the LP door opener (structure v3). The only AI-written part is the
    personal WHY THEM line; intro, GCC line, audience sentence and the ask are
    fixed house copy. No Google Search. Falls back to a fully fixed template."""
    api_key = _gemini_client.credential()
    prof = sender_profile(investor_sender_kind(investor))
    role_line = _lp_role_line(prof)
    recipient_warning = lp_recipient_warning(investor)

    name = investor.get("name", "")
    contact_name = investor.get("contact_name", "")
    contact_email = investor.get("contact_email", "")
    first = contact_name.split()[0] if contact_name.strip() else ""
    greeting = f"Hi {first}," if first else "Hello,"

    context_parts = []
    for label, key in [
        ("Type", "investor_type"), ("Description", "description"),
        ("HQ", "hq_country"), ("AUM (USD m)", "aum_m"),
        ("PE strategy preferences", "strategy_preferences"),
        ("Geographic mandate", "geo_preferences"),
        ("Open to first-time funds", "open_to_first_time"),
        ("PE fund commitments", "num_pe_commitments"),
        ("Companies in our universe they have backed", "source_companies"),
        ("Contact title", "contact_title"),
        ("Policy", "policy_description"),
        ("Network tags", "network_tags"),
    ]:
        val = investor.get(key)
        if val not in (None, ""):
            context_parts.append(f"{label}: {val}")
    lp_context = "\n".join(context_parts) if context_parts else f"Investor: {name}"

    # A person's subject line, not a mail merge's. No company name, no colon.
    subject = "Averroes Capital, an introduction"

    def _assemble(why_them: str) -> str:
        # 1. Who I am and what we do.
        # 2. Why THEM, when we know something true (dropped entirely otherwise:
        #    Ishu's own draft has no such line and reads perfectly without one).
        # 3. Why NOW: exits coming, more UK companies to buy, pool growing.
        # 4. The ask: coffee in London or Riyadh, or fifteen minutes.
        parts = [greeting, "", f"{role_line} {AVERROES_LP_WHO}", ""]
        if why_them:
            parts += [why_them, ""]
        parts += [AVERROES_LP_WHY_NOW, "", AVERROES_LP_ASK, "", "Best,"]
        return "\n".join(parts)

    # No AI available: send the email WITHOUT a why-them line rather than with
    # a generic one. v2's "Given your activity in private markets" was exactly
    # the corporate filler these rules exist to remove.
    fallback = {"subject": subject, "body": _assemble(""), "to": contact_email or "",
                "contact_name": contact_name or "", "investor": name,
                "from": sender_label(prof["kind"]), "recipient_warning": recipient_warning,
                "is_fallback": True}
    if not api_key:
        return fallback

    prompt = f"""You write ONE short sentence for a deliberately brief, personal email from Averroes Capital
(a London technology investor backing UK and Irish software, investing deal by deal with a small
group of co-investors, now expanding its investor base in the Gulf) to
{contact_name or 'the principal'} at {name}, a potential co-investor.

Write the WHY THEM sentence only: one specific, true reason we are writing to THEM rather than to
anyone else. Prefer, in this order: a company we both know (they have backed a company in our
universe); a stated co-investment or direct investing appetite; technology exposure; their
region or their presence in the Gulf.

RULES
- ONE sentence. Under 25 words. The whole email is four short paragraphs and this is one of them.
- Plain and human, as one person writes to another. No flattery, no adjectives like impressive or
  exciting, no sales language, nothing that sounds like a brochure.
- British spelling. No em dashes or en dashes, use commas or full stops.
- Do not mention Averroes, returns, performance, a call, a meeting or any document. The rest of
  the email does that.
- DO NOT INVENT ANYTHING. If the intelligence below gives you nothing specific and true, return an
  empty string. An empty string is a good answer and the email reads perfectly well without it.

INTELLIGENCE:
{lp_context}

Return ONLY valid JSON: {{"why_them": "..."}}"""

    try:
        from google import genai

        client = _gemini_client.make_client()
        response = client.models.generate_content(model="gemini-2.5-flash", contents=prompt)
        text = (response.text or "").strip()
        if text.startswith("```"):
            text = text.split("\n", 1)[1].rsplit("```", 1)[0].strip()
        why = (json.loads(text).get("why_them") or "").strip() if text else ""
        why = why.replace("—", ",").replace("–", ",")
        # One sentence means one sentence. A model that ignores the word limit
        # must not be allowed to turn a door opener back into a pitch.
        if len(why) > 220:
            why = why[:220].rsplit(".", 1)[0] + "."
        return {"subject": subject, "body": _assemble(why), "to": contact_email or "",
                "contact_name": contact_name or "", "investor": name,
                "from": sender_label(prof["kind"]), "recipient_warning": recipient_warning}
    except Exception as e:
        logger.warning(f"LP draft failed for {name}: {e}")
        return fallback


def draft_lp_followup_email(investor: Dict) -> Dict[str, str]:
    """The 14-day LP follow-up: fixed template, same thread (Re: subject),
    zero AI. Two sentences. It offers nothing new and asks nothing new, because
    a nudge that grows into a second pitch is worse than silence, and per rule 5
    no material goes out before they have replied."""
    contact_name = investor.get("contact_name", "")
    first = contact_name.split()[0] if contact_name.strip() else ""
    subj = investor.get("outreach_draft_subject") or "Averroes Capital, an introduction"
    body = (f"{'Hi ' + first + ',' if first else 'Hello,'}\n\n"
            f"Floating this back up in case it got buried. Still happy to find a coffee or "
            f"fifteen minutes whenever the timing suits you.\n\n"
            f"Best,")
    return {"to": investor.get("outreach_draft_to") or investor.get("contact_email") or "",
            "subject": subj if subj.lower().startswith("re:") else f"Re: {subj}",
            "body": body, "investor": investor.get("name", ""), "from": sender_label(investor_sender_kind(investor))}


# ── Email signature (appended automatically at send time) ────────────────────
# Matches Bea's real signature (per Ishu, 7 Sep 2026): the Averroes logo,
# name in bold, title, contact line, then the regulatory disclaimer in small
# bold grey. The logo is EMBEDDED (CID attachment, multipart/related) so it
# renders in every client without a hosted URL.
#
# The email shown is the OUTREACH mailbox, not Bea's personal bcarrara@
# address: replies must land where the sync reads them, and a founder who
# copies the signature address into a new email would otherwise vanish from
# the pipeline.
SIG_NAME = os.getenv("SIGNATURE_NAME", "Maria Beatrice Carrara")
SIG_FIRST_NAME = os.getenv("SIGNATURE_FIRST_NAME", "Beatrice")  # the name she signs with, not her first legal name
SIG_TITLE = os.getenv("SIGNATURE_TITLE", "Partner")
SIG_PHONE = os.getenv("SIGNATURE_PHONE", "")   # blank = no phone line (Ishu's copy omits it)
SIG_EMAIL = os.getenv("SIGNATURE_EMAIL", "beatrice@averroescapital.com")
SIG_LOGO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "assets", "averroes_logo.png")
SIG_LOGO_CID = "averroes-logo"

SIG_DISCLAIMER = (
    "Averroes Capital Limited is an Appointed Representative of Capricorn Fund Managers Limited, "
    "which is authorised and regulated by the Financial Conduct Authority. Averroes Capital Limited "
    "provides investment management services to Averroes Fund under a secondment arrangement with "
    "Capricorn Fund Managers Limited, the AIFM of record. Averroes Capital Limited is incorporated in "
    "England and the registered office is at 77 Charlotte Street, London, W1T 4PW. The investment "
    "products and services of Averroes Capital Limited are only available to professional clients and "
    "eligible counterparties. They are not available to retail clients. This email does not constitute "
    "an offer to buy or sell shares in any of the products offered by Averroes Capital Limited. This "
    "email contains confidential information and is intended only for the individual or entity named. "
    "If you are not the named addressee you should not disseminate, distribute or copy this email. "
    "Please notify the sender immediately by email if you have received this email by mistake and "
    "delete this email from your system."
)


def build_signature(name: str, title: str, email: str, phone: str = "") -> Dict[str, str]:
    """The signature block for one sender: plain text and HTML (logo via CID,
    contact line, regulatory disclaimer). Body ends with "Best,"; the
    signature follows directly beneath it."""
    contact_text = f"{phone} | {email}" if phone else email
    contact_html = (
        (f'<a href="tel:{phone.replace(" ", "")}" style="color:#1a56db; text-decoration:underline;">{phone}</a>'
         f'<span style="color:#9ca3af;"> | </span>' if phone else "")
        + f'<a href="mailto:{email}" style="color:#1a56db; text-decoration:underline;">{email}</a>'
    )
    text = f"\n{name}\n{title}\n{contact_text}\n\n{SIG_DISCLAIMER}"
    html = f"""
<br>
<img src="cid:{SIG_LOGO_CID}" alt="Averroes Capital" width="150" style="display:block; width:150px; height:auto; margin:10px 0 14px;">
<div style="font-family: Arial, Helvetica, sans-serif; font-size:14px; line-height:1.5; color:#6b7280;">
  <b style="color:#4b5563;">{name}</b><br>
  {title}<br>
  {contact_html}
</div>
<p style="font-family: Arial, Helvetica, sans-serif; font-size:11px; line-height:1.7; color:#9ca3af; font-weight:bold; margin:18px 0 0; max-width:760px;">
  {SIG_DISCLAIMER}
</p>
"""
    return {"text": text, "html": html}


_founder_sig = build_signature(SIG_NAME, SIG_TITLE, SIG_EMAIL, SIG_PHONE)
SIGNATURE_TEXT = _founder_sig["text"]
SIGNATURE_HTML = _founder_sig["html"]


# ── Sender profiles ──────────────────────────────────────────────────────────
# Founder outreach goes from Bea's outreach mailbox. Investor (LP) outreach
# goes from a SEPARATE mailbox (per Ishu, 8 Sep 2026), configured on Cloud Run
# with INVESTOR_OUTREACH_EMAIL / INVESTOR_OUTREACH_NAME / INVESTOR_SMTP_PASSWORD
# (+ optional INVESTOR_SIGNATURE_NAME / _TITLE / _PHONE). Each profile has its
# own signature and its own mailbox for the reply sync to read.
# UNTIL the investor mailbox is configured (TBU, per Ishu 8 Sep 2026) the
# investor profile FALLS BACK to the founder mailbox, VISIBLY: the profile
# carries fallback=True and every draft/modal From line says so. Once
# INVESTOR_OUTREACH_EMAIL + INVESTOR_SMTP_PASSWORD are set the fallback
# disappears without a code change.
# TWO INVESTOR MAILBOXES, ROUTED BY REGION (Ishu, 14 Sep 2026, "rule number
# one"): Ellie runs the Middle East investor pipeline from her mailbox
# (INVESTOR_*); Bea runs UK, Europe and everyone else from her SECONDARY
# mailbox (INVESTOR_INTL_*). `investor_sender_kind(investor)` is the ONE
# place that decides which, from the same region rollup the filters use, so
# the From line, the signature, the sync and the bounce pass can never
# disagree about whose conversation an investor is.
INVESTOR_SENDER_KINDS = ("investor", "investor_intl")
_INVESTOR_ENV_PREFIX = {"investor": "INVESTOR_", "investor_intl": "INVESTOR_INTL_"}
_INVESTOR_DESK = {"investor": "Middle East desk", "investor_intl": "UK, Europe and global desk"}


def sender_profile(kind: str = "founder") -> Dict[str, str]:
    founder = {
        "kind": "founder", "email": SENDER_EMAIL, "name": SENDER_NAME, "password": SMTP_PASSWORD,
        "sig_name": SIG_NAME, "sig_title": SIG_TITLE, "sig_phone": SIG_PHONE,
        "configured": bool(SENDER_EMAIL and SMTP_PASSWORD), "fallback": False,
    }
    if kind not in INVESTOR_SENDER_KINDS:
        return founder
    px = _INVESTOR_ENV_PREFIX[kind]
    email = os.getenv(f"{px}OUTREACH_EMAIL", "")
    name = os.getenv(f"{px}OUTREACH_NAME", "")
    pw = os.getenv(f"{px}SMTP_PASSWORD", "")
    if email and pw:
        return {
            "kind": kind, "email": email, "name": name, "password": pw,
            "sig_name": os.getenv(f"{px}SIGNATURE_NAME", name),
            "sig_title": os.getenv(f"{px}SIGNATURE_TITLE", ""),
            "sig_phone": os.getenv(f"{px}SIGNATURE_PHONE", ""),
            "configured": True, "fallback": False, "desk": _INVESTOR_DESK[kind],
        }
    if kind == "investor_intl":
        # BY DESIGN, not a fallback (Ishu, 14 Sep 2026: "Bea's secondary email
        # is the same I use for companies, so use the same"). The UK, Europe
        # and global desk IS the founder mailbox unless INVESTOR_INTL_* says
        # otherwise. Same address, same signature, read once by the sync.
        return {**founder, "kind": kind, "fallback": False, "desk": _INVESTOR_DESK[kind]}
    return {**founder, "kind": kind, "fallback": True, "desk": _INVESTOR_DESK[kind]}


def investor_sender_kind(investor: Optional[Dict]) -> str:
    """Which investor mailbox owns this investor. Middle East (by the shared
    region rollup, or a GCC network tag) -> "investor" (Ellie); everything
    else, INCLUDING an unknown region, -> "investor_intl" (Bea's secondary).
    Unknown goes to Bea because a wrong guess there costs a forwarded email,
    while a wrong guess the other way invites a Zurich office to Riyadh."""
    if not investor:
        return "investor_intl"
    try:
        from ai.investor_gate import region_bucket
        if region_bucket(investor) == "Middle East":
            return "investor"
    except Exception:
        pass
    tags = [t.strip().lower() for t in re.split(r"[,;|]", investor.get("network_tags") or "") if t.strip()]
    return "investor" if "gcc" in tags else "investor_intl"


def sender_label(kind: str = "founder") -> str:
    """'Name <address>' for the UI; says so when an investor desk is borrowing
    the founder mailbox, or when nothing is configured at all."""
    p = sender_profile(kind)
    if not p["configured"]:
        return "not configured (OUTREACH_EMAIL / OUTREACH_SMTP_PASSWORD)"
    label = f"{p['name'] or p['email']} <{p['email']}>"
    if p.get("fallback"):
        label += f" (founder mailbox; {p.get('desk', 'investor')} mailbox not configured yet)"
    return label


def _logo_part():
    """The embedded logo as a related MIME part, or None if the asset is absent."""
    try:
        from email.mime.image import MIMEImage
        with open(SIG_LOGO_PATH, "rb") as f:
            img = MIMEImage(f.read(), _subtype="png")
        img.add_header("Content-ID", f"<{SIG_LOGO_CID}>")
        img.add_header("Content-Disposition", "inline", filename="averroes_logo.png")
        return img
    except Exception as e:
        logger.warning(f"Signature logo unavailable ({e}); sending without it.")
        return None


def send_email(to: str, subject: str, body: str,
               in_reply_to: str = "", references: str = "",
               sender: str = "founder") -> Dict[str, str]:
    """
    Send an email via Gmail SMTP using App Password. Beatrice's signature
    (name, title, phone, email, logo if configured) is appended automatically.
    Returns {"status": "sent"} or {"status": "error", "detail": "..."}.

    THREADING IS HEADERS, NOT SUBJECTS. A "Re:" subject alone does not put a
    message in the same conversation: Gmail threads on the In-Reply-To and
    References headers carrying the previous message's Message-ID. Without
    them a follow-up lands as a separate email and the founder loses the
    context of the first one, which is the whole point of following up.
    Callers pass the ids from email_log; blank means a fresh conversation.
    """
    prof = sender_profile(sender)
    if not prof["configured"]:
        return {"status": "error", "detail": f"Sender mailbox for {sender} outreach is {sender_label(sender)}. Set it as Cloud Run env vars."}

    if not to:
        return {"status": "error", "detail": "No recipient email address provided."}

    # Bea's signature whenever the message leaves Bea's mailbox, whichever desk asked.
    sig = _founder_sig if (prof["email"] or "").lower() == (SENDER_EMAIL or "").lower() or prof.get("fallback") else build_signature(
        prof["sig_name"] or prof["name"], prof["sig_title"], prof["email"], prof["sig_phone"])
    try:
        # multipart/related wraps the alternative (text + html) AND the inline
        # logo, so the <img src="cid:..."> in the html resolves to the
        # attached bytes in every client. Plain-text readers still get the
        # full signature text including the disclaimer.
        msg = MIMEMultipart("related")
        msg["From"] = f"{prof['name'] or prof['email']} <{prof['email']}>"
        msg["To"] = to
        msg["Subject"] = subject
        if in_reply_to:
            msg["In-Reply-To"] = in_reply_to
        if references:
            msg["References"] = references

        alt = MIMEMultipart("alternative")
        alt.attach(MIMEText(body + sig["text"], "plain"))
        html_body = body.replace("\n", "<br>")
        html = f"""<html><body style="font-family: Arial, sans-serif; font-size: 14px; color: #333; line-height: 1.6;">{html_body}{sig["html"]}</body></html>"""
        alt.attach(MIMEText(html, "html"))
        msg.attach(alt)

        logo = _logo_part()
        if logo is not None:
            msg.attach(logo)

        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(prof["email"], prof["password"])
            server.sendmail(prof["email"], to, msg.as_string())

        logger.info(f"Outreach email sent to {to} (subject: {subject})")
        return {"status": "sent", "to": to, "subject": subject}

    except smtplib.SMTPAuthenticationError:
        logger.error("Gmail SMTP auth failed - check App Password")
        return {"status": "error", "detail": f"Gmail authentication failed for {prof['email']}. Check the app password env var."}
    except Exception as e:
        logger.error(f"Email send failed: {e}")
        return {"status": "error", "detail": str(e)}


def repeat_outreach_block(to: str, subject: str, prior_sends: int, last_sent: str = "",
                          is_test: bool = False) -> str:
    """THE REPEAT BLOCKER (Ishu, 2 Dec 2026: "make sure an outreach email is
    not sent to the same person over and over ... add a blocker"). BeMyEye's
    founder received the first outreach four times in two weeks, the last
    five hours after Bea had asked him for meeting slots.

    PURE. Returns the refusal message, or "" when the send may go.

    The rule is about the PERSON, not the row: a FRESH email (a subject that
    does not start "Re:") is refused when we have ever emailed that address
    before, whichever company row is asking and whatever stage it is in. That
    is what catches a duplicate row, a stale queue item or a wrong name, none
    of which a per-company check can see.

    What still goes: the one follow-up, a reply from the Responded column and
    a blank compose all carry "Re:" and continue the thread, so they pass; a
    corrected address after a bounce is a different address; the Internal
    Test row is exempt (its recipient is forced, and the loop must be
    testable from any state)."""
    if is_test or prior_sends <= 0:
        return ""
    if (subject or "").strip().lower().startswith("re:"):
        return ""
    when = f" (last on {str(last_sent)[:10]})" if last_sent else ""
    return (f"Blocked: {to} has already been emailed {prior_sends} time"
            f"{'s' if prior_sends != 1 else ''}{when}. A first outreach is never sent to the same "
            f"person twice. To write to them again, reply in the existing thread (subject starting 'Re:').")


def _fallback_template(company_data: Dict) -> Dict[str, str]:
    """Basic template when Gemini is unavailable."""
    name = company_data.get("name", "your company")
    contact_name = company_data.get("contact_name", "")
    contact_email = company_data.get("contact_email", "")
    first_name, instruction = _greeting_for(company_data)
    greeting = f"Hi {first_name}," if first_name else ("Hi team," if instruction.startswith('"Hi team,"') else "Hello,")
    body = (
        f"{greeting}\n\n"
        f"Hope you are having a great day.\n\n"
        f"I am a Partner at Averroes Capital, a London-based growth equity investor "
        f"focused on founder-led technology businesses. We typically get involved where "
        f"a company has a proven product and is looking at the next stage of growth.\n\n"
        f"We came across {name} and were impressed by what you are building.\n\n"
        f"At Averroes, we have backed similar companies such as Journey and Glowday, "
        f"and helped them scale with hands-on operational support alongside capital.\n\n"
        f"I appreciate this may not be a priority right now, but we would love to start "
        f"a dialogue, hear more about your ambitions for the future, and get to "
        f"introduce you to Averroes.\n\n"
        f"Look forward to hearing from you.\n\n"
        f"Best,"
    )

    return {
        "subject": f"Averroes Capital, introduction",
        "body": body,
        "to": contact_email or "",
        "contact_name": contact_name or "",
        "company": name,
        # Marks this as the emergency template: callers must NOT persist it as
        # a saved draft; the user should get a real generation on next click.
        "is_fallback": True,
    }
