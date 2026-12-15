package com.jobsdataplatform.gdelt;

import static org.junit.jupiter.api.Assertions.*;

import java.time.Duration;
import java.util.List;

import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.runtime.checkpoint.OperatorSubtaskState;
import org.apache.flink.shaded.jackson2.com.fasterxml.jackson.databind.node.ObjectNode;
import org.apache.flink.streaming.api.operators.KeyedProcessOperator;
import org.apache.flink.streaming.api.operators.StreamFlatMap;
import org.apache.flink.streaming.runtime.streamrecord.StreamRecord;
import org.apache.flink.streaming.util.KeyedOneInputStreamOperatorTestHarness;
import org.apache.flink.streaming.util.OneInputStreamOperatorTestHarness;
import org.junit.jupiter.api.Test;

final class ArticleDedupTest {
    private static final Duration WINDOW = Duration.ofSeconds(1);

    @Test
    void earlierNoncandidatesDoNotReserveAnIdOrUrlForLaterCandidates() throws Exception {
        try (Pipeline pipeline = new Pipeline(null, null)) {
            assertFalse(pipeline.emit(0, article("old-a", "https://site.test/story", "TAX_FNCACT")));
            assertTrue(pipeline.emit(100, article("new-a", "HTTPS://SITE.TEST:443/story")),
                    "noncandidate must not reserve a URL");
            assertFalse(pipeline.emit(200, article("another-candidate", "https://site.test/story")),
                    "candidate must reserve its URL");
            assertFalse(pipeline.emit(300, article("same-id", "https://site.test/noncandidate", "TAX_FNCACT")));
            assertTrue(pipeline.emit(400, article("same-id", "https://site.test/candidate")),
                    "noncandidate must not reserve an ID");
            assertFalse(pipeline.emit(500, article("same-id", "https://site.test/another")),
                    "candidate must reserve its ID");
        }
    }

    @Test
    void stagesObserveBothKeysEvenIfEitherKeyAlreadyRepeated() throws Exception {
        try (Pipeline pipeline = new Pipeline(null, null)) {
            assertTrue(pipeline.emit(0, article("a", "https://site.test/story")));
            assertFalse(pipeline.emit(100, article("a", "https://site.test/another")), "repeat record id");
            assertFalse(pipeline.emit(200, article("b", "HTTPS://SITE.TEST:443/another")), "URL from a dropped row");
            assertFalse(pipeline.emit(300, article("b", "https://site.test/third")), "ID from a URL-duplicate row");
            assertFalse(pipeline.emit(400, article("c", "https://site.test/third")), "third URL observed too");
        }
    }

    @Test
    void duplicateExtendsItsSlidingWindowAndExpiresAtBoundary() throws Exception {
        try (Pipeline pipeline = new Pipeline(null, null)) {
            assertTrue(pipeline.emit(0, article("a", "https://site.test/story")));
            assertFalse(pipeline.emit(999, article("b", "https://site.test/story")));
            assertFalse(pipeline.emit(1998, article("c", "https://site.test/story")));
            assertTrue(pipeline.emit(2998, article("d", "https://site.test/story")));

            assertTrue(pipeline.emit(3000, article("no-url", null)));
            assertFalse(pipeline.emit(3999, article("no-url", null)));
            assertTrue(pipeline.emit(4999, article("no-url", null)));
        }
    }

    @Test
    void missingUrlsAndMatchingHeadlinesNeverMergeIndependentRecords() throws Exception {
        try (Pipeline pipeline = new Pipeline(null, null)) {
            assertTrue(pipeline.emit(0, article("a", "")));
            assertTrue(pipeline.emit(10, article("b", "file:///news/story")));
            assertTrue(pipeline.emit(20, article("c", "https://site.test/story?id=1")));
            assertTrue(pipeline.emit(30, article("d", "https://site.test/story?id=2")));
            assertTrue(pipeline.emit(40, article("e", "https://other.test/story?id=1")));
        }
    }

