package com.jobsdataplatform.gdelt;

import java.nio.charset.StandardCharsets;
import java.time.Duration;
import java.util.Map;

import org.apache.flink.api.common.eventtime.WatermarkStrategy;
import org.apache.flink.configuration.CheckpointingOptions;
import org.apache.flink.configuration.Configuration;
import org.apache.flink.configuration.ExternalizedCheckpointRetention;
import org.apache.flink.connector.base.DeliveryGuarantee;
import org.apache.flink.connector.kafka.sink.KafkaSink;
import org.apache.flink.connector.kafka.source.KafkaSource;
import org.apache.flink.core.execution.CheckpointingMode;
import org.apache.flink.streaming.api.datastream.DataStream;
import org.apache.flink.streaming.api.environment.CheckpointConfig;
import org.apache.flink.streaming.api.environment.StreamExecutionEnvironment;
import org.apache.kafka.clients.producer.ProducerRecord;

public final class GdeltStreamingJob {
    static final String INPUT_TOPIC = "gdelt.articles";
    static final String NORMALIZED_TOPIC = "gdelt.articles.normalized";
    static final String WORKFORCE_TOPIC = "gdelt.workforce_news";
    static final int KAFKA_MAX_BYTES = 16 * 1024 * 1024;

    private GdeltStreamingJob() {}

    public static void main(String[] args) throws Exception {
        Map<String, String> vars = System.getenv();
        String bootstrap = setting(vars, "KAFKA_BOOTSTRAP_SERVERS", "kafka:9092");
        String group = setting(vars, "GDELT_KAFKA_GROUP_ID", "gdelt-streaming-v1");
        Duration ttl = Duration.ofSeconds(seconds(vars, "GDELT_DEDUP_WINDOW_SECONDS", 3600, 86400));
        StreamExecutionEnvironment env = executionEnvironment(vars);

        KafkaSource<KafkaRow> kafka = KafkaSource.<KafkaRow>builder()
                .setBootstrapServers(bootstrap)
                .setTopics(INPUT_TOPIC)
                .setGroupId(group)
                .setStartingOffsets(new InitialKafkaOffsets())
                .setProperty("enable.auto.commit", "false")
                .setProperty("commit.offsets.on.checkpoint", "true")
                .setProperty("max.partition.fetch.bytes", Integer.toString(KAFKA_MAX_BYTES))
                .setProperty("fetch.max.bytes", Integer.toString(KAFKA_MAX_BYTES))
                .setDeserializer(new KafkaRow.Deserializer())
                .build();

        DataStream<KafkaRow> bronze = env.fromSource(kafka, WatermarkStrategy.noWatermarks(), "GDELT bronze Kafka")
                .uid("gdelt-articles-source-v1");
        wireOutputs(bronze, bootstrap, ttl);
        env.execute("GDELT workforce news");
    }

    static void wireOutputs(DataStream<KafkaRow> bronze, String bootstrap, Duration ttl) {
        DataStream<Article> normalized = bronze
                .flatMap(new NormalizeRows()).name("Normalize GKG v1").uid("gdelt-normalize-v1");
        normalized.sinkTo(sink(bootstrap, NORMALIZED_TOPIC))
                .name("Normalized Kafka").uid("gdelt-normalized-sink-v1");

        normalized
                .flatMap(new WorkforceCandidates()).name("Classify workforce themes").uid("gdelt-workforce-match-v1")
                .keyBy(article -> article.recordId)
                .process(new ArticleDedup.ByRecordId(ttl)).name("Observe record ID").uid("gdelt-dedup-id-v2")
                .keyBy(Article::urlKey)
                .process(new ArticleDedup.ByUrl(ttl)).name("Deduplicate ID or URL").uid("gdelt-dedup-url-v2")
                .sinkTo(sink(bootstrap, WORKFORCE_TOPIC)).name("Workforce Kafka").uid("gdelt-workforce-sink-v1");
    }

    static StreamExecutionEnvironment executionEnvironment(Map<String, String> vars) {
        Configuration config = new Configuration();
        String directory = setting(vars, "FLINK_CHECKPOINT_DIR", "");
        if (!directory.isEmpty()) {
            config.set(CheckpointingOptions.CHECKPOINT_STORAGE, "filesystem");
            config.set(CheckpointingOptions.CHECKPOINTS_DIRECTORY, directory);
        }
        StreamExecutionEnvironment env = StreamExecutionEnvironment.getExecutionEnvironment(config);
        CheckpointConfig checkpoints = env.getCheckpointConfig();
        long defaultMillis = checkpoints.getCheckpointInterval() > 0 ? checkpoints.getCheckpointInterval() : 30_000;
        long intervalMs = vars.containsKey("FLINK_CHECKPOINT_INTERVAL_SECONDS")
                ? 1000L * seconds(vars, "FLINK_CHECKPOINT_INTERVAL_SECONDS", 30, 3600) : defaultMillis;
        env.enableCheckpointing(intervalMs);
        checkpoints.setCheckpointingConsistencyMode(CheckpointingMode.EXACTLY_ONCE);
        checkpoints.setMaxConcurrentCheckpoints(1);
        checkpoints.setMinPauseBetweenCheckpoints(1_000);
        checkpoints.setCheckpointTimeout(120_000);
        checkpoints.setExternalizedCheckpointRetention(ExternalizedCheckpointRetention.RETAIN_ON_CANCELLATION);
        return env;
    }

    private static KafkaSink<Article> sink(String bootstrap, String topic) {
        return KafkaSink.<Article>builder()
                .setBootstrapServers(bootstrap)
                .setDeliveryGuarantee(DeliveryGuarantee.AT_LEAST_ONCE)
                .setProperty("max.request.size", Integer.toString(KAFKA_MAX_BYTES))
                .setRecordSerializer((article, context, timestamp) -> new ProducerRecord<>(
                        topic, article.recordId.getBytes(StandardCharsets.UTF_8), article.json))
                .build();
    }

    static String setting(Map<String, String> vars, String name, String fallback) {
        String value = vars.getOrDefault(name, "").strip();
        return value.isEmpty() ? fallback : value;
    }

    static int seconds(Map<String, String> vars, String name, int fallback, int maximum) {
        try {
            int seconds = Integer.parseInt(setting(vars, name, Integer.toString(fallback)));
            if (seconds >= 1 && seconds <= maximum) {
                return seconds;
            }
        } catch (NumberFormatException ignored) {
            // Fall through to a field-specific startup error.
        }
        throw new IllegalArgumentException(name + " must be an integer from 1 to " + maximum);
    }
}
