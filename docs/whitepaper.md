# ForgeReceipts

**A Local-First Evidence Integrity Platform for Pro Se Fathers in Family Court**

Whitepaper v1.0 — July 2026

Author: Aziel Eliab

Empowering Documentation · Child-Focused Advocacy · Procedural Equity

**DISCLAIMER:** This document describes a documentation and organization
tool. It is **not legal advice** and does not guarantee any court
outcome. Family law varies by jurisdiction. Consult a licensed attorney
in your state. Canonical author is Aziel Eliab.

---

## 1. Executive summary

ForgeReceipts is a local-first, privacy-preserving evidence integrity
platform designed for pro se litigants—particularly fathers—in
high-conflict custody and family court proceedings. It transforms how
individuals build, organize, and present verifiable records by combining
cryptographic hash-chaining, a national legal-name stub, positive
parenting documentation, and beginner-accessible procedural templates.

This repository is **one software product**. Papers in the same series
(TemporalLock, VibeLock, CodeLock, VeilLock, GodLock, ShadowLock,
StaticClock, MirageGrid) are engines inside ForgeReceipts, not separate
apps and not separate downloads. There is one counted download page for
the product.

Core capabilities in v0.1.0:

- Hash-chained evidence logging (TemporalLock) with SHA-256 verification
- Required child-impact field on incident and journal receipts
- Forensics mode: hash a local file, store the hash on a receipt, re-verify later
- Time with Child journal with optional file hash and a private note
- Filing assistant: local caption/exhibit templates and conceptual e-filing checklists
- Optional local passphrase (PBKDF2-HMAC-SHA256); data dir `./.forgereceipts`
- Pattern Strength Score as a transparent local heuristic — not a win probability
- Tools panels that import the other engines when present
- Progressive-web-app-style UI on **127.0.0.1 only**, no CDN, no telemetry, no accounts

v0.2.0 added giant Add file / Import receipt / Export receipt, list + detail
views, `forgereceipts doctor`, `forgereceipts verify-receipt`, plain errors,
size limits, `FORGERECEIPTS_DEBUG=1`, and a sample demo.

v0.3.0 is a clean beginner UI (Log · Journal · Forensics · File · Guide ·
Verify · Import/Export) plus a user-selected jurisdiction covering all 50
states, DC, and a federal/national baseline that is always shown. Selecting
a state customizes tags, filing caption/exhibit defaults, Odyssey or generic
e-filing notes, and Guide snippets. The choice is saved in the local data
dir. Depth is labeled (`named` / `baseline` / `limited`). No fabricated
case citations. A receipt is not legal proof.

All data remains on the user's device. The platform addresses the
documentation gap, knowledge gap, and credibility gap that
disadvantage self-represented parents, so fathers can produce
organized, child-focused records. Admissibility is a question for the
court and counsel — this software does not declare records admissible.

---

## 2. The problem

In contested custody cases, documentation quality often determines
what a court can even evaluate. Pro se litigants frequently lack tools
to produce organized, timestamped records. Common failures include
inconsistent logging, missing corroboration, inability to show that a
file is the same bytes later, poor exhibit labeling, and failure to
connect facts to the child's interests.

Fathers frequently struggle to present evidence of involvement or of
interference patterns. Digital files are vulnerable to alteration
*claims* when there is no hash. Children suffer when a parent cannot
document either violations or their own positive parenting.

ForgeReceipts does not claim to fix family court. It gives one person
a local, append-only place to keep receipts.

---

## 3. Principles

1. **Integrity Over Narrative.** Hash-chained, cryptographically
   verifiable receipts. A receipt is an observation with evidence and
   an observer-assigned confidence. It is not a verdict and not a
   truth score. Corrections are new receipts. There is no edit and no
   delete.

2. **Child-First Documentation.** Incident and journal entries require
   an explicit child-impact field. The software will not append
   without it.

3. **Local-First Privacy.** All data remains on the user's device. No
   cloud accounts, no telemetry, no third-party access. The UI binds
   127.0.0.1 only.

4. **Empowerment Through Education — without practicing law.** Plain
   English, templates, and named national sources (Troxel, Stanley,
   UCCJEA) as blurbs that tell the user to read the primary source.
   Not legal advice. Indiana remains one shipped jurisdiction profile
   among all 50 states, DC, and territories (selector label only; not an
   author-home claim). v0.3.0 still does not encode a full statute book.

---

## 4. Architecture (one product)

```
forgereceipts ui   →  http://127.0.0.1:8787/
        │
        ├─ TemporalLock chain   (ledger JSONL)
        ├─ Forensics SHA-256
        ├─ Time with Child
        ├─ Filing templates (local export)
        ├─ Verify PASS/FAIL
        ├─ Optional PBKDF2 lock
        └─ Tools  →  VibeLock, CodeLock, ShadowLock,
                     VeilLock, GodLock, StaticClock, MirageGrid
```

