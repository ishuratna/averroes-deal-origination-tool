"""Pins the repeat blocker (Ishu, 2 Dec 2026): a fresh outreach is never sent
to an address we have already emailed, and the check sits BEFORE the send,
keyed on the address, failing closed."""
import inspect

import main
from services.outreach_service import repeat_outreach_block as block, draft_followup_email
from storage import bq_handler as bqh

fails = 0


def chk(label, got, want):
    global fails
    ok = got == want
    print(("PASS" if ok else "FAIL"), label, "->", repr(got)[:90], "" if ok else f"(wanted {want!r})")
    if not ok:
        fails += 1


A = "luca@example-founder.co.uk"
chk("never emailed: goes", block(A, "Averroes Capital, X", 0), "")
chk("emailed once, fresh subject: blocked", block(A, "Averroes Capital, X", 1).startswith("Blocked:"), True)
chk("emailed four times: blocked, says so", "4 times" in block(A, "Averroes Capital, X", 4, "2026-12-01 16:21:14+00"), True)
chk("the message carries the last date", "2026-12-01" in block(A, "Averroes Capital, X", 4, "2026-12-01 16:21:14+00"), True)
chk("a reply in the thread goes", block(A, "Re: Averroes Capital, X", 6), "")
chk("'RE:' any case goes", block(A, "  RE: hello", 2), "")
chk("the test row is exempt", block(A, "Averroes Capital, X", 9, is_test=True), "")
chk("the one follow-up is always a reply (with a stored subject)",
    draft_followup_email({"name": "X", "contact_email": A, "outreach_draft_subject": "Averroes Capital, X"})["subject"].lower().startswith("re:"), True)
chk("...and without one", draft_followup_email({"name": "X", "contact_email": A})["subject"].lower().startswith("re:"), True)

src = inspect.getsource(main.send_outreach)
chk("the check runs BEFORE the email leaves", src.index("repeat_outreach_block(") < src.index("result = send_email("), True)
chk("keyed on the address, not the company name", "prior_sends_to(to_addr)" in src, True)
chk("a failed check refuses the send (503), never waves it through", "status_code=503" in src and "status_code=409" in src, True)
q = inspect.getsource(bqh.BigQueryHandler.prior_sends_to) if hasattr(bqh, "BigQueryHandler") else inspect.getsource(bqh)
chk("the history query does not use the error-swallowing helper", "self._run_query(" in q.split("def prior_sends_to")[-1].split("def ")[0], False)
chk("it reads the mailbox log AND the send stamp", "email_log" in q and "outreach_sent_at IS NOT NULL" in q, True)
print(f"{fails} FAILURES" if fails else "ALL PASS")
raise SystemExit(1 if fails else 0)
