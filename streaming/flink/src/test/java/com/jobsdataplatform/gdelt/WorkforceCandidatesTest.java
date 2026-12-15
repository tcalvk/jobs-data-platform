package com.jobsdataplatform.gdelt;

import static org.junit.jupiter.api.Assertions.*;

import org.apache.flink.shaded.jackson2.com.fasterxml.jackson.databind.JsonNode;
import org.apache.flink.shaded.jackson2.com.fasterxml.jackson.databind.node.ObjectNode;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.CsvSource;
import org.junit.jupiter.params.provider.ValueSource;

final class WorkforceCandidatesTest {
    @ParameterizedTest(name = "{0}: {1}")
    @CsvSource({
        "job creation coverage, WB_1170_JOB_CREATION_AND_JOB_OPPORTUNITIES, hiring",
        "collective redundancies, WB_2792_COLLECTIVE_REDUNDANCY_PROCEDURES, layoffs",
        "public sector downsizing, WB_2085_PUBLIC_SECTOR_DOWNSIZING, layoffs",
        "return to work coverage, WB_2736_RETURNS_TO_WORK, other_workforce_change",
        "pay cut coverage, ECON_PAY_CUTS, other_workforce_change",
        "broad jobs coverage, WB_2670_JOBS, general_employment"
    })
    void officialThemeIsACandidateNotAVerifiedEvent(String label, String theme, String category) throws Exception {
        Article candidate = WorkforceCandidates.classify(article("", theme + ",19", null));
        assertNotNull(candidate, label);
        JsonNode json = NormalizeRows.JSON.readTree(candidate.json);
        assertEquals("id", json.get("record_id").textValue());
        assertEquals("gdelt_theme_candidate", json.get("signal_type").textValue());
        assertEquals(1, json.get("classifier_version").intValue());
        assertEquals(theme, json.get("matched_themes").get(0).textValue());
        assertEquals(category, json.get("workforce_categories").get(0).textValue());
    }

    @ParameterizedTest
    @ValueSource(strings = {
        "TAX_FNCACT;TAX_FNCACT_WORKERS;TAX_FNCACT_MANAGER",
        "RECRUITMENT;MILITARY", "RESIGNATION;ELECTION", "UNEMPLOYMENT", "WB_2670_JOBS_DIAGNOSTICS",
        "ECON_DEBT;WB_454_DEBT_RESTRUCTURING", "ECON_LAYOFFS"
    })
    void unrelatedBroadOrInventedThemeDoesNotSignal(String themes) throws Exception {
        assertNull(WorkforceCandidates.classify(article(themes, "", "Layoffs at example corp")));
    }

    @Test
    void employmentContextQualifiesRecruitmentAndPreservesAllLabels() throws Exception {
        Article source = article("RECRUITMENT;WB_2670_JOBS", "WB_2790_LABOR_REDUNDANCY,4", "Example news");
        Article candidate = WorkforceCandidates.classify(source);
        JsonNode workforce = NormalizeRows.JSON.readTree(candidate.json);
        assertEquals("[\"general_employment\",\"hiring\",\"layoffs\"]", workforce.get("workforce_categories").toString());
        assertEquals("[\"RECRUITMENT\",\"WB_2670_JOBS\",\"WB_2790_LABOR_REDUNDANCY\"]", workforce.get("matched_themes").toString());
        assertFalse(NormalizeRows.JSON.readTree(source.json).has("workforce_categories"));
    }

    private static Article article(String themes, String v2Themes, String headline) throws Exception {
        ObjectNode root = NormalizeRowsTest.envelope("id");
        ObjectNode columns = (ObjectNode) root.get("source_columns");
        columns.put("themes", themes);
        columns.put("v2_themes", v2Themes);
        if (headline != null) {
            columns.put("extras", "<HEADLINE>" + headline + "</HEADLINE>");
        }
        return NormalizeRows.normalize(NormalizeRowsTest.kafkaRow(root, "id"), ignored -> {});
    }
}
