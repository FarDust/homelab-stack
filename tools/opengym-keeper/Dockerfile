# openGym's API at a fixed digest, plus restic and the keeper as the first process.
# Upgrade procedure and reasons: docs/adr/opengym_stack_adr.md
FROM rust:1.94.0-alpine@sha256:ff0adc35894eb79586ce752a1b5a9eadc88b938c56d8f2b4b537b6258ff3fa10 AS build
WORKDIR /src
ARG CARGO_BUILD_JOBS=2
COPY Cargo.toml Cargo.lock ./
COPY src ./src
RUN cargo build --locked --release

FROM restic/restic:0.20.0@sha256:93999df80d4ac6cb148e82d2ef1fe6a81996f17ff535e772723538211b31555a AS restic

FROM ghcr.io/duartesantos8/opengym-api:1.4.7@sha256:a3ce0f7d77d6b7f5a4bc4388b366094621eb22ada1c0c49b8611af750fe89fb7
COPY --from=restic /usr/bin/restic /usr/local/bin/restic
COPY --from=build /src/target/release/opengym-keeper /usr/local/bin/opengym-keeper
# A new named volume takes over this ownership.
RUN mkdir -p /state/data /state/guard /state/stage && chown -R 1000:1000 /state
USER 1000:1000
HEALTHCHECK NONE
ENTRYPOINT ["/usr/local/bin/opengym-keeper"]
CMD ["run"]
