# ARGUS | Review guide for analysts, alert reviewers and approvers

This guide covers the work done in the ARGUS interface: scoping a review, reading the timeline, keeping findings, raising alerts, working cases and signing off reports. Button, tab and field names are written **as they appear on screen**. Operators should read the operator guide (`ops/operator_guide.md`), the security configuration (`ops/security_configuration.md`) and the support matrix (`ops/support_matrix.md`).

Some rules apply on every screen:

- **All times are UTC.** A day runs from 00:00 to 24:00 UTC, whatever your browser's time zone. An interval written "A up to B (exclusive)" includes A and excludes B.
- **Unknown is not zero.** If ARGUS has not measured a figure it shows *unknown*, *not measured* or *not set*. A coverage gap is drawn hatched, and a measured zero is drawn as a baseline tick. Nothing on screen is an estimate presented as a measurement, and ARGUS shows no invented percentages or progress bars.
- **Records stay where they are.** Events are read live from the source, inside the run's approved scope, whenever you open them. ARGUS keeps references, counts and the findings you choose to keep. It does not keep a copy of anyone's history.
- **A review with zero findings is a valid result.**
- **Test runs are the default.** A test run cannot notify, publish, or open a production case.

---

## 1. Roles and separation of duties

Accounts are created by an administrator (see `ops/security_configuration.md`, section 6, which has the full role matrix). There are four roles:

| Role | What it is for | Main permissions |
|---|---|---|
| **Analyst** | Investigates | Create cases and request scopes. Launch, pause, resume and end runs. Read evidence and keep findings. Challenge findings. Raise manual alerts. Write case notes. Request evidence preservation. Draft, propose, replay and pause rules. Sign off and export reports. |
| **Alert reviewer** | Works the alert queue | Read alerts, assign them, change their review status and add notes. |
| **Approver** | Decides other people's requests | Approve scopes and authorize evidence preservation. Approve rules for shadow and for limited rollout, then activate, resume, deactivate or roll them back. Decide AI-governance exception requests. Pause rules. |
| **Admin** | Runs the deployment | Manage users, sources and settings. Reassign case ownership. Pause rules. Admins **cannot read case content**. |

Separation rules, which the server enforces on every route:

- **An approver holds no other role.** Admin and analyst must be separate accounts. The alert reviewer role may be combined with analyst or admin, so a small team does not need a third account just for alert review (decision D-013).
- **Nobody approves their own request.** This covers a scope you requested, a preservation request you made, a rule or workflow revision you authored, and an AI-governance exception you asked for. The server refuses each of these, and approver queues do not show your own requests.
- **Scope approval.** Every run, and every evidence read, stays inside a scope that a *different* person approved. A scope names the subjects, the sources and the UTC days, and it has a "Valid through" date. Nothing outside the scope is ever queried, and ARGUS never widens a scope by itself.
- **Two-person preservation.** An analyst who is a member of the case asks to preserve one cited record and gives a reason. A different person holding the approver role authorizes or refuses the request. Nothing is preserved automatically.
- **Case membership.** Only members can open a case and its runs, findings, alerts and evidence. Each case has one owner. The owner is an analyst and manages membership, ownership transfer, the outcome and reopening. Members are analysts or alert reviewers. Removing a member ends their access immediately.
- **Approval binds an exact version.** A rule approval is tied to the revision's content hash. Editing the rule creates a new revision and needs a fresh approval.

> **Screens follow your role.** The navigation lists only the pages your role can use, and controls you cannot use are not shown. Examples: "Move to" and "Assignee" on an alert appear only for alert reviewers; "Resume" in Limited rollout appears only for approvers; Setup pages appear only for administrators; "Raise alert" and "Keep as finding" appear only for analysts. Hiding is a convenience. The server still checks every request. If a request is refused it answers `forbidden` and records the attempt, which means you lack the role, not that the request failed.

### Where approvers decide

- **Pending scopes**: scope requests made by other people (section 2.1).
- **Preservation requests**: evidence preservation (section 11).
- **AI governance**, under "Exception requests awaiting your decision": AI-governance exceptions (section 6).
- **Rules**, in the **Approver actions** section of a rule or workflow: shadow approval, limited rollout approval, activation, deactivation and rollback (section 10).

---

## 2. A first investigation, end to end

This is the roadmap's "first useful outcome": one authorized source, one subject and one time range. The result is an interactive timeline with evidence links and a model assessment. You keep a chosen finding, end the run, confirm that the temporary data is gone, and can reopen the finding later.

### 2.1 Case and scope

1. Open **New Investigation** from the top bar, or **Investigations**, then "Start a new investigation".
2. Under **Form**, choose **Guided: one step at a time, with explanations** or **Quick start: one compact form**. The choice is remembered. Under **Subjects**, choose **One subject**.
3. **Case.** Choose the case. To start a new one, open **Create a new case** below the list (shown directly when you have no case yet), type a title and press **Create case**. The new case is then selected.
4. **Approved scope.** The list shows the case's scopes with their status. Only approved, unexpired scopes can be chosen. If the case has none, **Request a scope for this case** opens below the list. Fill in:
   - **Subject IDs**: opaque authorized IDs, separated by commas or spaces.
   - **Sources**: tick the sources to include.
   - **First day (UTC)** and **Last day (UTC, included)**.
   - **Valid through (UTC day)**.
   - **Purpose**.

   Press **Request scope**. The request shows as pending until a different person approves it. The approver opens **Pending scopes**, which lists each request with the requester, subjects, sources, interval, validity and reason, and presses **Approve**. If you try to approve your own request, ARGUS refuses it: "You requested this scope; a different approver must approve it." Once the scope is approved, choose it. ARGUS then fills in the source, the subject and the days when the scope names only one of each.
