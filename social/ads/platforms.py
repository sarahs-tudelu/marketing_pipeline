"""Paid destinations and their advertiser authorization names."""

from ..config import PLATFORMS

PAID_ONLY = {
    "google": "Google Ads",
    "microsoft": "Microsoft Advertising",
    "chatgpt": "ChatGPT Ads",
    "youtube": "YouTube Ads",
    "reddit": "Reddit Ads",
}
AD_PLATFORMS = (*PLATFORMS, *PAID_ONLY)
AD_OAUTH = {
    "linkedin_ads": "LinkedIn Advertising",
    "google_ads": "Google Ads and YouTube Ads",
    "microsoft_ads": "Microsoft Advertising",
    "reddit_ads": "Reddit Ads",
}
