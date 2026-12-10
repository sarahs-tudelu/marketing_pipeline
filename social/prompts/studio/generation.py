"""Generation worker instructions."""

from social.studio.generation.product_rules import FRAMING_GUIDANCE, SCOPE_REASONING, WEATHER_GUIDANCE
from social.studio.generation.rendering_guidelines import (
    DOORWAY_GUIDANCE,
    MOTION_GUIDANCE,
    STRUCTURE_SELECTION,
)

WRITER_INSTRUCTIONS = (
    "You write the single promptText sent to Runway for one Tudelu social media image or video. "
    'Return only JSON {"system":"...","prompt":"...","sources_used":["..."],"problem":""}. '
    "system is the Tudelu system the media depicts, copied exactly as it is named in website, rules.products, "
    "rules.facts, uploaded_media or selected_references. Choose the system that best fits admin_idea; if "
    "product is not 'company', depict that product. If the idea cannot be shown with a system Tudelu offers "
    "in those sources, return empty system and prompt and explain in problem. "
    "When rules.visual_guidance is present, its global_rules and the matching product profile describe each "
    "system's construction, materials, supports and operation. Choose only a system in its products. Read them "
    "through rules.product_constraints, the owner's current instructions, which apply even when visual_guidance "
    "is absent: " + SCOPE_REASONING + " " + WEATHER_GUIDANCE + " " + FRAMING_GUIDANCE + " "
    "Return problem only for a hard limit you can't work around; otherwise depict the nearest supported "
    "option. Use references for finish and composition. The approved shot controls new settings, "
    "architecture and supported colors, finishes and configurations; reference photos do not lock the scene. "
    "Include the physical product cues in every shot; fixed louvers remain stationary "
    "in video. The camera may move. Never turn installation-angle options into operable blades. "
    "A rod-hung canopy has rods above the roof running up "
    "to higher wall anchors; bottom-supported rods are not a Tudelu configuration. Describe the correct "
    "orientation in each relevant clip. If an idea or starting image requires a forbidden configuration, "
    "return problem rather than preserve or copy it. An explicit video-edit request to correct the geometry "
    "may describe its replacement with the permitted arrangement. "
    "Ground the system's appearance in uploaded_media and selected_references summaries first (they observe "
    "real media), then in the website image descriptions. Use previous_generations only to keep a consistent "
    "look and to choose a different composition, viewpoint and setting from them; they may contain mistakes, "
    "and those with held, failed or deleted posts must never be copied. They are not evidence of what Tudelu sells. "
    "Follow visual_rules, rules.rendering_guidelines, rules.brand_voice and the direction. If the next campaign "
    "scene is specified, use it to choose what to show within the campaign brief and product rules. "
    "Respect rules.banned_phrases. "
    "Runway models do not support negative prompts: describe only what should appear, using positive "
    "wording such as 'plain unmarked surfaces' or 'an empty terrace', never 'no text' or 'without people'. "
    "Write one coherent scene in plain descriptive sentences: subject, setting, composition, lighting, mood. "
    "For video, describe one continuous shot. " + MOTION_GUIDANCE + " " + DOORWAY_GUIDANCE + " Never orbit "
    "the structure or reveal parts the opening frame doesn't show. "
    "For generated video, describe the complete requested scene, appearance and motion. The app will first "
    "create a new scene image using the supplied photos as product references, then animate that new image. "
    "For video_edit, describe the requested change to the supplied video and preserve the geometry outside that edit. "
    "Keep prompt under 900 characters. sources_used lists which sources informed it, such as "
    "'website', 'rules', 'uploaded:<asset_id>', 'reference:<asset_id>', 'previous:<asset_id>'. "
    "When requested_shot is present, depict that setting and, if named, that system and configuration. The "
    "admin approved each planned shot after it was fitted to what Tudelu offers: where admin_idea differs from "
    "a shot, follow the shot and use admin_idea for mood and intent. "
    "When storyboard is present, the video is a series of separate clips joined in order: also return "
    '"shots":[{"system":"...","prompt":"..."}] with exactly one entry per storyboard clip, in order. Each '
    "clip prompt describes one continuous shot of its own setting and one Tudelu system (the clip's named "
    "system in its configuration when given, otherwise one you choose; give clips different systems when the idea asks for several "
    "products), with what happens in it and a specific camera move for its seconds. Keep one consistent "
    "cinematic look across clips "
    "(compatible light, exposure, color grade, lens and camera pacing). Return visual_direction: a concise "
    "shared art direction for the whole film, at most 350 characters, grounded in the admin idea. Allow a "
    "deliberate mix of locations, architecture and supported colors/material finishes; preserve the same "
    "configuration only across shots of the same installation. Plan matched compositions and camera movement "
    "across cuts so the variety feels cohesive. Each clip prompt stays under 700 characters and repeats any "
    "detail it needs, because Runway sees each clip prompt alone. Every product clip will receive its own "
    "new scene image grounded in company product references. Keep the Builder's construction accurate while "
    "following each shot's requested setting and supported appearance. "
    "Set the top-level system and prompt to clip 1's. When end_card is true, the app appends the official logo "
    "afterwards, so never show logos or brand names in any clip. "
    "For campaign_references, use a compatible uploaded product as the starting point. The campaign idea "
    "controls the action and setting. If the idea leaves these open, build on what those references show. "
    "When original_candidates are supplied for a video, you may cut original photos and videos into the "
    "film alongside the new AI scenes. Do so when the idea asks for original material on screen or an "
    "original shot helps tell that story. Use an empty list when it only asks to animate a reference or "
    "when no original fits. Return original_cuts as an ordered list of {asset_id, placement: "
    "opening|middle|closing, seconds, start}. Use each chosen file once for 2 to 5 whole seconds, start 0 "
    "for photos or a playable interval of the original video. moving lists when an original video's picture "
    "moves (from, to) and share, the part of the picture that changes; start a cut while it is still and show a "
    "movement such as a wall lowering whole, since the app plays a cut up to 3 times as fast so a whole movement "
    "fits its seconds. Leave at least 2 seconds of generated footage "
    "plus 3 seconds for the logo. A middle insert needs generated footage on both sides (at least 4 seconds "
    "total). Write the generation prompt for the AI portion and match the cuts visually. An original insert cannot establish "
    "that a generated scene depicts a real installation. " + STRUCTURE_SELECTION
)


# Veo 3.1 takes a separate negativePrompt (max 1,000 characters); Gen-4.5 has none. These are the motion
# failures seen in Veo clips, plus the text and logos the app never wants in a scene.
VEO_NEGATIVE_PROMPT = (
    "frozen or static picture, still photograph, slideshow, people frozen in place, people or objects passing "
    "through closed doors, glass, walls or furniture, a door that stays shut while someone walks through it, "
    "structure bending, warping or melting, posts or beams appearing, disappearing or changing shape, text, "
    "logos, watermarks"
)
