package com.jobsdataplatform.gdelt;

import static org.junit.jupiter.api.Assertions.*;

import java.time.Duration;
import java.util.List;
import java.util.Map;
import java.util.function.Function;
import java.util.stream.Collectors;

import org.apache.flink.api.common.typeinfo.TypeInformation;
import org.apache.flink.streaming.api.environment.StreamExecutionEnvironment;
import org.apache.flink.streaming.api.graph.StreamEdge;
import org.apache.flink.streaming.api.graph.StreamGraph;
import org.apache.flink.streaming.api.graph.StreamNode;
import org.junit.jupiter.api.Test;

final class GdeltStreamingJobTest {
    @Test
    void normalizedKafkaBranchesDirectlyAndOnlyClassifiedRowsReachWorkforceDedup() {
        StreamExecutionEnvironment env = StreamExecutionEnvironment.getExecutionEnvironment();
        var source = env.fromData(List.of(new KafkaRow()), TypeInformation.of(KafkaRow.class));
        GdeltStreamingJob.wireOutputs(source, "kafka:9092", Duration.ofSeconds(60));

        StreamGraph graph = env.getStreamGraph();
        Map<String, StreamNode> uids = graph.getStreamNodes().stream()
                .filter(node -> node.getTransformationUID() != null)
                .collect(Collectors.toMap(StreamNode::getTransformationUID, Function.identity()));
        StreamNode normalized = uids.get("gdelt-normalize-v1");
        StreamNode byId = uids.get("gdelt-dedup-id-v2");
        StreamNode byUrl = uids.get("gdelt-dedup-url-v2");
        StreamNode workforceMatch = uids.get("gdelt-workforce-match-v1");
        StreamNode normalizedWriter = uids.get("gdelt-normalized-sink-v1");
        StreamNode workforceWriter = uids.get("gdelt-workforce-sink-v1");

        assertTrue(normalizedWriter.getOperatorName().contains("Normalized Kafka"));
        assertTrue(workforceWriter.getOperatorName().contains("Workforce Kafka"));
        assertInput(normalizedWriter, normalized);
        assertInput(workforceMatch, normalized);
        assertInput(byId, workforceMatch);
        assertInput(byUrl, byId);
        assertInput(workforceWriter, byUrl);
    }

    private static void assertInput(StreamNode downstream, StreamNode upstream) {
        assertEquals(List.of(upstream.getId()), downstream.getInEdges().stream().map(StreamEdge::getSourceId).toList());
    }
}
