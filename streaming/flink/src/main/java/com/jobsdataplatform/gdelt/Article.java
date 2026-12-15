package com.jobsdataplatform.gdelt;

/** Flink POJO for the dedup shuffles; keyed state stores only per-key presence and TTL. */
public class Article {
    public String recordId;
    public String canonicalUrl;
    public String[] themes;
    public byte[] json;
    public boolean duplicateRecordId;

    public Article() {}

    Article(String recordId, String canonicalUrl, String[] themes, byte[] json) {
        this.recordId = recordId;
        this.canonicalUrl = canonicalUrl;
        this.themes = themes;
        this.json = json;
    }

    String urlKey() {
        // No shared null key, and no URL state is written for this fallback path.
        return canonicalUrl == null ? "id:" + recordId : "url:" + canonicalUrl;
    }
}
