# Both base images are pinned by digest so a rebuild cannot pick up a changed tag;
# the tag stays in the reference so the digest remains readable and Dependabot's
# docker ecosystem can move the two together. The Flink tag must match
# flink.version in pom.xml.
# maven:3.9-eclipse-temurin-17
FROM maven:3.10.0-eclipse-temurin-27@sha256:a83dca2f65c72ace081f55a63231adbd6d88741caa4fdc68f7d5c9e450d1070c AS build
WORKDIR /build
COPY pom.xml .
COPY src src
RUN mvn --batch-mode --no-transfer-progress package

# flink:1.20.5-scala_2.12-java17
FROM flink:1.20.5-scala_2.12-java17@sha256:b5f45470f4fb459b074e9da0ffe6ccf1f6b653d99b315a7b74563ceb5c2df2b8
COPY --from=build /build/target/forge-sql-runner.jar /opt/flink/usrlib/forge-sql-runner.jar
COPY --from=build /build/target/dependency/*.jar /opt/flink/lib/
RUN mkdir -p /opt/flink/plugins/s3-fs-hadoop && \
    cp /opt/flink/opt/flink-s3-fs-hadoop-*.jar /opt/flink/plugins/s3-fs-hadoop/
