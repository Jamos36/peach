"""Assistant (16A): natural-language requests become typed, policy-checked plan proposals.

argus.assistant.plans turns an analyst's request into a PlanDraft (ids, interval, modules, budgets, retention,
test flag; no query text exists in the schema), validates every id, and classifies it against the case's approved
scopes: an in-scope proposal carries a read-only estimate from the shared plan service (argus.jobs.planning) and a
launch token bound to the plan hash; anything outside the approved scope becomes a scope-change proposal that only
the normal scope request and approver flow can satisfy. The assistant never approves, widens or launches by itself.
"""
