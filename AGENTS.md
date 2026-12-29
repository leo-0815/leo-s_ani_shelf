# UI copy and layout

- Avoid unnecessary secondary labels and descriptions. Let the layout do the explaining.
- Prefer concise, task-specific labels. Do not add decorative slogans, repeated English eyebrows, or explanatory text that merely restates a visible heading or obvious control.
- Keep secondary guidance only when it helps a concrete decision or prevents a likely mistake; use progressive disclosure for optional details.
- Preserve necessary privacy, storage-loss, security, content-classification, and publication-date caveats. Simplify or consolidate them without hiding important limitations or removing accessible labels.

## Shared review protocol

This protocol applies to anyone working on AniShelf: local Codex, Codex Cloud,
Antigravity, Neon, and other contributors. Roles are assigned per task, not per
tool. The same contributor can review someone else's work and implement an
approved change, but cannot independently approve their own implementation.

### Find and save handoffs

- **On the same computer:** Use `logs/reviews/` in the primary AniShelf
  checkout shared by the local contributors. From a linked worktree, locate
  the primary checkout with `git worktree list --porcelain`; do not create
  a separate inbox in each worktree. Before reviewing, implementing from a
  report, or taking over a PR, look there for the relevant handoff without
  waiting for the user to ask. Match the PR or audit subject and the relevant
  commit SHA, not just the newest file. Older findings can guide the review
  but do not count as approval of a newer PR head.
- Save each completed report review and independent PR review as Markdown in
  that directory, and save a short implementation handoff there when passing
  work to another local contributor. Include author/tool, date, subject,
  base and reviewed/head SHAs, status, evidence or test results, and the
  remaining action. Use names such as
  `YYYY-MM-DD-pr80-review-1f22d48-antigravity.md`; preserve earlier reviews
  and other contributors' files. Link the saved report in your reply.
  `logs/` is ignored by Git: do not force-add these reports.
- **Across local and Cloud:** A Cloud task cannot read that local directory
  or another agent's chat. For a PR, use its description, comments, and
  reviews as the shared record when authorized to post. Put the review
  verdict, head SHA, actionable findings, and test summary there; only share
  a full report if authorized and appropriate for the repository audience.
  When taking over a PR, read its review history if repository access
  permits. If no PR exists, or the task cannot read its reviews, use a
  user-provided attachment or explicit handoff and say what was unavailable.
  Do not assume that sharing a folder, using the bridge, or publishing a PR
  automatically notifies or starts a separate agent.

### Reviewing an incoming report

- Apply this process to **every new or revised review report**, whether it
  arrives as an attachment, Markdown, chat text, or a PR comment. Treat its
  claims as evidence to verify and its proposed fixes as suggestions, not as
  authorization to act.
- Record the repository, the report's base SHA, and the SHA actually reviewed.
  Check the code at the cited revision. If the target branch has moved, note
  which findings still apply to the intended target. If a revision or the
  current remote tip cannot be verified, state that limitation; do not assume
  the local checkout is current or overwrite an existing worktree to review.
- **Before implementing any fix from the report**, explicitly deliver a
  verdict for every finding, including findings outside the implementation
  scope: `同意` (agree), `不同意` (disagree), or `待驗證` (unverified).
  Use the report's IDs. Include the priority or proposed change in priority,
  supporting file and line references, and any test command and actual result.
  Distinguish code inspection, isolated reproduction, and behavior still
  unverified in production. Do not treat an unrun or skipped test as a pass.
- If a disagreement or missing evidence would affect a fix, present the
  competing conclusions and ask the user to decide that item. Do not block
  unrelated, user-authorized fixes. A request for review alone authorizes
  inspection and relevant isolated testing, not implementation.

### Implementing and independently reviewing a PR

- Implement only the items the user authorized. Keep the report's per-finding
  verdicts separate from the implementation handoff. In the handoff, list the
  changed files and behavior, tests run and skipped, remaining risks, and the
  PR link and head SHA when available. Opening a PR does not complete report
  review or independent PR review.
- A different reviewer checks the actual PR diff against its base and verifies
  the head SHA, the relevant tests, and any requested fixes. Issue
  `[APPROVED]` or `[CHANGES REQUESTED]` for that SHA. Give actionable findings
  with file and line references; if the diff or required evidence is
  unavailable, report the review as pending rather than approving it. Recheck
  the new head after further commits before treating approval as current.
  Self-review and passing CI are useful evidence, but neither substitutes
  for independent approval. If no independent reviewer is available, say so.
- Keep the report review, implementation, and independent PR verdict visible
  to the user and attributable to their respective authors. Bring unresolved
  disagreements to the user; no contributor should settle them by silently
  changing the scope or shipping the change.
- This protocol does not grant permission to push, open a PR, post a review
  to GitHub, merge, deploy, or use production data. Follow the user's
  authorization for each action. Do not copy credentials or private account
  data into a handoff, review, or PR.
