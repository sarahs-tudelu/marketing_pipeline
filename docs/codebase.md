# Codebase map

[social/app.py](../social/app.py) creates the web application. [social/worker.py](../social/worker.py) advances background jobs. [social/cli.py](../social/cli.py) contains the command-line entry point.

| Working on | Start here |
| --- | --- |
| Turning an idea into a campaign or media job | [Studio planning](../social/studio/planning/) interprets the brief and creates jobs. |
| Recurring campaigns and platform availability | [Account readiness](../social/campaigns.py), [per-platform waits](../social/studio/media_queue.py), [campaign worker](../social/studio/media_studio.py) and [recovery tests](../tests/studio/test_campaign_destinations.py). |
| Daily Tulia episodes and construction videos | [Campaign file](../social/resources/tulia.yaml), [episode matching and construction storyboards](../social/studio/series.py), [series tests](../tests/studio/test_video_series.py) and [library drop tests](../tests/web/test_studio_upload_ui.py). |
| Software demos | [Verified Tulia capabilities](../social/resources/tulia-capabilities.yaml), [versioned facts](../social/studio/tulia_facts.py), [capture classification](../social/assets/provenance.py), [quotation checks](../social/publishing/testimonials.py), [video preparation](../social/studio/editing/platform_media.py), [review tests](../tests/publishing/test_screen_recordings.py) and [facts tests](../tests/studio/test_tulia_facts.py). |
| A queued, interrupted or failed media job | [Media worker](../social/studio/media_studio.py) advances job state. [Rendering](../social/studio/job_render.py) builds the output and attaches it to a draft. |
| Generated images and video | [Generation](../social/studio/generation/) selects references, reviews scenes and prepares Runway requests. |
| Editing real footage or repairing one part | [Editing](../social/studio/editing/) contains the edit planner, media assembly, clip replacement and soundtrack changes. |
| Uploaded media, Drive imports, rights and provenance | [Assets](../social/assets/) owns library operations. [Storage](../social/storage.py) reads and writes the underlying bytes. |
| Captions, approvals, scheduling and retries | [Publishing](../social/publishing/) advances a post. [Adapters](../social/adapters/) implement the individual platform APIs. |
| Approve anyway | [Human review](../social/publishing/human_review.py), [editorial decisions](../social/publishing/editorial.py), [gate](../social/publishing/gate.py), [approval tests](../tests/publishing/test_approve_anyway.py) and [browser tests](../tests/web/test_human_review_ui.py). |
| Paid campaigns | [Promotions](../social/ads/promotions/) prepares and delivers ads; [line_ads.py](../social/ads/promotions/line_ads.py) places experiment and winning ads on Google Ads, ChatGPT Ads and Reddit. [Optimization](../social/ads/optimization/) handles budgets and experiments; [winners.py](../social/ads/optimization/winners.py) promotes winning experiments to core lines. [Targeting](../social/ads/targeting.py) reads what each line targets and creates test lines; [targeting providers](../social/ads/targeting_providers/) holds one reader per ad platform, and the line builders for Meta, LinkedIn, X, TikTok, Pinterest, ChatGPT Ads and Reddit; Google's builder is [google_lines.py](../social/ads/targeting_providers/google_lines.py). |
| Website outcomes | [Delivery links](../social/publishing/gate.py), [receipt validation and reporting](../social/reporting/website.py), [Studio table](../social/templates/website_outcomes.html) and [integration tests](../tests/reporting/test_website_outcomes.py). See [setup](ad-platform-setup.md#website-outcomes) and [GTM pixel setup](conversion-tags.md). |
| Results and costs | [Ads reporting](../social/ads/reporting/) reads advertiser results. [Studio reporting](../social/reporting/) tracks organic performance, AI usage and billed costs. |
| Convention ads | [Events](../social/events/) handles convention discovery and delivery. |
| A page, form or browser interaction | [Web routes](../social/web/), [ad workspace](../social/ads/web.py), [templates](../social/templates/) and [static assets](../social/static/). |
| A worker's instructions or provider response | [Prompts by task](../social/prompts/README.md) and [AI clients and response schemas](../social/ai/). |

## Tests

[Tests](../tests/) are grouped by feature. For example, run `python -m pytest tests/studio` for Studio, `python -m pytest tests/ads` for advertising, or `python -m pytest tests/web` for the web workspace. Integration tests cover deployment configuration, schema health and installation from a wheel. Run `python -m pytest` for the complete suite.