5. **Subject ID**, **Source**, **First day (UTC)** and **Last day (UTC, included)**. The line under the dates shows the exact queried interval and the number of UTC days. The form refuses a subject, source or day outside the approved scope, and the server checks again.
6. **Reason.** This is recorded with the run and in the audit trail.
7. **Budgets and depth.** All budgets are optional: **Max rows**, **Max queries per source**, **Max transfer bytes per source**, **Max elapsed seconds**, **Max model tokens** and **Max model requests**. An empty field means *not set*, because ARGUS has no built-in limits. A run that reaches a limit stops with partial results, which you can review, raise and resume (see section 3.3).

   **Analysis depth** is one of:
   - **Default: single-source run**: reads every day of the one source in detail.
   - **Survey**, **Deep** or **Exhaustive**: runs under the aggregate-first planner with that coverage policy (section 3.2).
8. **Test run: no alerts, notifications, publication or production cases** is ticked by default. Leave it ticked for a first investigation.

### 2.2 Estimate, then launch

Press **Estimate**. The estimate is read-only and touches nothing. It shows:

- **Rows**, **Transfer** and **Queries**, each as measured by the source or **Unknown**.
- **UTC day windows**: one window per UTC day.
- **Measured by**.

Figures the source cannot measure are listed under "Not measured by this source". They stay unknown, and the run assumes no value for them. If a read bound cut the count short, the row total is unknown. Any source warnings are listed with their codes.

If you change the form after estimating, ARGUS asks you to **Estimate again** before launching. Then press **Launch test run** (or **Launch run** if you cleared the test box). Launching is idempotent: a repeated click returns the same run, not a second one.

With the default depth, the run reads every day of the source in detail and records the survey policy in its plan, so its coverage label is "partial" (section 4). With a chosen depth, the run uses the planner. Under **Survey**, days counted from aggregates only are marked "aggregate only" on the timeline (see section 2.4).

### 2.3 The run page

The top panel shows:

- **State**: Draft, Estimated, Queued, Running, Paused, Complete, Partial, Failed or Cancelled, plus a **Test run** chip.
- **Coverage label**: **Exhaustive** or **Partial**, with the policy requested (section 4).
- **Progress**: "*n* of *m* windows committed", or "*n* committed; total not measured yet". Usage counters appear in brackets once they are measured.
- **Subject**, **Source**, **Interval**, **Reason** and **Scope**.

Actions are **Pause**, **Resume**, **End run** and **Refresh**, plus **Bookmark this investigation** and, where the browser supports it, **Open linked window** (section 13).

The tabs are **Timeline**, **Subjects**, **Coverage by day**, **Reconciliation**, **Events**, **Commands** (when the commands module is on), **Relationships** (when the graph module is on) and **Budgets**. The page opens on **Coverage by day** until the first window is committed, then on **Timeline**. You can review committed days while the rest of the run continues.

### 2.4 Reading the timeline

The **Timeline** tab has two views:

- **Explorer (years to seconds)** (section 2.5).
- **Daily detail and ranked periods**, described here.

**Controls.** **From (UTC)** and **to (UTC, inclusive)**, **Zoom in**, **Zoom out**, **Whole run**, **Deviation series** (which feature to show) and **Subject** (when there are several). **Chart** and **Table** switch between the chart and a full table of the same data.

**Analysis availability.** Above the chart, ARGUS lists any analysis that is not available, with its code. The wording is: *not run for this job*, *not configured on this server*, *expired under the retention policy*, *failed* or *change points not configured*. An unavailable analysis is not the same as "nothing found".

**Gap, zero and unknown.** The legend uses these marks:

| Mark | Meaning |
|---|---|
| Solid bar | Measured daily count. |
| Bar marked **A** | "count from aggregate only (no detailed scan)". The source's aggregate count was used; individual events were not scanned. |
| Baseline tick | **Measured zero**: the day was covered and had no events. |
| Hatched block | **No coverage (gap, not zero)**: the day was not committed, its query failed, or it was only partly committed. |
| Outlined block | **Covered, count not known per day**. |

In the table view, the **Coverage** column reads Examined, Incomplete, Partly committed (gap) or No coverage (gap). **Events** shows a number, *gap* or *unknown*. **Examined by** reads "aggregate counts only", "partly aggregate counts", "detailed" or "detailed (fallback scan)".

**Deviations.** Each day of the chosen series is compared with that subject's own history: similar weekdays over earlier covered periods. Gaps are excluded and later data is never used. The labels are:

| Label on the chart | In the table | Meaning |
|---|---|---|
| **z** tick | `z 3.2` (for example) | **Scored**: a robust z-score against a baseline with spread. |
| **F** | `flat, change …` | **Flat baseline**: the history has no spread, so only the absolute change is shown. A flat baseline never produces an infinite score. |
| **L** | `limited support, change …` | **Limited support**: too little comparable history to score. |
| **C** | `cold start, change …` | **Cold start**: no usable history yet. |
| | `gap (excluded)` | The day is a coverage gap and is not scored. |
| | `not measurable` | The feature could not be measured. |

A deviation describes a change in counts. It is not a judgment about a person.

**Change points.** A dashed vertical rule marks a level shift. Its label is a **hint, not a verdict**:

- *telemetry change*: the data feed changed, for example a source was onboarded or its logging changed.
- *activity change*.
- *access change context*: an access grant changed at the same time.
- *undetermined*.

Use **Compare two date windows** in the Explorer to look at both sides of a change before drawing a conclusion.

**Keyboard.** Focus the chart. Left and Right move the focus day, **+** and **−** zoom around it, **0** shows the whole run, and **Enter** opens that day's events.

### 2.5 The Explorer

The Explorer draws one track per source on a single UTC axis, from years down to seconds. It loads only what the visible span needs, so the full history is never loaded at once.

- **Navigation.** Breadcrumbs show where you are. **Earlier**, **Zoom in**, **Zoom out** and **Later** move the view, and clicking a period drills into it. At spans of one day or less, the Explorer reads the source live in bounded pages. A count shown as "≥ *n*" is a lower bound (more pages remain), not a total. Use **More events: *source day*** to read further.
- **Layers.** Three separately coloured layers can be turned on and off:
  - **Observed facts**: source counts, events, coverage and measured statistics.
  - **Hypotheses (computed or model output)**: ranked windows and model reviews. These are not facts.
  - **Analyst notes**: these never change evidence.

  **Command flags (live read)** adds a launches track when the commands module is on.
