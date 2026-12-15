# GDELT workforce stream

Java 17, Flink **1.20.3**, Kafka connector **3.4.0-1.20**. The job consumes `gdelt.articles` and sends every successfully normalized row to `gdelt.articles.normalized`, including repeat IDs, URLs, and replays. A separate branch selects rows that match the versioned workforce rules, deduplicates those candidates, and sends the winners to `gdelt.workforce_news`.

## Build and submit

From repository root, run `mvn -f streaming/flink/pom.xml clean package`. Without host Java/Maven:

```sh
docker run --rm \
  --mount "type=bind,src=$PWD/streaming/flink,dst=/workspace" \
  --mount type=volume,src=jdp-gdelt-maven-cache,dst=/root/.m2 \
  -w /workspace maven:3.9.9-eclipse-temurin-17 mvn -B -ntp clean package
```

The shaded jar is `streaming/flink/target/gdelt-streaming.jar`; its manifest `Main-Class` is `com.jobsdataplatform.gdelt.GdeltStreamingJob`. Run with the Flink CLI (not `java -jar`) from a submission environment that has the jar and access to the session cluster:

```sh
KAFKA_BOOTSTRAP_SERVERS=kafka:9092 FLINK_CHECKPOINT_DIR=file:///flink-state/checkpoints \
  flink run -d -c com.jobsdataplatform.gdelt.GdeltStreamingJob streaming/flink/target/gdelt-streaming.jar
```

These environment variables are read where `main` executes (the CLI for `flink run`, not the TaskManager). There are no job arguments or topic overrides.

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `KAFKA_BOOTSTRAP_SERVERS` | `kafka:9092` | Bootstrap servers reachable from the cluster workers. |
| `GDELT_KAFKA_GROUP_ID` | `gdelt-streaming-v1` | For submissions without restored state, use committed offsets when available; start at the oldest retained offsets only where no offset is committed. Only one active job should commit for this group. |
| `GDELT_DEDUP_WINDOW_SECONDS` | `3600` | Sliding processing-time window; integer `1`–`86400`. |
| `FLINK_CHECKPOINT_DIR` | unset | If set, use filesystem checkpoint storage at this URI. Otherwise honor Flink's `execution.checkpointing.storage` / `execution.checkpointing.dir`; use durable storage for recovery across cluster restarts. For `file:///...`, JobManager and TaskManager must see the same writable persistent path. |
| `FLINK_CHECKPOINT_INTERVAL_SECONDS` | Flink config or `30` | Override with an integer `1`–`3600`. The job uses aligned exactly-once Flink checkpoints with at most one in progress, 1 s minimum pause, and 120 s timeout. |

## Contracts

Input is strict UTF-8 JSON from the Phase 1 row contract (`contract_version: 1`, `batch_id`, `batch_timestamp_utc`, `source_columns` with authoritative snake_case names and string values). The Kafka key must equal `source_columns.gkg_record_id` byte-for-byte in UTF-8. Both output topics use that same key and UTF-8 JSON values. No headers or Kafka-wide ordering contract.

**Normalized v1** (fields are always present; nullable as specified):

| Field | Type / meaning |
| --- | --- |
| `schema_version`, `contract_version` | Integers, both `1`. |
| `record_id`, `batch_id` | Nonblank strings; source record and Phase 1 batch identity. |
| `batch_timestamp_utc`, `gkg_timestamp_utc` | ISO-8601 UTC strings or `null` if missing/invalid; the GKG date is not a verified publication or event time. |
| `batch_timestamp_raw`, `gkg_date_raw` | Original nonblank timestamp strings or `null`. |
| `source_common_name`, `source_collection_identifier`, `tone_raw` | Source strings or `null`; `tone_raw` is the supplied `v2_tone`. |
| `document_identifier`, `canonical_url` | Original nonblank document identifier and conservative normalized HTTP(S) URL, respectively; `null` for missing, or for an unusable canonical URL. |
| `headline` | Optional `<PAGE_TITLE>` (preferred) or `<HEADLINE>` from `extras`, with simple entity decoding; otherwise `null`. No article is fetched. |
| `themes`, `organizations` | Sorted distinct string arrays (empty if unknown); union of each base and V2 column with numeric V2 mention offsets removed. Theme IDs are uppercased. |
| `bronze_kafka` | Object containing `topic` (string), `partition` (integer), `offset` (integer). Use these coordinates with the original batch identifiers to inspect the input while retained. |

