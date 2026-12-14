# SFRA Memory Engine — GitHub storage foundation

This package is the first GitHub Git-data adapter for the repository-backed memory model. It is intentionally separate from the W1 retrieval worker and does not grant or request additional permissions to that worker.

## Included in this foundation

- Canonical UTF-8 JSON serialization and SHA-256 content identities.
- An append-only object/event model.
- Schema validation against the versioned schemas stored on `sfra-memory`.
- Atomic Git-data commits containing the immutable object, event, event-head and updated catalogue.
- Exact-commit read-back verification.
- Non-force branch advancement. A racing writer cannot overwrite another writer's commit.
- Hierarchical taxonomy/assignment validation and explicit facet filtering that defaults to confirmed assignments only.
- Immutable taxonomy proposal and reviewed activation snapshots, with exact parent digests and an append-only transition event history.
- A read-only exact-commit integrity auditor that verifies ledger continuity, catalogue/object reconciliation, taxonomy lineage and chunk payload hashes.
- Cross-session interaction restoration and immutable, chunked computation artifacts.
- Fixed branch/path allowlists and a bounded JSON object size.

## Store protocol

`MemoryAuditor.audit()` enumerates one pinned `sfra-memory` commit and verifies the complete event sequence and previous-event hash chain, the catalogue/ledger head, schema validity, logical IDs, content-addressed object bytes, taxonomy transitions in event-time order, source bindings and every transcript/artifact chunk. It returns a deterministic summary or fails closed on the first integrity violation. The auditor is read-only.

Each object has a logical ID (hash of the record without its ID field) and a physical object hash (hash of the final canonical bytes including that logical ID). The immutable object lives at `memory/v1/objects/sha256/<physical-hash>.json`.

Each accepted write emits an event at `memory/v1/events/<event-id>.json`. Events form a hash chain using sequence number and previous event digest. In the same commit, the store advances `ledger/HEAD.json` and `catalogue/current.json`.

The commit is created with the exact observed `sfra-memory` head as its parent. The Git ref update is non-force. The store retries from a freshly read head after a concurrency conflict, but never force-pushes. Exact output bytes are read back from the resulting commit before success is returned.

## Facet semantics

Taxonomy changes are versioned immutable snapshots. A proposal advances exactly one semantic version and pins the exact digest of the previous snapshot. A reviewer activates only the current review-state version; activation writes a new active snapshot with reviewer and timestamp provenance rather than overwriting the proposal. Every transition atomically advances the taxonomy pointer, ledger head and catalogue. Historical snapshots and transition events remain in Git history.

Taxonomy structure is checked for duplicate IDs, unresolved parents, cycles and invalid value hierarchies. An assignment must resolve against the exact taxonomy ID/version, use a facet that applies to its target type, and use a valid controlled value where required. A taxonomy in draft/review state accepts proposals but cannot yield confirmed assignments. Query filtering supports all/any facet conditions, exclusions and optional descendant matching; proposed labels are excluded unless the caller explicitly opts in.

Assignment `valid_from` and `valid_until` define an optional half-open valid-time interval `[valid_from, valid_until)`: the start is inclusive and the end is exclusive. Both bounds must be timezone-aware RFC3339 date-times; a null or omitted bound is unbounded. A finite interval must have `valid_from < valid_until`. Review and supersession records must preserve the exact predecessor interval. Cardinality-one assignments with different values may coexist only when their valid-time intervals do not overlap; the append-only successor relationship remains explicit.

Facet queries accept one `as_of` instant across knowledge, interaction, artifact and combined-memory search. It is normalized to UTC once per query; when omitted, the current UTC instant is used and returned in query-result metadata. Supply an explicit value for reproducible or historical reads, for example `as_of="2026-12-10T00:00:00Z"`. Query-time filtering applies the same inclusive-start/exclusive-end rule before matching assignments and their validated successor transitions. The valid-time instant does not replace snapshot pinning: `commit_sha` still determines which events and assignment revisions are known to the Reader, while `as_of` determines which of those known assignments are effective at the requested business time.

## Cross-session restoration and artifacts

