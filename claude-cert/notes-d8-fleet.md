# D8 Agent fleets: verified notes

Checked 2026-12-22 against the official guide v1.0 and the Claude Code docs (links at the end). A second agent
re-read every cited page: 86 claims confirmed, 14 corrected, and the corrections are applied here. Nothing here was
run hands-on. Lines marked *(practice)*, the diagnoses under "Diagnose by cohort" and the rules of thumb are design
advice, not doc facts.
**The guide names no flags, env vars, metric names or git commands for D8.** Learn the patterns; the names below are
anchors, not things to memorise.

## What the guide asks (p.8, four skill areas, no numbered task statements)
1. Parallel agent orchestration: fan-out on isolated worktrees, task decomposition, merge and conflict strategy,
   fleet-level failure modes from fleet telemetry.
2. Verification and AI code review: generation outpaces review; AI review in shadow mode, calibrated against human
   review before it gates merges; human oversight design.
3. Unattended and event-driven: goal-, schedule- or event-driven agents (e.g. CI/CD incident first response), with
   checkpointing, notification and escalation.
4. Org-wide config: managed settings and policies, MCP allowlists, telemetry, gateway routing, governance with a
   quality and safety bar for shared prompts, Skills and MCP servers.

Related: D1 multi-agent orchestration and durable execution, D3 telemetry and trace analysis at scale, D7 guardrails.
Section 6 says to practise running parallel and unattended coding agents.

## 1. Parallel agents on worktrees
### Isolation
- `claude --worktree <name>` (`-w`) -> `.claude/worktrees/<name>/` on branch `worktree-<name>`. It branches from the
  remote default branch (`worktree.baseRef: "fresh"`); `"head"` uses local HEAD, so unpushed commits come along.
- Shares `.git`, history and remote. A fresh checkout: **no gitignored files (`.env`), no installed dependencies**.
  `.worktreeinclude` (gitignore syntax) copies matching gitignored files; keep it to small files and put the install
  command in CLAUDE.md. Ports and databases: not isolated (the docs say nothing about them).
- Subagent frontmatter `isolation: worktree`. `/batch <instruction>` splits a change into 5-30 independent units, one
  background subagent per unit in its own worktree; each runs the tests and opens a PR.
- Background sessions (`claude --bg`, agent view `claude agents`, research preview) move into their own worktree
  before they edit.
- Inside a worktree session Claude Code blocks edits to main-checkout paths and git redirects (`git -C`, `GIT_DIR`).
  `cp`, shell redirects and git inside scripts can still reach the main checkout.
- Cleanup at exit: a clean worktree of an unnamed session is removed with its branch; a named session, or one with
  changes or new commits, prompts first. `claude -p --worktree` is
  never cleaned up (`git worktree remove`). Gitignored files don't count as work and can be lost.
- Non-git version control: `WorktreeCreate` / `WorktreeRemove` hooks (create prints the path; remove deletes the
  folder itself).
- **Trap:** with agent teams on, a named subagent launches as a teammate in the lead's folder unless the spawn call
  passes isolation. Frontmatter `isolation: worktree` does not stop it.

### Pick the mechanism (who coordinates, do workers talk, same files?)
| Mechanism | Who holds the plan | Workers talk? | Files | Cost |
|---|---|---|---|---|
| Subagents | Claude, turn by turn; results go back to the caller | not needed (`SendMessage` exists) | own worktree with `isolation` | lowest |
| Agent teams (experimental, `CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1`) | lead + shared task list | yes, by name | **no worktrees**: give each teammate its own files | about 7x tokens in plan mode |
| Workflows | a script (`agent()`, `pipeline()`, `parallel()`) | no | as the script asks | dozens to hundreds of agents |
| Separate sessions, `claude --cloud "<task>"` | you | cross-session messages | own worktree or checkout | per session |

### Task split
- A unit is self-contained with a clear deliverable (a function, a test file, a review): no shared files, no
  ordering dependency. Teams: start with 3-5 teammates, 5-6 tasks each. Try a small slice first.
- *(practice, not from the docs)* Shared hot spots (lockfile, central config or registry, CI file, migration
  numbers): one serial change on main before the fan-out, or a single owner.
- Team task list: pending / in progress / completed, with dependencies. Quality gates are hooks where exit 2 says no:
  `TaskCreated` (blocks the task), `TaskCompleted` (keeps it open), `TeammateIdle` (keeps the teammate working).

### Merge and conflicts
- *(practice, not from the docs)* One branch and PR per unit; merge one at a time; after each merge rebase the rest
  and rerun the tests. A semantic conflict merges cleanly and still breaks.
- A person approves the merge. A `/ship` or `/steward` watch fixes conflicts by merging the base branch into the PR
  branch and pushing; you merge. When Claude acts without your message, Claude Code blocks its own merge, approve,
  auto-merge and force-push.
- Cloud auto-fix can't react to conflicts (GitHub sends no webhook): ask Claude to rebase.
- No documented procedure reconciles many parallel branches: the split is the strategy.

