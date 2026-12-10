# Content and ad experiment workflow verification

Tested locally on December 9, 2026, with Python 3.14.6, starting from `dd765598b1093bbaae6faf4157b4f50bc4fc2c54`.

## Outcome

The simulated content and location experiment workflows complete from the weekly agent's tool calls through draft generation, approval, paused ad placement, activation, measurement, line shutdown, and adoption of winning content guidance. Testing exposed three defects, now covered by regression tests and corrected:

| Defect | Reproduction | Corrected behavior |
| --- | --- | --- |
| Interrupted variant preparation stalled | Interrupt caption generation or checking after the arm records have been saved; retry the drafted experiment. | Automation resumes unfinished `draft`/`generated` arms using their existing post IDs. It respects the retry delay and does not regenerate completed arms. |
| Ads could start after exhausting the reported test reserve | Place both ads paused, record one arm's spend at its cap, then enable automatic starts. | Automation checks both arms before either can be placed or started. Direct placement/start validation also rejects the exhausted arm. |
| Duplicate checks rejected matched content variants | Approve the control, then review the intentionally similar variant. | The duplicate check exempts only the companion post registered in the same open paid experiment. Unregistered posts with copied tags, unrelated ads, completed experiments, and organic posts remain subject to duplicate checks. |

The original source post remains unchanged. Location tests reuse one creative on two geographic lines; content tests use separate arm posts. A winning location does not become content style guidance. Winning content guidance stays scoped to the audience tested.

## Evidence

- Baseline: **216 passed** across the existing ads, automation, targeting, recommendations, audiences, trend generation, weekly review, delivery, paid review, promotions, copy, results, and spending suites.
- Initial added cases reproduced both interruption failures, the exhausted-reserve launch, and the content split's duplicate-check hold. The geographic end-to-end case already passed.
- After corrections: **11 passed** in `tests/ads/test_agentic_experiments.py`.
- Full repository suite after corrections: **1,441 passed, 52 skipped, 0 failures, 0 errors** in 13 minutes 9 seconds. Of the skipped checks, 48 require `BROWSER_BINARY` and four require `CADDY_BINARY`; neither was configured. The run emitted 45 warnings.
- Repository lint: `python -m ruff check social tests migrations scripts` passed.
- Whitespace checks for the changed source and tests passed. The pre-existing `.gitignore` edit was left unchanged.

The new end-to-end cases execute `research.weekly_agent` with scripted model tool responses, the actual tool dispatcher, and mocked ad HTTP exchanges. They read performance and targeting, search locations, create two paused Meta lines, propose the split, request variants, save the weekly review, run automated approval and placement, and ingest 14 simulated reporting days. They confirm that website clicks determine the outcome even when total clicks favor the other arm, verify both lines are paused afterward, and verify audience-specific content guidance. Repeating automation does not create duplicate ads.

The existing suites additionally cover LinkedIn placement, targeting advice for unsupported platforms, switch-off behavior, kill switches, review holds, uncertain provider responses, daily budget limits, generated-media completion, and CRM-based allocation.

Run the new cases from the repository root:

```powershell
.\.venv\Scripts\python.exe -m pytest tests/ads/test_agentic_experiments.py --basetemp=data/agentic-verification-temp -o addopts='' -q
```

Use an unused temporary-directory path. Pytest manages the directory supplied to `--basetemp`.

Full-suite command used:

```powershell
.\.venv\Scripts\python.exe -m pytest tests --basetemp=data/agent-workflow-full --junitxml=data/agent-workflow-full.xml --disable-warnings --tb=short --maxfail=8 -o addopts='' -q
```

## Scope

All databases and generated media used for testing are isolated local fixtures. The new tests reject unmocked HTTP transport requests. Model tool responses are scripted; caption generation and content checks use offline fixtures, and the paid live-review boundary is simulated. These tests verify orchestration, persisted state, requests, and guardrails; they do not measure live model judgment or creative quality.

No real ads were launched, no real ad spend was incurred, and no production deployment, migrations, or service restarts were performed. The changes require the user's normal deployment from `origin/main` before affecting the running service. No schema migration is needed. Spend protection uses available reporting; it is not a real-time platform spending cap.
