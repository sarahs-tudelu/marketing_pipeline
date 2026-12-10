"""Instructions for adapting published copy for paid audiences and experiment arms."""


def promotion_caption(reader, copy_brief):
    audience = (
        f"This ad's targeting reaches {reader['who']}: write for them, following "
        "style_brief.approach.audience and style_brief.approach.emphasis. "
        if reader
        else ""
    )
    return (
        "Write fresh paid copy for someone new to the brand, using the published caption only as context, "
        "not as wording to keep. Start from what the media shows, let one specific approved benefit explain "
        "why it's worth a click, and end with one friendly next step. " + audience + copy_brief
    )


def experiment_caption(tailored):
    if tailored:
        return (
            "Write this experiment arm's ad copy from its style_brief, for the audience and emphasis it names. "
            "Choose the approved facts that matter most to that reader. For context, the source caption: "
        )
    return (
        "Write this experiment arm's ad copy from its style_brief. Retain the "
        "control message and cited facts from this source caption: "
    )