Engines are copied under `engines/` and imported. Optional numeric /
crypto extra dependencies may be absent; Tools panels must degrade
without taking down the product.

**Not in v0.1.0 (on purpose):**

- No Odyssey or any court portal
- No email, no cloud sync, no accounts
- No real IP hiding even though MirageGrid is included (logical nodes only)
- No fabricated statutes or case holdings
- No fake court-win probabilities

---

## 5. Ledger (TemporalLock)

Each receipt's core hash covers:

`timestamp, summary, evidence, confidence, prev_hash`

SHA-256 of canonical UTF-8 JSON (sorted keys, compact separators).
Genesis `prev_hash` is 64 zero hex characters. The receipt `hash`
field is not an input. TemporalLock's core field set is unchanged.

ForgeReceipts supplementary fields use schema
`forgereceipts.supplement/v1`. One last `evidence` line,
`SUPPLEMENT_COVERAGE:`, carries the commitments, so the core hash
covers that line:

- **Public commitment.** SHA-256 of every public supplementary field.
  Known keys: `kind`, `child_impact`, `file_sha256`, `file_name`,
  `imported`, `imported_hash`. Any other public extra key is covered
  the same way. Changing one changes the receipt hash. Child impact
  is still copied into the evidence body as well.
- **Private commitment.** Salted SHA-256 of `private_note`. The note
  text is not an input to the core hash. The 32-byte salt is public
  and stored on the receipt so the commitment can be recomputed. A
  missing note is committed as `{}`. The chain file still stores the
  note text on this computer.
- **Unbound names.** Listed in `unbound_fields` on that same line.
  This version writes an empty list, because every public key is
  covered. A row with no coverage line is older: verification names
  every supplementary key as unbound and does not rewrite the row.

`forgereceipts.store.coverage_spec` is the exact preimage contract.

Verify walks hashes, consecutive links, and these commitments, and
returns PASS or FAIL. Forks are valid and detectable; this product
does not pick a winner.

---

## 6. Screens

1. **Log** — append-only entries; child impact required; state tags.
2. **Journal** — Time with Child; optional file hash; private note.
3. **Forensics** — SHA-256 a local file; store hash; re-verify later.
4. **File** — caption placeholders, exhibit labels for the selected state,
   Odyssey or generic e-filing checklist, export .txt/.html.
5. **Guide** — beginner procedure stubs plus the federal baseline.
6. **Verify** — paste or load JSONL, PASS/FAIL.
7. **Import/Export** — Add file / Import receipt / Export receipt / sample.
8. **Check this computer** — doctor, optional lock, engine tools (footer).

---

## 7. Pattern Strength Score

Transparent local heuristic. **Not a court-win probability.**

```
PSS = 100 * (0.40 * F + 0.35 * C + 0.25 * J)

F = min(1, unique stored file hashes / 10)
C = min(1, chain length / 20)
J = min(1, journal entries / 10)
```

Weights are engineering defaults. Documented in `forgereceipts/score.py`.

---

## 8. Legal reference stub

Shipped names: Troxel v. Granville, 530 U.S. 57 (2000); Stanley v.
Illinois, 405 U.S. 645 (1972); UCCJEA. Plain-English blurbs that
refuse to state a holding for the user's facts. Jurisdiction is a user
selector label (no author-home claim). Consult an attorney. Not legal advice.

---

## 9. Security and ethics

- Not legal advice, no outcome guarantees
- No contacting courts, Odyssey, email, or cloud
- No real anonymity network. Hosted suite mesh (`/v1/mesh/*`) is a
  QNM-BUILD-1.0 rollup proxy (default OFF; live|locked|isolated counts
  only) plus a QNS-CD-1.0 photon QNS1 cross-map cite. It is not a Node
  Gate, login mesh, public qnsd proxy, or anonymity network. Full node
  process is local `qnm-node/`. Anon-broadcast is not a publish path.
- No CSAM, no targeting minors; Time with Child is the user's own
  parenting documentation
- Passphrase: `hashlib.pbkdf2_hmac` (SHA-256, 200_000 iterations).
  Verifier on disk; derived material in memory. Not full-disk encryption.

---

## 10. Conclusion

ForgeReceipts gives pro se fathers a cryptographically grounded,
child-focused, local documentation product. It does not file, serve,
or argue. It keeps receipts. Courts and counsel decide what those
receipts mean.

Child's Best Interests First. Integrity Over Narrative. Local Control. Always.

Signed

Aziel Eliab
July 2026

**Not Legal Advice**
