package com.jobsdataplatform.gdelt;

import java.io.IOException;
import java.net.URI;
import java.net.URISyntaxException;
import java.nio.ByteBuffer;
import java.nio.charset.CharacterCodingException;
import java.nio.charset.StandardCharsets;
import java.time.LocalDateTime;
import java.time.OffsetDateTime;
import java.time.ZoneOffset;
import java.time.format.DateTimeFormatter;
import java.time.format.DateTimeParseException;
import java.time.format.ResolverStyle;
import java.util.EnumMap;
import java.util.Locale;
import java.util.Set;
import java.util.TreeSet;
import java.util.function.Consumer;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

import org.apache.flink.api.common.functions.OpenContext;
import org.apache.flink.api.common.functions.RichFlatMapFunction;
import org.apache.flink.metrics.Counter;
import org.apache.flink.metrics.MetricGroup;
import org.apache.flink.shaded.jackson2.com.fasterxml.jackson.core.JsonParser;
import org.apache.flink.shaded.jackson2.com.fasterxml.jackson.databind.DeserializationFeature;
import org.apache.flink.shaded.jackson2.com.fasterxml.jackson.databind.JsonNode;
import org.apache.flink.shaded.jackson2.com.fasterxml.jackson.databind.ObjectMapper;
import org.apache.flink.shaded.jackson2.com.fasterxml.jackson.databind.node.ArrayNode;
import org.apache.flink.shaded.jackson2.com.fasterxml.jackson.databind.node.ObjectNode;
import org.apache.flink.util.Collector;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

final class NormalizeRows extends RichFlatMapFunction<KafkaRow, Article> {
    static final ObjectMapper JSON = new ObjectMapper()
            .enable(DeserializationFeature.FAIL_ON_TRAILING_TOKENS)
            .enable(JsonParser.Feature.STRICT_DUPLICATE_DETECTION);
    private static final Logger LOG = LoggerFactory.getLogger(NormalizeRows.class);
    private static final DateTimeFormatter GKG_DATE = DateTimeFormatter.ofPattern("uuuuMMddHHmmss", Locale.ROOT)
            .withResolverStyle(ResolverStyle.STRICT);
    private static final Pattern ASCII_TIMESTAMP = Pattern.compile("[0-9]{14}");
    private static final Pattern MENTION_OFFSET = Pattern.compile("[0-9]+");
    private static final Pattern PAGE_TITLE = Pattern.compile("<PAGE_TITLE>([^<>]*)</PAGE_TITLE>");
    private static final Pattern HEADLINE = Pattern.compile("<HEADLINE>([^<>]*)</HEADLINE>");
    private static final Pattern XML_ENTITY = Pattern.compile("&(amp|lt|gt|quot|apos|#[0-9]{1,7}|#x[0-9a-fA-F]{1,6});");
    // Leave room for the key, Kafka protocol overhead, and the workforce annotation.
    static final int MAX_NORMALIZED_BYTES = 15 * 1024 * 1024;
    private static final int MAX_KEY_CHARS = 512;
    private static final int MAX_URL_CHARS = 8192;

    private transient EnumMap<Problem, Counter> counters;
    private transient Counter received;
    private transient Counter normalized;

    enum Problem {
        INVALID_SIZE, INVALID_UTF8, INVALID_JSON, INVALID_ENVELOPE, UNSUPPORTED_CONTRACT,
        INVALID_SOURCE_COLUMNS, MISSING_RECORD_ID, INVALID_KEY, OUTPUT_TOO_LARGE,
        INVALID_GKG_DATE, INVALID_BATCH_TIMESTAMP, MISSING_URL, INVALID_URL
    }

    @Override
    public void open(OpenContext context) {
        MetricGroup metrics = getRuntimeContext().getMetricGroup().addGroup("gdelt");
        counters = new EnumMap<>(Problem.class);
        for (Problem problem : Problem.values()) {
            counters.put(problem, metrics.counter(problem.name().toLowerCase(Locale.ROOT)));
        }
        received = metrics.counter("received");
        normalized = metrics.counter("normalized_emitted");
    }

    @Override
    public void flatMap(KafkaRow row, Collector<Article> out) {
        received.inc();
        try {
            Article article = normalize(row, problem -> observe(problem, row));
            out.collect(article);
            normalized.inc();
        } catch (Rejected rejected) {
            observe(rejected.problem, row);
        }
    }

    private void observe(Problem problem, KafkaRow row) {
        Counter count = counters.get(problem);
        count.inc();
        if (count.getCount() <= 3 || count.getCount() % 1000 == 0) {
            LOG.warn("GDELT {} at {} partition {} offset {}; count in this subtask attempt: {}",
                    problem, row.topic, row.partition, row.offset, count.getCount());
        }
    }

