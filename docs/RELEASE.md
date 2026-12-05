# Release number

| Field | Value |
|-------|--------|
| scheme | Semantic Versioning |
| current | **none published** (no git tags, no package version file on `main`) |
| proposed while contract can change | `0.1.0` |
| proposed when owner declares API/ops contract stable | `1.0.0` |

## Owner decision required

Reply with one of:

- `0.1.0` — still hacking; public contract can change  
- `1.0.0` — treat current prepare/load/forecast contracts as stable  
- or copy another existing number if you introduce one first  

The agent does **not** choose the number and does **not** create the git tag.

## Release gate (when cutting a version)

1. Accepted release issue naming the bump  
2. Green tests on default branch: `python -m unittest tests.test_data tests.test_forecast`  
3. No open “Do now” issues the owner included in this version  
4. License text change (if any) reviewed before tag  

Patch = fix only. Minor = new backward-compatible behavior. Major = breaking change to operator/API contracts.
