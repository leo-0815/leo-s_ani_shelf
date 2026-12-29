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

### Planning and release boundaries

- Use [docs/ROADMAP.md](docs/ROADMAP.md) for user-approved PR sequencing,
  ownership, dependencies, and progress. Keep unplanned ideas and historical
  notes in `docs/future-work.md`. A roadmap entry is not itself authorization
  to implement, publish, or deploy. Before assigning the next PR, distinguish
  completed work, accepted findings, and findings still needing verification.
- Define one independently reviewable scope per PR by default. Assign an
  implementer and a different reviewer based on the task, environment, and
  available access; neither platform owns a role by default. Record the
  intended base, acceptance criteria, tests, and risks before editing. Use
  an isolated branch/worktree from that base; preserve existing user changes.
  Website changes target `cloud/deployment`; work specific to the local
  edition uses the user-designated local base. Do not assume `main` is the
  cloud release branch or push directly to either shared branch.
- **Codex is the default release operator**, regardless of who implements
  or independently reviews. The roadmap needs to assign only the
  implementer and independent reviewer.
- **Standing user authorization:** For work the user has authorized, Codex
  merges the existing PR without asking again once the implementer agrees
  it is ready, the independent reviewer has approved its exact current
  head SHA, all applicable CI checks are complete and passing, and there
  is no unresolved disagreement or blocker. Verify the target branch and
  head immediately before merging. If the merged website change calls for
  a Render release, deploy the merge commit and smoke-test it without
  requesting a second approval. A docs-only change needs no redeploy.
- Merge, Render deployment, and scheduled GitHub Actions execution are
  separate events. This standing authorization does not cover out-of-scope
  changes, ad hoc production data writes, migrations, environment changes,
  CI/CD or deployment configuration changes, or manual runs of scheduled
  workflows. Respect any narrower, explicit instruction for the task.
  Record verified milestones in the roadmap when authorized to update it.

### Continue an authorized roadmap run

- A user kickoff for the **approved roadmap sequence** is sufficient to
  start and continue that sequence. It satisfies the roadmap's kickoff
  requirement for stages within the approved run; do not request another
  kickoff, item selection, or role assignment at each handoff. An instruction
  for only one stage, or to stop after a stage, is not a kickoff for the
  whole roadmap. Do not retroactively resume a paused or completed task.
- When closing a stage, check the current roadmap and the actual completion
  records (for example, merged PRs and release records). Identify the next
  approved stage by name and state who implements and who independently
  reviews it. If the same agent implements it and the run can continue, start
  it without asking again. If it changes hands, provide a ready-to-paste
  kickoff prompt with the stage, scope, roles, base, and evidence so the
  user can relay it without reselecting the work. Do not claim that another
  agent has started merely because a prompt was delivered.
- Pause before a user-requested hold, an action outside the authorized
  scope, a high-risk action without its specific authorization, or a stage
  with an unmet prerequisite or unverified condition. Also pause a disputed
  item after two rounds without agreement, as specified below. A failed
  review or CI check blocks completion and release, but can be addressed
  within the same authorized scope. Report the specific blocker and next
  action; do not silently skip a gate or invent work when the approved
  sequence ends. Existing independent-review, CI, and release gates remain
  in force for every PR.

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
  `logs/` is ignored by Git: do not force-add these reports. For a local
  PR review, use `logs/reviews/_TEMPLATE.md` if available, otherwise follow
  the fields in this protocol. Do not overwrite previous rounds.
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
  acceptance criteria and evidence for each, changed files and behavior,
  tests run and skipped, remaining risks, and the
  PR link and head SHA when available. When authorized to publish a PR,
  commit and open it from a feature branch before formal independent
  review, so the reviewer checks the actual head instead of an uncommitted
  snapshot. Opening a PR does not finish either kind of review.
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
- Separate blocking findings from optional suggestions. Focus on behavior,
  scope, compatibility, security, data integrity, and test evidence, not
  personal style preferences. Do not bypass tests or smuggle in optional
  changes, dependencies, public API or schema changes beyond approved scope.
- For a disputed finding, exchange evidence for at most two rounds. Do not
  ask the user to arbitrate in those rounds. If still unresolved after
  round two, stop work on that item and report `[NEEDS USER DECISION]` with both positions,
  options, and risks. This is a blocked state, not approval. If evidence is
  merely unavailable, report the review as pending.
- The standing authorization above applies only to in-scope merges and
  necessary Render releases. Do not infer permission to start new work,
  push, open a PR, post to GitHub, or use production data from a review
  verdict. Do not copy credentials or private account data into a handoff,
  review, or PR.

### Required completion records and relay prompts

- **Every completed stage must leave a handoff, without waiting for a
  reminder.** The agent that did the work records its own outcome:
  planning saves the proposed or approved plan in the appropriate location;
  implementation saves the changes, verification, and remaining actions;
  review saves the actual verdict, evidence, blockers, and next action;
  release saves the merged/deployed SHA and smoke-test results. Update a
  roadmap milestone only when authorized and verified.
- **A chat reply is not the only copy.** On the shared local checkout, save
  the applicable Markdown record in `logs/reviews/`; a local reviewer must
  save the review there as part of finishing, not ask for separate permission
  by default. Preserve earlier records. If the user explicitly prohibits
  all writes or the folder is inaccessible, give the report and disclose
  that it was not saved. From Cloud, use the authorized GitHub PR record;
  if posting is not authorized or unavailable, save to the task workspace
  and return a shareable copy or paste-ready text. Say which side can read
  the artifact; never claim that the other agent can see a private chat.
- **End the handoff reply with a ready-to-paste, neutral prompt for the next
  person or agent**, and include the saved report or PR reference. Name
  the recipient's role, scope, evidence location, and base/head SHA. If
  uncommitted, label it a worktree snapshot, give its base SHA and path, and
  do not present it as approval of a future commit. If blocked, make the
  prompt request the decision or missing evidence, not action beyond scope.
  Do not ask the recipient to rubber-stamp a result or assume the prompt
  itself grants permission or starts work automatically.

- **To review:** “Review PR #<n> at <head SHA> against <base>. Check the
  diff, acceptance criteria, and relevant tests. Report blockers and give a
  SHA-bound verdict. Do not change code or merge.”
- **To revise:** “For PR #<n> at <reviewed SHA>, address the authorized
  blockers in <review reference>. Report tests and the new head. Publish
  only if authorized; return the new SHA for independent review.”
- **To release:** “PR #<n> at <head SHA> has independent approval in
  <reference>. Verify the release gates, then merge and deploy if needed
  under the standing authorization. Record the result, then check the
  next approved stage under the active roadmap run.” PR approval alone
  does not start a roadmap run or override its pause conditions.
- **To start the next authorized stage:** “You implement <stage and scope>
  from <base>; <reviewer> reviews independently. Read <roadmap and prior
  record> and follow <prerequisites and authorized actions>. Continue the
  approved run without reselecting the stage.”
- **To escalate:** “At <SHA>, <item> is unresolved after two rounds.
  Compare the options and risks in <reference> and tell us which to use.”
