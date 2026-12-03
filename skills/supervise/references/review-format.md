# Review format

Use the exact round and snapshot_id from manifest.json. `reviewer_id` is optional in the draft; the coordinator supplies the actual host-returned ID at registration. Do not guess your runtime ID.

```json
{
  "round": 1,
  "snapshot_id": "sha256 from manifest",
  "verdict": "revise",
  "summary": "A required behavior is not implemented.",
  "checks": [
    {"requirement": "Original criterion", "status": "fail", "evidence": "artifacts/report.md:18 and evidence/raw.json:34 show the mismatch"}
  ],
  "findings": [
    {"id": "F1", "severity": "blocking", "location": "artifacts/report.md:18", "evidence": "Specific observation with source locator", "impact": "Why this matters", "fix": "Minimum correction", "recheck": "How to verify the corrected result"}
  ],
  "resolutions": [],
  "files_read": ["goal.md", "plan.md", "artifacts/report.md", "evidence/raw.json", "execution.md"],
  "limitations": []
}
```

Allowed verdicts: pass, revise, blocked. Allowed check statuses: pass, fail, unknown. Allowed finding severities: blocking, minor. Resolutions use `{"id":"F1","status":"fixed|open|withdrawn","evidence":"specific current proof or counterevidence"}`. All fields shown are required (arrays may be empty except checks and files_read). Each check concerns a required acceptance criterion; put optional advice in minor findings. A revise verdict needs at least a failed/unknown required check, a blocking finding or an open prior blocker.

`files_read` uses snapshot-relative paths listed in manifest.json (not original workspace paths). It is your honest reading declaration, not an access log. Read the complete file before listing it. To pass, inspect every declared input, including notes; keep required checks unknown when relevant material is uninspected. For large bundles, request a narrower explicit scope rather than pretending complete coverage. Each finding and resolution must have nonempty evidence, location or impact as applicable.

The frozen manifest includes the full input inventory and hashes. When extra evidence is required, request that the executor capture and submit it in the next round. Do not approve on transient or unrecorded evidence alone.
