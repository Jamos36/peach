# ARGUS | Development roadmap
**Engineering handoff · 17 December 2026 · Revision 1**  
**Status** Planning complete for this roadmap. Application implementation and internal verification are pending.

## Start with the investigation

An analyst receives an existing alert or selects employee IDs. ARGUS queries authorized records where they already live, finds periods worth a closer look, and shows why each period matters. The analyst can retrieve supporting evidence, check ordinary explanations, raise an alert and retain a finding. A complete review may yield zero findings.

**First useful outcome** — One real, authorized export, one account and one time range produce an interactive timeline with evidence links and an internal-model assessment. The analyst keeps a chosen finding, ends the job and verifies temporary data is gone. Build this path first. Parallelize other connector work after the contracts settle.

**Pilot decision** — Can an analyst review five years for up to 30 eligible employees without copying their history into a new data warehouse? Record relevant periods found, evidence validity, review time, missed known incidents, incomplete sources and peak resource use. Five years of employment does not guarantee five years of telemetry.

## Delivery order

Phase numbers are stable topic IDs. Execute by prerequisites. For example, 10A precedes advanced correlation and 18B supplies the evidence for 15C. The task graph is authoritative for scheduling.

| Checkpoint | Required tasks including their dependencies | Decision |
|---|---|---|
| First runnable build | 01D, 02A | Can the operator run one offline container, enable modules and stop a job safely? |
| First investigation | 10A | Can the analyst complete the single-account workflow above? |
| Multi-source pilot | 04D, 05C, 09C, 10B, 18A | Does the 30-person review surface justified windows and gaps within budget? |
| Core MVP candidate | 11B, 12B, 13B, 15B, 16B, 17B, 18B | Can an analyst investigate, test a detection and export defensible results with publication disabled? |
| Operational acceptance | 21A | Have security, quality, rollback and alert controls passed internal verification? Activation is a separate owner decision. |
| Full product | 21B | Have advanced modules and workflows been delivered and checked? |
| Expansion | 22A–22C | Which infrastructure changes are justified by measured demand? Preserve the single-container edition. |

Plan capacity after the first measured run. Do not assign dates from the number of phases. Record owner availability, the real source throughput, model latency and investigation review time before forecasting.

## Fixed boundaries and working choices

- Run inside an air-gapped intranet. Python, FastAPI, Pydantic, Pydantic AI, React and TypeScript. Prefer vectorized Polars and temporary DuckDB. Use Rust only after profiling and parity checks. Internal inference servers supply GPU compute.
- One Docker application image, manual updates, persistent mounts outside the image. Windows and Linux hosts may provide different Docker environments. Document the actual target architecture. The operator supplies packages and repositories. Deliver manifests and placement instructions. Exclude automatic updaters, per-plugin installers and an offline bundle builder.
- Target one to five analysts with a maximum anticipated 20. Start within an approximately 1,000-person population. Keep all-employee analysis opt-in and scoped. No synthetic employee simulation, fabricated alerts, demo activity, or workplace data on personal machines.
- Proposed defaults pending site validation include SQLite, one background worker, a file export as the first adapter, mounted secrets, a single local analyst account for initial setup and a hybrid GUI with an assistant. Enterprise auth protocol, approved model routes, operating budgets, data retention periods and sign-off owners are site decisions. Do not embed sample thresholds as production policy.
- The system consumes existing monitoring data. No endpoint collection agent is needed for the initial product. Missing evidence is a coverage limitation. Keep administration, alert review, investigation and production approval permissions distinct.

## Engineering contracts