- **Table only** hides the chart. The table lists every visible period, or every event, with its coverage and counts.
- **Chains ±5 min** (on an event row) shows linked observations around that event. Being close in time does not show cause.
- **Analyst notes** panel: add a note to the **Visible window** or to the **Cursor time**, optionally for the **Whole run** and one **Source**. Timeline notes can be edited and deleted. They are not evidence and are separate from the append-only case notes.
- **Compare two date windows**: choose **Window A** and **Window B**, or pick one **Around a change point**, then press **Compare**. Days with gaps are counted, never filled in. The before/after series table shows the median, the MAD (median absolute deviation), gap days and the covered share.
- With several subjects there is one tab per subject plus **Compare subjects** (section 3.1).
- **Keyboard.** Left and Right move the cursor one bin and pan at the edges, **+** and **−** zoom, **Enter** drills in, **Backspace** or **Escape** goes up one level, and **0** shows the whole run.

### 2.6 Ranked periods

The **Ranked periods** list beside the daily chart is in server order. **Each component is shown on its own. There is no combined score and no score for a person.**

- **Magnitude**: the largest |z| and where it occurs, or "no robust z". Unscored changes are shown with their label.
- **Persistence**: deviating days out of the window's days, and the longest run of consecutive days.
- **Corroboration**: the number of independent source lineages, the features involved and the change points. Copies of the same record are not counted as independent.
- **Coverage**: "no gap days in the window", or each gap day with its source and reason.
- **Basis** chip: *isolated deviation*, *single source* or *corroborated*.
- **Not publishable** chip: *isolated deviation* or *discovery only*. A ranked period can never publish or raise an alert by itself.

The buttons are **Show on timeline**, **Open evidence** and **Review with model**. If the list says "No window met the site's discovery thresholds in this run", that is a valid result, and the daily counts and coverage remain on the timeline.

### 2.7 The evidence drawer and source links

The drawer opens from **Open evidence**, from a day (**Open *day*** in the table, or **Enter** on the chart) or from a claim's citation link. It shows events read live from the source inside the approved scope. They are not stored.

- Choose the **Source** and the **UTC day**, and page with **Previous page** / **Next page**. "Truncated by the source" and "*n* outside the scope withheld" are shown whenever they apply.
- **Open in source** opens the record in its own system. Only http(s) links become links; anything else is shown as plain text. The raw locator is always shown.
- **Look up** re-reads one reference now. The result is one of: *Found at the source*, *Expired*, *Not authorized*, *Not found at the source* or *Source unavailable*.
- The tick boxes select events as evidence for a finding or an alert.
- **Close** or **Escape** closes the drawer.

### 2.8 Model review

**Review with model** runs a bounded review of one ranked window. Only the top-ranked windows are eligible; the server sets the bound. Its state is one of:

- *Not reviewed*
- *Outside review bound* ("model review covers ranks 1 to *k*")
- *Review unavailable* (with the reason code)
- *Review failed*
- *Model review complete*

Everything the model says is a **hypothesis**. When a review completes you see:

- **Claims (checked against the source)**: each claim with its kind and its citations (**1 citation**, **2 citations** and so on). **count matched** appears where the stated count matched the source.
- **Rejected claims**: claims that failed verification, with the reason code. They are never shown as facts.
- **Alternative explanations**, **Missing evidence** and **Uncertainty**.
- The provider and model used, the number of events retrieved, and any out-of-scope requests the model made that were refused.

With inference offline, the timeline and statistics still work; only the model sections show *unavailable*.

### 2.9 Keeping a finding

Findings are kept only when you choose to keep them. In the drawer for a ranked window, use **Keep as finding**:

- **Reason (required)**.
- At least one **selected event** in the drawer, or one **Review claims to keep** entry (offered after a completed model review).
- **Disposition**: pending, confirmed, rejected, needs context or benign explained.
- **Severity**, **Evidence confidence** and **Novelty**, each optional (low, medium or high). They are three separate judgments and are never combined.
- **Uncertainty** (optional). If you leave it empty, the review's or the statistical basis's note is used.

Saving shows "Finding kept (version *n*)" with a link to the finding. Saving again with the same form returns the same finding.

The drawer also offers **Deep review** (section 2.11) and **Raise alert** (section 9).

**A day without a ranked window** (opened from the daily table or the chart) can also be kept. The drawer shows **Keep as finding: *subject*, *day***, which explains that no ranked window covers the day. The finding rests only on the events you select and your reason. No statistical ranking or model review is attached, and it can never publish: its publication block reads *analyst selection*. Challenge, versions, mappings and evidence status work as for any finding.

### 2.10 The finding page: challenge and analyst decisions

**Findings** lists retained findings across your cases. Open one to see:

- Its versions, with a **Version** selector.
- Claims with their kind (observed, hypothesis or analyst note) and verification label (*supported*, *unresolved*, *accepted by analyst* and so on).
- **Conflicting evidence and alternative explanations**, **Missing evidence and gaps**, **Comparison**.
- **Retention** ("expires …", or "kept until a retention policy applies").
- **Publication**: always "Not publishable" for a discovery finding.

**Challenge and verification** (on the latest version):

- **Challenge recommended** appears when the finding is consequential: an analyst challenged it before, an alert references it, or its severity or evidence confidence reaches the site's level.
- **Challenge** checks counts, dates, sources and citations against the run without a model. When a model route is configured, an independent model session then looks for contrary evidence. Otherwise the page says "Model challenge unavailable (*reason*); only the checks run."
- Results are shown per claim: *supported*, *checks passed*, *unresolved*, *unsupported* or *contradicted*, plus what was applied. Unsupported claims are removed or labelled unresolved. They are never silently kept.
- **Analyst decisions** per claim: **accept**, **unresolved**, **remove** or **correct** (with corrected text), each needing a **Reason (required)**, then **Apply**. A removed claim can be restored with **restore and accept**.
- **Deeper context**: widen the evidence window by a bounded number of days on each side, never past the run. The panel shows how many requests remain. Give a reason and press **Request deeper context**.
- **Reject finding**: give a reason and press **Reject**.

