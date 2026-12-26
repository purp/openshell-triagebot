<!-- SPDX-License-Identifier: Apache-2.0 -->

# OpenShell TriageBot: design

Owner: Jim Meyer. Status: draft.

## Intent

OpenShell maintainers triage issues and release failures in Slack. TriageBot gives each item one top-level message, with agent results, status reactions and human decisions in its thread.

TriageBot is a Slack communication and signalling service. It runs no LLM. The OpenShell software factory does the work and reports events through a one-way queue; TriageBot shows them in Slack. A maintainer's request in Slack becomes a label change on GitHub, made as that maintainer, and the factory acts on the label.

TriageBot serves the `ai-openshell` repositories listed in its config, all in #openshell-triage.

## Goals

1. **Triage cards.** When an issue is marked for triage, post a card styled like the GitHub app's issue card and keep its status current. Finished cards are minimized, so open work stands out.
2. **Triage results in thread.** Post the factory's `triage-helper` results (contributor context, then the triage report) in the card's thread. The skills run in dry-run mode and post nothing to GitHub.
3. **Acceptance from Slack.** A maintainer accepts an issue from its thread, with no LLM involved.
4. **Triage on demand.** A maintainer triages or re-triages an issue by number or URL. PRs are out of scope.
5. **Release failure analysis.** When a pre-release run fails, an agent decides whether rerunning the failed jobs is likely to pass, and a deterministic workflow step reruns them if so. TriageBot posts the failure, shows progress and verdict with reactions, and reports the rerun's result in the same thread.
6. **Finding messages TriageBot didn't post through its bot user**, such as notices from the incoming webhook.

## Non-goals

- TriageBot calls no LLM, starts no workflows, and reads no workflow results.
- Agents never talk to Slack.
- PRs, private channels, other Slack workspaces.

## Anti-goals

- A credential inside an agent sandbox, a workflow log, or an LLM context window.
- A queue agents can read from or use to talk to each other.
- Acting on a message because its text looks right.
- Duplicate cards or replies, or more than one automatic rerun of a run.

## Constraints

- **Security requirements**, because agents are in the workflow:
  - Bot token (`xoxb`) only.
  - Code scanning and secret scanning on the repository.
  - Activity logs (requesting user, bot ID, channel, correlation ID, action) with no secrets or prompt content.
  - An approved deployment environment and secret store.
  - Active only in channels from reviewed config; respects each user's access controls.
  - Persistent secrets held only in memory by the process or credential broker that needs them.
  - Internal or external data, never both.
- **OpenShell sandboxes and providers.** Every agent runs in an OpenShell sandbox. A provider outside the sandbox holds its credentials and attaches them to outbound requests.
- **Slack app:**
  - The incoming webhook posts under its own bot ID, with no `app_id`; `bots.info` maps it to the app. It can reply in a thread given `thread_ts`.
  - The bot user must be invited to each channel; attaching the webhook doesn't add it.
  - Config pins channel IDs: channel names repeat across workspaces.
- **Repository:** `ai-openshell/triagebot`, public, under the org's rules: changes land by pull request with maintainer approval, DCO sign-off and Apache-2.0 SPDX headers. Deployment values (workspace, channel, app and bot IDs, cloud project, mention targets) and the values file that carries them stay out of it; `deploy/` holds the Helm chart with placeholder defaults.
- **CNCF Slack.** TriageBot later moves from NVIDIA Slack to CNCF Slack by reconfiguration, not redeployment. It serves one workspace at a time (internal or external data, never both); store keys include the Slack team ID.

## Approaches

1. **Bot with its own LLM.** Rejected: one process would hold the Slack token, read internal Slack and process untrusted issue text, mixing internal and external data.
2. **Agents post to Slack**, through a provider or the incoming webhook. Rejected: Slack credentials would live in the factory, checks and card state would be spread across agents, and agents can't learn a thread's `ts` (the webhook returns only `ok`).
3. **Bot polls GitHub and collects workflow artifacts.** Rejected: puts the bot in the path of the work, reading GitHub and starting workflows.
4. **Bot-hosted tool interface (MCP).** Rejected: needs an endpoint the factory can reach.
5. **Chosen: a one-way, schema-enforced queue from the factory to TriageBot** (GCP Pub/Sub, pull). TriageBot does all Slack posting; requests from Slack go back to GitHub as label changes.

## Architecture

