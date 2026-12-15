#!/bin/sh
set -eu

if [ "${GDELT_HA:-}" = true ]; then
    export FLINK_PROPERTIES="${FLINK_PROPERTIES:-}
high-availability.type: zookeeper
high-availability.zookeeper.quorum: zk:2181
high-availability.cluster-id: /gdelt
high-availability.storageDir: file:///opt/flink/pilot-state/ha"
fi

if [ "${1:-}" != standalone-job ]; then
    exec /docker-entrypoint.sh "$@"
fi

fail() {
    printf 'GDELT JobManager startup refused: %s\n' "$*" >&2
    exit 1
}

[ "$#" -eq 1 ] || fail 'set the startup environment instead of passing standalone-job arguments'
state_dir=/opt/flink/pilot-state
initialized="$state_dir/.gdelt-initialized"
mountpoint -q "$state_dir" || fail 'shared Flink state volume is not mounted'
if [ "${GDELT_ROLLBACK:-}" = true ]; then
    [ -d "$state_dir/.gdelt-snapshot-ready" ] || fail 'missing completed manual snapshot'
fi
mode=${FLINK_START_MODE:-}
restore_uri=${FLINK_RESTORE_PATH:-}
ha_id=11111111111111111111111111111111
claim="$state_dir/.gdelt-ha-migrated"

zk_tree() {
    gosu flink java -Xmx96m -cp '/opt/flink/lib/*' \
        org.apache.flink.shaded.zookeeper3.org.apache.zookeeper.ZooKeeperMain \
        -server zk:2181 ls -R /flink/gdelt
}

if [ "${GDELT_HA:-}" = true ]; then
    case "$mode" in
        ha-recover)
            [ -z "$restore_uri" ] || fail 'HA recovery forbids a bootstrap path'
            [ -d "$claim" ] && [ -d "$state_dir/ha/gdelt" ] || fail 'missing HA state'
            tree=$(zk_tree) || fail 'cannot read ZooKeeper HA metadata'
            root=/flink/gdelt/jobs/$ha_id
            printf '%s\n' "$tree" | grep -Fxq "/flink/gdelt/jobgraphs/$ha_id" || fail 'missing HA job graph'
            printf '%s\n' "$tree" | grep -Fxq "$root/checkpoint_id_counter" || fail 'missing HA counter'
            # Flink 1.20 pads checkpoint znodes to 19 digits. A restored manual
            # snapshot alone does not count: require a native HA checkpoint.
            latest=$(printf '%s\n' "$tree" | sed -nE "s|^$root/checkpoints/([0-9]{19})$|\\1|p" |
                sort | tail -1 | sed 's/^0*//')
            [ -n "$latest" ] || fail 'missing HA checkpoint pointer'
            [ -s "$state_dir/checkpoints/$ha_id/chk-$latest/_metadata" ] || fail 'missing HA checkpoint state'
            # A new submission must fail rather than start at the source defaults.
            exec /docker-entrypoint.sh standalone-job --job-id "$ha_id" --fromSavepoint file:///dev/null/no-bootstrap
            ;;
        ha-migrate) ;;
        *) fail 'HA requires migration or recovery mode' ;;
    esac
elif [ "$mode" = ha-migrate ] || [ -e "$claim" ]; then
    fail 'HA state requires the HA overlay'
fi

# Docker restarts preserve the writable container layer, but recreates do not.
# Consume the launch before validation so even a failed attempt cannot be retried
# later with the same container and an old path.
launch_stamp=/var/lib/gdelt-launch-attempted
mkdir "$launch_stamp" 2>/dev/null || fail 'one-shot launch already attempted or cannot be recorded; recreate the container'
sync /var/lib

case "$mode" in
    fresh)
        [ -z "$restore_uri" ] || fail 'FLINK_RESTORE_PATH is only valid in restore mode'
        # Also recognize pre-existing state from releases without a marker. The
        # two empty directories created by Docker are the only permitted entries.
        existing=$(find "$state_dir" -mindepth 1 \
            ! \( -type d \( -path "$state_dir/checkpoints" -o -path "$state_dir/savepoints" \) \) -print -quit)
        [ -z "$existing" ] || fail 'fresh mode requires an unused Flink state volume'
        ;;
    restore|ha-migrate)
        # Flink emits file:/...; accept the equivalent file:///... form too.
        case "$restore_uri" in
            file:///*) local_path=${restore_uri#file://} ;;
            file://*) fail 'FLINK_RESTORE_PATH must be a local file: URI with no host' ;;
            file:/*) local_path=${restore_uri#file:} ;;
            *) fail 'restore mode requires FLINK_RESTORE_PATH as a local file: URI' ;;
        esac
        local_path=${local_path%/}
        case "$local_path" in
            *[!a-zA-Z0-9._/-]*) fail 'FLINK_RESTORE_PATH must be a plain Flink state path' ;;
            "$state_dir"/*) ;;
            *) fail 'FLINK_RESTORE_PATH must be under the mounted Flink state volume' ;;
        esac
        # Canonical equality rejects traversal and symlinks, even before Flink
        # dereferences any metadata. Accept the directory or its _metadata file.
        resolved_path=$(realpath -e -- "$local_path") || fail 'restore path does not exist'
        [ "$resolved_path" = "$local_path" ] || fail 'restore path must be canonical with no symlinks'
        case "$local_path" in
            */_metadata) metadata=$local_path ;;
            *) metadata="$local_path/_metadata" ;;
        esac
        [ -f "$metadata" ] && [ -s "$metadata" ] && [ ! -L "$metadata" ] && gosu flink test -r "$metadata" ||
            fail 'restore path must contain a non-empty readable Flink _metadata file'
        ;;
    *) fail 'set FLINK_START_MODE to fresh or restore explicitly' ;;
esac

if [ "$mode" = ha-migrate ]; then
    [ -d "$initialized" ] && [ ! -e "$state_dir/ha" ] && [ ! -e "$state_dir/checkpoints/$ha_id" ] ||
        fail 'migration requires initialized manual state without HA history'
    # With both manual processes stopped, preserve a complete independent
    # volume at the same logical restore paths before consuming the claim.
    backup=/opt/flink/manual-snapshot
    mountpoint -q "$backup" || fail 'missing manual snapshot volume'
    [ -z "$(find "$backup" -mindepth 1 -print -quit)" ] || fail 'manual snapshot volume already used'
    cp -a "$state_dir/." "$backup/"
    sync -f "$backup"
    mkdir "$backup/.gdelt-snapshot-ready"
    sync -f "$backup"
    mkdir "$claim" || fail 'HA migration already attempted'
    sync "$state_dir"
    exec /docker-entrypoint.sh standalone-job --job-id "$ha_id" --fromSavepoint "$restore_uri"
fi

# The atomic claim survives container recreation, including job failures before
# the first checkpoint. Restore can reuse a previously initialized volume.
if ! mkdir "$initialized" 2>/dev/null; then
    if [ "$mode" != restore ] || [ ! -d "$initialized" ] || [ -L "$initialized" ]; then
        fail 'Flink state is already initialized or cannot be marked'
    fi
fi
sync "$state_dir"

# A new job ID keeps new checkpoints separate from retained source checkpoints.
job_id=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')
set -- standalone-job --job-id "$job_id"
if [ "$mode" = restore ]; then
    set -- "$@" --fromSavepoint "$restore_uri"
fi
exec /docker-entrypoint.sh "$@"
