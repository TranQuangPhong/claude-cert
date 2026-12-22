# CCDV-P study plan (Claude Certified Developer - Professional)

Exam: Thu 2026-12-31. December is 100% this exam (big-plan decision, see ../plan.md).
Budget: ~64-79 h (workday 2.5-3 h, weekend 0.5-1 h).
Source of truth: the official exam guide v1.0 (Nov 2026). Facts below are from it unless marked.

## Exam facts (official guide)
- 70 items: 60 scored + 10 unscored (not marked). Scenario-based single and multiple choice; each item says how many to pick.
- 120 min (about 1.7 min per item). Pearson: online (OnVUE) or test centre, closed book.
- Pass: scaled 720 on 100-1000, fixed standard (not curved). Report = pass/fail + % per domain.
- No formal prerequisite, but the **Developer Foundations (CCDV-F) scope is assumed knowledge**.
- $175 per attempt. Retake waits 14 / 30 / 90 days, max 4 attempts in 12 months.
- Reschedule/cancel: OnVUE up to 1 h before, test centre up to 48 h before; later = fee lost.
- Photo ID: the name must match the registration exactly (you can fix it yourself once).
- Valid 12 months; on-time renewal is a free, unproctored assessment.
- Language: not stated in the guide. Not an issue for me (2026-11-29: I read English fine); read docs and practice in English, timed.
- Accommodations (section 10): only for documented disabilities or needs, approved by Pearson before you schedule.

## Domains and starting point
| # | Domain | Weight | Start | Why |
|---|---|---|---|---|
| 2 | Production Integration, Reliability, Knowledge Grounding | 20% | Partial | Retries, queues, backpressure known from backend/Kafka; stop reasons, refusals, MCP ops, RAG are new |
| 1 | Advanced Agent Architecture and Orchestration | 17% | Partial | Subagents/workflows in Claude Code; checkpoint + idempotent steps known from the saga |
| 3 | Observability and Production Monitoring | 12% | Partial | ELK and log pipelines; OTel for LLM calls, SLOs, drift are new |
| 5 | Evaluation Engineering and QA | 12% | Gap | Judge calibration, online evals |
| 7 | Runtime Guardrails and Production Security | 11% | Partial | Hooks and rules in daily use; adversarial testing, OWASP/NIST are new |
| 4 | Advanced Debugging and Incident Response | 10% | Partial | Debugging carries over; LLM failure classes are new |
| 8 | Agent Fleet Operations for Software Delivery | 10% | Strong | Close to your team-wide AI workflow at work |
| 6 | Cost and Latency Optimization at Scale | 8% | Partial | Caching, batches, effort basics in the Week 1 refresher |

Biggest risk: the exam targets people who already run a tool-using agent in production; you haven't built an AI
backend yet. The labs close that gap, so don't skip them.

## Labs: one small service that grows
- Language: **Python** (decided 2026-11-28). Why: the Agent SDK exists only for Python and TypeScript, and most doc
  and cookbook examples are Python, so you copy patterns instead of translating them. Go comes back with booking in January.
- Theme: a hotel **support assistant** over fake in-memory data (not the booking repo): Q&A over a few policy docs,
  `lookup_booking` (fake data), `send_email` (a stub that only logs). That gives the risky combination by design:
  untrusted input + private data + an external channel.
- Use a test API key with a low spend limit. Keep the key in an env var, never in code.

## Week 1: Sat 28 Nov - Fri 4 Dec | Foundations refresher + D6 Cost & latency (~14-17 h)
Admin
- [x] Confirm the Pearson booking: date, time, OnVUE or test centre; registration name = ID name
- [x] Read the official guide (PDF link under Resources) sections 5 (blueprint) + 7 (sample questions). No skill
      rating: the starting points in the domain table stand.
- [x] Open the Partner Academy CCDV-P prep path (needs your login) and note what it offers: one reading course
      (~6.6 h, a module per domain), no quiz, no repo. Optional reading only; we don't follow its examples.
- [ ] Find the source for practice exam 2: check the practice site (your login) for a timed full-length set
      (70 items, 120 min). If it has none, Preporato's paid set ($19.99, "6 Practice Exams"; check that one is
      full length before you buy).

Foundations (assumed knowledge; every scenario builds on it)
- [x] Messages API: roles, system prompt, streaming; all 7 stop reasons: `end_turn`, `max_tokens`,
      `stop_sequence`, `tool_use`, `pause_turn`, `refusal` (+ `stop_details`), `model_context_window_exceeded`
- [x] Errors: retry 429 / 529 / 5xx with backoff, never 400 / 404; SDK retries and timeouts
- [x] Models: tiers, adaptive thinking, `effort` levels; token counting; Models API
- [x] Tool use: the loop, parallel calls (all results in one message), `is_error`, `strict: true`,
      structured output (`output_config.format`), Tool Runner vs your own loop