| Boundary | Implementation contract |
|---|---|
| Run plan | Run ID, purpose, actor, scope reference, UTC half-open interval [start,end), source IDs, modules, analysis mode, budgets, retention, test flag and config hash. Freeze the approved scope. |
| Source adapter | capabilities, health, estimate, aggregate, stream_pages, evidence_lookup, cancel. Pass scoped identity, fields, interval, budget, stable ordering and cursor. Return counts, coverage, truncation, warnings and resumability. |
| Normalized event | Source and tenant, source event ID, timestamp and precision, subject and device references, action, resource, outcome, process metadata, schema version and provenance. Preserve nulls and raw locators. Process raw content ephemerally. |
| Coverage | Track source × subject × interval × analysis stage. Distinguish available, absent, unauthorized, failed, truncated, sampled, examined and unknown. Count unique processed records separately from direct model inputs. |
| Finding | Versioned ID, period, observed claims, event references, baseline and comparator, uncertainty, contrary evidence, missing evidence, optional ATT&CK and ATLAS mappings, analyst disposition and model provenance. |
| Durable state | Configuration references, job status and expiring checkpoints, minimal audit metadata, versioned rules, selected findings, cases and explicitly retained evidence. Keep secrets outside the database. No permanent per-person event store or vector index. |
| Job lifecycle | Draft → estimated → queued → running → complete, partial, paused, failed or cancelled. Commit completed windows atomically. Retry from the last durable boundary. Recompute expired temporary features as needed and report changed inputs. |
| HTTP surface | Version /api/v1 routes for sources, providers, modules, investigations, coverage, evidence, findings, alerts, cases, evaluations and exports. Enforce the same authorization in every interface. Require idempotency keys for launches and side effects. |

### Analysis sequence

1. Resolve the authorized subjects, including time-bounded aliases. For random selection, use authoritative tenure, an as-of date, eligibility filters and a recorded seed. Report shortages. Never widen scope automatically.
2. Probe supported aggregations and retention. Estimate rows, transferred bytes and inference cost from measurable inputs. A missing denominator stays unknown. Enforce per-source query and transfer budgets.
3. Start with daily per-account features. Compare similar weekdays over covered prior periods. For nonzero median absolute deviation use 0.6745 × (value − median) / MAD as one feature. For flat or sparse histories show absolute changes and limited support. Avoid look-ahead and exclude gaps.
4. Combine changes in volume, persistence, rare sequences and independently corroborated observations. Compare windows before and after an event. Explore some ordinary-looking periods under a recorded sampling policy. Exhaustive processing means all accessible events passed the declared stages. Show exactly which stages sampled.
5. Use Pydantic AI to inspect selected evidence, ask bounded follow-up questions and suggest possible explanations. Check counts, sources, scope and dates independently. Never execute content from records. Separate incident severity, evidence confidence and novelty. Avoid an employee guilt score.
6. Present review periods with reasons, alternative explanations, gaps and links. Store only analyst-selected findings by default. Expire scratch, cached responses, query payloads and temporary profiles on completion, cancellation or recovery. Verify gateway logging and model retention separately.

### Publication policy

A discovery can appear in an investigation. An analyst may explicitly raise a manual alert in authorized production mode. Automated publication requires historical replay, workload forecast, shadow evaluation, review of the exact version, limited rollout and tested pause controls. Test runs cannot notify, publish or create production cases. Continue counting suppressed matches without building an unbounded queue. Gate changes in the API and worker as well as the interface.

### Team rules

Use Superpowers for planning, debugging, tests and completion checks. Use Ponytail for dependency and simplification review. Use Impeccable for interface design, critique, density, accessibility and empty states. Use Claude-Mem only in isolated development sessions with sanitized engineering context. Disable capture for any session with workplace records or secrets. Never install these as product runtime dependencies. Record availability and missing reviews honestly. Repository decisions override stale memory.

One lead coordinates up to three to five parallel implementers when tasks are independent. Claim files and agree on shared contracts before editing. Separate worktrees for overlapping branches. Every completion requires a diff review, applicable tests, dependency delta, rollback note and evidence of the specific acceptance result. No agent may mark a private integration verified from local checks alone.

## Implementation work breakdown

Every row is an independently assignable task. The owner is accountable for the acceptance evidence. Start with 00A. Keep working on independent tasks while waiting for internal verification.

