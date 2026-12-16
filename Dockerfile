# Stage 1: Build MuPDF 1.28.2 from source (pinned + checksum verified)
FROM alpine:3.21@sha256:48b0309ca019d89d40f670aa1bc06e426dc0931948452e8491e3d65087abc07d AS mupdf-builder

RUN apk add --no-cache build-base curl

ARG MUPDF_VERSION=1.28.2
ARG MUPDF_SHA256=44075a84e329db55b9bef5f342a70fd26d69e48ad1d33cb89d9664581c641156

RUN curl -fsSL "https://mupdf.com/downloads/archive/mupdf-${MUPDF_VERSION}-source.tar.gz" -o /tmp/mupdf.tar.gz && \
    echo "${MUPDF_SHA256}  /tmp/mupdf.tar.gz" | sha256sum -c && \
    tar xzf /tmp/mupdf.tar.gz -C /tmp && \
    rm /tmp/mupdf.tar.gz

RUN cd /tmp/mupdf-${MUPDF_VERSION}-source && \
    make HAVE_X11=no HAVE_GLUT=no HAVE_CURL=no build=release libs -j$(nproc) && \
    make HAVE_X11=no HAVE_GLUT=no HAVE_CURL=no build=release prefix=/usr/local install

# Stage 2: Build Go binaries (router + parser linked against MuPDF)
FROM golang:1.27.5-alpine@sha256:5f45016684b61f62471a0fb44e9f5db16a4583df2cd2897c8e601123415c124d AS go-builder

RUN apk add --no-cache gcc musl-dev

COPY --from=mupdf-builder /usr/local/lib/libmupdf*.a /usr/local/lib/
COPY --from=mupdf-builder /usr/local/include/mupdf/ /usr/local/include/mupdf/

WORKDIR /app
COPY go.mod go.sum ./
ENV GOTOOLCHAIN=local
RUN go mod download && go mod verify

COPY internal/ ./internal/
COPY cmd/ ./cmd/
RUN CGO_ENABLED=0 go build -mod=readonly -trimpath -buildvcs=false -o /app/bin/router -ldflags="-s -w -buildid=" ./cmd/router && \
    CGO_ENABLED=0 go build -mod=readonly -trimpath -buildvcs=false -o /app/bin/parserd -ldflags="-s -w -buildid=" ./cmd/parserd && \
    CGO_ENABLED=0 go build -mod=readonly -trimpath -buildvcs=false -o /app/bin/sandbox-exec -ldflags="-s -w -buildid=" ./cmd/sandbox-exec && \
    CGO_ENABLED=0 go build -mod=readonly -trimpath -buildvcs=false -o /app/bin/healthcheck -ldflags="-s -w -buildid=" ./cmd/healthcheck
RUN CGO_ENABLED=1 go build -mod=readonly -trimpath -buildvcs=false -o /app/bin/pdfparser -ldflags="-s -w -buildid=" ./cmd/pdfparser && \
	chmod 0500 /app/bin/pdfparser /app/bin/parserd /app/bin/sandbox-exec

# Document parser tests on the runtime's Python and locked libraries. Only
# `docker build --target sidecar-test .` builds this stage.
FROM python:3.12.16-alpine@sha256:c5ba3deef00c7758561a0f03c26f44f10589263d40e732b8748e0d1f38f6dd89 AS sidecar-test
COPY sidecar/requirements.lock sidecar/requirements-test.lock /tmp/
RUN python -m pip install --no-cache-dir --only-binary=:all: --require-hashes \
	-r /tmp/requirements.lock -r /tmp/requirements-test.lock
COPY sidecar/ /src/
RUN python -B -m unittest discover -s /src -v

# Stage 3: Runtime. The same immutable image runs either the secret-bearing
# router or the networkless parser broker, selected by the deployment command.
FROM python:3.12.16-alpine@sha256:c5ba3deef00c7758561a0f03c26f44f10589263d40e732b8748e0d1f38f6dd89
# Security fixes the pinned python image does not ship yet: busybox
# (CVE-2026-140044), Kerberos (CVE-2026-107364 and others) and zlib
# (CVE-2026-4738). Drop each pin once the base image includes that version.
RUN apk add --no-cache --upgrade \
    busybox=1.37.0-r34 busybox-binsh=1.37.0-r34 ssl_client=1.37.0-r34 \
    krb5-libs=1.22.4-r0 sqlite-libs=3.54.1-r1 zlib=1.4-r0
RUN addgroup -S -g 65532 app && \
    adduser -S -D -H -u 65532 -G app app && \
    install -d -o app -g app -m 0750 /run/docparser

COPY sidecar/requirements.lock /tmp/requirements.lock
# The parser imports each format's library only when a file of that format
# arrives, so a missing package would otherwise pass health checks and fail
# uploads instead of the build.
RUN python -m pip install --no-cache-dir --only-binary=:all: --require-hashes -r /tmp/requirements.lock && \
	python -B -c "import bs4, docx, lxml, openpyxl, PIL, pptx, striprtf, xlrd" && \
	python -m pip uninstall --yes pip && \
    rm /tmp/requirements.lock

COPY --from=go-builder /app/bin/router /usr/local/bin/router
COPY --chown=65532:65532 --from=go-builder /app/bin/pdfparser /usr/local/bin/pdfparser
COPY --chown=65532:65532 --from=go-builder /app/bin/parserd /usr/local/bin/parserd
COPY --chown=65532:65532 --from=go-builder /app/bin/sandbox-exec /usr/local/bin/sandbox-exec
COPY --from=go-builder /app/bin/healthcheck /usr/local/bin/healthcheck
COPY --chown=65532:65532 sidecar/app.py /app/docparser.py

# The router's UID can connect to the broker but cannot read or execute parser
# code from the shared image. The parser UID owns these immutable files.
RUN chown 65532:65532 /usr/local/bin/python3.12 && \
	chmod 0500 /usr/local/bin/python3.12 && \
	chmod 0400 /app/docparser.py

EXPOSE 5000

# The default command is the secret-bearing router. The parser deployment
# explicitly overrides this with its distinct owner UID.
USER 65533:65532

CMD ["/usr/local/bin/router"]
