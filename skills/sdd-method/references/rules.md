# Why the method is the way it is: rules M-01 to M-13

What each rule says is in the `SKILL.md` of `sdd-method`; here, why it was chosen and what was discarded. M-10 also
gives its detail here, because the core only summarizes it. A project adopts the rules with its seed decision 001
("We adopt sdd-salesforce vX.Y") and cites them by ID ("rule M-08"). To depart from one in a project, record a project
decision that says so and justifies it.

## M-01 · Cycle with independent review
**Why:** a project with an extensive customer design, a single integration org and several Claude sessions needs what
was agreed to be verifiable, the status not to depend on any conversation, and whoever reviews not to be whoever
writes. "Ready to integrate", "integrated", "deployed" and "accepted" are different states: a step only counts as
integrated when the integrator has deployed it and verified it in the org.
**Discarded:** only the 4 gates, with no method (no contracts, traceability or independent review); only ADLC (it
covers the Agentforce agent, not the metadata, the portal or the integration).

## M-02 · Local git and baseline tags
**Why:** the org has no source tracking that is useful across several sessions, and the status has to be identified
by a commit, not by whatever is in the org. The tags `baseline-<date>` (Plan gate), `design-approved` (Design gate)
and `release-N` (each release) fix where changes are counted from. Each step goes on its own branch; the candidate
under review is a specific commit plus its diff.
**Discarded:** no git (there is no way to pin down what was reviewed or to revert); a remote from the start (it forces
an early decision on where the customer's code lives).

## M-03 · Document structure
**Why:** to separate what lasts (the why and what was agreed, in `knowledge/`) from what changes every day (status
and plan, in `docs/delivery-plan/`) and to isolate the customer's material (`docs/client/`, outside git). That way any
session starts cold with `CLAUDE.md` → `handover.md` → `status.md` and chooses what to read by the headers.
**Discarded:** everything in one specs folder (it mixes what was agreed with the status and the customer's material).

## M-04 · Orchestration, status and communication
**Why:** with several sessions, the status gets lost if it lives in a conversation, and a message sent on the
approver's behalf cannot be undone. That is why `status.md` has a single writer and every external message needs its
own OK.
**Discarded:** coordinating through a Slack channel (the status ends up outside the repository and mixed with
customers).

## M-05 · "Verified with"
**The question:** what does the platform already do? "Verified with" records, for each technical choice, the standard,
configuration or declarative option that was considered first and why it was or was not enough, not only that the
custom option is viable.
**Why:** the customer's design says what they want; what the platform can do is said by the skills, the official
documentation, Slack and the org itself. A choice backed only by the customer's design may be impossible or fragile,
and a custom piece that is viable but unnecessary is the most common over-engineering. Whatever is not documented
becomes a validation in the org before building.
**Discarded:** deciding from the customer's design alone (fast, but it leads to contracts the platform cannot meet);
checking only that the custom option is viable (until 0.6: nobody asked whether it was needed).

## M-06 · Requirements and AC first, with levels of ceremony
**Why:** if the agents build against a design without verifiable criteria, nobody can check that the result complies.
The rules: A, requirements with AC before the design; B, the what separated from the how; C, traceability checked by
a script; D, test-first limited to level 3, and an Apex test only where it protects something (data exposure, business
calculations, integration parsing, irreversible data changes); E, levels of ceremony 0-3, because the usual criticism
of SDD is that it applies the same ceremony to everything.
**Discarded:** a free-form spec (without IDs and AC, traceability cannot be checked); test-first everywhere (in Screen
Flows, OmniScripts and sites there are no automated tests to write beforehand); a test per AC in Apex (0.6: it pushed
the logic into Apex and test hooks into production code).

## M-07 · Escalation according to autonomy
**Why:** asking for an OK on every detail slows the work down; not asking for it on what changes the product takes
control away from whoever answers to the customer. The project chooses `strict` or `critical` at bootstrap (in its
seed decision 001 and in `sdd.config.json`) and can change it with a new decision.
**Discarded:** a single level for every project.

## M-08 · Verify the environment at the start of Plan
**Why:** the method relies on the Salesforce skills, the ADLC plugin and the CLI. If one is missing, or an old copy
shadows the good one, the work comes out worse without anyone noticing. The minimums are read from the frontmatter of
the sf-skills themselves (`metadata.cliTools`, `metadata.minApiVersion`), so they are not maintained by hand. An
unchecked API is a blocker because, without it, the gate cannot know whether it is below the minimum.
**Discarded:** trusting the skills to activate on their own (if they are not installed, nobody sees it); a fixed list
of versions (it goes stale).

## M-09 · Change requests
**Why:** the cycle is designed for building something the first time. Without a path for later changes, either they
skip the spec and the spec stops describing the system, or the whole cycle is applied to them and the method is
abandoned; and if they are all made in the orchestrator's conversation, the why is lost when it is compacted. The
delta is written before the code, with its approval pending, so that what gets approved is what was written and not a
proposal in the conversation.
**Discarded:** editing the spec without a trace; a new spec per change request (it fragments the contract); a folder
per change with a proposal and deltas (more ceremony: left for a later version).

## M-10 · Language
**The rule:**
- Answer in the user's language, whatever language the project's documents are in.
- Write the project's documents (spec, decisions, gotchas, delivery plan, `status.md`, handover, step reports, reviews)
  in `method.language` of `sdd.config.json` (for example, `"es"`); if it is not set, in the user's language. Every
  brief to an author or reviewer subagent states that language.
- Structural tokens stay exactly as in the project's templates, in the project's vocabulary (`method.vocabulary`),
  whatever the language: the headings, field names and frontmatter keys of the templates, above all those the checks
  read (`## Change log` and the type of its rows, `ADDED`, `MODIFIED` or `REMOVED`, `## Solution map`, `Depends on`,
  `Satisfies`, `Test first`, `## Verification cases`, the verification labels and the evidence states), IDs (`R-…`,
  `AC-…`, `W1.2`, `CH-NNN`, `P-NN`, `Q-NN`), git tags and file names. Translate the prose, never those tokens.
- In a project bootstrapped with 0.2 or 0.3 (vocabulary `es`), its templates are the Spanish ones it was created with:
  copy the headings and fields from the project's own documents, never from the plugin's templates, which are English.
  The hook's equivalences line gives each English token with its Spanish name in that project.

**Why:** the plugin keeps a single copy of its rules and templates, in English, and the people who use it work in
different languages. Answering in the user's language keeps the conversation natural. A single document language per
project keeps it from mixing languages when several people or subagents write in it, which is why each brief states
it. The checks read headings, fields, IDs, tags and paths literally, in the project's vocabulary: a translated
heading or field is no longer found, and the check reports an error or stops seeing what it should check. The
accepted cost is that a project in Spanish has its prose in Spanish and the template headings in English.
**Discarded:** a copy of the rules and templates per language (two copies to keep in sync); checks that accept both
languages at once (short separators and markers such as "and", "to" or "except" multiply the false positives);
writing each document in whatever language the session that writes it speaks (the project ends up mixing languages).

## M-11 · Profiles: full and light
**The rule:** a project is `full` (the whole method, with `strict` or `critical` autonomy) or `light`
(`method.profile`). Light keeps the three gates, the spec with requirements and AC, the traceability, org isolation and
the approver's OK for every external message and every irreversible setting; it relaxes the rest (the light block of
the `sdd-method` skill). It is chosen at bootstrap and changed with a decision.

**Irreversible org settings** (with the approver's OK in every profile): enabling Person Accounts; enabling
multi-currency; provisioning Data Cloud; deleting data or metadata without a recycle bin (hard delete, purging the
recycle bin, destructive changes); and any setting whose official help says it cannot be disabled once enabled. When in
doubt, it is irreversible. Any other setting is reversible: it is decided and recorded with its evidence.

**Why:** levels 0-3 (M-06) grade the changes after the Design gate, and `critical` (M-07) only removes the OK of each
step: the first build of a demo still went through the whole ceremony, and the people who build demos found it slow.
In a demo with synthetic data, an automatic deployment in the project's org can be undone (another version is
activated, or the previous commit is deployed), while an external message or an irreversible setting cannot.
**Discarded:** the first light profile, which only generated fewer templates and kept the same process (withdrawn on
2026-11-05, before 0.2); merging the Plan and Design gates (the approver wants to validate the discovery before the spec);
dropping the spec in light (without AC, nobody can check that the demo does what was asked).

## M-12 · Browser with Playwright, per project
**The rule:** the UI is seen and tested only with the project's Playwright MCP (`.mcp.json` generated by
`sdd-bootstrap`, a pinned version, Playwright's own Chromium, the profile in `.playwright/profile`) and only against the
project's org. The user logs in by hand. UI AC have the verification `browser check`, and the demo walkthrough is run
in Chromium.
**Why:** in Salesforce enterprise orgs the Browser pane and Claude in Chrome are disabled, and the managed Chrome closes
the pages that Playwright opens; Playwright's own Chromium works. A profile per project keeps each customer's org
session in its own folder: with a shared profile, one project could browse with the session of another customer's
org. Each version of `@playwright/mcp` asks for its own Chromium revision, which is why the version is pinned in the
catalog.
**Discarded:** an MCP inside the plugin (it would start in every session, also outside sdd projects, with a shared
profile); the Browser pane and Claude in Chrome (disabled); screenshots by hand from the user (slow, and the evidence
is not reproducible).

## M-13 · Standard first
**The rule:** each piece of the solution climbs a ladder and stops at the first rung that satisfies its AC:
1 · standard (out-of-the-box functionality); 2 · configuration (Setup, validation rules, sharing, Dynamic Forms, the
agent's standard actions); 3 · declarative (Flow, OmniStudio with a licence, logic in Agent Script); 4 · code (Apex,
LWC, React). Rungs 1 and 2 cost nothing in the method; rung 3, one line with the reason in the spec's "Solution map";
rung 4, a decision that says why rungs 1 to 3 do not serve, with its "Verified with". Custom work that the customer
imposes is recorded citing their document. When removing and adding fix something equally, remove.
**Why:** the method had many paths to add and none to remove, and nothing in it valued simplicity: in the project it
came from, most AC ended up as Apex with its test, and superseded code stayed in the repository "just in case". Every
piece of code has to be reviewed, tested, deployed and explained in the demo; a standard feature is already tested and
documented.
**Discarded:** forbidding code (demos and POCs need it where the platform does not reach); a fixed quota of code per
project (an arbitrary number); leaving it to the reviewer (until 0.7 the review could only add).