`MemoryReader` restores persisted records for one session in sequence order, including complete saved transcript entries when requested. It can also build a compact recent-interaction context with summaries, decisions, open questions and intentions. Returned context is pinned to an exact memory commit SHA. Computation artifacts are stored as a canonical manifest plus SHA-256-addressed binary chunks; each chunk and the complete payload are verified before bytes are returned.

### Faceted computation artifact queries

`MemoryReader.query_artifacts()` combines immutable source provenance, producer version, Node ID / Content Hash / role links, interaction references and taxonomy facets in one query. The query is evaluated against one exact memory commit and its exact taxonomy snapshot.

```python
matches = reader.query_artifacts(
    artifact_kind="b1_context_pack",
    source_repository="yeatu/obsidianGP",
    source_branch="main",
    source_scope="ГП/",
    source_commit_sha="<40-character-source-commit>",
    producer_component="B1",
    producer_version="1.0.0",
    node_id="<exact-node-id>",
    node_content_hash="sha256:<64-hex-digest>",
    required_facets=[
        {"facet_id": "artifact.domain", "value": "artifact.domain.context"}
    ],
    mode="all",
    exclude=[
        {"facet_id": "artifact.review", "value": "review.pending"}
    ],
    include_descendants=True,
    limit=100,
)
```

Facet assignments are read from the same pinned catalogue and validated against the exact taxonomy version. Only `confirmed` assignments participate by default. Include proposed model labels only with an explicit opt-in such as `states=("proposed",)`; rejected, disputed and superseded states must likewise be named explicitly. Orphaned artifact assignments and target mismatches fail closed. Use `load_artifact_payload(object_sha256, commit_sha=...)` to reassemble and verify the payload from the same pinned memory commit.

## Separate write path

A dedicated GitHub Actions writer consumes immutable requests from the `sfra-memory-inbox` branch and appends validated records to `sfra-memory`. The writer is restricted to pushes made by the repository owner (`github.actor == 'yeatu'`) on the exact `sfra-memory-inbox` branch, is serialized, and has a separate `contents: write` job permission. It no longer depends on a repository variable to be manually enabled. W1 remains read-only. Inbox requests use `inbox/v1/requests/<request-id>.json` with optional SHA-256-addressed payloads under `inbox/v1/payloads/`. The consumer validates exact request schema, actor identity, path, byte size and content hash before invoking the memory store. Duplicate JSON keys and high-confidence credential material are rejected.

On every accepted owner push to `sfra-memory-inbox`, and on an owner-authored same-repository pull request targeting `main` that adds exactly one immutable marker under `.github/sfra-memory-dispatch/<request-id>.json`, the writer validates the trigger and enumerates the bounded inbox (maximum 500 pending requests per run). The dispatch PR is a trigger only and is never merged into `main`; it is closed after the workflow completes. This PR path also supports API-created inbox updates when a Git ref update does not emit a push workflow event. Previously submitted requests are replayed through the store's event-ID idempotency check. This recovers pending requests without duplicating an already committed interaction. Inbox requests and payloads remain immutable. Rejected malformed requests are excluded only by an append-only owner-authored tombstone at `inbox/v1/rejections/<request-id>.json`, which must reference an existing replacement request; original files are never rewritten or deleted.

## Source-pinned computation capture and offline preview

The capture adapters live in `sfra_memory.capture`:

- `build_e1_index_snapshot_request()` requires a trusted E1 state verifier and bundles the exact E1 manifest plus `structure.sqlite3`. The E1 vault input revision (`vault_ref` / `vault_commit_sha`) remains separate from the SFRA source binding (`main:ГП/`).
- `build_e2_index_snapshot_request()` accepts only an integrity-checked schema-v2 SQLite/FTS5 index. `sfra run-once --snapshot-output <path>` can explicitly export the disposable E2 index; without that argument, the one-shot index remains in memory.
- `build_e2_retrieval_result_request()` stores a retrieval report with exact Node ID + Content Hash references.
- `build_b1_context_pack_request()` requires the B1 producer validator and links Included, Deferred, Known and Version Changes node versions.
- `write_computation_artifact_to_inbox()` is a separate local append operation. It never overwrites a request ID and validates payload digest, size and the complete write-request schema before writing.

For a request and payload already staged locally, run an offline, metadata-only preview:

