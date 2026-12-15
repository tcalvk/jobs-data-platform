package com.jobsdataplatform.gdelt;

import java.io.IOException;
import java.util.Map;
import java.util.Set;
import java.util.TreeSet;

import org.apache.flink.api.common.functions.OpenContext;
import org.apache.flink.api.common.functions.RichFlatMapFunction;
import org.apache.flink.metrics.Counter;
import org.apache.flink.shaded.jackson2.com.fasterxml.jackson.databind.node.ObjectNode;
import org.apache.flink.util.Collector;

final class WorkforceCandidates extends RichFlatMapFunction<Article, Article> {
    private static final Map<String, String> DIRECT = Map.ofEntries(
            Map.entry("WB_1170_JOB_CREATION_AND_JOB_OPPORTUNITIES", "hiring"),
            Map.entry("WB_1664_DIRECT_JOB_CREATION", "hiring"),
            Map.entry("WB_2085_PUBLIC_SECTOR_DOWNSIZING", "layoffs"),
            Map.entry("WB_2790_LABOR_REDUNDANCY", "layoffs"),
            Map.entry("WB_2792_COLLECTIVE_REDUNDANCY_PROCEDURES", "layoffs"),
            Map.entry("WB_2806_DISMISSAL_PROCEDURES", "layoffs"),
            Map.entry("WB_1676_EARLY_RETIREMENT", "other_workforce_change"),
            Map.entry("WB_2736_RETURNS_TO_WORK", "other_workforce_change"),
            Map.entry("ECON_PAY_CUTS", "other_workforce_change"),
            Map.entry("WB_2670_JOBS", "general_employment")
    );
    private static final Set<String> EMPLOYMENT_CONTEXT = Set.of(
            "WB_2670_JOBS", "WB_2748_EMPLOYMENT", "WB_855_LABOR_MARKETS", "WB_2747_UNEMPLOYMENT",
            "UNGP_JOB_OPPORTUNITIES_EMPLOYMENT");
    private static final Map<String, String> CONTEXTUAL = Map.of(
            "RECRUITMENT", "hiring",
            "RESIGNATION", "other_workforce_change",
            "RETIREMENT", "other_workforce_change",
            "RETIREMENTS", "other_workforce_change"
    );

    private transient Counter emitted;

    @Override
    public void open(OpenContext context) {
        emitted = getRuntimeContext().getMetricGroup().addGroup("gdelt").counter("workforce_candidates");
    }

    @Override
    public void flatMap(Article article, Collector<Article> out) throws IOException {
        Article candidate = classify(article);
        if (candidate != null) {
            emitted.inc();
            out.collect(candidate);
        }
    }

    static Article classify(Article article) throws IOException {
        boolean contextual = false;
        for (String theme : article.themes) {
            if (EMPLOYMENT_CONTEXT.contains(theme)) {
                contextual = true;
                break;
            }
        }
        Set<String> categories = new TreeSet<>();
        Set<String> matched = new TreeSet<>();
        for (String theme : article.themes) {
            String category = DIRECT.get(theme);
            if (category == null && contextual) {
                category = CONTEXTUAL.get(theme);
            }
            if (category != null) {
                matched.add(theme);
                categories.add(category);
            }
        }
        if (matched.isEmpty()) {
            return null;
        }
        // Only candidates are re-encoded; do not mutate the common normalized payload.
        ObjectNode result = (ObjectNode) NormalizeRows.JSON.readTree(article.json);
        result.put("signal_type", "gdelt_theme_candidate");
        result.put("classifier_version", 1);
        NormalizeRows.putArray(result, "matched_themes", matched);
        NormalizeRows.putArray(result, "workforce_categories", categories);
        return new Article(article.recordId, article.canonicalUrl, article.themes,
                NormalizeRows.JSON.writeValueAsBytes(result));
    }
}
