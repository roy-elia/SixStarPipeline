---
owner: roy-elia
status: active
last_updated: 2026-11-23
source_of_truth: local
tags: []
---
# Rights outreach tracker

Licensing correspondence is workflow state, not publication permission. The
outreach ledger is separate from `rights_ledger.sqlite`; no outreach status,
reply, restriction, evidence reference, or expiry can authorize a source. A
reviewed grant still has to be entered through `manage_rights.py`.

Record a draft without sending it:

```bash
.venv/bin/python manage_rights_outreach.py add \
  --source-account examplecreator \
  --organization "Example Media" \
  --contact-email rights@example.com \
  --follow-up-at 2026-10-02T14:00:00+00:00
```

After the operator sends or receives correspondence, update the record with a
non-secret evidence reference. Store the actual message or agreement in the
operator's password manager or approved document store.

```bash
.venv/bin/python manage_rights_outreach.py update OUTREACH_ID \
  --status replied \
  --restrictions "Credit required; source audio excluded" \
  --evidence-reference "NordPass: licensing/example-media/2026-09" \
  --permission-expires-at 2027-09-30T23:59:59+00:00
.venv/bin/python manage_rights_outreach.py summary
```

Operations status reports drafted messages, follow-ups due, and permissions
expiring within 30 days. It does not report message bodies or contact addresses.