```bash
python -m sfra_memory.cli preview-artifact \
  --input-root /tmp/sfra-capture-preview \
  --request-file requests/<request-id>.json \
  --payload-file payloads/<sha256>.bin
```

This command does not require `GITHUB_TOKEN`, does not call GitHub, and does not modify the input directory. It checks the write-request schema, source binding, producer metadata, credential patterns and exact payload digest/size. Its output contains only request/payload digests, byte size, media type, producer, source binding and reference counts. Payload bytes, source paths and node IDs are not printed. Previewing does not create the staged files; a caller must first create them deliberately.

For several artifacts, create a manifest below the same input root:

```json
{
  "format": "sfra.memory.capture-preview-manifest.v1",
  "schema_version": 1,
  "artifacts": [
    {
      "request_file": "requests/e1.json",
      "payload_file": "payloads/<sha256>.bin"
    },
    {
      "request_file": "requests/e2.json",
      "payload_file": "payloads/<sha256>.bin"
    },
    {
      "request_file": "requests/b1.json",
      "payload_file": "payloads/<sha256>.bin"
    }
  ]
}
```

Then run:

```bash
python -m sfra_memory.cli preview-batch \\
  --input-root /tmp/sfra-capture-preview \\
  --manifest-file capture-manifest.json
```

The batch is bounded to 1–100 items. It rejects duplicate request IDs and unsafe paths, validates every request/payload pair before emitting a report, and returns a deterministic aggregate digest, total byte size and counts by artifact kind. Like the single-item preview, it is read-only and metadata-only.

### Local E1/E2/B1 producer capture

When the E1 state snapshot and its SQLite database are already available locally, `capture-producers` runs the real E1 verifier, E2 one-shot search/snapshot export and B1 Context Builder/validator, then returns one redacted batch preview:

```bash
python -m sfra_memory.cli capture-producers \\
  --e1-state-dir /local/path/to/e1-state \\
  --e2-source-db /local/path/to/e1-state/state/structure.sqlite3 \\
  --query "your retrieval query" \\
  --source-commit <40-character-main-commit-sha> \\
  --request-prefix capture-20261209-001
```

This is preview-only. It creates no bundle and does not write to an inbox. Add `--stage-dir /local/path/to/new-capture-bundle` to deliberately create a new local directory containing immutable request files, content-addressed payloads, `capture-manifest.json` and a metadata-only `preview.json`. The target directory must not already exist. E2 retrieval is bounded top-k, so B1 receives it as incomplete rather than claiming exhaustive corpus coverage.

Appending that staged bundle to a local inbox is a separate step:

```bash
python -m sfra_memory.cli submit-bundle \\
  --bundle-root /local/path/to/new-capture-bundle \\
  --inbox-root /local/repo-checkout/inbox/v1
```

This only writes to the specified local inbox. It does not push a branch or contact GitHub. Review and preview the inbox, then use a separate owner-authenticated Git operation to publish its immutable request/payload files to `sfra-memory-inbox`. The writer action remains the only path that commits those records to `sfra-memory`.

**Data-handling warning:** E1 and E2 SQLite snapshots can contain indexed source text. The repository is public, so storing real source-bearing payloads under `sfra-memory` would make them publicly readable. Real Vault/E1 capture remains disabled pending a separate storage/access decision. W1 stays read-only. The adapters and preview path are tested with synthetic fixtures only.

The dedicated `.github/workflows/sfra-memory-producer-integration.yml` workflow installs the actual E1, E2, B1 and memory packages and runs one synthetic producer path:
1. E1 indexes a temporary Markdown tree and verifies its temporary SQLite state manifest.
2. E2 searches only that E1 snapshot, performs an exact Node ID + Content Hash source lookup, and exports its disposable SQLite index.
3. B1 builds and validates a Context Pack from the exact E2 source result.
4. The E1/E2/B1 requests are combined into one metadata-only batch preview and then staged only under the runner's temporary directory.

The workflow grants `contents: read`, uses sparse checkout, and asserts that `ГП/` and `sfra-state` are absent. It does not push a memory record or contact GitHub from the test process.

## Boundaries