- [x] MCP basics: stdio vs streamable HTTP, auth, the MCP connector
- [x] Who runs what: Messages API loop vs Agent SDK vs Managed Agents (who hosts the loop and the sandbox)
- [x] First-party API vs Bedrock / Vertex / Foundry: features differ per platform

D6 Cost and latency
- [x] Cost architecture: caching (prefix order tools -> system -> messages, breakpoints, silent invalidators,
      `cache_read_input_tokens`), Batches (50% off, results keyed by `custom_id`), model routing and cascades,
      effort vs model choice, cost per completed task, forecasting, per-tenant budgets
- [x] Latency: time to first token vs total, streaming, parallel tool calls, cache checkpoints, effort tuning, fast mode
- [x] Lab 0 (~2 h): CLI with a streamed call, retries by error class, a cached long system prompt; print usage and
      cost per call; the second call shows `cache_read_input_tokens` > 0

## Week 2: Sat 5 - Fri 11 Dec | D2 Production integration (20%) (~14-17 h)
- [x] Reliability: backoff with jitter, circuit breaker, graceful degradation; fallbacks across model / region /
      platform that branch on the cause: rate limit vs refusal vs output-length stop vs context-window stop (guide sample 1)
- [x] Idempotent requests and tools; retries that don't multiply cost (same idea as idempotent by `saga_id`)
- [x] Scale: rate-limit headers, queues and backpressure, batch pipelines, multi-tenant quota and isolation,
      capacity planning; find the binding constraint (rate limit, token throughput, or batch economics)
- [x] Production MCP and change management: remote MCP deploy + auth, tool/schema versioning, model-migration tests
      against behaviour changes, platform config parity, gateway/routing, prompt versioning, progressive rollout + rollback
- [x] Retrieval: agentic search vs RAG, chunking and embeddings, hybrid search, reranking; citations, uncertainty
      declaration, confidence signals; diagnose retrieval failures stage by stage
- [x] Lab 1 (~4 h): the support assistant: Q&A with citations, fallbacks by stop reason, a rate-limit-aware queue
      (simulate 429 with a fake client), the two tools above

## Week 3: Sat 12 - Fri 18 Dec | D1 Agents (17%) + D3 Observability (12%) + D4 Debugging (10%) (~14-17 h)
D1
- [x] Multi-agent: supervisor/worker, parallel subagents, delegation and context isolation, inter-agent messages,
      human-in-the-loop and approval flows
- [x] Durable execution: session persistence, checkpoints, resume after crash / restart / model version change
- [x] Architecture selection: when data says move between workflow and agent; which harness and team standards
- [x] Context and memory: compaction vs context editing vs memory; cache-safe mid-conversation instructions;
      tool search (`defer_loading`) to keep big tool catalogs out of context

D3
- [x] Telemetry: OTel spans for the agent loop and tool calls, token and cost metrics, cache diagnostics,
      structured logs, content capture under privacy rules (ZDR, PII)
- [x] Monitoring: SLIs/SLOs (refusal rate, stop-reason mix, p95 latency, cost per task), dashboards, alerts,
      quality drift and drift after model updates
- [x] Trace analysis at scale: sampling, aggregation, failure-cohort analysis

D4
- [x] Diagnosis: find the origin among model output, harness, tools, data; refusals as a failure class;
      retrieval-grounding failures; non-deterministic and multi-agent failures
- [x] Incident response: triage, mitigate, roll back, communicate; each incident becomes an eval case, a monitor
      and a postmortem
- [x] Lab 1 part 2 (~3 h): add OTel tracing (console exporter is enough), inject a failure (bad tool result or
      stale doc), find it in the trace, write a one-page postmortem

## Week 4: Sat 19 - Thu 24 Dec | D5 Evals (12%) + D7 Security (11%) + D8 light (10%) + practice 1 (~11-14 h)
D5
- [x] Eval design: golden sets, regression suites, behaviour checks, CI gates, retrieval precision and
      groundedness, release criteria; contamination, saturation, coverage gaps
- [x] LLM-as-judge: rubric, position bias (randomise order), calibration against human labels, inter-rater
      reliability, judge drift across model versions; no gating power before agreement is good (guide sample 2)
- [x] Online quality: live-traffic sampling, A/B tests, feedback loops, metric per task type

D7
- [x] Guardrails: layered input/output filters, PII redaction, hook-based policy, destructive-action prevention,
      sandboxing, approval gates, refusal handling, deterministic enforcement for irreversible actions, FP/FN tuning
- [x] Threats: prompt injection via tools and documents, tool and memory poisoning, exfiltration paths, the
      private data + untrusted input + external channel combination (guide sample 3); red-team design, secure MCP
      config; skim OWASP Top 10 for LLM Applications and the NIST AI RMF Generative AI Profile
- [x] Identity: agent identity, Workload Identity Federation instead of static keys, secrets/vaults,
      least-privilege tools, audit logs

