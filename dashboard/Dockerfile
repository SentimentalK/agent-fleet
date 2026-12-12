# Multi-stage build for the fleet-board server. The final image is a static
# ARM64 binary on distroless, matching the target cluster's arm64 node.
FROM golang:1.22-alpine AS build
WORKDIR /src
COPY go.mod ./
COPY . .
RUN CGO_ENABLED=0 GOOS=linux GOARCH=arm64 \
    go build -trimpath -ldflags="-s -w -X main.version=container" \
    -o /out/fleet-board ./cmd/fleet-board

FROM gcr.io/distroless/static-debian12:nonroot
COPY --from=build /out/fleet-board /fleet-board
USER nonroot:nonroot
EXPOSE 8080
ENTRYPOINT ["/fleet-board"]
