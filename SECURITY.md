# Security Policy

## Reporting a Vulnerability

If you discover a security vulnerability in Coortx Core, **please do not open a public issue.**

Instead, email: security@coortx.ai

Include:
- Description of the vulnerability
- Steps to reproduce
- Potential impact
- Suggested fix (if any)

I will acknowledge receipt within 48 hours and provide a timeline for a fix.

## Scope

Security issues include:
- Data exfiltration from the local store
- Unauthorized access to the API server
- Capture of data from excluded apps
- Vulnerabilities in the OCR or indexing pipeline
- Path traversal or injection in the API

## Supported Versions

| Version | Supported |
|---------|-----------|
| 0.1.x   | ✅ Current |

## Security Design

Coortx Core is designed with these security principles:

- **Local-only network** — API binds to localhost by default
- **No outbound connections** — core never phones home
- **File permissions** — data directory uses restrictive permissions (700)
- **No eval/exec** — no dynamic code execution from captured data
- **Input validation** — all API inputs are validated and sanitized