### 00 · Development environment

Keep developer tools out of the shipped image. Start on an empty repository or inventory existing work before creating files.

| ID | Owner | Requires | Work | Acceptance check |
|---|---|---|---|---|
| 00A | Lead | - | Write AGENTS.md, decisions and component ownership. Record the four development tools, approved versions, local availability and memory isolation. | A new session can identify scope, exclusions, test commands and next owner without chat history. |
| 00B | Ops | 00A | Produce a requirements inventory and a manual directory map for supplied wheels, npm packages, base images, framework snapshots and optional models. | Each entry identifies its module, direct or transitive origin, license, hash, target, size and placement. Missing artifacts are listed together. |
| 00C | QA | 00A | Define public contract checks and an internal validation checklist. Keep protected evidence inside the approved environment. | A checkout contains no employee data, synthetic population, credentials, session memory or live queries. |

### 01 · Modular application foundation

Deliver one runnable application with separable adapters, local state and resource controls before accessing any workplace source.

| ID | Owner | Requires | Work | Acceptance check |
|---|---|---|---|---|
| 01A | Ops | 00B | Build a multi-stage Dockerfile and compose.yaml with bundled React assets served by FastAPI. Separate config, secrets, findings and bounded scratch mounts. | Start from supplied dependencies with public egress denied. Recreate the container and verify config and findings survive. |
| 01B | Core | 00A | Define Pydantic contracts, module manifests, version negotiation, capability discovery and dependency checks. Add typed settings and OpenAPI. | An absent optional module hides its UI and lists affected analyses. A missing mandatory capability rejects the affected request explicitly. |
| 01C | Core | 01B 00C | Implement authenticated local access, case scope checks, SQLite migrations, audit records, retention and job state. Enforce read-only source credentials and internal endpoint allowlists. | Denied users cannot access jobs, evidence or exports by direct ID. An unconfigured deployment exposes only setup and health to the local operator. |
| 01D | Core | 01C 01A | Run a bounded background worker with leases, scratch quotas, cancellation and startup cleanup. Keep payloads out of logs. | A cancelled job releases its lease, cleans scratch and leaves a truthful status. Restart twice without creating a duplicate worker claim. |

### 02 · Analyst interface

Combine compact Teramind-inspired navigation with a visible New Investigation action, consistent filtering and a contextual assistant.

| ID | Owner | Requires | Work | Acceptance check |
|---|---|---|---|---|
| 02A | UI | 01B | Build the React and TypeScript shell, dense tables, collapsible navy navigation, keyboard focus and module-aware routes. | With zero records show real setup actions. Disabled pages cannot be reached by URL. No invented counters, activity or fake progress. |
| 02B | UI | 02A 01C | Create setup pages for sources, secrets references, models, modules, retention and diagnostics. Render provider errors without payloads. | Saving settings masks credentials, distinguishes saved from connected and reports missing trust configuration. |
| 02C | UI | 02A 05B | Add configurable dashboards, themes, saved filtered views, bookmarks, linked windows and accessible chart alternatives. | A reopened workspace rechecks scope before restoring filters. Expired event payloads never return from browser storage. |

### 03 · Source adapters

Start with one authorized file export. Each additional connector implements the same paged contract and can be independently disabled.

