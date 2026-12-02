"""LinkedIn Advertising member authorization."""

from .authorization import access_token, refresh, save_authorization

PLATFORM = "linkedin_ads"

__all__ = ["access_token", "refresh", "save_authorization"]