D8 (light review)
- [x] Parallel agents on worktrees, task split, merge/conflict strategy, fleet telemetry
- [x] AI code review in shadow mode, calibrated against human review before it gates merges
- [x] Unattended agents: goal / schedule / event-driven (CI incident first response), checkpoints, escalation;
      headless mode, GitHub Actions
- [x] Org-wide config: managed settings, MCP allowlists, telemetry, gateway routing, governance for shared
      prompts / Skills / MCP servers

- [ ] Lab 2 (~3 h; after practice exam 1, decided 2026-12-23): 10-20 eval cases for the assistant with a judge checked against your own labels; then a
      red-team ticket with hidden instructions -> add a recipient allowlist or approval on `send_email`, scope
      `lookup_booking` to the ticket's own booking, add an audit log
- [x] By Sat 19 Dec: ask Claude to build practice exam 1: 70 items weighted by the blueprint, in the style of the
      guide's samples, API facts checked against the docs, as a timed artifact with a per-domain score. Don't read
      the items while it builds.
      **Built 2026-12-19, don't build it again:** https://claude.ai/artifact/KiyK9DF2rcyuUXUj3jDkyw (private, home
      account). Take it in one browser (progress is saved there only) and don't open its `key.json`.
      Read the score as an upper bound: a strong model got 69 of 70 from the options alone, without the questions.
- [ ] Thu 24 Dec: **practice exam 1** (Claude's), timed, 120 min. Note every domain below 70%.

Practice exams come from two sources (decided 2026-11-29). Why: Claude also wrote this plan, so its questions lean
toward what the plan covers; a second author shows the blind spots. Neither set is calibrated to the real exam,
so treat scores as rough: the 720 cut is a scaled score, not 72% correct.

Checkpoint: if you are far below the pass level on 24 Dec, consider moving the exam into January (OnVUE can be
rescheduled up to 1 h before and keeps the price). A failed attempt costs $175 more and 14 days.

## Week 5: Fri 25 - Thu 31 Dec | Weak areas and exam (~12 h)
- [ ] Re-study the two weakest domains from practice 1
- [ ] Redo the guide's 3 samples and the free practice questions; explain why each wrong option is wrong
- [ ] Mon 28 Dec: **practice exam 2** (the second source, see Week 1), timed, 120 min
- [ ] Logistics: photo ID; OnVUE system test (room, webcam, network) or the route to the test centre
- [ ] Wed 30 Dec: light review only, then rest
- [ ] Thu 31 Dec: exam

## How the right answers look (from the guide's samples)
- Fix the cause, not the symptom. More retries or a stronger prompt is rarely the answer.
- Branch on why a request failed or stopped; one retry path for every failure is the bug.
- A prompt instruction is not a security boundary. Enforce controls outside the model, deterministically.
- Logging detects, it doesn't prevent. Pick prevention when the question asks to close a path.
- An LLM judge gets gating power only after it agrees with human labels; a bigger judge is not proof.
- Pace: about 1.7 min per item. Flag and move on.

## Resources
- Official guide (v1.0): https://cc.sj-cdn.net/instructor/6nizmqk8tpzpfjvt6qmmav7rh/public/1794947325/Claude_Certified_Developer-Professional_Exam_Guide.pdf
- Partner Academy prep path (login; one reading course, no quiz; optional): https://anthropic-partners.skilljar.com/path/claude-certified-developer-professional
- Claude API docs: https://platform.claude.com/docs (Messages API: https://platform.claude.com/docs/en/api/http/messages/create)
- Claude Code and Agent SDK docs: https://code.claude.com/docs
- MCP spec: https://modelcontextprotocol.io
- Building effective agents: https://www.anthropic.com/engineering/building-effective-agents
- OpenTelemetry: https://opentelemetry.io/docs/
- OWASP Top 10 for LLM Applications: https://genai.owasp.org/llm-top-10/
- NIST AI RMF (and its Generative AI Profile): https://www.nist.gov/itl/ai-risk-management-framework
- Preporato (third party), CCDV-P posts:
  - domains + 25 skills: https://preporato.com/blog/claude-certified-developer-professional-exam-domains-2026
  - 20 free practice questions: https://preporato.com/blog/claude-developer-professional-practice-questions-2026
    (the same page sells "6 Practice Exams" for $19.99 one-time; length not stated; written by Preporato)
  - cheat sheet: https://preporato.com/blog/claude-developer-professional-cheat-sheet-2026
- Practice site (login, not checked by Claude): https://learning.hoangduong92.workers.dev/learning/
- Shared tracker of this plan (tick progress there): https://claude.ai/artifact/UE4cfGGJiqQGCq5fehbi3L
- Company study plans: ../docs/Certs/Claude/ (the CCDV-P one has the same 5-week shape; its facts match the guide)
- Study partner: ask Claude to explain a skill with a small example, or to quiz you with exam-style scenarios.
