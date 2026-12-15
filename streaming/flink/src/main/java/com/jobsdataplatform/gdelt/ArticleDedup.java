package com.jobsdataplatform.gdelt;

import java.time.Duration;

import org.apache.flink.api.common.functions.OpenContext;
import org.apache.flink.api.common.state.StateTtlConfig;
import org.apache.flink.api.common.state.ValueState;
import org.apache.flink.api.common.state.ValueStateDescriptor;
import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.metrics.Counter;
import org.apache.flink.metrics.MetricGroup;
import org.apache.flink.streaming.api.functions.KeyedProcessFunction;
import org.apache.flink.util.Collector;

final class ArticleDedup {
    private ArticleDedup() {}

    abstract static class Observe extends KeyedProcessFunction<String, Article, Article> {
        private final Duration window;
        private final String stateName;
        private transient ValueState<Boolean> seen;

        Observe(Duration window, String stateName) {
            this.window = window;
            this.stateName = stateName;
        }

        @Override
        public void open(OpenContext context) throws Exception {
            ValueStateDescriptor<Boolean> descriptor = new ValueStateDescriptor<>(stateName, Types.BOOLEAN);
            descriptor.enableTimeToLive(StateTtlConfig.newBuilder(window)
                    .setUpdateType(StateTtlConfig.UpdateType.OnCreateAndWrite)
                    .setStateVisibility(StateTtlConfig.StateVisibility.NeverReturnExpired)
                    .cleanupIncrementally(32, true)
                    .cleanupFullSnapshot()
                    .build());
            seen = getRuntimeContext().getState(descriptor);
        }

        protected boolean observe() throws Exception {
            boolean duplicate = seen.value() != null;
            // Every observation renews the sliding processing-time window, even if dropped.
            seen.update(true);
            return duplicate;
        }

        protected MetricGroup metrics() {
            return getRuntimeContext().getMetricGroup().addGroup("gdelt");
        }
    }

    static final class ByRecordId extends Observe {
        private transient Counter repeated;

        ByRecordId(Duration window) {
            super(window, "record-id-seen-v1");
        }

        @Override
        public void open(OpenContext context) throws Exception {
            super.open(context);
            repeated = metrics().counter("repeated_record_id");
        }

        @Override
        public void processElement(Article article, Context context, Collector<Article> out) throws Exception {
            if (observe()) {
                repeated.inc();
                // Only the workforce branch needs the repeat flag. Don't mutate the shared row.
                article = new Article(article.recordId, article.canonicalUrl, article.themes, article.json);
                article.duplicateRecordId = true;
            }
            // Never skip URL observation just because this record ID repeated.
            out.collect(article);
        }
    }

    static final class ByUrl extends Observe {
        private transient Counter repeated;
        private transient Counter dropped;
        private transient Counter emitted;

        ByUrl(Duration window) {
            super(window, "canonical-url-seen-v1");
        }

        @Override
        public void open(OpenContext context) throws Exception {
            super.open(context);
            MetricGroup metrics = metrics();
            repeated = metrics.counter("repeated_canonical_url");
            dropped = metrics.counter("workforce_branch_duplicates_dropped");
            emitted = metrics.counter("workforce_emitted");
        }

        @Override
        public void processElement(Article article, Context context, Collector<Article> out) throws Exception {
            boolean duplicateUrl = article.canonicalUrl != null && observe();
            if (duplicateUrl) {
                repeated.inc();
            }
            if (article.duplicateRecordId || duplicateUrl) {
                dropped.inc();
                return;
            }
            emitted.inc();
            out.collect(article);
        }
    }
}