- Fixed target branch: `sfra-memory`.
- Fixed write root: `memory/v1/**`.
- No write path accepts a caller-supplied branch or arbitrary repository path.
- No writes to `main`, `ГП/`, workflow files, code or the legacy `sfra-state` branch by the memory store.
- This package does not activate the W1 production worker, perform a real-corpus import, or capture conversations automatically.
- The package supports full interaction payloads through the interaction schema; caller capture policy is explicit and is not altered by repository visibility.
- Credentials and private keys are never accepted by the current write-request consumer as memory payload content.

## Read-only integrity audit

Run the memory auditor against the current branch head or a pinned commit SHA:

```bash
GITHUB_TOKEN=... python -m sfra_memory.cli audit --repository yeatu/obsidianGP
GITHUB_TOKEN=... python -m sfra_memory.cli audit --repository yeatu/obsidianGP --commit-sha <full-commit-sha>
```

A dedicated read-only GitHub Actions workflow audits each push to `sfra-memory` under `memory/v1/**`; it can also be started manually from the Actions page by selecting the `sfra-memory` branch. Both modes check out the exact event SHA and grant only `contents: read`.

### Read-only retained historical B+ index audit

To verify all retained candidate catalogue, EventLedger v2/v3 and facet-lineage root descriptors at one immutable commit, and reconcile their reachable B+ nodes with the physical node inventory:

```bash
GITHUB_TOKEN=... python -m sfra_memory.cli audit-historical-index \
  --repository yeatu/obsidianGP \
  --commit-sha <full-40-character-candidate-commit-sha>
```

The command requires an explicit full commit SHA and is read-only. It treats every canonical root descriptor physically present in the specified snapshot as retained, validates the corresponding versioned B+ roots, and detects missing, corrupt and orphan index-node files. Temporary SQLite tables keep repository-wide reachability bookkeeping off the Python heap. Network-backed adapters must use exact Git blob entries and budgeted exact-path reads. Each audit defaults to **800 GitHub REST GET attempts** across commit metadata, tree enumeration and blob-content reads, including bounded retries. Most REST GETs cost one secondary-limit point, but some endpoints have unpublished costs. The 800 ceiling is per invocation, not a time-window or token-wide limiter; concurrent commands and separate GitHub rate-limit constraints still apply. Treat it as a conservative request-count ceiling for this read path, not a guarantee against secondary limits. For a confirmed rate-limit response (HTTP 429, or HTTP 403 with `X-RateLimit-Remaining: 0` or `Retry-After`) the adapter does not fast-retry. Use the sanitized `Retry-After` or `X-RateLimit-Reset` hint when present; otherwise wait at least one minute before another attempt. A permission-related 403 without those signals is reported as an ordinary authorization error, not as a rate-limit event. The limit can be explicitly adjusted with `--max-api-gets` (1–4,096); the separate non-recursive Tree GET ceiling remains 4,096. Budget checks happen before the outbound attempt, so the over-limit request is never sent. The JSON summary reports both `api_get_attempts` and `tree_get_attempts`. Path-only fallback is retained for local synthetic/legacy adapters only. It audits B+ index-node reachability only. It does not audit payload chunk or location-descriptor blob inventories, and it does not authenticate Git ancestry. Supply a commit from the approved candidate history; do not point it at the authoritative `sfra-memory` branch without explicit owner authorization. [GitHub rate-limit guidance](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api).

### Bounded replay-only EventLedger terminal inventory

The candidate `audit-event-ledger` command exposes two distinct untrusted replay cursors:

- `--resume-cursor` continues the event-page prefix.
- `--phase-resume-cursor` continues one terminal inventory phase after the full exact-commit EventLedger replay.

