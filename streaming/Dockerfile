FROM flink:1.20.3-scala_2.12-java17@sha256:6a2b771c073b523e43d72b46e338ce6cef25e969965444f6afe1b0bb15fa9772

# Docker copies these directories and permissions into the new named volume.
RUN install -d -o flink -g flink /opt/flink/usrlib /opt/flink/pilot-state \
    /opt/flink/pilot-state/checkpoints /opt/flink/pilot-state/savepoints
COPY --chown=flink:flink flink/target/gdelt-streaming.jar /opt/flink/usrlib/gdelt-streaming.jar
COPY --chmod=0555 docker/flink-entrypoint.sh /opt/flink/bin/gdelt-entrypoint.sh

ENTRYPOINT ["/opt/flink/bin/gdelt-entrypoint.sh"]