    @Test
    void checkpointRestoreReinstatesSeparateUrlAndIdTtlState() throws Exception {
        OperatorSubtaskState idState;
        OperatorSubtaskState urlState;
        try (Pipeline before = new Pipeline(null, null)) {
            assertTrue(before.emit(10, article("url-winner", "https://site.test/story")));
            assertTrue(before.emit(20, article("id-winner", null)));
            idState = before.id.snapshot(1, 30);
            urlState = before.url.snapshot(1, 30);
        }
        try (Pipeline restored = new Pipeline(idState, urlState)) {
            assertFalse(restored.emit(100, article("id-winner", "https://site.test/new")), "saved ID membership");
            assertFalse(restored.emit(101, article("different-id", "https://site.test/story")), "saved URL membership");
        }
        try (Pipeline afterDowntime = new Pipeline(idState, urlState)) {
            assertTrue(afterDowntime.emit(1020, article("id-winner", "https://site.test/story")),
                    "wall time since stored observation expires both restored keys");
        }
    }

    private static Article article(String id, String url) throws Exception {
        return article(id, url, "WB_2670_JOBS");
    }

    private static Article article(String id, String url, String theme) throws Exception {
        ObjectNode root = NormalizeRowsTest.envelope(id);
        ObjectNode columns = (ObjectNode) root.get("source_columns");
        if (url == null) {
            columns.remove("document_identifier");
        } else {
            columns.put("document_identifier", url);
        }
        columns.put("extras", "<HEADLINE>Identical headline</HEADLINE>");
        columns.put("themes", theme);
        return NormalizeRows.normalize(NormalizeRowsTest.kafkaRow(root, id), ignored -> {});
    }

    private static final class Pipeline implements AutoCloseable {
        final OneInputStreamOperatorTestHarness<Article, Article> classify =
                new OneInputStreamOperatorTestHarness<>(new StreamFlatMap<>(new WorkforceCandidates()));
        final KeyedOneInputStreamOperatorTestHarness<String, Article, Article> id =
                new KeyedOneInputStreamOperatorTestHarness<>(new KeyedProcessOperator<>(new ArticleDedup.ByRecordId(WINDOW)),
                        article -> article.recordId, Types.STRING);
        final KeyedOneInputStreamOperatorTestHarness<String, Article, Article> url =
                new KeyedOneInputStreamOperatorTestHarness<>(new KeyedProcessOperator<>(new ArticleDedup.ByUrl(WINDOW)),
                        Article::urlKey, Types.STRING);

        Pipeline(OperatorSubtaskState idState, OperatorSubtaskState urlState) throws Exception {
            id.initializeState(idState);
            url.initializeState(urlState);
            classify.open();
            id.open();
            url.open();
        }

        boolean emit(long millis, Article input) throws Exception {
            id.setStateTtlProcessingTime(millis);
            url.setStateTtlProcessingTime(millis);
            classify.processElement(new StreamRecord<>(input));
            List<Article> candidates = classify.extractOutputValues();
            classify.getOutput().clear();
            if (candidates.isEmpty()) {
                return false;
            }
            assertEquals(1, candidates.size());
            id.processElement(new StreamRecord<>(candidates.get(0)));
            List<Article> forwarded = id.extractOutputValues();
            assertEquals(1, forwarded.size(), "ID operator must observe and forward every candidate");
            id.getOutput().clear();
            url.processElement(new StreamRecord<>(forwarded.get(0)));
            List<Article> output = url.extractOutputValues();
            url.getOutput().clear();
            if (!output.isEmpty()) {
                assertEquals(List.of(input.recordId), output.stream().map(article -> article.recordId).toList());
            }
            return !output.isEmpty();
        }

        @Override
        public void close() throws Exception {
            try (classify; id; url) {
                // Close both Flink harnesses, preserving suppressed cleanup exceptions.
            }
        }
    }
}