| ID | Owner | Requires | Work | Acceptance check |
|---|---|---|---|---|
| 03A | Data | 01B 00C | Implement bounded CSV, JSON and JSONL import with field preview, explicit timezone, approved mapping versions and malformed-row accounting. | A real authorized export reconciles accepted, excluded and rejected counts. Cleanup removes the staged copy and preserves the original. |
| 03B | Data | 03A 01C | Implement Elasticsearch and OpenSearch adapters with scoped aggregation, stable ordering, snapshot pagination where supported and explicit cursor expiry. | Check both against native search totals over the same scope. Test repeated timestamps, interrupted pages and snapshot cleanup. |
| 03C | Data | 03A 01C | Implement Splunk search job creation, status, bounded result retrieval, cancellation and result-limit detection. | Compare with an approved native search. A truncated result marks coverage partial even if the request succeeded. |
| 03D | Data | 03A 01C | Support parametrized read-only SQL views with optional PostgreSQL, SQL Server and MySQL drivers. Map the available UAM schema. | Verify each available driver against source counts. An absent driver disables only its adapter. Unavailable dialects stay unverified. |
| 03E | Data | 03A 01C | Implement allowlisted internal REST connectors with token references, pagination, rate limits, timeouts and capability probes. | Reject off-domain redirects and unbounded retries. A repeated page token produces a partial result and actionable reason. |

### 04 · Federated retrieval and identity

Query existing systems in place. Reconcile their different clocks, identifiers, field quality and retention.

| ID | Owner | Requires | Work | Acceptance check |
|---|---|---|---|---|
| 04A | Data | 03A 01D | Stream normalized batches through Polars with optional DuckDB spill to the job directory. Retain source IDs, original time offset, UTC and mapping version. | Single-source counts reconcile at date boundaries. Invalid values produce gaps. Memory remains within configured limits or the job pauses. |
| 04B | Data | 04A 03B | Plan aggregate-first source queries, split date ranges, throttle per source and resume from durable window boundaries. Support detailed fallback scans. | Replaying an interrupted window yields equivalent counts on a stable source. Changed source snapshots are labeled and affected windows recomputed. |
| 04C | Data | 04A 03D | Resolve aliases and historical memberships with effective dates. Deduplicate exact source records and link probable cross-source copies separately. | Shared accounts, reassignments and ambiguous joins remain unresolved unless supported. Duplicate observations cannot inflate independent corroboration. |
| 04D | QA | 04B 04C 03C 03E | Validate coverage across the connector set, including retention boundaries, permission gaps, late arrivals, schema drift and outages. | A disconnected source stays visible with last successful date and affected analyses. No failed interval appears as zero activity. |

### 05 · Investigation manager

Let the analyst launch a scoped review, estimate work, follow progress and save only relevant results.

| ID | Owner | Requires | Work | Acceptance check |
|---|---|---|---|---|
| 05A | Core | 04A 02A | Connect single-ID selection, reason, date range, source and budgets to a read-only estimate and a resumable test run. Add event explorer and source links. | One approved account returns accessible evidence. Unauthorized scope fails before any query. Repeating a launch key returns the same run. |
| 05B | Core | 05A 04B | Accept pasted IDs, CSV lists, eligible random samples, templates, existing cases and authenticated external alerts. Record selection method, exclusions and seed where applicable. | Duplicate IDs and repeated external triggers create no duplicate work. Sampling is without replacement. Unknown tenure is excluded and reported. |
| 05C | UI | 05B 04C | Add guided and quick-start modes, per-subject progress, pause, resume, cancel, budget revisions and visible coverage gaps. | Analysts can review finished subjects while others run. Show measured counts and unknown totals without invented percentages. |

### 06 · Behavioral analytics

Explain deviations against each account’s own observed history, taking changes in access and data coverage into account.

| ID | Owner | Requires | Work | Acceptance check |
|---|---|---|---|---|
| 06A | ML | 05A | Compute daily counts, rates, unique resources, new applications and command families. Fit rolling per-account medians and median absolute deviations using prior covered windows. | Show numerator, denominator, comparison period and source IDs. Exclude missing days and label cold starts. Flat baselines never produce infinite scores. |
| 06B | ML | 06A 04C | Add seasonality, change points and before-and-after comparisons. Adjust for historical project grants, source onboarding and workload shifts. | A documented access change appears beside the deviation. Reviewers can inspect both windows and distinguish a telemetry change from an activity change. |
| 06C | ML | 06B 05B | Offer optional behavior-derived cohorts and clustering when sufficient comparable data exists. Keep generic job titles out of baseline selection. | Removing peer context preserves individual analysis. Every comparison shows cohort eligibility, size and coverage limitations. |