```mermaid
flowchart LR
  subgraph Tools["cluster: triagebot workspace"]
    Bot["TriageBot<br/>(no LLM)"]
  end
  subgraph Factory["cluster: factory workspace"]
    WF["Workflows and agents<br/>(OpenShell sandboxes)"]
  end
  Topic[("Pub/Sub topic<br/>triagebot-events<br/>(protobuf schema)")]
  Slack["Slack"]
  GH["GitHub ai-openshell repos"]
  WF -- "publish only" --> Topic
  Topic -- "pull (outbound)" --> Bot
  Bot -- "Socket Mode + Web API" --> Slack
  Bot -- "label changes as the maintainer" --> GH
  GH -- "label events" --> WF
```

### Actions

| Action | What it does |
| --- | --- |
| Post | Post a top-level message or card and record its `ts` against the item |
| Update | Edit a message TriageBot posted |
| React | Add or remove TriageBot's own reactions |
| Reply | Post in a thread |
| Listen | Receive mentions and reactions over Socket Mode |
| Consume | Pull, validate and deduplicate queue events, and turn each into Slack actions |
| Label | Change an issue's labels with the requesting maintainer's token |
| Link | Link a Slack user to a GitHub account |
| Find | Find a message by poster and key |

TriageBot stores item → `ts` (an item is `repo#issue` or a run ID), processed event IDs, and linked accounts. Refresh tokens are stored encrypted with a key held in the approved secret store.

## The queue

- **One topic, `triagebot-events`.** Factory workflows publish; only TriageBot's subscription reads. IAM enforces both.
- **Schema:** protobuf, attached to the topic as a Pub/Sub schema, so Pub/Sub rejects non-conforming messages. JSON encoding. One top-level `Envelope` with a `oneof` payload. `buf` lint and breaking-change checks.
- **The schema lives in `triagebot`**: it is TriageBot's API. The factory imports it.
- **Delivery:** at least once; TriageBot skips processed event IDs. Events for one item share an ordering key. Undelivered messages wait up to 7 days. An event that Slack rate-limits is retried in place for up to 10 minutes, holding back later events for its item. If Slack accepts a post but its answer is lost, the redelivered event posts it again: a card or reply can appear twice. A run event about an attempt older than the latest one with a stored outcome changes no status; a late analysis result is still posted in the thread.
- **Content:** agents supply facts and size-limited Markdown. TriageBot formats each type with its own template and never acts on text content.

**Envelope:** `schema_version`, `id`, `type` (the `oneof` case), `ordering_key`, `sent_at`, `payload`. Every issue payload includes `repo`.

| Type | Payload | TriageBot does |
| --- | --- | --- |
| `issue.triage_requested` | repo, issue, triage_id, title, author, labels, body_excerpt, url | Post the issue's card, or reset an existing one (F3) |
| `issue.contributor_context` | repo, issue, triage_id, markdown | Reply in the card's thread |
| `issue.triage_report` | repo, issue, triage_id, markdown | Reply in the card's thread |
| `issue.triage_failed` | repo, issue, triage_id, markdown | Reply in the card's thread |
| `issue.state_changed` | repo, issue, labels, state, actor | Update the issue's card |
| `run.failed` | repo, workflow, run_id, attempt, tag, failed jobs, url | Attempt 1: post the failure notice. Later: reply in its thread |
| `run.succeeded` | repo, workflow, run_id, attempt, tag, url | As `run.failed` |
| `run.analysis_started` | run_id, attempt | Update the notice |
| `run.analysis_result` | run_id, attempt, verdict (`rerun`, `no_rerun`, `error`), markdown | Reply with the reasoning; update the notice |
| `run.rerun_started` | run_id, new attempt | Reply with a link to the new attempt |

## Commands and identity

