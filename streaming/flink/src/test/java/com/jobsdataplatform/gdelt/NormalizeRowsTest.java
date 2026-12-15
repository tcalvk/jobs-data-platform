package com.jobsdataplatform.gdelt;

import static java.nio.charset.StandardCharsets.UTF_8;
import static org.junit.jupiter.api.Assertions.*;

import java.util.ArrayList;
import java.util.List;

import org.apache.flink.shaded.jackson2.com.fasterxml.jackson.databind.JsonNode;
import org.apache.flink.shaded.jackson2.com.fasterxml.jackson.databind.node.ObjectNode;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;

final class NormalizeRowsTest {
    static ObjectNode envelope(String id) {
        ObjectNode root = NormalizeRows.JSON.createObjectNode();
        root.put("contract_version", 1);
        root.put("batch_id", "20240229120000:gkg:english");
        root.put("batch_timestamp_utc", "2024-02-29T12:00:00Z");
        ObjectNode columns = root.putObject("source_columns");
        columns.put("gkg_record_id", id);
        columns.put("date", "20240229120000");
        columns.put("document_identifier", "https://example.test/one");
        return root;
    }

    static KafkaRow kafkaRow(ObjectNode root, String key) throws Exception {
        return new KafkaRow(key == null ? null : key.getBytes(UTF_8), NormalizeRows.JSON.writeValueAsBytes(root),
                GdeltStreamingJob.INPUT_TOPIC, 2, 89);
    }

    @Test
    void sourceContractV1PreservesProvenanceAndNormalizesMetadata() throws Exception {
        ObjectNode root = envelope("20240229120000-1");
        ObjectNode columns = (ObjectNode) root.get("source_columns");
        columns.put("document_identifier", "HTTPS://EXAMPLE.TEST:443/Story?a=1#section");
        columns.put("source_common_name", "example.test");
        columns.put("source_collection_identifier", "1");
        columns.put("themes", "Z_FIRST;WB_2670_JOBS;");
        columns.put("v2_themes", "wb_2670_jobs,12;A_V2,42;BAD,bogus;BROKEN");
        columns.put("organizations", "Acme;Université de Paris;");
        columns.put("v2_organizations", "Acme,21;Acme, Inc.,24");
        columns.put("extras", "<PAGE_TITLE>Acme &amp; partners — &#x1F4C8;</PAGE_TITLE>");
        columns.put("v2_tone", "1,2,3,4,5,6,101");
        List<NormalizeRows.Problem> problems = new ArrayList<>();
        Article article = NormalizeRows.normalize(kafkaRow(root, "20240229120000-1"), problems::add);
        assertTrue(problems.isEmpty());
        JsonNode json = NormalizeRows.JSON.readTree(article.json);
        assertEquals(1, json.get("schema_version").intValue());
        assertEquals("20240229120000-1", json.get("record_id").textValue());
        assertEquals("20240229120000:gkg:english", json.get("batch_id").textValue());
        assertEquals("2024-02-29T12:00:00Z", json.get("gkg_timestamp_utc").textValue());
        assertEquals("2024-02-29T12:00:00Z", json.get("batch_timestamp_utc").textValue());
        assertEquals("HTTPS://EXAMPLE.TEST:443/Story?a=1#section", json.get("document_identifier").textValue());
        assertEquals("https://example.test/Story?a=1#section", json.get("canonical_url").textValue());
        assertEquals("Acme & partners — 📈", json.get("headline").textValue());
        assertEquals("example.test", json.get("source_common_name").textValue());
        assertEquals("1", json.get("source_collection_identifier").textValue());
        assertEquals("1,2,3,4,5,6,101", json.get("tone_raw").textValue());
        assertArrayEquals(new String[] {"A_V2", "WB_2670_JOBS", "Z_FIRST"}, article.themes);
        assertEquals("[\"Acme\",\"Acme, Inc.\",\"Université de Paris\"]", json.get("organizations").toString());
        assertEquals("{\"topic\":\"gdelt.articles\",\"partition\":2,\"offset\":89}", json.get("bronze_kafka").toString());
    }