Do not pass both cursor options together. Phase continuation requires a finite `--max-work-pages` and a positive `--max-phase-items-per-invocation`. For phase-aware continuation (`--phase-resume-cursor` with `--max-phase-items-per-invocation`), exactly one terminal phase may be selected per run; a non-cursor audit may combine multiple terminal scan options: `--scan-orphan-event-records`, `--scan-orphan-payload-chunks`, `--scan-orphan-taxonomy-snapshots`, `--scan-orphan-facet-assignment-references`, or `--scan-catalogue-objects`. Payload continuation uses one ordinal across v3 location-descriptor objects, interaction chunks, then artifact chunks (v2 starts at interaction chunks); every resume rebuilds the v3 SQLite reconciliation and replays the complete saved physical prefix at the same commit. Before V2 physical chunk inventory, the Auditor preflights `inventory_items_scanned + pair.payload_chunk_count` (`M+R`: replayed manifest-part occurrences plus the exact pinned V2 digest-reference count) against the selected item budget and rejects an uncompletable snapshot before either namespace walk. V3 uses the corresponding `M+2R` lower bound because each unique map reference also requires one descriptor and one physical chunk file. Catalogue-object continuation replays and revalidates the complete saved object-directory prefix at the same exact commit. Before the object-directory walk, the Auditor sums the four pinned catalogue root counts and preflights `inventory_items_scanned + indexed_count` against `--max-items-per-invocation`. A valid catalogue that cannot fit in one replay invocation is rejected before a phase cursor or physical directory walk; per-batch reservation remains an additional forward-progress check. Event Record, Taxonomy Snapshot and Assignment Reference inventories also preflight their complete indexed lower bounds before opening the corresponding physical inventory: EventRecord uses `inventory_items_scanned + event_count`; Taxonomy Snapshot uses `inventory_items_scanned + len(taxonomy_snapshot_paths)` for the exact pinned set accumulated during replay; Assignment Reference uses `inventory_items_scanned + lineage.assignment_event_count` (zero when no lineage root exists). Each phase fails closed when that lower bound exceeds the invocation item budget. For these three phases, a returned cursor reserves `min(max_phase_items_per_invocation, max(1, expected_remaining))`: the final reservation shrinks to the expected suffix but retains a one-item probe so an unexpected unindexed file is still detected on resume. The cursor never authorizes a seek or an unchecked skip.

Example for the assignment-reference inventory:

```bash
GITHUB_TOKEN=... python -m sfra_memory.cli audit-event-ledger \
  --repository yeatu/obsidianGP \
  --commit-sha <full-40-character-candidate-commit-sha> \
  --scan-orphan-facet-assignment-references \
  --max-pages 4 \
  --max-work-pages 4 \
  --max-items-per-invocation 300000 \
  --max-phase-items-per-invocation 100
```

When the command returns `complete: false`, pass its `next_cursor` value to the next invocation with `--phase-resume-cursor`, preserving the same exact commit SHA and every profile, budget and scan option:

```bash
GITHUB_TOKEN=... python -m sfra_memory.cli audit-event-ledger \
  --repository yeatu/obsidianGP \
  --commit-sha <same-candidate-commit-sha> \
  --scan-orphan-facet-assignment-references \
  --max-pages 4 \
  --max-work-pages 4 \
  --max-items-per-invocation 300000 \
  --max-phase-items-per-invocation 100 \
  --phase-resume-cursor "$NEXT_CURSOR"
```

A phase cursor is an ordinal replay target, not proof of prior verification and not a seek offset. Every invocation replays the complete pinned EventLedger and re-enumerates the saved terminal directory prefix. Partial reports leave that phase's orphan count unset until the full directory has been checked. The CLI does not resolve branch heads; use only an approved candidate commit SHA from `main`, never the authoritative `sfra-memory` branch without separate owner authorization.

Example for bounded catalogue-object reconciliation (resume with the same commit and options):

```bash
GITHUB_TOKEN=... python -m sfra_memory.cli audit-event-ledger \\
  --repository yeatu/obsidianGP \\
  --commit-sha <full-40-character-candidate-commit-sha> \\
  --scan-catalogue-objects \\
  --max-pages 4 \\
  --max-work-pages 4 \\
  --max-items-per-invocation 300000 \\
  --max-phase-items-per-invocation 100
```

When this returns `complete: false`, resume with `--phase-resume-cursor "$NEXT_CURSOR"` and keep the exact commit SHA, profile and all budgets unchanged.

For network-backed adapters, all five supported terminal inventory phases share one invocation-wide Tree GET ceiling of 4,096 attempts. V3 payload auditing also has separate persistent child ceilings: 263 attempts for location-descriptor exact-path reads plus descriptor-directory inventory, and 262 each for interaction and artifact chunk-body reads plus their physical directory inventories. V2 chunk-body reads and physical walks share the same 262-attempt child per namespace. All child budgets consume the same invocation parent; EventLedger roots/B+ nodes, bootstrap and catalogue-object reads remain within the parent ceiling. Event-record and taxonomy-snapshot scans enumerate immutable Git tree entries; payload-chunk, assignment-reference and catalogue-object scans also hydrate exact blob entries without re-resolving paths. Network-backed adapters without the required budgeted exact reader and immutable blob-entry capability fail before bootstrap reads or directory iteration. Path-only compatibility is restricted to local synthetic/legacy adapters.

