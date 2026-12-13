# Multi-stage build for the fleet-board server. The final image is a static
# binary on distroless, built for the target platform (no QEMU for cross-arch).
FROM --platform=$BUILDPLATFORM golang:1.22-alpine AS build
ARG TARGETOS=linux
ARG TARGETARCH=arm64
WORKDIR /src
COPY go.mod ./
COPY . .
RUN CGO_ENABLED=0 GOOS=${TARGETOS} GOARCH=${TARGETARCH} \
    go build -trimpath -ldflags="-s -w -X main.version=container" \
    -o /out/fleet-board ./cmd/fleet-board

FROM --platform=$TARGETPLATFORM gcr.io/distroless/static-debian12:nonroot
COPY --from=build /out/fleet-board /fleet-board
USER nonroot:nonroot
EXPOSE 8080
ENTRYPOINT ["/fleet-board"]
