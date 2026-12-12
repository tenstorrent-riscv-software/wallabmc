# Static Web Resources

This directory contains static assets served by the WallaBMC web interface.

**index.html** and **script.js** – the web UI, one page and its script. Each
is gzipped into the firmware and served on its own, and each must stay
under 16 KiB compressed: a larger static resource trips Zephyr's HTTP/2
server (`src/web.c` checks at build time). Nothing else keeps the two
apart, so a change can touch either.

**logo.png** – WallaBMC logo. See the repository root `LICENSE-DOCS` file for details.
