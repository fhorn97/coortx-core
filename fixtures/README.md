# Fixture / Demo Data

This directory contains synthetic fixture data that lets you run coortx-core in **demo mode** without granting screen recording or accessibility permissions.

## What's here

| File | Description |
|------|-------------|
| `demo_events.jsonl` | 63 event ledger entries representing a ~2-hour work session |
| `demo_sessions.jsonl` | 2 AI chat sessions (18 messages) in Kiro CLI format |
| `demo_captures.json` | 18 screen capture metadata entries (no actual images) |
| `demo_memory_packet.json` | 1 example Memory Packet with full structure |

## The scenario

A developer named Alex is working on **Aurora**, a web app built with Next.js, React, Drizzle ORM, and PostgreSQL. During this session they:

1. Debug an infinite re-render in their AuthProvider component
2. Fix a token refresh race condition
3. Design a database schema for team features (members, roles, invites)
4. Build a team invite dialog component
5. Add email notifications for invites
6. Push a PR for the feature

The session spans multiple apps (VS Code, Terminal, Safari, Firefox, Figma, Slack, Notes) across 4 virtual desktops.

## Usage

Run coortx-core with the `--demo` flag to use this fixture data instead of live capture:

```bash
coortx --demo
```

Or point to the fixtures directory directly:

```bash
coortx --data-dir ./fixtures
```

This is useful for:
- **Development** — work on coortx-core without setting up screen capture permissions
- **Testing** — deterministic data for integration tests
- **Demos** — show coortx-core features without exposing real screen content

## Data format notes

- **Timestamps** are Unix floats starting from `1721500000` (~July 20, 2024), spaced 60-120s apart
- **Events** use the standard ledger format with `source`, `event_type`, `app`, `title`, `desktop`, and optional `metadata`
- **Sessions** follow the Kiro CLI message format with `kind` (Prompt/AssistantMessage) and nested `data.content` arrays
- **Captures** reference image paths under `fixtures/frames/` — these files don't exist (metadata only)
- **Memory Packets** show the assembled output format that coortx generates from raw events

## No real data

All content is fictional. No personal information, real credentials, or actual browsing history. URLs are limited to well-known developer sites (stackoverflow.com, github.com, developer.mozilla.org).