    @ParameterizedTest
    @ValueSource(strings = {"20240230120000", "20230229120000", "20240229240000", "20240229120060", "20240229"})
    void invalidDateRemainsQueryableWithoutInventingATimestamp(String date) throws Exception {
        ObjectNode root = envelope("id");
        root.put("batch_timestamp_utc", "2024-02-30T00:00:00Z");
        ((ObjectNode) root.get("source_columns")).put("date", date).remove("document_identifier");
        List<NormalizeRows.Problem> problems = new ArrayList<>();
        Article result = NormalizeRows.normalize(kafkaRow(root, "id"), problems::add);
        JsonNode json = NormalizeRows.JSON.readTree(result.json);
        assertEquals(date, json.get("gkg_date_raw").textValue());
        assertTrue(json.get("gkg_timestamp_utc").isNull());
        assertTrue(json.get("batch_timestamp_utc").isNull());
        assertTrue(json.get("canonical_url").isNull());
        assertEquals(List.of(NormalizeRows.Problem.INVALID_BATCH_TIMESTAMP, NormalizeRows.Problem.INVALID_GKG_DATE,
                NormalizeRows.Problem.MISSING_URL), problems);
    }

    @Test
    void malformedUtf8AndJsonAndKeyAreExplicitRejections() throws Exception {
        assertRejected(NormalizeRows.Problem.INVALID_UTF8, new KafkaRow(null, new byte[] {(byte) 0xc3, 0x28}, "bronze", 0, 0));
        for (String value : List.of("{", "{} {}", "{\"contract_version\":1,\"contract_version\":2}")) {
            assertRejected(NormalizeRows.Problem.INVALID_JSON, new KafkaRow(null, value.getBytes(UTF_8), "bronze", 0, 0));
        }
        assertRejected(NormalizeRows.Problem.INVALID_SIZE, new KafkaRow(null, null, "bronze", 0, 0));
        assertRejected(NormalizeRows.Problem.INVALID_KEY, kafkaRow(envelope("id"), null));
        assertRejected(NormalizeRows.Problem.INVALID_KEY, kafkaRow(envelope("id"), "different"));
        assertRejected(NormalizeRows.Problem.UNSUPPORTED_CONTRACT, kafkaRow(envelope("id").put("contract_version", "1"), "id"));
        ObjectNode broken = envelope("id");
        ((ObjectNode) broken.get("source_columns")).put("date", 20240229000000L);
        assertRejected(NormalizeRows.Problem.INVALID_SOURCE_COLUMNS, kafkaRow(broken, "id"));
        ((ObjectNode) broken.get("source_columns")).put("date", "").remove("gkg_record_id");
        assertRejected(NormalizeRows.Problem.MISSING_RECORD_ID, kafkaRow(broken, "id"));
    }

    @Test
    void urlEquivalenceIsConservative() {
        assertEquals("https://example.test/", NormalizeRows.canonicalUrl(" HTTPS://Example.TEST:443 "));
        assertEquals("http://[::1]/story", NormalizeRows.canonicalUrl("http://[::1]:80/story"));
        assertNull(NormalizeRows.canonicalUrl("https://user@example.test/path"));
        assertNull(NormalizeRows.canonicalUrl("urn:gkg:article"));
        assertNull(NormalizeRows.canonicalUrl("https://example.test:99999/path"));
        for (String distinct : List.of("http://example.test/a", "https://other.test/a", "https://www.example.test/a",
                "https://example.test/a/", "https://example.test/A", "https://example.test/a?aid=1",
                "https://example.test/a#/elsewhere", "https://example.test/%61")) {
            assertNotEquals("https://example.test/a", NormalizeRows.canonicalUrl(distinct), distinct);
        }
    }

    private static void assertRejected(NormalizeRows.Problem reason, KafkaRow row) {
        NormalizeRows.Rejected error = assertThrows(NormalizeRows.Rejected.class,
                () -> NormalizeRows.normalize(row, ignored -> {}));
        assertEquals(reason, error.problem);
    }
}
