# Security

## Reporting a vulnerability

Please report privately, not in a public issue. Use GitHub's "Report a vulnerability" button on the Security tab of this repository. Include what you did, what you expected and what happened. Do not include real credentials or real device configurations.

## What to expect

Tidemark is a one-person project. I will acknowledge a report as soon as I can and fix confirmed problems before describing them publicly.

## Scope

In scope: credential handling, redaction gaps (a secret that survives with `store_raw` off), restore safety (anything that sends configuration without the confirmations described in [docs/safety-model.md](docs/safety-model.md)), path handling for device names, and the login-lockout breaker.

Out of scope: anything that needs an attacker who already controls your user account, and the old AutoConfigBackup application, which is no longer in the repository (tag `legacy-final`).

The design and its known limits are in [docs/safety-model.md](docs/safety-model.md).
