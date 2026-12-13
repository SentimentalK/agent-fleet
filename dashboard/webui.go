// Package dashboard exposes the embedded, zero-build SPA assets.
package dashboard

import "embed"

// WebFS holds the static UI shipped inside the binary.
//
//go:embed web/index.html web/login.html web/styles.css web/markdown.js web/app.js
var WebFS embed.FS