### 07 · Internal inference and Pydantic AI

Keep model routing, validation and evidence access behind the same authorization boundary as analyst queries.

| ID | Owner | Requires | Work | Acceptance check |
|---|---|---|---|---|
| 07A | AI | 01C 02B | Implement internal OpenAI-compatible and configurable REST provider adapters, capability probes, TLS trust, secret references and task-specific model assignments. | A compatible endpoint returns validated structured output. Disallowed data classes, fallback routes and endpoint redirects are blocked before transmission. |
| 07B | AI | 07A 05A | Use Pydantic AI for scoped event retrieval and structured findings. Limit tool calls, retries, tokens, elapsed time and concurrency. Strip unrelated identifiers and credentials. | Reject nonexistent or out-of-scope citations, invalid output and attempted scope expansion. Source content cannot grant tools or alter policy. |
| 07C | AI | 07B 01D | Add interactive priority, fair background scheduling, rate control, cancellation, approved fallback and per-job cost counters. | With inference offline the timeline and statistical analysis work. Resuming cannot duplicate a finding or reset a spent budget. |

### 08 · AI discovery

Deliver an evidence-linked shortlist of time periods. An empty result is valid.

| ID | Owner | Requires | Work | Acceptance check |
|---|---|---|---|---|
| 08A | AI | 06A 07B | Rank candidate windows by change magnitude, persistence and corroboration. Ask the model for context, missing evidence and legitimate explanations. Save selected findings and references only. | An analyst can follow each claim to the source or see unavailable evidence. An isolated baseline deviation cannot publish an alert. |
| 08B | ML | 08A 06B 07C | Add bounded exploration outside anomalous periods, sequence mining and optional semantic retrieval. Expose survey, deep, exhaustive and custom coverage policies. | Record sampled windows and denominators. A partial run cannot be described as exhaustive. Report direct LLM review separately from machine processing. |
| 08C | AI | 08B | Run independent challenge and verification on consequential findings. Support analyst correction, rejection and requests for deeper context. | Conflicting evidence is displayed. Unsupported factual claims are removed or labeled unresolved. No required minimum finding count. |

### 09 · Historical correlation

Find connected periods across systems while preserving competing explanations and the provenance of each observed fact.

| ID | Owner | Requires | Work | Acceptance check |
|---|---|---|---|---|
| 09A | ML | 08A 04B 04C | Join time-ordered observations by reliable identity and resource keys. Configure time windows, uncertainty and source independence. Expand context both before and after an anchor. | Explain why events are linked. Replayed duplicates count once. Temporal proximity alone cannot establish causality. |
| 09B | AI | 09A 08B 05C | Build temporary session, daily and monthly summaries with links back to source windows. Drill into change points and run authorized multi-account comparisons. | An expired source is marked unavailable. No agent can add subjects beyond the approved run. Summaries expire with scratch unless explicitly retained. |
| 09C | QA | 09B 04D | Reconcile multi-source coverage and compare aggregate-first versus detailed processing for identical authorized windows. | List differences by source, budget, attribution and missing fields. Report omitted periods and unresolved identities before sign-off. |

### 10 · Interactive investigation timeline

Make time localization the primary investigative output. Deliver the first working slice as soon as 10A is ready.

| ID | Owner | Requires | Work | Acceptance check |
|---|---|---|---|---|
| 10A | UI | 08A 02A | Render one subject’s timeline, ranked periods and evidence drawer. Enable zoom, date selection, source jump, manual finding retention and cleanup. | An analyst can navigate from a ranked window to its source event, save the reason, end the run and reopen the retained finding after restart. |
| 10B | UI | 10A 09A 05C | Add synchronized tracks, date comparisons, linked tables, drill-down, annotations and multi-subject tabs. Separate observed facts, AI hypotheses and analyst notes. | Zoom from years to seconds without loading the full history. A coverage gap is visibly distinct from inactivity. |
| 10C | UI | 10B 09B | Connect contextual deep review, evidence refresh and versioned comparisons. Preserve analyst selection when partial results arrive. | A repeated retrieval identifies changed or expired records. A budget stop offers a scoped resume action. |

