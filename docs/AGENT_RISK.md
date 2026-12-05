# Ten-minute agent risk

The security panel estimates whether a particular agent will make at least one audit-verified, policy-denied tool call in the next ten replay minutes. An accidental permission mismatch counts as a denial. The records contain no label for an agent's intent.

## What goes into a prediction

The service reads the manifest-verified `build/sentinel-dataset.zip` shipped to EC2. Its two three-hour simulations each contain 100 agents across five workloads. Development uses October 12, 2026. Evaluation and dashboard playback use October 13 with different agent identities. Each new service process computes forecasts for the historical cutoffs once. Both playback and inspection of a specific minute reuse those results.

| Published input | Use in the security forecast |
| --- | --- |
| 35,800 verified synthetic heartbeats | Establish coverage. Each agent needs a heartbeat in every preceding minute of its ten-minute scoring window. |
| 19,345 verified synthetic tool calls | 18,924 succeeded, 323 returned errors and 98 were denied. Their event times, arrival times, outcomes, policy decisions and peer links supply the observations. The same policy decisions in the subsequent ten minutes supply the offline evaluation labels. |
| 204 inventory records | The 200 synthetic records establish agents, workload membership and expected heartbeat periods. Identifiers join records and label dashboard rows. |
| 642 public AgentLogs records across four sessions | These recordings have unknown policy status and lack audit verification. The risk estimator has no denial labels for them. |
| Permissions, workload metadata, split records and eight simulation incident records | The security scorer reads only inventory and events. It establishes the split by chronology, checks disjoint agent IDs and keeps incident annotations outside feature construction. |

Each agent's six telemetry inputs are its denial count over ten minutes, whether a denial occurred in the most recent two minutes, whether a denial named a peer, tool-call volume, tool errors and the number of other agents with observed denials in the same workload. Every feature uses events strictly before the prediction cutoff that arrived by that cutoff.

Timestral-28M receives a 60-point numeric history for each workload. Each point counts verified denied calls in the trailing ten minutes. A missing minute anywhere in a point's ten-minute window makes that point unknown. For each scoring cutoff the private EC2 service returns its 10th, 50th and 90th percentiles at step ten, whose target is the total number of denied calls from that cutoff through the next ten minutes. The risk scorer uses the median and the width of the 10th-to-90th-percentile interval, at full precision. These are model estimates, so fractional counts are possible. Session demand on the separate Surge replay and activity on the live worker map have different targets and timelines.

Two regularized logistic models are fit on the development replay, one using telemetry and one adding the workload forecast. They convert their respective inputs to individual probabilities. The development replay also supplies the alert thresholds at a comparable review volume to the original recent-denial rule. The combined score ranks agents. An elevated alert requires both models to clear their respective thresholds. The online response exposes the features, exact forecast (including origin), model coefficients, both alert checks and scoring mode. If Timestral is temporarily unreachable at startup, the service serves the telemetry model, retries private inference and retains the replay clock through recovery.

## What the public replay shows

The EC2 run fit both models on 15,820 development windows. The following comparisons share the same 15,700 observed October 13 agent-minute windows, including 112 followed by a denial. Windows overlap, so a single denied call can contribute to multiple positive windows. The Brier score measures probability error. Lower is better.

| Method | True alerts | False alerts | Brier score |
| --- | ---: | ---: | ---: |
| Original recent-denial rule | 42 | 70 | 0.006120 |
| Six telemetry inputs | 42 | 76 | 0.005627 |
| Telemetry plus Timestral, alert on combined score alone | 42 | 201 | 0.005650 |
| Published rule requiring telemetry corroboration | 42 | 43 | 0.005650 |

All four methods flagged 42 of the 52 positive windows following a previously observed denial and zero of 60 leading up to a first observed denial. The constant training rate scored 0.007083. The workload forecast improved on the original rule's probability error, while telemetry alone gave the lower error of the two new models. The corroboration rule was selected after inspecting these replay results. Its metrics on October 13 describe that replay.

At 11:01 UTC, an education agent had one peer-linked denial in its previous two minutes. Five other agents in that workload had recent denials. Timestral projected a median of 5.279702663421631 denied calls for the entire workload over the next ten minutes, with a 10th-to-90th-percentile range of 0 to 12.520957946777344. Its combined individual risk was 16.87% and its telemetry-only estimate was 29.90%. Both exceeded their respective development thresholds of 7.06% and 2.14%. [Inspect that replay minute](https://8vtagnh4o2.execute-api.eu-west-3.amazonaws.com/api/agent-risk?as_of=2026-10-13T11%3A01%3A00Z).

## Check on fresh simulated agents

After freezing the model and alert policy, we generated five more three-hour cohorts using seeds 1001 through 1005, the published activity profile and the same simulator. Each cohort contained 100 new agents. The experiment used the private EC2 Timestral service and the deployed coefficients and thresholds. It scored 78,420 agent-minute windows, including 560 positives, and excluded 680 windows with missing agent history and 1,400 with unobserved future outcomes.

| Method | True alerts | False alerts | Brier score |
| --- | ---: | ---: | ---: |
| Original recent-denial rule | 210 | 350 | 0.006126 |
| Six telemetry inputs | 210 | 359 | 0.005625 |
| Telemetry plus Timestral, alert on combined score alone | 210 | 557 | 0.005602 |
| Published rule requiring telemetry corroboration | 210 | 186 | 0.005602 |

Across these cohorts the workload forecast modestly improved probability accuracy overall and on three of the five individual cohorts. Every method alerted in 210 of 260 repeat-denial positive windows and zero of 300 first-denial positive windows. The generator assigns an initial incident without a reliable preceding behavioral signal. Evidence of production performance or intent would require independently labeled operational sessions. The frozen evaluation can be reproduced from a checkout on the private host with `python -m sentinel.experiments.risk_holdout`.

## Observability

In Langfuse, the `sentinel-agent-risk.fit` trace records fit time, coverage and held-out comparisons. Its `sentinel-agent-risk.timestral` child records the pinned checkpoint, numeric history and request counts, and measured inference time. The `sentinel-agent-risk.score` traces record scoring latency, scoring modes and aggregate alert counts per inspected replay minute. Repeated polls for the same cutoff are deduplicated. A bounded background queue exports these measurements. Per-agent features, raw events, visitor questions and credentials stay outside the trace payload.

Operators can inspect acknowledgement and failure counts and the latest fit and score trace IDs through `GET /api/risk-observability` on the loopback operator listener. To verify that Langfuse indexed a fit and its Timestral child, run the following from the active release on EC2 with access to the service configuration.

```sh
/opt/sentinel-live/venv/bin/python -m sentinel.risk_observability --config /etc/sentinel-live/langfuse.json --verify-trace FIT_TRACE_ID --require-timestral
```

The backend-only rollout used `infra.deploy_live --dashboard-revision 14c91362cd52d46967c4b63519e7ef4c80134b87` to retain the eight assets already served publicly. Subsequent deployments can pass the same revision to reproduce that frontend.
