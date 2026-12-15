package com.jobsdataplatform.gdelt;

import java.util.ArrayList;
import java.util.Collection;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

import org.apache.flink.connector.kafka.source.enumerator.initializer.OffsetsInitializer;
import org.apache.kafka.clients.consumer.OffsetResetStrategy;
import org.apache.kafka.common.TopicPartition;

/** Choose a fresh offset explicitly so the runtime never silently resets a stale checkpoint. */
final class InitialKafkaOffsets implements OffsetsInitializer {
    @Override
    public Map<TopicPartition, Long> getPartitionOffsets(Collection<TopicPartition> partitions,
                                                         PartitionOffsetsRetriever retriever) {
        if (partitions.isEmpty()) {
            return Map.of();
        }
        Map<TopicPartition, Long> committed = retriever.committedOffsets(partitions);
        Map<TopicPartition, Long> offsets = new HashMap<>();
        List<TopicPartition> missing = new ArrayList<>();
        for (TopicPartition partition : partitions) {
            Long offset = committed.get(partition);
            if (offset == null) {
                missing.add(partition);
            } else {
                offsets.put(partition, offset);
            }
        }
        if (!missing.isEmpty()) {
            Map<TopicPartition, Long> earliest = retriever.beginningOffsets(missing);
            for (TopicPartition partition : missing) {
                Long offset = earliest.get(partition);
                if (offset == null) {
                    throw new IllegalStateException("Kafka did not return a beginning offset for " + partition);
                }
                offsets.put(partition, offset);
            }
        }
        return offsets;
    }

    @Override
    public OffsetResetStrategy getAutoOffsetResetStrategy() {
        // KafkaSourceBuilder installs this as auto.offset.reset for all reader seeks,
        // including offsets loaded directly from restored source state.
        return OffsetResetStrategy.NONE;
    }
}