Requests are @mentions, so the channel sees who asked: `@TriageBot triage <issue>`, `@TriageBot accepted` or `@TriageBot validated` (in a card's thread), `@TriageBot link`, `@TriageBot unlink`, `@TriageBot help`. A bare issue number means `ai-openshell/openshell`; other repos need a URL or `repo#number`. `triage <issue>` is accepted only in the channel. In an issue card's thread a bare `triage` means that card's issue; in any other thread `triage` is refused. TriageBot listens to anyone in its channels and answers in the request's thread. Replies to `help`, `link` and `unlink` are visible only to the person who asked (ephemeral).

**Linking:**

1. A person sends `@TriageBot link`. TriageBot replies with a GitHub device-flow code.
2. They enter it at github.com/login/device and approve.
3. TriageBot reads their GitHub username and their permissions on each configured repo. It links them only if they can change labels (triage role or higher) on at least one; otherwise it refuses and says why.
4. TriageBot stores the GitHub App user token (refresh token valid 6 months) and Slack ID → GitHub username, and confirms with a link to the GitHub profile.

`@TriageBot unlink` deletes the requester's stored token and link.

A completed `link` or `unlink` request ends with ✅ in place of 👍.

**Acting:** before each label change, TriageBot checks that the repo is in its config, and that the requester's GitHub profile is linked in that repo's `MAINTAINERS.md` on `main` and can change its labels. It asks GitHub each time and refuses if GitHub doesn't answer. It then makes the change with their token, so GitHub records it as theirs. The App requests only `issues: write`. TriageBot adds 👍 to a request it is acting on, then replies in thread naming the change and the maintainer it acted for ("Accepted by @person") and updates the item's reactions. On refusal it replaces 👍 with 👎 and replies with the reason (not linked, not a maintainer of that repo, or no permission). When GitHub refuses the label change itself, the reply names the repo and says to check that the GitHub App is installed there. Audit lines for GitHub failures carry the HTTP status.

## Item status

Each card and failure notice is a work item with two signals:

- **Color bar:** the item's state on GitHub. It always follows GitHub events, whoever is handling the item in Slack. Only messages TriageBot posted have one.
- **Reactions** on the top-level message: how the item is being handled in Slack. A reaction means the same whoever adds it; who added it shows who is driving.

| Item | Bar |
| --- | --- |
| Issue | Red: needs triage. Amber: validated, decision pending. Green: accepted. Grey: closed |
| Release run | Red: failed. Amber: rerun in progress. Green: passed |

| Reaction | Handling |
| --- | --- |
| 👀 | An agent is working on it |
| `:waiting-for-someone-to-do-something:` | Waiting for a maintainer's decision |
| 🔂 `:rerunning-once:` | Failed jobs rerunning |
| ⚠️ | Agent or system error; a person needs to look |
| 🎉 | Release run passed on attempt 1. Terminal |
| ✅ | Done; no further attention. Terminal |
| ❌ | Ended unsuccessfully; no further attention. Terminal |

On a terminal reaction, from anyone, TriageBot minimizes the card or notice to one line. A terminal reaction says nothing about GitHub: a maintainer's ✅ on a card means "done triaging", not "accepted".

**TriageBot's reactions:**

- Issue card: 👀 on posting; waiting after the triage report; ✅ once accepted, validated or closed; ⚠️ on `issue.triage_failed`.
- Release notice: 🎉 on a first-attempt pass; 👀 during analysis; 🔂 on verdict `rerun`; ✅ when the rerun passes; ❌ on verdict `no_rerun` or a failed rerun; ⚠️ on verdict `error`.

**Control:** one entity drives an item at a time.

- When a person adds a status reaction, they take control. TriageBot removes its own reactions there, replies "Handing control to @person", and stops setting reactions. It stores the person's decision first and retries those Slack calls if Slack rate-limits them. It still posts factory results and keeps the bar current.
- A request to TriageBot on the item (`@TriageBot accepted`, `@TriageBot triage`) hands control back. TriageBot resumes its own reactions and ignores reactions people added earlier.

## Flows

### F1: new issue

1. An issue gets `state:triage-needed`; the factory publishes `issue.triage_requested`.
2. TriageBot posts the card and records `repo#issue` → `ts`.
3. The factory publishes `issue.contributor_context`, then `issue.triage_report`; TriageBot replies with each in the card's thread. After the report the card waits for a decision.
4. Every label or state change, from Slack or GitHub, arrives as `issue.state_changed` from the factory's labeler. TriageBot updates the card.

The card follows the GitHub app's issue card:

```
openshell#6767  Migrate triage-helper skill into the OpenShell repo
Opened by @jdoe · 2h ago · area:build  topic:dx
> First ~300 characters of the issue body…
Status: waiting for a maintainer's decision
```

The status line reads: triage running → waiting for a maintainer's decision → accepted by @person, validated by @person, or closed.

Bar, first match wins: `state:accepted` → green; closed → grey; `state:validated` → amber; anything else → red. Accepted outranks closed because it is the weightier decision and closing is trivially reversed.

### F2: accept

A maintainer replies `@TriageBot accepted` in the card's thread. TriageBot adds `state:accepted` and removes `state:triage-needed`, `state:validated` and `ready-for:human`, as that maintainer. The factory acts on the label.

### F2b: validate

A maintainer replies `@TriageBot validated` in the card's thread when the issue is sound and the decision to accept it is delegated or postponed. TriageBot adds `state:validated` and `ready-for:human` and removes `state:triage-needed`, as that maintainer. The item is finished in Slack; the issue stays open.

Once GitHub confirms the label changes of an accept or a validate, TriageBot updates the card at once. The bar shows only confirmed GitHub state: a failed call changes nothing. Changes made on GitHub reach the card as `issue.state_changed`. Delegation is conversation in the thread, and TriageBot assigns nobody.

### F3: triage on request

1. A maintainer sends `@TriageBot triage <issue>`, or `@TriageBot triage` in a card's thread. On a PR, TriageBot replies that PRs aren't supported.
2. **No card for the issue yet:** TriageBot removes `state:triage-needed` if present, then adds it, as the maintainer, and replies in the request's thread. The factory publishes `issue.triage_requested` and TriageBot posts the card, as in F1. The card is the confirmation that triage started. With no event within 10 minutes, TriageBot says so in the request's thread.
3. **A card exists:** TriageBot replies in the card's thread with "Also send to channel" set, bringing the item back into view, and restores a minimized card. Then:
   - **Decided** (accepted, validated or closed): TriageBot asks for `@TriageBot triage` in the card's thread to confirm a re-triage, and changes nothing until it gets one.
   - **Undecided or errored** (👀, waiting, or ⚠️): TriageBot re-triages at once; the issue may have changed.
   - A request made in the card's thread is the confirmation, so it re-triages at once.
4. A re-triage flips the label as in step 2. Its events carry a new `triage_id` and land in the same card and thread; TriageBot resets the card's status and reactions. The bar still follows GitHub: a closed issue stays grey.

### F4: release run

The factory's analysis workflow and rerun guard sit outside TriageBot; the events below report them, and TriageBot sets status per the table above.

1. `run.succeeded`, attempt 1: post the success notice.
2. `run.failed`, attempt 1: post the failure notice, mentioning people per config, and record run → `ts`.
3. `run.analysis_started`, then `run.analysis_result`: reply with the reasoning.
4. `run.rerun_started`: reply with a link to the new attempt.
5. A later attempt's `run.succeeded` or `run.failed`: reply in the first notice's thread. A failed rerun gets its own analysis; the rerun guard makes its verdict `no_rerun`.

Config marks each workflow `post` or `find`. For a `post` workflow, TriageBot posts the notices (steps 1–2). A `find` workflow still posts its attempt-1 notice through the incoming webhook; TriageBot Finds it by poster (resolved through `bots.info`) and run-link key `actions/runs/<id>/attempts/<n>`, retrying for up to 5 minutes since the event and the webhook message arrive in either order, and uses it as the run's thread. It can't edit those notices, so they have no bar and aren't minimized.

## Deployment

- The same cluster as the factory, in its own workspace: TriageBot holds Slack tokens and maintainers' GitHub tokens, and the factory runs agents on untrusted input.
- Slack over Socket Mode and Pub/Sub over a pull subscription, both outbound. Workload identity for Pub/Sub. The same deployment later serves CNCF Slack instead of NVIDIA Slack.
- Event intake and credential access sit behind small interfaces, so TriageBot can move into an OpenShell sandbox (providers for its credentials; service exposure, RFC 0017, for an HTTPS address) without a rewrite.

## Security

- **Secrets:** Slack bot token, Socket Mode app token, GitHub App client credentials, maintainers' refresh tokens. Stored in an approved secret store, held only in memory, revoked on unlink or suspected exposure.
- **Writes:** Slack actions in allowlisted channels; label changes made with the requester's token.
- **Reviewed config:** repositories, channel IDs, event types, reactions, mention targets, each workflow's `post` or `find` mode. Cards and notices stored for a channel, repository or workflow no longer in the config get no further updates.
- **Logs:** actions and IDs only.
- **Slack scopes used:** `chat:write`, `app_mentions:read`, `channels:history`, `reactions:read`, `reactions:write`, `users:read` (for `bots.info`); `connections:write` on the app token. The rest are trimmed after prototyping.

## Open items

1. Security approval of the cluster and its secret store, and of GitHub code and secret scanning as the repository's scanning.
2. How factory workflows publish to the queue and authenticate (factory concern).
3. Whether OpenShell providers can hold per-user refresh tokens.
4. Create the TriageBot GitHub App (`issues: write`, device flow enabled) and install it on the configured `ai-openshell` repos; an org owner does this.

## Follow-ons

- An Accept button on the card.
- A command to hand a release notice back to TriageBot (issue cards return to TriageBot on any request).

## Left to the builder

- Language and libraries (Python with Bolt fits Socket Mode).
- TriageBot's store.
- Card layout within the GitHub-app style.
- Proto package layout.
