// Command tgdigest is the single static binary: a thin wrapper around cli.Main so every exit
// code and narration decision stays in the testable internal package. Build with CGO_ENABLED=0;
// release builds stamp the version via -ldflags "-X tgdigest/internal/cli.Version=<ver>".
package main

import (
	"os"

	"tgdigest/internal/cli"
)

func main() {
	os.Exit(cli.Main(os.Args[1:]))
}