    static Article normalize(KafkaRow row, Consumer<Problem> report) throws Rejected {
        if (row.value == null || row.value.length == 0 || row.value.length > GdeltStreamingJob.KAFKA_MAX_BYTES) {
            throw new Rejected(Problem.INVALID_SIZE);
        }
        String utf8;
        try {
            utf8 = StandardCharsets.UTF_8.newDecoder().decode(ByteBuffer.wrap(row.value)).toString();
        } catch (CharacterCodingException invalid) {
            throw new Rejected(Problem.INVALID_UTF8);
        }
        JsonNode envelope;
        try {
            envelope = JSON.readTree(utf8);
        } catch (IOException invalid) {
            throw new Rejected(Problem.INVALID_JSON);
        }
        if (envelope == null || !envelope.isObject()) {
            throw new Rejected(Problem.INVALID_ENVELOPE);
        }
        JsonNode version = envelope.path("contract_version");
        if (!version.isIntegralNumber() || !version.canConvertToInt() || version.intValue() != 1) {
            throw new Rejected(Problem.UNSUPPORTED_CONTRACT);
        }
        String batchId = text(envelope, "batch_id");
        if (batchId == null || batchId.length() > MAX_KEY_CHARS) {
            throw new Rejected(Problem.INVALID_ENVELOPE);
        }
        JsonNode columns = envelope.path("source_columns");
        if (!columns.isObject()) {
            throw new Rejected(Problem.INVALID_SOURCE_COLUMNS);
        }
        for (JsonNode field : columns) {
            if (!field.isTextual()) {
                throw new Rejected(Problem.INVALID_SOURCE_COLUMNS);
            }
        }
        String id = text(columns, "gkg_record_id");
        if (id == null || id.length() > MAX_KEY_CHARS) {
            throw new Rejected(Problem.MISSING_RECORD_ID);
        }
        try {
            if (row.key == null || row.key.length > MAX_KEY_CHARS * 4
                    || !id.equals(StandardCharsets.UTF_8.newDecoder().decode(ByteBuffer.wrap(row.key)).toString())) {
                throw new Rejected(Problem.INVALID_KEY);
            }
        } catch (CharacterCodingException invalid) {
            throw new Rejected(Problem.INVALID_KEY);
        }

        String batchRaw = text(envelope, "batch_timestamp_utc");
        String batchTime = parseBatchTimestamp(batchRaw);
        String dateRaw = text(columns, "date");
        String gkgTime = parseGkgDate(dateRaw);
        String urlRaw = text(columns, "document_identifier");
        String url = canonicalUrl(urlRaw);
        if (batchTime == null) {
            report.accept(Problem.INVALID_BATCH_TIMESTAMP);
        }
        if (gkgTime == null) {
            report.accept(Problem.INVALID_GKG_DATE);
        }
        if (url == null) {
            report.accept(urlRaw == null ? Problem.MISSING_URL : Problem.INVALID_URL);
        }

        Set<String> themes = new TreeSet<>();
        addTerms(themes, text(columns, "themes"), false, true);
        addTerms(themes, text(columns, "v2_themes"), true, true);
        Set<String> organizations = new TreeSet<>();
        addTerms(organizations, text(columns, "organizations"), false, false);
        addTerms(organizations, text(columns, "v2_organizations"), true, false);

        ObjectNode normalized = JSON.createObjectNode();
        normalized.put("schema_version", 1);
        normalized.put("contract_version", 1);
        normalized.put("record_id", id);
        normalized.put("batch_id", batchId);
        normalized.put("batch_timestamp_utc", batchTime);
        normalized.put("batch_timestamp_raw", batchRaw);
        normalized.put("gkg_timestamp_utc", gkgTime);
        normalized.put("gkg_date_raw", dateRaw);
        normalized.put("source_common_name", text(columns, "source_common_name"));
        normalized.put("source_collection_identifier", text(columns, "source_collection_identifier"));
        normalized.put("document_identifier", urlRaw);
        normalized.put("canonical_url", url);
        normalized.put("headline", extractHeadline(text(columns, "extras")));
        putArray(normalized, "themes", themes);
        putArray(normalized, "organizations", organizations);
        normalized.put("tone_raw", text(columns, "v2_tone"));
        ObjectNode provenance = normalized.putObject("bronze_kafka");
        provenance.put("topic", row.topic);
        provenance.put("partition", row.partition);
        provenance.put("offset", row.offset);
        byte[] json;
        try {
            json = JSON.writeValueAsBytes(normalized);
        } catch (IOException invalid) {
            throw new Rejected(Problem.INVALID_JSON);
        }
        if (json.length > MAX_NORMALIZED_BYTES) {
            throw new Rejected(Problem.OUTPUT_TOO_LARGE);
        }
        return new Article(id, url, themes.toArray(String[]::new), json);
    }