## Run tests

```bash
python -m pip install -e ".[test]"
pytest -q
```


### Read-only computation artifact query CLI

Query the current memory catalogue without exposing payload bytes, source paths, node IDs or facet evidence. The command resolves the `sfra-memory` branch once and passes that exact commit SHA to every Reader operation:

```bash
GITHUB_TOKEN=... python -m sfra_memory.cli query-artifacts \\
  --artifact-kind b1_context_pack \\
  --source-commit-sha <source-commit-sha> \\
  --producer-component B1 \\
  --facet '{"facet_id":"artifact.kind","value":"artifact.kind.b1_context_pack"}' \\
  --mode all \\
  --include-descendants
```

Repeat `--facet` and `--exclude-facet` to combine required and excluded labels. Repeat `--state` to select facet states; the default is `confirmed`. Reading `proposed` assignments requires an explicit facet filter. The output is a metadata-only projection containing artifact identities, source repository/branch/revision, producer, payload digest/size, reference counts and facet labels. It omits payload content, source paths, Node IDs, interaction references and assignment evidence. The command requires a GitHub token with read access and has no write path.


### Read-only Knowledge Memory query CLI

Use `query-knowledge` to search hydrated knowledge records with the exact taxonomy snapshot attached to the current `sfra-memory` branch head:

```bash
GITHUB_TOKEN=... python -m sfra_memory.cli query-knowledge \\
  --facet '{"facet_id":"knowledge.kind","value":"knowledge.observation"}' \\
  --mode all \\
  --limit 100
```

Repeat `--facet` and `--exclude-facet` to combine required and excluded classifications. Repeat `--state` to select assignment states; the default is `confirmed`. Proposed assignments require an explicit facet filter and an explicit `--state proposed` opt-in. The command pins one observed `sfra-memory` commit and passes that SHA to `MemoryReader.query_knowledge_records()`.

Output is a metadata-only projection: record/object identities, record kind and timestamp, repository/branch/source revision and content hashes, body label/language and entity/relation counts, plus safe facet labels and states. It omits knowledge text, normalized content, source paths, heading paths, line ranges, Node IDs, entity names, relation details, assignment evidence and review details. The command requires a GitHub token with read access and has no write path.


## Stable entity registry and relation links

Knowledge records with `record_kind="entity"` form the entity registry. An entity has a stable opaque identity derived from an explicit tuple:

```python
from sfra_memory.entity_registry import entity_id_for

entity_id = entity_id_for(
    namespace="sfra",
    entity_type="person",
    identity_key="people/example-001",
)
# ent:<64 lowercase hex characters>
```

The `identity_key` is an owner/source-defined stable key, not a display name. It is case-sensitive and Unicode-normalized to NFC. Labels and aliases may change without changing the entity ID. This avoids treating spelling changes, transliterations or homonyms as automatic identity changes.

An entity knowledge record stores the `entity_id`, namespace, entity type, immutable identity key, preferred label and bounded aliases in `body.entity`. Alias lookup normalizes Unicode compatibility forms, case and whitespace. Alias collisions across entities are preserved. `MemoryReader.resolve_entity()` returns `ambiguous` with all candidates instead of guessing.

Entity revisions are immutable knowledge records. A new revision must set `supersedes` to the exact current prior `record_id`; forks, missing predecessors, disconnected histories and duplicate stable IDs are rejected. The stable entity ID remains the same across all revisions. Facet assignments may target that stable ID with `target_type="entity"`, so a label update does not detach classification from the entity.

Relations use knowledge records with `record_kind="relation"`. The relation identity is derived from predicate, source entity ID, target entity ID and scalar qualifiers. Each relation record stores stable endpoint IDs only. The writer rejects a relation unless both endpoints already exist in the same observed `sfra-memory` snapshot. Relation revisions use the same exact-predecessor rule as entities.