**Workforce v1** contains all normalized fields plus `signal_type: "gdelt_theme_candidate"`, `classifier_version: 1`, and sorted distinct string arrays `matched_themes` and `workforce_categories`. Category vocabulary: `hiring`, `layoffs`, `other_workforce_change`, `general_employment`. A row can have several labels. Exact [GDELT GKG theme identifiers](https://data.gdeltproject.org/api/v2/guides/LOOKUP-GKGTHEMES.TXT) are matched against the combined theme array. Examples include job creation (`WB_1170_JOB_CREATION_AND_JOB_OPPORTUNITIES`), collective redundancies (`WB_2792_COLLECTIVE_REDUNDANCY_PROCEDURES`), early retirement (`WB_1676_EARLY_RETIREMENT`), pay cuts (`ECON_PAY_CUTS`), and broad jobs coverage (`WB_2670_JOBS`). Ambiguous `RECRUITMENT`, `RESIGNATION`, and retirement tags require a recognized employment context theme. Generic actor tags, headlines alone, and substrings do not qualify. These are candidates for review, **not verified workforce events**; news coverage includes proposals, policy, and historical mentions, and genuine events can lack the matching tags.

## Deduplication, recovery, and operation

- Only qualifying workforce candidates participate in deduplication. The ID stage observes every candidate keyed by ID and forwards it with a repeat flag. The URL stage observes every usable candidate URL independently and drops the candidate if **either** key repeated. Duplicate candidates renew the TTL on both usable keys; a key expires after one full window without a qualifying observation. Noncandidates neither reserve keys nor renew TTL, so an earlier nonmatch cannot suppress a later candidate with the same ID or URL. Candidates without a usable URL use only ID dedup. URL identity lowercases scheme and host, removes only the scheme's default port, and maps empty paths to `/`. Scheme, non-default port, path, raw query and fragment remain significant. No headline, alias host, redirect, or content-based merging. Winner selection is by processing arrival, not GKG timestamp or a total order across Kafka partitions.
- Both stages keep a boolean plus TTL timestamp per key on Flink's keyed state backend, not article payloads. Expiration never returns stale values. The default heap backend performs incremental cleanup during traffic and drops expired entries from full snapshots; physical cleanup is not instantaneous while idle. State size scales with distinct candidate IDs and URLs seen per window, so a longer window or fast replay uses more memory. Tune window and parallelism with real measurements. Qualifying rows are re-encoded with workforce fields before the branch's two key shuffles, including candidates later dropped as duplicates. The two independent output producers add network and buffer cost.
- The source offsets and both dedup states are checkpointed together. In-cluster failover uses the latest completed checkpoint; after losing the job/JobManager without HA, explicitly restore from a retained external checkpoint (the `_metadata` file) or a savepoint, for example `flink run -d -s "$CHECKPOINT_METADATA" streaming/flink/target/gdelt-streaming.jar`. Preserve operator UIDs, state settings, and source topic across restores; verify the checkpoint and the input offsets still exist. Processing-time TTL counts downtime; after a long interruption older keys expire. Merely resubmitting with the same group can resume at committed offsets **without** dedup state and is not equivalent to a restore.
- The candidate-only keyed operators use `gdelt-dedup-id-v2` and `gdelt-dedup-url-v2`. Do not restore a pre-pilot checkpoint from the earlier topology: its `v1` dedup state can contain noncandidates. The other operator UIDs are unchanged.
- Kafka auto-reset is `none`: a committed/restored offset outside the retained log fails rather than silently jumping to an available offset. On such failure inspect Flink's source error and compare the group's committed offsets against the broker's earliest offsets per partition. Group commits are diagnostic, not necessarily the exact offsets in an older checkpoint. An intentional clean replay can only read data retained in Kafka or explicitly republished from the archive.
- Checkpoints are externalized and retained on cancellation; set the **JobManager** `execution.checkpointing.num-retained` to a small value (Flink default: one). Retention is per job and does not prune savepoints or retained data from previous jobs. Remove obsolete snapshots only after verifying the intended recovery point. Use a separate consumer group and checkpoint location for an intentional clean replay; replay still writes the same topics, so isolate the local stack if replay outputs must not mix with live data.
- Kafka sinks use **at least once**: checkpoint barriers flush each producer, but a failure after publication and before checkpoint completion can replay already-visible outputs. Producer retries and TTL dedup do not change this; the two topics are not atomic or transactional, and `read_committed` does not remove duplicates. Consumers needing exactly-once effects must be idempotent (for example, by `record_id` for article upserts or by `bronze_kafka` coordinates for delivery retries).
- Inspect per-subtask `gdelt` Flink counters: `received`, `normalized_emitted` (all successfully normalized rows), `workforce_candidates` (matched, before dedup), `repeated_record_id`, `repeated_canonical_url`, `workforce_branch_duplicates_dropped`, `workforce_emitted` (matched and deduplicated), plus reason counters for malformed rows, missing/unusable URLs, or invalid timestamps. Malformed rows and key mismatches are skipped (no DLQ); missing/invalid dates and URLs can still emit with `null` normalized fields. Logs sample reason and Kafka coordinates, not raw payload. Counters are attempt-local operator counts, not Kafka acknowledgments or a durable audit ledger. Track lag and checkpoint size/duration before making throughput claims.
- `fetch.max.bytes`, `max.partition.fetch.bytes` and producer `max.request.size` are all 16 MiB to cover JSON-escaped Phase 1 rows; align broker, publisher, and topic size limits. Input values over 16 MiB and normalized values over 15 MiB are skipped with a counter. Large records consume proportionate parse/serialization memory and can amplify backpressure; these are upper limits, not target row sizes.
