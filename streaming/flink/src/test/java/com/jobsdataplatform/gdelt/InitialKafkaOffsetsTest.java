package com.jobsdataplatform.gdelt;

import static org.junit.jupiter.api.Assertions.*;

import java.util.Collection;
import java.util.List;
import java.util.Map;

import org.apache.flink.connector.kafka.source.enumerator.initializer.OffsetsInitializer;
import org.apache.kafka.clients.consumer.OffsetAndTimestamp;
import org.apache.kafka.clients.consumer.OffsetResetStrategy;
import org.apache.kafka.common.TopicPartition;
import org.junit.jupiter.api.Test;

final class InitialKafkaOffsetsTest {
    private final InitialKafkaOffsets initializer = new InitialKafkaOffsets();
    private final TopicPartition existing = new TopicPartition(GdeltStreamingJob.INPUT_TOPIC, 0);
    private final TopicPartition fresh = new TopicPartition(GdeltStreamingJob.INPUT_TOPIC, 1);

    @Test
    void choosesEarliestOnlyWhenNoOffsetWasCommitted() {
        var retriever = new Retriever(Map.of(existing, 8L), Map.of(fresh, 42L));
        assertEquals(Map.of(existing, 8L, fresh, 42L), initializer.getPartitionOffsets(List.of(existing, fresh), retriever));
        assertEquals(List.of(fresh), retriever.earliestRequested);
    }

    @Test
    void leavesStaleCoordinatesToFailInsteadOfResettingToEarliest() {
        var retriever = new Retriever(Map.of(existing, 8L), Map.of(existing, 42L));
        assertEquals(Map.of(existing, 8L), initializer.getPartitionOffsets(List.of(existing), retriever));
        assertTrue(retriever.earliestRequested.isEmpty());
        assertEquals(OffsetResetStrategy.NONE, initializer.getAutoOffsetResetStrategy());
    }

    @Test
    void missingBeginningOffsetIsAnErrorNotAnUnspecifiedSeek() {
        assertThrows(IllegalStateException.class,
                () -> initializer.getPartitionOffsets(List.of(fresh), new Retriever(Map.of(), Map.of())));
        assertTrue(initializer.getPartitionOffsets(List.of(), null).isEmpty());
    }

    private static final class Retriever implements OffsetsInitializer.PartitionOffsetsRetriever {
        private final Map<TopicPartition, Long> committed;
        private final Map<TopicPartition, Long> earliest;
        private List<TopicPartition> earliestRequested = List.of();

        private Retriever(Map<TopicPartition, Long> committed, Map<TopicPartition, Long> earliest) {
            this.committed = committed;
            this.earliest = earliest;
        }

        @Override
        public Map<TopicPartition, Long> committedOffsets(Collection<TopicPartition> partitions) {
            return committed;
        }

        @Override
        public Map<TopicPartition, Long> beginningOffsets(Collection<TopicPartition> partitions) {
            earliestRequested = List.copyOf(partitions);
            return earliest;
        }

        @Override
        public Map<TopicPartition, Long> endOffsets(Collection<TopicPartition> partitions) {
            throw new AssertionError("Might skip retained records by fetching the end");
        }

        @Override
        public Map<TopicPartition, OffsetAndTimestamp> offsetsForTimes(Map<TopicPartition, Long> timestamps) {
            throw new AssertionError("Must use committed or earliest only");
        }
    }
}