**Content-addressing boundary:** entity IDs (`ent:...`) and relation IDs (`rel:...`) are identity keys, not record/object digests. Relation records never point at entity object hashes, and entity records do not embed relation object hashes. This removes recursive content-address dependencies. The semantic relation graph may still contain cycles; it is stored as a flat edge set and queried one hop at a time, without recursively embedding related entities.

Read-only APIs pin the same exact memory commit throughout each operation:

```python
registry = reader.list_entity_registry(commit_sha=memory_sha)
resolution = reader.resolve_entity(
    "Example Person",
    entity_type="person",
    commit_sha=memory_sha,
)
edges = reader.list_entity_relations(
    resolution["candidates"][0]["entity_id"],
    direction="outgoing",
    commit_sha=memory_sha,
)
```

`list_entity_registry()` returns latest entity revisions and counts of resolved relation records. `resolve_entity()` accepts an exact entity ID or a preferred label/alias. `list_entity_relations()` returns flat edges with endpoint IDs and labels; it does not recursively inline the registry or relation graph. Orphaned endpoints and invalid revision histories fail closed.

The entity registry implementation reuses the existing append-only `knowledge_records` catalogue and `knowledge-record.schema.json`. It does not add a second mutable catalogue or require a new memory-branch migration. The GitHub writer remains scoped to `sfra-memory` and `memory/v1/**`; W1 remains read-only.


The same read-only operations are available as CLI commands. All resolve the branch head once and pass that exact SHA to the Reader:

```bash
GITHUB_TOKEN=... python -m sfra_memory.cli list-entities \
  --entity-type person \
  --limit 100

GITHUB_TOKEN=... python -m sfra_memory.cli resolve-entity \
  --identifier "Example Person" \
  --entity-type person \
  --namespace sfra

GITHUB_TOKEN=... python -m sfra_memory.cli query-relations \
  --entity-id ent:<64-hex-id> \
  --direction outgoing
```

`resolve-entity` preserves `ambiguous` results and emits all candidates; it never selects one by rank or insertion order. `query-relations` returns flat edges and deliberately omits arbitrary qualifier payloads. `list-entities` emits identity metadata and alias counts, not alias strings, source paths or entity content. All three commands require read access only.


## Unified cross-family facet search

`MemoryReader.query_memory_records()` and the `query-memory` CLI apply the same versioned taxonomy filters across three record families in one exact `sfra-memory` snapshot:

- `knowledge`: source observations, knowledge notes, entities, relations and other knowledge records;
- `interactions`: structured interaction records, with facet assignments hydrated from the append-only assignment catalogue;
- `artifacts`: E1/E2/B1 computation artifacts.

Example:

```bash
GITHUB_TOKEN=... python -m sfra_memory.cli query-memory \
  --facet '{"facet_id":"knowledge.kind","value":"knowledge.observation"}' \
  --mode all \
  --state confirmed \
  --limit 100
```

Repeat `--facet` and `--exclude-facet` to combine required and excluded labels. Repeat `--family` to narrow the search; without it, all three families are searched. The default assignment state is `confirmed`; proposed assignments require an explicit facet filter and `--state proposed`.

All three families are queried using one observed memory commit SHA. Results are merged by creation time and returned in a deterministic order. Each family contributes up to the requested global limit of candidates, which is sufficient to compute the merged top-limit result. The catalogue count for artifacts is reported as a lower bound when the artifact candidate window fills; in that case `total_matches` is `null`, `total_matches_lower_bound` is populated and `candidate_window_full` is true. The CLI does not pretend a bounded result window is an exact global count.

The command emits only a safe metadata projection. It does not emit knowledge or transcript content, summaries, session IDs, participant details, source paths, heading paths, Node IDs, entity identity keys, relation qualifiers, facet evidence, review details or payload bytes. It requires read access only and does not write to either memory or inbox branches.


## Metadata-only facet review queue

Before confirming a proposed classification, inspect the current taxonomy and assignment queue without reading payloads or source notes:

```bash
GITHUB_TOKEN=... python -m sfra_memory.cli facet-review-queue
```