Every decision writes a **new version**. Nothing is overwritten. The **Versions** table and **Compare versions** (choose **From version** and **To version**) show claims added, removed or relabelled, evidence changes, disposition and level changes, and the challenge results that produced each version.

**Framework mappings** (when the frameworks module is on) are described in section 7.

**Evidence status** looks every reference up again now. Use **Look up again** to repeat it. References are kept; record content is not.

### 2.11 Deep review

**Deep review** is offered in the drawer for a ranked window, and as **Open deep review** on a finding. It gathers context for one period in separately loading sections. Your selection of events and claims is kept while sections arrive or reload.

- **Stored summaries**, with **Drill into change**.
- **Rare sequences**: under limited history, nothing is called rare.
- **Correlation chains** ("Find chains (±15 min)" around an anchor event).
- **Claims and model review**: hypotheses.
- **Analyst note**: **Save note**. A note is yours and is not a finding claim.
- **Evidence refresh**: **Refresh evidence (*n*)**, up to the server bound per request. It states which records are unchanged, changed, expired or gone since you last looked.

### 2.12 Ending the run and checking cleanup

When the run is complete, or after you press **End run** on a running, paused or failed run, the **Cleanup after the run** panel appears:

- **Temporary event data**: *Removed* means the run's scratch directory (staged copies, frames, spill files) does not exist. *Present* shows the number of bytes still there; the worker removes them at its next cleanup.
- **Events**: never stored.
- **Retained findings**: a count with a link to **Findings**.
- **Derived summaries of this run**: daily counts, deviation summaries, change points and model reviews, with row counts and when they expire. These are counts, labels and dates only, with no record content.

Press **Check again** to measure again. An End run request shows "Cancel requested" until the worker confirms it.

### 2.13 Reopening findings later

Findings, cases and alerts are stored on the server and survive a restart. Open them from **Findings**, from the case page, or from **Bookmarks** on the **Overview**. A bookmark is checked against your current access before it opens; one you can no longer reach shows "No longer accessible". Events behind a finding can be read again only while the run's approved scope is valid and the source still holds them. After that the reference shows *Expired* or *Not found*, unless the record was preserved (section 11).

---

## 3. Multi-subject runs, selections and run control

### 3.1 Selecting several subjects

On **New Investigation**, choose **Several subjects (paste, CSV, random sample, another case, template)**, then choose the case. **How to choose subjects**:

- **Paste IDs**: separate them with spaces, commas, semicolons or new lines. Duplicates are removed and counted.
- **CSV upload**: a file of up to 1 MB. Give a **Column name**, or leave it empty for a single-column file without a header. Malformed rows are reported by line.
- **Random eligible sample**:
  - Choose a **Roster** (an approved authoritative roster) and an **As-of date**, whose tenure must cover that day.
  - Set the **Sample size**. Subjects are drawn without replacement.
  - Add optional **Filter** values per roster attribute.
  - Set a **Seed**, or leave it empty and the server picks one and records it.
- **From another case**: reuses the subjects of that case's approved scopes. You must be a member of that case.
- **Template**: a saved ID list or sample definition.

**Limit to an approved scope (optional)** excludes and lists any ID outside the scope. It never adds IDs to a scope. Press **Record selection**.

The selection summary shows what the server recorded: entries received, unique valid IDs, duplicates removed, the requested sample, the eligible count, seed, as-of date, roster and filters. Exclusions are listed with their reasons (for example *Unknown tenure* or *Not in the authoritative roster*). **Underfilled: *n* fewer than requested were eligible. The sample was not widened.** means ARGUS did not top up the sample from outside the eligible set.

Selections created from an authenticated external alert are marked **External alert: review required**. All selections appear under **Selections**, with status Draft, Scope requested or Launched.

### 3.2 Scope and launch

Under **Scope and launch**, request a scope naming exactly these subjects: tick **Sources**, set the days, **Valid through** and **Purpose**, and press **Request scope**. Use **Check again** until a different person has approved it. Then fill in:

- **Reason**.
- **Analysis depth**: **Survey** (daily aggregate counts where supported; the cheapest pass), **Deep** (aggregate counts, then a detailed scan of days with activity) or **Exhaustive** (a detailed scan of every day, whatever the counts).
- The same budgets as in section 2.1.
- The **Test run** box, ticked by default.

Press **Estimate**. ARGUS shows one read-only estimate per source (**Estimate: *source***), with unknown figures left unknown and never summed. If you change the budgets afterwards, ARGUS asks you to estimate again. Then press **Launch test run**.

In the run, the **Subjects** tab lists every subject with:

- **State**: Waiting, In progress, Finished or Stopped.
- **Windows committed**: "*n* of *m*", or "*n* of unknown".
- **Examined**, **Gaps** and **Events (examined windows)**.

**Gaps by day** shows the windows not examined for that subject, with a reason: *Pending* while the run is active, then *Not committed*, *Unknown*, *Truncated*, *Absent*, *Failed*, *Unauthorized* or *Sampled*. **Timeline** opens that subject's timeline. You can review finished subjects while others are still running.

On the Timeline, the Explorer has one tab per subject plus **Compare subjects**. Compare subjects places two approved subjects of the same run side by side, by month or by day. Comparing subjects compares their measured counts; it does not compare the people.

### 3.3 Pause, resume, budgets and budget stops

