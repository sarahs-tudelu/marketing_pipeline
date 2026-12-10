"""Paid destinations and their advertiser authorization names."""

from ..config import PLATFORMS

PAID_ONLY = {
    "google": "Google Ads",
    "microsoft": "Microsoft Advertising",
    "chatgpt": "ChatGPT Ads",
    "youtube": "YouTube Ads",
    "reddit": "Reddit Ads",
}
# YouTube is both: Studio posts videos to the channel, and its ads are placed through Google Ads with the
# ad-only draft and console handling of the other destinations here. An ad-only post tells the two apart.
AD_PLATFORMS = tuple(dict.fromkeys((*PLATFORMS, *PAID_ONLY)))
# Ads-only destinations where Studio creates test lines. Experiments there test targeting (who sees an ad, where,
# and where and when it shows) with ads made from a social post. The ad itself is tested on the social platforms.
TARGETED_ONLY = ("google", "chatgpt", "reddit")
AD_OAUTH = {
    "linkedin_ads": "LinkedIn Advertising",
    "google_ads": "Google Ads and YouTube Ads",
    "microsoft_ads": "Microsoft Advertising",
    "reddit_ads": "Reddit Ads",
}