The default view contains only `proposed` assignments. Repeat `--state` to inspect other lifecycle states; `--facet-id` and `--target-type` can narrow the view. The command pins one exact `sfra-memory` commit and reports taxonomy ID/version/status and counts by assignment state. Pass `--commit-sha <40-character-commit>` to inspect a caller-pinned historical snapshot rather than resolving the current branch head again.

Each queue row contains assignment/object identities, facet and controlled value, state, origin, confidence, creation time, taxonomy identity, target type and evidence count. Stable entity/relation/content-addressed target IDs may be shown; opaque Node IDs and source paths are redacted. Evidence content, reviewer identity/comments and knowledge/transcript/payload content are never emitted.

This is a **read-only review aid**. It cannot confirm, reject, dispute or supersede an assignment and cannot activate a taxonomy. Those transitions remain explicit owner-reviewed writes through the separate memory writer. The queue does not change assignment states or make review decisions; current counts are read from the pinned snapshot rather than hard-coded.


### Authenticated append-only facet review transitions

A `confirmed`, `rejected` or `disputed` assignment is an owner review event, not just a record with a matching `review.outcome` string. The write path and integrity auditor require:

- The event actor is `user`, and `review.reviewer` exactly matches the event's actor ID.
- `review.reviewed_at`, assignment `created_at` and event `created_at` are identical.
- `origin=reviewer` and `review.outcome` exactly matches the new assignment state.
- `supersedes` points to an existing `proposed` assignment with the exact same target, taxonomy, facet and value.
- That proposal has no prior reviewed successor. Competing decisions/forks are rejected.

The proposal itself is never rewritten. A review appends a new immutable assignment and a `facet_assignment_reviewed` event. A failed review validation does not advance the memory branch. Rejected/disputed decisions can be recorded while a taxonomy is in review; a `confirmed` assignment still requires an active taxonomy under the existing taxonomy rules.

The `facet-review-queue` command is read-only. Creating any review decision remains an explicit, owner-authenticated writer operation. No current live assignment has been reviewed or changed by this implementation.

### Single-assignment owner preview and transaction boundary

Before preparing any owner decision, preview one exact proposed assignment and one possible outcome:

```bash
GITHUB_TOKEN=... python -m sfra_memory.cli facet-review-preview \\
  --assignment-id sha256:<64-hex-assignment-id> \\
  --outcome rejected \\
  --commit-sha <40-character-memory-commit>
```

The required outcome is exactly one of `confirmed`, `rejected` or `disputed`. The command pins the requested memory snapshot, verifies that the selected assignment is still an unresolved proposal, checks that no reviewed successor already exists, and runs the same facet and owner-predecessor validators used by the writer. Its diff shows the current `proposed` state, the hypothetical next state, the exact proposal ID that would be named by `supersedes`, fields that must remain identical, and other assignments for the same target/facet. It does not print evidence references, reviewer identity, source paths, Node IDs or payload content.

A preview marked `READY_FOR_EXPLICIT_OWNER_SUBMISSION` is not an approval and is not a durable review request. It means only that the hypothetical transition passed checks against the pinned snapshot. The authenticated actor, human-review evidence and one shared review/event timestamp are bound when the owner deliberately prepares and submits the actual immutable write request. The writer repeats validation against its then-current memory head; a changed head, a competing successor or a different actor causes rejection.

Each decision is a separate owner transaction for one assignment. There is no batch-apply or auto-confirm path. The preview command has no write capability: it never creates an inbox request, appends an assignment, or changes taxonomy state. While `sfra.core v2` is `review`, `confirmed` previews are blocked with `taxonomy_not_active`; this command does not activate the taxonomy. Rejected/disputed previews may be structurally ready, but still require a deliberate owner-authenticated write.


### Reproducible exact-snapshot queries

All read-only query commands accept the optional `--commit-sha` argument:

- `query-artifacts`
- `query-knowledge`
- `query-memory`
- `list-entities`, `resolve-entity`, `query-relations`
- `facet-review-queue`, `facet-review-preview`

Without the option, a command resolves the current `sfra-memory` branch head once. With it, the supplied lowercase 40-character Git commit SHA is validated and used for the entire operation. This lets integrity workflows pin one SHA at job start and pass it to every subsequent CLI query, even while another writer advances the branch. It avoids a mixed-snapshot report and makes audit results reproducible.