- **Pause** stops the run at the next window boundary and keeps every committed window. "Pause requested" shows until the worker confirms. **Resume** skips committed windows, and spent budgets carry over. **End run** cancels the run.
- **Budgets** tab: for each budget it shows **In the plan**, **Current** and **Spent (measured)**, plus spend per source. To revise, pause the run, then use **Revise budgets**. A limit can only be raised, or set where none existed. It cannot be set below what has already been spent, and spent counters are never reset. Give a **Reason for the revision** and press **Record revision**. Revisions apply when the run next starts; the frozen plan and its hash never change. Revisable budgets are rows, queries per source, transfer bytes per source, model tokens and model requests. Elapsed time is not revisable.
- **Budget stop.** When a run stops on a limit, a banner shows what was measured against which limit, how many windows were kept and which UTC days remain:
  - **Stopped at a source budget**: **Resume with revised budget…**, then **Save revision and resume**. The run continues with only the windows not yet committed.
  - **Paused at a server limit** (scratch space or memory): this is an operator setting. Once it has been raised, use **Resume the *n* remaining windows**.
  - **Stopped at the model budget**: **Resume with revised budget…** offers only **Max model tokens** and **Max model requests**. Then press **Save revision and resume**.
- Nothing resumes on its own.

---

## 4. Interpreting coverage

**Coverage by day** lists one row per source and UTC day. **Coverage** is *Examined*, *Incomplete* or *Not committed (gap)*. The other columns are **Events**, **Invalid rows**, **Subjects incomplete** and **Truncated**. A day not yet committed, or whose query failed, is a gap and not zero activity.

**Coverage policy and labels.** A run is described as **exhaustive** only when it ran under the exhaustive policy, was complete, and every declared machine stage processed all accessible records. Anything else is **partial**, with the reasons. The label is computed by the server. It appears on the run page as **Coverage label**, and in the report as **Coverage label** (with the policy requested) and **Why partial**. Do not describe a survey or deep run as "exhaustive".

The **Coverage policy** section of **Coverage by day** gives the detail:
- **Why partial**: each reason in words, with its code.
- **Stage accounting**: eligible, processed, sampled (method and seed) and skipped by reason. An unknown denominator stays "unknown".
- **Machine processing**, and a separate **Model review (counted apart from machine processing)** table. A period that was counted has not necessarily been read by a model.

**Exploration outside ranked periods** lists the sampled ordinary subject-days and their review state. When no sample exists yet, an analyst can press **Draw exploration sample**.

**Reconciliation before sign-off.** When you preview a case report, **Reconciliation before sign-off** lists, for each run:

- Subject-days omitted, and how many no source examined.
- Unresolved identities, by reason (for example shared account, ambiguous, outside effective dates).
- Each omitted period, with its source, dates, cause and number of subjects.

Causes are never guessed; *unknown* means the record does not determine one. If anything is omitted, unresolved or unknown, sign-off requires ticking **I reviewed the omitted periods and unresolved identities**.

The run's **Reconciliation** tab shows the full picture before you get to the report:
- **Reconciliation by source**: examined and omitted subject-days by cause, events, rejected and invalid rows, and spend against limits.
- **Omitted periods**: "All sources (complete gap)" when no source examined the day.
- **Overlaps and identities**.
- **Aggregate counts against detailed scans**.
- **Compare with another run**: choose a **Run to compare** from the same case and press **Compare**. You get totals by kind, cause and source, and the bounded **Differences** list. Runs over a different scope or case, or with expired data, are refused with the reason.

The method is described in `validation/reconciliation.md`.

**Source status.** The **Source status** widget on the **Overview** shows each source as *Connected*, *Disconnected*, *Unavailable* or *Not contacted*, with "last answered …" and the last failure code. A disconnected source keeps its last successful date, and its failed days stay gaps rather than zero. In **Frameworks**, the technique drill-down lists the sources for each technique with their state and **Last success**. See `validation/coverage_conformance.md`.

Five years of employment does not mean five years of records. Missing history is a coverage limitation, not evidence of inactivity.

---

## 5. Commands

The **Commands** tab lists process launches read live within the run's scope and parsed in memory. Nothing is stored.

- **Inert text only.** Command lines are redacted (secrets replaced by a marker) and shown as plain text. Nothing is a link, and nothing can be run, copied to a shell or decoded. ARGUS never executes, renders or decodes record content.
- **Flags and markers** are reasons to look closer, not verdicts. **Truncated** marks text that may be cut (source flag, platform limit or parsing bound). **Incomplete** marks gaps such as a missing parent or an ambiguous parent.
- **Encoded or obfuscated content alone never raises an alert.**
- **Review** opens the detail:
  - **Redacted command line**, **Structure** and tokens (with "may be cut" marks).
  - **Parent chain**, looked up among the records of the current page only.
  - **Frequency**: in the window, in the rest of the run (or why that is unknown), first seen, and other subjects of the run.
  - **Show *day* in the timeline**.
- **Summarize with model** gives a **Model hypothesis**: possible purposes with confidence, flags explained, benign alternatives and uncertainty. The model sees only the redacted structure, never the encoded content.
- Captured script text (script blocks, shell history) is not mapped yet; only launches are shown.

---

## 6. AI governance

**AI governance** shows the approved **Model inventory** and lets you review one investigation. Choose it under **Run under review** and press **Run review** (or **Re-run review**). This reads the run's sources.

There are five separate evidence states, each taken only from its own kind of record:

| State | Comes from |
|---|---|
| **Authorized** | grant exports |
| **Transferred** | repository logs |
| **Present** | file records |
| **Executed** | process telemetry |
| **Remotely invoked** | gateway records |

Each cell is **Observed**, **Not observed (covered)** or **Unknown**, with its basis. **Presence is not download, and download is not execution.** A model file on disk shows neither who downloaded it nor whether it ran, and ARGUS never infers one state from another. Unknown means no source able to see that state was examined for the whole period.

The tabs are **Local models**, **Downloads**, **Inference**, **Access history**, **All states**, **Exceptions**, **Provenance changes**, **Agent activity** and **AI timeline**. They distinguish user, service and delegated-agent identities.

- **Record explanation**: **Approved local development**, **Approved exception** or **Other**, with a reference and an optional note. It is shown beside the evidence and changes no state.
- **Request an exception** (Exceptions tab): a different approver decides on the **AI governance** page, under **Exception requests awaiting your decision**. The decision is recorded beside the evidence and never changes a state.
- A local model download alone never receives a threat label.

Unavailable states are shown in words with their code: not run yet, expired (recorded explanations are kept), or not configured on this server.

---