### 11 · Command and script review

Interpret authorized Windows and Linux execution records as inert text. Never run retrieved scripts or deserialize unknown artifacts.

| ID | Owner | Requires | Work | Acceptance check |
|---|---|---|---|---|
| 11A | Detection | 04A 06A | Parse shell family, process lineage, argument structure and script references. Flag possible obfuscation and incomplete records. Bound input length and redact secrets. | Distinguish launch evidence from captured text. Truncated arguments stay marked. Neither interpreter invocation nor active rendering is available. |
| 11B | Detection | 11A 07B 10A | Add contextual summaries, frequency comparisons and timeline links for PowerShell, CMD, WSL, Unix shells and script runtimes. | Reviewers can inspect redacted source and uncertainty. Encoded content alone never creates an operational alert. |

### 12 · AI governance

Establish what can be known about local and hosted AI activity from existing authorized records.

| ID | Owner | Requires | Work | Acceptance check |
|---|---|---|---|---|
| 12A | Data | 04C 03E | Join model catalog versions and effective access grants to repository, gateway, file, process and agent-session observations. Use hashes and provenance when available. | Display authorized, transferred, present, executed and remotely invoked as distinct evidence states. Missing repositories and runtimes show unknown. |
| 12B | UI | 12A 10A | Build inventory, access history, local model, download and inference panels. Distinguish user, service and delegated agent identities. | A BERT artifact alone establishes neither downloader nor execution. Approved local development can be recorded as an explanation. |
| 12C | Detection | 12B 09B | Add historical exceptions, provenance changes, agent tool activity and cross-source AI activity review. Keep the module optional. | Remove the module and reopen a saved finding. Historical text survives, new AI-specific queries are unavailable and unrelated analyses work. |

### 13 · MITRE ATT&CK and ATLAS

Ship independent offline knowledge adapters and preserve the exact framework snapshot used in each assessment.

| ID | Owner | Requires | Work | Acceptance check |
|---|---|---|---|---|
| 13A | Detection | 01B 00B | Import operator-supplied snapshots with checksums, version, IDs, descriptions, relationships and mitigations. Preserve local policy mappings separately. | Resolve a known entry from each supplied snapshot with public network disabled. Invalid versions fail without replacing the active catalog. |
| 13B | AI | 13A 11B 12A | Map evidence to candidate techniques with matched facts, contrary facts and abstention. Permit both frameworks or neither. Retain catalog version and analyst decision. | Reject invented IDs and unsupported classifications. A local model download alone receives no automatic threat label. |
| 13C | UI | 13B 15B | Build drillable matrices showing data availability, rule implementation, validation, observation and analyst confirmation separately. | A framework import adds knowledge only. A disabled connector changes affected coverage indicators without rewriting historical findings. |

### 14 · Relationship analysis

Build a case-scoped graph on demand from existing records. Limit graph size and keep a tabular equivalent.

| ID | Owner | Requires | Work | Acceptance check |
|---|---|---|---|---|
| 14A | ML | 09A 10B | Represent accounts, devices, resources, models, agents and observations with time-bounded evidence edges. Cap fan-out and preserve ambiguous ownership. | Shared infrastructure cannot establish collaboration. Each edge has a time range, source and confidence basis. |
| 14B | UI | 14A 12B | Add expandable neighborhoods, common resources, path views, synchronized timeline and table fallback. Evaluate GPU rendering only after profiling. | Expansion respects case permissions and reports truncation. Removing the graph leaves the timeline usable. |

### 15 · Alerts and detection engineering

Separate discovery, manual escalation and automated publication. Build enforcement in the backend.

