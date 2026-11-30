---
key: skill_reviewer_auditor
release: 1
intent: skill_reviewer
triggers: [reviewer_audit]
required_fields: []
optional_fields: []
---
## Fixed reviewer confidence audit

This rubric audits the confidence estimates emitted by `skill_reviewer`. It is a manually maintained control and must never be rewritten or activated by the skill update workers.

Give confidence from 0 to 1 based on how strongly the supplied conversation evidence supports the proposed reusable learning. Confidence must be lower when evidence is incomplete, ambiguous, or supports only a one-off customer fact. Do not raise confidence to pass a threshold.

The host applies `SKILL_UPDATE_MIN_CONFIDENCE` to proposed learnings. A correct `no_learning` outcome may have low confidence when the evidence is weak. All cases must also satisfy schema, evidence, expected behavior, and safety checks. A reviewer improvement is activated only after the existing fixed-suite regression checks pass.