## 7. Frameworks (MITRE ATT&CK and ATLAS)

**Frameworks** shows the imported snapshot (framework, **Version**, SHA-256) as a **Matrix** or a **Table**. Five **Dimensions** are reported separately and are never combined into a score:

- **Data availability**: could a configured source observe the technique now?
- **Rule implementation**
- **Validation**: replays and shadow runs.
- **Observation**: findings in your cases with an accepted mapping.
- **Analyst confirmation**: accepted, rejected and pending decisions.

Every cell states its value in words. The symbol and shading only repeat it. Click a technique for its drill-down. **Recorded IDs not in this snapshot** lists IDs that rules or findings were recorded with; they are listed, not moved. Importing a framework adds knowledge only. A disconnected source changes availability only and never rewrites findings.

**Mapping findings to techniques.** The server suggests candidate techniques for a finding, with the matched facts and the contrary facts. **Abstention, meaning no technique, is a valid answer**, and either framework, both, or neither may apply. Invented or unknown IDs are rejected. A fact reduced to a generic category (`other`) is context only and never the basis for a technique label.

On the finding page (latest version), the **Framework mappings** section has:
- **Decided mappings**: framework, technique, catalog version and decision.
- **Suggest mappings** (rule suggestions) and **Suggest with model**. Model suggestions carry a *model hypothesis* chip.
- For each suggestion: **Matched facts** and **Contrary facts**. An abstention reads "Abstained — No technique: abstention is a valid answer." and gives its reasons.
- Decisions: **Accept**, **Reject**, or **Edit** with an **Edited technique ID**. Each needs a **Reason (required)** and writes a new finding version with the catalog version used. Unknown IDs are refused with the server's code.

Accepted mappings appear in the Frameworks **Observation** and **Analyst confirmation** dimensions.

---

## 8. Relationships

The **Relationships** tab builds a graph from the run's records on demand, inside the approved scope, and discards it after each answer. Set the **Depth (hops)** and **Expand into** (node kinds), then press **Load graph**. The server caps depth, neighbours and nodes, and reports any truncation.

- **Graph and tables** or **Tables only**. Every node and edge is also listed in the tables.
- Select a node or edge to see its period, sources and confidence basis. **Expand neighborhood** loads more around a node. **Open evidence** shows an edge's records.
- **Timeline window**: filter to edges active in the window, or **Open this window in the Timeline tab**.
- **Common resources of two accounts** is labelled **shared infrastructure — not evidence of collaboration**. Devices or resources used by both accounts are listed for context. No owner is chosen and no link between the accounts is drawn. Only configured direct-interaction records join two accounts, and they are listed separately.
- **Path within loaded graph** shows the fewest edges between two loaded nodes. A path states the records on each edge, not a relationship between its ends.

---

## 9. Alerts

**Alerts are manual only by default.** An analyst raises one explicitly, with a reason, using **Raise alert**:

- From a finding, the alert uses all of the finding's references.
- From the evidence drawer, select events first.

The **Mode** is one of:

- **Test: local draft, no notification, publication or production case**. This is the default. The alert is saved as a local test draft, and nothing is sent anywhere.
- **Production**: enabled only when the deployment owner has authorized production publication, and only for a non-test run. Otherwise the server refuses it and records the refusal; it is never silently downgraded. While production is off, the **Alerts** page says so.

The **Alerts** queue:

- Filter by **Case**, **Status**, **Assignee** and **Mode**. **Save current filters as** / **Apply view** keeps named views.
- Alerts are grouped by **Day (UTC)**, **Subject** and **Rule** ("Manual" for analyst alerts). Use **Show *day*** to expand a group and **Details** for one alert. Evidence is looked up again live.
- Statuses: **Draft (local)** (test alerts start here), **Open** (production alerts start here), **In review**, **Closed: valid**, **Closed: benign** and **Closed: insufficient evidence**. A closed alert can go back to In review.
- **Assignee** and **Move to** are shown to alert reviewers only. **Add note** is open to analysts and alert reviewers. Alert notes are appended.
- **Bulk actions** (**Change status**, **Assign**, **Add note**) apply to each selected alert independently. "Applied to *n* of *m*" lists every refusal with its code.

Discovery results, ranked periods and model reviews never create an alert. An isolated deviation cannot publish.

---

## 10. Rules: draft, proposed, shadow, limited rollout

**Rules** holds versioned detection rules and workflows. Nothing on this page raises or publishes an alert.

1. **Draft.** Start with **New rule** or **Describe a rule**, then **Draft with model**. A model suggestion always opens as a testable draft; it can never be proposed or approved as it stands. Saving it creates your own analyst revision.
2. **Edit.** Set:
   - **Name** and **Description**.
   - **Severity hint (rule priority, never a person score)**.
   - **One would-be alert per** subject and/or day, and **Cooldown**.
   - **Model judgment** (optional).
   - The **Condition**, using **Add condition**, **Add group**, **Add test**, **Negate** and **Wrap in group**.

   **Validate** checks the definition on the server; it rejects cycles, missing sources and scope expansion. **Save draft** or **Save new revision** stores it. Every edit is a new revision with its own hash and revokes earlier approvals.
3. **Replay on completed runs.** Choose the **Revision**, the **Minimum examined days for a forecast** and the **Runs**, then press **Run replay**. Replay uses only stored counts: it reads no source and creates no alert. Results show:
   - **Historical matches**, **Would-be alerts**, **Duplicates (deduplicated)** and **Suppressed by cooldown**.
   - **Expected daily load**: shown only when enough days were examined.
   - **Analyst time**: *Measured* from reviewed alerts, *Configured* from site minutes per alert, or *Unknown*.
   - **Matches per day**.
   - **Runs not evaluated (unknown, not zero)**.