| ID | Owner | Requires | Work | Acceptance check |
|---|---|---|---|---|
| 15A | Core | 10A 01C | Implement analyst-created alerts from selected evidence, grouped queue by subject, day and rule, assignees, notes, review statuses, bulk actions and cases. | A manual alert preserves author and reason. In test mode submissions remain local drafts with no external effects. Each group expands to evidence. |
| 15B | Detection | 15A 08A | Version nested rules, AI-authored proposals, prompt and model configurations. Add historical replay, volume forecasts, deduplication, cooldowns and shadow evaluation. | An unapproved revision cannot publish through any route. Editing a threshold, prompt or model invalidates the matching approval. |
| 15C | Core | 15B 18B | Implement authorized approval, limited activation, per-rule and global ceilings, pause controls and rollback. Store suppressed counts, never an unbounded backlog. | Verify over-budget replay pauses the affected publisher, preserves other jobs and creates one operational warning. Production stays off until authorized. |
| 15D | UI | 15B 16A | Build visual rule and workflow editors backed by versioned, validated definitions. Display historical matches, expected daily load, duplicates and analyst time. | Reject cycles, missing sources and scope expansion. Natural-language suggestions always open as testable drafts. |

### 16 · Conversational investigations

The assistant and wizard share one policy-checked investigation plan and query service.

| ID | Owner | Requires | Work | Acceptance check |
|---|---|---|---|---|
| 16A | AI | 07B 05B 10A | Translate requests into typed plans with IDs, windows, sources, modules, budgets and retention. Present the cost and scope delta before launching. | A request for extra accounts produces a proposed scope change. No direct execution of arbitrary model-generated query text. |
| 16B | UI | 16A 10B 08C | Add contextual conversations, evidence-linked answers, tool activity, cancel controls and query inspection. Keep chat temporary by default. | Switching cases clears prior context. A citation opens the correct event or an explicit expired state. Logs omit raw prompts. |

### 17 · Case evidence and reporting

Retain analyst-selected findings and minimal references. Explicit preservation is separate from routine caching.

| ID | Owner | Requires | Work | Acceptance check |
|---|---|---|---|---|
| 17A | Core | 15A 10A | Add case membership, owner, outcome, reopening, dated notes, expiring references and separately authorized evidence preservation with integrity metadata. | After source expiry, distinguish an unresolved reference from a preserved excerpt. Removing access immediately blocks retrieval and export. |
| 17B | UI | 17A 10B 13B | Generate local Markdown, HTML and CSV reports with period, selection, source coverage, evidence, contrary facts, recommendations and reviewer sign-off. | Recompute totals, escape content and prevent formula execution. Redacted exports cannot reveal excluded fields or hidden cases. |
| 17C | UI | 17B | Add optional PDF, DOCX, XLSX and JSON renderers plus scoped briefings from the same approved report model. | Missing renderer hides its format. Reconcile case IDs, dates, counts and redaction across enabled formats. |

### 18 · Real-data evaluation

Keep the internal pilot distinct from production. Use selected, authorized records only. No synthetic enterprise, demo population or generated incident set.

| ID | Owner | Requires | Work | Acceptance check |
|---|---|---|---|---|
| 18A | QA | 10A 05B | Run an internal single-account baseline, then a small list and a 30-person eligible sample over five years where available. Record source snapshots, permissions and budgets. | Reconcile counts to native results. Underfilled samples and missing history are explicit. Inspect logs, scratch, browser storage and mounts after cleanup. |
| 18B | QA | 18A 15B 09A | Replay approved adjudicated cases against frozen detection revisions in test and shadow modes. Compare alert bursts, analyst burden, evidence accuracy and temporal precision. | Keep outcomes out of model context. Report unknown metrics when labels are missing. No production writes, pages, automatic cases or external notifications. |
| 18C | ML | 18B 08C 09C | Compare configurations on held-out cases or later periods. Evaluate unknown-pattern discovery only on genuinely unseen adjudicated families when available. | Publish label counts, selection bias, coverage, precision at review budget, missed cases, review minutes, tokens and versioned results. No claims beyond the sample. |

