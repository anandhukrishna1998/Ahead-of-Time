# Delivery record

| Field | Value |
|-------|--------|
| host | GitHub (`github.com`) |
| tracker | GitHub Issues (pending owner confirmation) |
| organization | `anandhukrishna1998` |
| project | `Ahead-of-Time` |
| board_url | https://github.com/anandhukrishna1998/Ahead-of-Time/issues |
| consent | **pending** — owner must confirm agent may file issues, set status, and link PRs |
| connection | `setup-needed` |

No tokens are stored in this file.

## Current status

`gh` is authenticated on this machine as `jkcg-learning`, and the remote is `anandhukrishna1998/Ahead-of-Time`. Connection stays **`setup-needed`** until the copyright owner confirms:

1. Tracker = GitHub Issues (or names Azure DevOps / GitLab / Jira instead)
2. Consent = yes for the agent to create issues, move Todo → In Progress → Done, and put `Refs #N` / `Fixes #N` on PRs

## Setup steps (GitHub)

1. Confirm consent in chat or by editing this file (`consent: yes`).
2. Ensure the authenticated `gh` user can write Issues/PRs on `anandhukrishna1998/Ahead-of-Time`.
3. Run `gh auth status` (must succeed).
4. Set `connection: connected` only after steps 1–3.

## When connected

- File one issue before implementation (problem, smallest slice, acceptance check, non-goals).
- PR body includes `Refs #N` and `Fixes #N` before merge.
- Done waits for green checks on the default branch when CI exists.