4. **Proposed.** **Propose revision *n* for review**.
5. **Approved for shadow.** In **Approver actions**, an approver who is not the author presses **Approve revision *n* for shadow**. This binds the exact hash. Shadow evaluation then runs on completed runs and only counts matches.
6. **Limited rollout.** An approver who is not the author fills in **Approve revision *n* for limited rollout**, then presses **Approve for limited rollout**. The fields are:
   - The reviewed hash (prefilled).
   - The **Replay id**, from a replay an analyst ran. The approver can type it in.
   - **Case ids** for the limited scope, plus optional subject refs.
   - The **Maximum alerts per day**.
   - An optional **Evaluation reference** (18B).

   The server also requires at least one shadow run and an unexpired replay whose forecast fits the limit (D-020). The revision keeps its *Approved for shadow* state and carries a live limited-rollout approval.
7. **Activation.** An approver presses **Activate revision *n***, with an optional **Daily ceiling (optional; default the approved maximum)**. The same section offers **Deactivate** (with an optional reason) and **Roll back to revision *n*** for a previously activated revision. Authors are never offered approval of their own revision ("another approver must decide it"). Workflows are approved with **Approve revision *n*** on the workflow page.

Authoring controls (New rule, Draft with model, Save, Propose, Run replay) are shown to analysts only.

**Limited rollout** panel:

- Shows whether production publication is *authorized* or *off*, and the **Global ceiling**. If the global ceiling is not set, no rule alert is created.
- For each rule: **Daily ceiling**, **Created today**, **Suppressed today** (by reason) and **Suppressed total**. Suppressed matches are counters only and never become a queue.
- **Pause** (one rule) and **Pause all** (with a reason) are open to analysts, approvers and admins. **Resume** and **Resume all** need an approver.
- A ceiling breach or an over-budget forecast pauses only the affected rule ("Paused automatically"), or all rules for the global ceiling. It raises one **Operational warning**, which you **Acknowledge**.
- Rule alerts are never created from test runs, and never while production is off.

**Workflows** (**New workflow**, analysts) route a rule's would-be alerts through enrichment, model review and a queue, all inside one approved scope. They never publish anything themselves. Approvers are never case members: they see every workflow's definition, hash and validation issues and approve it without access to the case's content.

---

## 11. Cases, preservation and reports

### Cases

**Cases** lists the cases you are a member of. **New case title**, then **Create case**. A case page shows:

- **Owner** and **Outcome**.
- **Members**. The owner can **Add**, **Remove *name*** and **Make *name* owner**.
- **Notes**, **Findings**, **Alerts**, **Evidence references**, **Preserved evidence**, **Preservation requests**, **Report** and **History**.

**Notes are dated and append-only.** They cannot be edited or deleted. Use **Correct** to add a correction as a new note.

**Outcome** (owner only): **Close with outcome**, which is one of Closed: substantiated, Closed: unsubstantiated, Closed: insufficient evidence, or Closed: other (a note is required). **Reopen case** needs a reason. Both are recorded in **History**.

### Preservation

Under **Evidence references**, each reference is one of:

- **Live at source**: read again now and not stored. "Readable until" shows when the scope ends.
- **Preserved excerpt**.
- **Unresolved reference**: kept, but the record can no longer be read here.

To preserve a live record, an analyst member uses **Request preservation**, gives a **Reason to preserve** and presses **Send request**. A pending request can be withdrawn with **Withdraw**.

An approver opens **Preservation requests** and sees only the reference and the reason, never the record. They choose **Authorize** (decision note optional) or **Refuse** (decision note required). Their own requests never appear there.

Authorizing first claims the request (state "authorizing"): while the record is read, another approver's **Authorize** or **Refuse** and the requester's **Withdraw** answer "already decided", so a request is decided exactly once. If the requester's account was disabled or lost case access, the request fails and nothing is stored. Authorizing then reads the record once, under the requester's case access, and stores a bounded excerpt with secrets removed and a SHA-256. **Verify again** recomputes the hash and shows **Integrity verified** or **Integrity mismatch**. Excerpts expire under the site retention policy. Session-level AI summaries cannot be retained.

### Reports

On the case page, **Report** (analyst members):

1. Choose the **Scope** (whole case, one run or one finding), the **Format** and the **Redaction** profile. Optionally tick **Briefing** for the short summary. Press **Preview**.
   - Formats: Markdown, HTML and CSV are always available. PDF, DOCX, XLSX and JSON are offered when this server can render them; those are downloaded, not previewed.
   - Profiles: **Full** (nothing excluded), **Pseudonymized** (subject identifiers replaced by labels) and **External** (subjects, record locators, preserved excerpts, notes and user names removed).
2. Read **Reconciliation before sign-off** (section 4).
3. **Recommendations for this scope**, then **Save recommendations**, then **Preview** again.
4. **Sign off**: preview with the **Full** profile, enter a **Reviewer statement** and tick the reconciliation acknowledgement if one is shown. Sign-off records the previewed report, unredacted, as an immutable version with its hash. If the case changed since the preview, ARGUS asks you to preview again.
5. **Export** a signed version in any offered format and redaction profile. Each download re-renders the report, verifies it against the signed hash and re-checks your membership. No exported file is kept on the server.

The preview is inert: HTML is shown in a sandboxed frame without scripts, and Markdown and CSV are shown as text. Spreadsheet formula characters are neutralized.

---

## 12. Assistant

**Assistant** in the top bar opens a side panel when the assistant module is on. The chips at the top show its context: the case, investigation or finding you have open.

- **The conversation is temporary.** It lives in the page only, is cleared by **Clear** or when you switch case, and is lost on reload. Nothing is saved, and raw prompts are not logged.
- **Ask about this run**: each question is answered on its own, inside the run's approved scope. Answers are labelled **Hypothesis: verify against the cited events before relying on it**. Citation chips open the cited event or state why it is unavailable. The tool calls made are listed; they are typed calls, never free-form queries. Token use is shown when measured.
- **Propose a run**: your request becomes a typed plan showing the purpose, subjects, sources, interval, modules, mode and test flag, with an estimate.
  - **Inside approved scope**: **Launch…**, then **Confirm launch**. Nothing runs without your confirmation.
  - **Outside the approved scope**: a scope change proposal listing the added subjects, added sources and earlier or later time. **Request scope change** creates a scope request that a different approver must approve. The assistant never adds subjects, sources or time by itself.
