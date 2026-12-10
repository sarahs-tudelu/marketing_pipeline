# Worker prompts

Find an instruction by the task the worker performs. Python modules hold the prompt text and any wording that changes with the task inputs. The calling feature selects the inputs, attaches media and validates the response.

| Task | Prompt source |
| --- | --- |
| Turn an idea into a plan | [Studio idea planner](studio/ideas.py) |
| Write image or video generation instructions | [Generation prompt writer and model-specific wording](studio/generation.py) |
| Choose product references and check generated scenes | [Reference selection](studio/references.py), [scene review](studio/scenes.py) |
| Describe library media or rank matching originals | [Library prompts](studio/library.py) |
| Plan an edit using real company footage | [Footage planner](studio/footage.py) |
| Choose parts to regenerate or diagnose a text repair | [Media repairs](studio/repairs.py) |
| Write organic captions, paid copy or responsive search ads | [Caption and ad copy](publishing/captions.py) |
| Review caption claims, listen to audio or evaluate audio claims | [Publishing checks](publishing/review.py) |
| Check a finished image or video | [Visual review](publishing/visual_review.py) |
| Adapt a published caption or write an experiment variant | [Advertising copy](ads/copy.py) |
| Extract event details from an official page | [Event extraction](ads/events.py) |
| Review weekly ad allocation and commission follow-up work | [Advertising allocation instructions](ads/ad_allocation.md) |

Shared product guidance is maintained in [product rules](../studio/generation/product_rules.py), [rendering guidelines](../studio/generation/rendering_guidelines.py) and the [versioned resources](../resources/). The task prompts import that wording where it applies.
