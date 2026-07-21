# Contributing to Coortx Core

Thanks for your interest in contributing. This document covers the basics.

## Getting Started

1. Fork the repository
2. Clone your fork locally
3. Run `./scripts/install.sh` to set up dependencies
4. Run `./scripts/demo.sh` to verify everything works
5. Create a branch for your change

## Development Setup

```bash
git clone https://github.com/YOUR_USERNAME/coortx-core
cd coortx-core
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
./scripts/demo.sh
```

## What to Work On

- Issues tagged `good-first-issue` are scoped and ready
- Check the roadmap in docs/ for larger initiatives
- Connector contributions are always welcome

## Code Style

- Python 3.12+
- No external frameworks for core (stdlib HTTP server, SQLite)
- Type hints encouraged but not required
- Tests for new functionality
- Keep imports minimal — each module should work independently

## Pull Requests

- Keep PRs focused — one feature or fix per PR
- Include a clear description of what and why
- Add or update tests
- Run `python -m pytest` before submitting
- Reference any related issues

## Commit Messages

Use clear, descriptive commit messages:

```
feat: add Firefox browser connector
fix: OCR failing on retina displays
docs: add Linux installation guide
```

## Architecture Principles

- **Local-first** — no network calls in core functionality
- **Privacy by default** — never capture more than configured
- **Modular** — each capture source is an independent adapter
- **No build step** — pure Python, no transpilation
- **Fast startup** — under 2 seconds to begin capturing

## Connector Development

See `docs/connector-guide.md` for how to build a new capture source. The connector SDK provides:

- Base adapter class with lifecycle hooks
- Event schema and validation
- Registration in the capture pipeline
- Test fixtures and helpers

## Security Issues

If you discover a security vulnerability, please report it privately via email (see SECURITY.md) rather than opening a public issue.

## License

By contributing, you agree that your contributions will be licensed under the Apache 2.0 license.
