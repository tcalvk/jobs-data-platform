package com.jobsdataplatform.gdelt;

import org.apache.flink.api.common.typeinfo.TypeInformation;
import org.apache.flink.connector.kafka.source.reader.deserializer.KafkaRecordDeserializationSchema;
import org.apache.flink.util.Collector;
import org.apache.kafka.clients.consumer.ConsumerRecord;

/** Keep the Kafka key and coordinates so validation and provenance use the original record. */
public class KafkaRow {
    public byte[] key;
    public byte[] value;
    public String topic;
    public int partition;
    public long offset;

    public KafkaRow() {}

    KafkaRow(byte[] key, byte[] value, String topic, int partition, long offset) {
        this.key = key;
        this.value = value;
        this.topic = topic;
        this.partition = partition;
        this.offset = offset;
    }

    static final class Deserializer implements KafkaRecordDeserializationSchema<KafkaRow> {
        @Override
        public void deserialize(ConsumerRecord<byte[], byte[]> record, Collector<KafkaRow> out) {
            out.collect(new KafkaRow(record.key(), record.value(), record.topic(),
                    record.partition(), record.offset()));
        }

        @Override
        public TypeInformation<KafkaRow> getProducedType() {
            return TypeInformation.of(KafkaRow.class);
        }
    }
}
