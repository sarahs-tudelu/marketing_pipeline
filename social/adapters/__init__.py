from .platforms import Facebook, Instagram, LinkedIn, Pinterest, TikTok, X, YouTube

ADAPTERS = {
    "facebook": Facebook,
    "instagram": Instagram,
    "linkedin": LinkedIn,
    "pinterest": Pinterest,
    "tiktok": TikTok,
    "x": X,
    "youtube": YouTube,
}


def adapter(settings, db, post, client=None):
    return ADAPTERS[post.platform](settings, db, post, client=client)