    static void putArray(ObjectNode node, String field, Iterable<String> terms) {
        ArrayNode array = node.putArray(field);
        terms.forEach(array::add);
    }

    private static String text(JsonNode parent, String name) {
        JsonNode value = parent.path(name);
        return value.isTextual() && !value.textValue().isBlank() ? value.textValue() : null;
    }

    private static String parseBatchTimestamp(String value) {
        if (value == null) {
            return null;
        }
        try {
            OffsetDateTime date = OffsetDateTime.parse(value);
            return date.getYear() > 0 && date.getOffset().equals(ZoneOffset.UTC) ? date.toInstant().toString() : null;
        } catch (DateTimeParseException invalid) {
            return null;
        }
    }

    private static String parseGkgDate(String value) {
        if (value == null || !ASCII_TIMESTAMP.matcher(value).matches()) {
            return null;
        }
        try {
            LocalDateTime date = LocalDateTime.parse(value, GKG_DATE);
            return date.getYear() > 0 ? date.toInstant(ZoneOffset.UTC).toString() : null;
        } catch (DateTimeParseException invalid) {
            return null;
        }
    }

    static String canonicalUrl(String raw) {
        if (raw == null || raw.length() > MAX_URL_CHARS || raw.isBlank()) {
            return null;
        }
        try {
            URI uri = new URI(raw.strip());
            String scheme = uri.getScheme();
            String host = uri.getHost();
            int port = uri.getPort();
            if (scheme == null || host == null || host.indexOf('%') >= 0 || uri.getRawUserInfo() != null || port > 65535) {
                return null;
            }
            scheme = scheme.toLowerCase(Locale.ROOT);
            if (!scheme.equals("http") && !scheme.equals("https")) {
                return null;
            }
            boolean defaultPort = port == -1 || port == (scheme.equals("http") ? 80 : 443);
            String path = uri.getRawPath();
            return scheme + "://" + host.toLowerCase(Locale.ROOT) + (defaultPort ? "" : ":" + port)
                    + (path.isEmpty() ? "/" : path)
                    + (uri.getRawQuery() == null ? "" : "?" + uri.getRawQuery())
                    + (uri.getRawFragment() == null ? "" : "#" + uri.getRawFragment());
        } catch (URISyntaxException invalid) {
            return null;
        }
    }

    private static void addTerms(Set<String> target, String field, boolean positioned, boolean upperCase) {
        if (field == null) {
            return;
        }
        int start = 0;
        while (start < field.length()) {
            int end = field.indexOf(';', start);
            end = end < 0 ? field.length() : end;
            String term = field.substring(start, end).strip();
            start = end + 1;
            if (positioned) {
                int comma = term.lastIndexOf(',');
                if (comma < 0 || !MENTION_OFFSET.matcher(term.substring(comma + 1).strip()).matches()) {
                    continue;
                }
                term = term.substring(0, comma).strip();
            }
            if (!term.isEmpty()) {
                target.add(upperCase ? term.toUpperCase(Locale.ROOT) : term);
            }
        }
    }

    private static String extractHeadline(String extras) {
        if (extras == null) {
            return null;
        }
        Matcher title = PAGE_TITLE.matcher(extras);
        if (!title.find()) {
            title = HEADLINE.matcher(extras);
            if (!title.find()) {
                return null;
            }
        }
        String headline = XML_ENTITY.matcher(title.group(1)).replaceAll(match -> {
            String entity = match.group(1);
            String replacement = switch (entity) {
                case "amp" -> "&";
                case "lt" -> "<";
                case "gt" -> ">";
                case "quot" -> "\"";
                case "apos" -> "'";
                default -> decodeNumericEntity(entity, match.group());
            };
            return Matcher.quoteReplacement(replacement);
        }).strip();
        return headline.isEmpty() ? null : headline;
    }

    private static String decodeNumericEntity(String entity, String fallback) {
        int value = entity.startsWith("#x") ? Integer.parseInt(entity.substring(2), 16)
                : Integer.parseInt(entity.substring(1));
        return Character.isValidCodePoint(value) && !(value >= 0xd800 && value <= 0xdfff)
                && !Character.isISOControl(value) ? Character.toString(value) : fallback;
    }

    static final class Rejected extends Exception {
        final Problem problem;

        Rejected(Problem problem) {
            this.problem = problem;
        }
    }
}
