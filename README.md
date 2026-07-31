# Coortx Core

<p align="center">
  <img src="assets/logo.png" alt="Coortx" width="480" />
</p>

<p align="center">
  <strong>Your computer is your working memory. Coortx makes it searchable.</strong>
</p>

<p align="center">
  <a href="https://coortx.ai">Website</a> ·
  <a href="#quickstart">Quickstart</a> ·
  <a href="#architecture">Architecture</a> ·
  <a href="#api">API</a> ·
  <a href="#contributing">Contributing</a>
</p>

---

Coortx Core is a local-first context capture and memory engine for AI-native work. It records and indexes windows, screen frames, browser context, AI sessions, terminal activity, and other digital-work events.

Use it to:

- **Search** what you saw
- **Rewind** through your work visually
- **Recover** what was open around a moment
- **Package** portable Memory Packets with full context
- **Give local agents** context about your work

## Quickstart

```bash
git clone https://github.com/coortx/coortx-core
cd coortx-core
cp .env.example .env
./scripts/install.sh
./scripts/start.sh
```

Or try demo mode without granting any permissions:

```bash
./scripts/demo.sh
```

## Architecture

```
Capture → Event Ledger → Index → Search → Rewind → Memory Packet
```

**Capture adapters** collect events from your system:
- Active window/app metadata
- Screen frames at configurable intervals
- AI chat session imports (Kiro CLI, Claude Code, ChatGPT exports)
- Browser URLs and tab events
- Terminal command history

**Event Ledger** stores everything locally in SQLite — one append-only timeline.

**Index** builds full-text search (FTS5), OCR text extraction, and semantic similarity over your captured data.

**Search** finds moments by keyword, app, time range, or semantic query.

**Rewind** renders a visual timeline you can scrub through — filtered by project, app, or desktop.

**Memory Packets** bundle a time range with its surrounding context (screenshots, AI sessions, terminal commands, browser pages) into a portable, shareable unit.

## What's Captured

| Source | Data | Storage |
|--------|------|---------|
| Windows | App name, title, desktop, position | SQLite events |
| Screen | Frames at configurable interval | PNG + OCR text |
| AI Sessions | Full conversation transcripts | JSONL imports |
| Browser | Active URL, tab switches | SQLite events |
| Terminal | Commands + working directory | SQLite events |
| Voice | Ambient transcription (optional) | Text segments |

All data stays on your machine. Nothing leaves without your explicit action.

## Privacy Model

- **Local-only by default** — no cloud, no accounts, no telemetry
- **You own your data** — plain files and SQLite databases you can inspect, export, or delete
- **Configurable capture** — disable any source, set intervals, exclude apps
- **Delete everything** — `coortx purge` removes all captured data permanently
- **Inspect raw data** — browse your event ledger directly at any time

## API

```
GET  /api/events          # Query the event ledger
GET  /api/search?q=       # Full-text and semantic search
GET  /api/rewind          # Timeline frames with filters
GET  /api/context/:id     # Full context around a moment
POST /api/packets         # Create a Memory Packet
```

## Project Structure

```
coortx-core/
├── capture/              # Source adapters (window, screen, browser, terminal, ai)
├── index/                # FTS5, OCR, semantic indexing
├── search/               # Query engine and ranking
├── rewind/               # Timeline viewer and frame serving
├── packets/              # Memory Packet creation and export
├── api/                  # Local HTTP API server
├── storage/              # SQLite schema, migrations, data layer
├── connectors/           # Plugin SDK for custom sources
├── fixtures/             # Demo data for testing without real captures
├── scripts/              # install.sh, start.sh, demo.sh
├── tests/                # Test suite
├── docs/                 # Architecture, privacy model, connector guide
└── .env.example          # Configuration template
```

## Demo Mode

Run Coortx Core with synthetic data to explore the interface without granting screen recording or accessibility permissions:

```bash
./scripts/demo.sh
```

This loads fixture data representing a fictional work session and exposes the full API and Rewind UI.

## Coortx App

Coortx Core is the open-source infrastructure layer. The commercial **Coortx App** adds:

- Polished cognitive cockpit UI
- Workspace Rescue — safely close and recover window groups
- Thinking River — visual branching timeline of your thought process
- Cognitive state detection and adaptive suggestions
- Memory Packets with AI-generated summaries
- Cloud sync and collaboration features

[Join the Coortx App beta →](https://coortx.ai)

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for guidelines.

Good first issues are tagged `good-first-issue`. Areas where help is especially welcome:

- **Connectors** — Linux window managers, additional browsers, IDE integrations
- **Platform support** — Linux and Windows adapters
- **Search** — relevance tuning, query syntax
- **Accessibility** — screen reader support, keyboard navigation
- **Documentation** — tutorials, guides, translations

## License

Apache 2.0 — see [LICENSE](LICENSE).

The Coortx name and logo are trademarks — see [TRADEMARKS.md](TRADEMARKS.md).