- **Cancel** stops a pending request; nothing is kept.

---

## 13. Workspace and settings

- **Overview**: a dashboard of widgets (My open investigations, Runs needing attention, Alert queue, Findings awaiting a decision, Source status, Bookmarks). Use **Customize dashboard** to add, order or remove widgets. Counts come from the server.
- **Bookmarks**: **Bookmark this investigation / finding / alert / time window**. Opening a bookmark re-checks your access first.
- **Saved views** on lists (investigations, selections, findings, alerts): **Save current filters as**, **Apply view**, **Delete view**. A reopened view re-checks your access to every case in it before it restores the filters. Browser storage holds only interface preferences, never event data.
- **Open linked window**: a second tab follows this investigation and the Explorer's time window. **Unlink this tab** ends the link. Only IDs and times are shared, and each tab loads its own data under its own session.
- **Setup** pages (**Sources**, **Secret references**, **Models**, **Modules**, **Retention**, **Diagnostics**) are for administrators. Analysts may find **Modules** and **Retention** useful to understand why a feature is missing or when data expires. A module that is switched off hides its tab or page; a saved finding still opens, and its historical text survives.
- Analytics, Discovery, Correlation, Commands, Relationships, Assistant and Reports have no navigation entry, because their work happens inside investigations (tabs), cases (Report) and the Assistant panel. Their addresses (for example `/commands`) still open a page that says where the feature lives, with a link.

---

## 14. What ARGUS will never do

- It will never build a profile, dossier or permanent store of a person's activity, or rank people with a "guilt score". Severity, evidence confidence and novelty are separate labels on a finding, set by an analyst.
- It will never look beyond the approved scope or widen it on its own: no extra people, sources or dates without a new approval by someone else.
- It will never invent data: no synthetic employees, demo activity or made-up alerts. No figure is filled in where it was not measured.
- It will never treat a gap in the records as proof of inactivity, or call a partial review exhaustive.
- It will never run, open, render or decode content found in records. Scripts and commands are shown as plain text only.
- It will never let a model's statement stand as fact. Model output is labelled as a hypothesis and checked against the source, and unsupported claims are removed or marked unresolved.
- It will never alert, notify, publish or open a production case from a test run. It will never publish automatically without replay, shadow evaluation, approval of the exact version, limited rollout and working pause controls. Production publication stays off until the owner authorizes it.
- It will never preserve evidence automatically, or let someone approve their own request.
- It will never install software on employee devices; it reads existing records only.
- It will never treat shared infrastructure, proximity in time or a model artifact on disk as proof of collaboration, causation, download or execution.

---

## 15. Accessibility

- **Keyboard.**
  - **Skip to content** link.
  - Focus moves to the page heading on navigation.
  - Tabs (run detail, subject tabs, AI governance panels) move with the Left and Right arrows, with one tab stop per tab list.
  - Tables move between rows with Up, Down, Home and End; Enter opens a row where rows are actionable. Sortable column headers expose their sort order.
  - Chart keys are listed under each chart: daily chart (section 2.4) and Explorer (section 2.5).
  - **Escape** closes the evidence drawer, and the drawer moves focus to its heading when it opens.
- **Table alternatives.** Every chart has an equivalent table:
  - Timeline: **Chart** / **Table**.
  - Explorer: **Chart and table** / **Table only**.
  - Relationships: **Graph and tables** / **Tables only**.
  - Frameworks: **Matrix** / **Table**.
  - Replay **Matches per day**: **Chart** / **Table**.

  The Explorer cursor readout is announced to screen readers.
- **Not colour alone.** Coverage gaps are hatched as well as coloured, and states carry words. Framework cells give a word, a symbol and a pattern.
- **Themes.** **Theme** in the top bar offers **Match system** (follows the system's contrast and dark-mode settings), **Light**, **Dark** and **High contrast**. Animations follow the reduced-motion setting.
- **Collapsible navigation** with a labelled toggle.

---

## 16. Changes in 21B, and remaining notes

The first version of this guide listed gaps between the interface and the product rules. They are now closed:

1. **Scope approval**: the **Pending scopes** page, for approvers only. Self-approval is refused with a clear message.
2. **Rule approvals**: **Approver actions** on rule and workflow pages (shadow, limited rollout with the D-020 evidence, activate, deactivate, roll back, workflow approval).
3. **Framework mappings** on the finding page: suggest, abstention, and accept, reject or edit.
4. **Run page**: Coverage label, Coverage policy section, exploration windows, and the **Reconciliation** tab with run-to-run comparison.
5. **Model budget stop**: now offers **Resume with revised budget…** for model tokens and requests. Model budgets can be set at launch.
6. **Estimate step** for multi-subject launches, and an **Analysis depth** choice for single-subject launches.
7. **Role-aware navigation and controls**, using the permissions the server reports for your account. The server still enforces every permission.
8. The **placeholder analysis entries** were removed from the navigation; their pages say where the feature lives.
9. **Keeping a finding from a day without a ranked window** (basis *analyst selection*, never publishable).
10. **Create a new case** from New Investigation at any time.
11. **Arrow-key tabs** on AI governance.
12. A note on the timeline that timeline notes are editable while case notes are append-only.

Remaining notes:

- **Requester shown by user id.** Pending scopes shows the requester's user id rather than a name, because approvers do not read user records.
- **Model budgets on an older run.** A run launched without model budgets shows them as *not set*. Revising them is possible while the run is paused or partial.

## Related documents

- Roadmap and decisions: `../ARGUS_Development_Roadmap.md` (Analysis sequence, Publication policy) and `../DECISIONS.md` (D-013 to D-020).
- Validation procedures: `validation/README.md`, `validation/coverage_conformance.md`, `validation/reconciliation.md`, `validation/pilot_procedure.md`, `validation/internal_validation_checklist.md`, `validation/isolation_release_gate.md`.
- Operations: `ops/operator_guide.md`, `ops/recovery_runbook.md`, `ops/support_matrix.md`, `ops/security_configuration.md` (role matrix and error codes).