## 2. Fleet telemetry
- Enable: `CLAUDE_CODE_ENABLE_TELEMETRY=1` + `OTEL_METRICS_EXPORTER` / `OTEL_LOGS_EXPORTER` + OTLP endpoint.
  Org-wide: the managed settings `env` block. A repo's `.claude/settings.json` ignores exporter variables. A managed
  endpoint locks the destination; set the `OTEL_*_EXPORTER` selectors there too, they are not locked.
- Metrics: `claude_code.session.count`, `cost.usage`, `token.usage`, `lines_of_code.count`, `commit.count`,
  `pull_request.count`, `code_edit_tool.decision`, `active_time.total`. Cost and token carry `agent.name` (the agent
  type) and `query_source` (`main`, `subagent`, ...).
- One agent instance: `agent_id`, `parent_agent_id`, `workflow.run_id` are on events and spans, **never on metrics**
  (cardinality). Traces (beta): subagent spans nest under the spawning tool's span; `session.id` on every span.
- Fleet tags: `OTEL_RESOURCE_ATTRIBUTES=team.id=platform,cost_center=eng-123` (no spaces). Each key becomes a metric
  label, so high-cardinality values cost storage.
- Content capture is off by default (`OTEL_LOG_USER_PROMPTS`, `OTEL_LOG_TOOL_DETAILS`, ...).
- Without OTel: the analytics dashboard (Team/Enterprise and API customers): accept rate, active users, PRs with
  Claude Code (contribution metrics, beta, needs the GitHub app, not under ZDR). The Claude Code Analytics Admin API
  (`GET /v1/organizations/usage_report/claude_code`, Admin key, per user per day) covers Console usage only.
- Diagnose by cohort: group by file, tool, team, model, version. The same failure across many agents = a shared cause.
  - Conflicts clustered on a few files -> the split.
  - `claude_code.api_error` is emitted only after retries are exhausted -> a fleet-wide rate limit or outage.
  - A cost step right after an upgrade -> check for an instrumentation change first (v2.1.326 counts auto-mode
    classifier requests for some sign-ins; v2.1.349 also logs failed and cancelled requests).
  - Acceptance rate = accepted / (accepted + rejected). No official cost-per-PR formula.

## 3. The next D8 items (facts already checked)
- **AI review in shadow mode:** Code Review (Team/Enterprise) never approves or blocks by itself. Gating = a Claude
  Approvals policy (`.claude/approvals.yml`). `mode: observe` shows the decision and the check ends neutral, which
  GitHub counts as passing. To enforce: remove `mode: observe`, rerun on open PRs, make the check required. Observe
  runs are still billed. `/eval-builder` tests `/code-review` on the repo's past bugs.
- **Unattended:** `/loop` (inside an open session), `/schedule` (cloud scheduled task; GitHub-event or API triggers;
  protect main with a branch rule it can't bypass). `claude -p` with `--max-turns`, `--max-budget-usd`,
  `--permission-prompts none` (denies anything that would prompt), `--output-format json` (`total_cost_usd`).
  GitHub Actions: `anthropics/claude-code-action@v1`; commits with the default `GITHUB_TOKEN` don't trigger CI.
  Agent view notifies via the Notification hook (`agent_needs_input`, `agent_completed`). Checkpoints cover only
  Claude's file-tool edits, not Bash: keep git. No doc found on escalation design.
- **Org-wide config:** managed settings apply after every other source. `allowedMcpServers` / `deniedMcpServers`,
  `allowManagedMcpServersOnly`; `disableWorkflows`; agent teams forced on or off. Gateway routing: on Bedrock, Agent
  Platform and Foundry, per-user attribution comes from OTel, a Claude apps gateway, or an LLM gateway (LiteLLM:
  unaffiliated, unaudited). A workflows switch set only by the admin toggle or server-managed settings doesn't hold when
  `ANTHROPIC_BASE_URL` points at an LLM gateway. Governance bar for shared prompts, Skills and MCP: not found.

## Exam rules of thumb
- Parallel agents conflict -> fix the split or the isolation, not the merge. A prompt rule is not isolation; a merge
  bot plus auto-merge treats the symptom and removes oversight.
- Fleet failure -> aggregate first (cohort by file, tool, team, model), then open single traces.

## Sources
- Guide v1.0 (p.8 D8; p.4 D1; p.6 D3; p.7 D6; p.9 Section 6): link in study-plan.md, Resources
- https://code.claude.com/docs/en/ + `worktrees`, `agents`, `sub-agents`, `agent-teams`, `agent-view`, `commands`
  (`/batch`), `workflows`, `hooks`, `best-practices`, `headless`, `ship-command`, `code-review`, `approvals-setup`,
  `claude-code-on-the-web`, `github-actions`, `monitoring-usage`, `analytics`, `costs`, `settings-reference`
- https://platform.claude.com/docs/en/build-with-claude/claude-code-analytics-api