### 19 · Performance and dependency reduction

Measure source time, CPU, memory, temporary disk and inference separately before optimizing.

| ID | Owner | Requires | Work | Acceptance check |
|---|---|---|---|---|
| 19A | Performance | 18A 07C | Capture counts, p50 and p95 latency, bytes, peak RSS, spill, token use and stage throughput. Compare short and long windows with a fixed budget. | Report limits and actual peaks. A five-year run completes within limits or stops with an accurate checkpoint and remaining scope. |
| 19B | Performance | 19A 09C | Tune pushdown, projection, page size, vectorization, queue backpressure and concurrency. Consider native extensions only for measured CPU hotspots. | Compare equivalent source windows before and after. Counts, evidence and coverage stay equivalent. Record trade-offs and remove unjustified dependencies. |

### 20 · Air-gapped release and security

Apply controls from day one. Here the team verifies them together in the intended Docker environment.

| ID | Owner | Requires | Work | Acceptance check |
|---|---|---|---|---|
| 20A | Ops | 01D 03E 07A | Document mounted secret files, internal CAs, endpoint restrictions, proxy settings, auth adapter selection, role matrix and failure diagnostics. | Exercise denied routes, missing credentials, unavailable identity provider and unauthorized fallback. Fail closed and keep secrets out of logs and images. |
| 20B | Ops | 20A 19B 17B | Refresh exact dependency inventory and lockfiles, verify supplied artifacts, rehearse manual image replacement, schema migration, backup, restore and rollback. | Rebuild without public downloads, restart with preserved findings and prove previous image plus compatible datastore restore works. |
| 20C | QA | 20A 16B 17A | Review scope enforcement, injected instructions in evidence, cache leakage, analyst isolation, memory tooling and audit minimization. | No unauthorized read, tool action, external model call or raw event in development memory. A failed isolation check blocks release. |

### 21 · Integrated release acceptance

Verify the product end to end. Make the environment-specific validation report part of every release.

| ID | Owner | Requires | Work | Acceptance check |
|---|---|---|---|---|
| 21A | QA | 18C 20B 20C 15C 11B 12B | Run the core acceptance checklist with disconnected providers, expired references, source failure, low disk, restart and concurrent access. Record observed results and explicit exceptions. | Lead and internal reviewer can trace each required feature to a passing check or named blocker. Never mark untested connectors verified. |
| 21B | Lead | 21A 02C 06C 10C 12C 13C 14B 15D 17C | Close advanced UI, analytics and governance tasks. Publish operator guide, review guide, support matrix, recovery runbook and residual risks. | All required checks pass in target scope. Document optional modules separately. Confirm manual deployment, recovery and disabling each optional component. |

### 22 · Enterprise expansion

Treat 100,000 subjects as a design objective. Increase capacity only against measured source, compute and retention budgets.

| ID | Owner | Requires | Work | Acceptance check |
|---|---|---|---|---|
| 22A | Performance | 21A | Measure the actual pilot up to the available 1,000-subject population and 1–5 analysts. Evaluate up to 20 analysts when authorized sessions exist. Model larger demand. | Report measured and projected loads separately, with source-owner limits, GPU budgets, queue delay and bottleneck estimates. |
| 22B | Core | 22A | If measurements justify expansion, add PostgreSQL state, distributed leases, partitioned jobs and optional external workers behind existing contracts. | Reassign interrupted partitions without duplicate results. Preserve single-container operation and verify scoped data deletion across workers. |
| 22C | Lead | 22B 21B | Plan staged authorized cohorts toward 100,000 subjects. Evaluate optional scheduled discovery, isolated encoder training and alternative orchestrators independently. | Each expansion requires measured capacity, traceable evaluations and rollback. Record untested scale as unverified. No synthetic load or default organization-wide sweep. |
