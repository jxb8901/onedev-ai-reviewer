# Candidate evidence only

After authorized #81 sync, reconcile a single target with trusted config
and the public run and finding identifiers from a published review.

    oar feedback candidate --config config.json --server https://example.invalid \
      --project group/name --pr-number 7 --run-id RUN --finding-id FINDING --rule RULE

Repeat after edits, sync, deletion or authorization changes. Collection
is explicit. It does not observe changes between invocations. Never infer
current approval from a stored observation. Future consumers must recheck
current scope, authorization, source events and knowledge revision.

The optional candidate_history_v1 table is created transactionally on
first eligible collection. It references the original finding and run
(including immutable SHAs, model binding and knowledge attribution).
It stores rule, event references, disposition, risk and observation time,
without copying text. The latest sequence per candidate is its last
observation. Repeating identical evidence adds no row. Loss of eligibility
records withdrawal on reconciliation. No candidate can become a rule.
No model call, evaluation, publication or changes to active skill roots.

The existing SQLite size limit applies. Explicit #81 retention pruning
cascades with source findings, including their withdrawal history. Back up
before collection. Older v2 clients ignore this additive table. Stop
collection to roll back behavior. Restore the matching private backup
to roll back storage, reconciling later source events separately.
