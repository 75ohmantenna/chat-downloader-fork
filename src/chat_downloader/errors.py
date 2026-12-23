# SPDX-License-Identifier: MIT

"""Public exception hierarchy for chat-downloader."""

from __future__ import annotations


class ChatDownloaderError(Exception):
    """Base class for chat-downloader errors."""


class InvalidParameter(ChatDownloaderError):
    """Raised if an invalid parameter is specified."""


class RetriesExceeded(ChatDownloaderError):
    """Raised when no attempts remain, including when none were allowed."""


class IncompleteContinuationError(RetriesExceeded):
    """Raised for unusable YouTube continuation data, with or without retries."""


class VideoNotFound(ChatDownloaderError):
    """Raised when a YouTube or Twitch lookup reports a missing resource."""


class UserNotFound(ChatDownloaderError):
    """Raised when a provider response fails to identify a user or channel."""


class NoVideos(ChatDownloaderError):
    """Raised when the selected YouTube tab fails the video type check.

    The title must match the requested type after lowercasing both.
    """


class ParsingError(ChatDownloaderError):
    """Raised for invalid data, provider errors or unsupported requests.

    Examples include unclassified Twitch GraphQL errors and HTTP policy
    violations.
    """


class VideoUnavailable(ChatDownloaderError):
    """Raised when a video is unavailable."""


class LoginRequired(ChatDownloaderError):
    """Raised when a provider requires login or denies authorization."""


class CaptchaChallengeRequired(LoginRequired):
    """Raised when a CAPTCHA or challenge gate blocks requests."""


class VideoUnplayable(ChatDownloaderError):
    """Raised when a video is unplayable, such as for members-only content."""


class NoChatReplay(ChatDownloaderError):
    """Raised when a response or clip metadata provides no usable chat replay."""


class ChatDisabled(ChatDownloaderError):
    """Raised for a disabled chat notice or an offline stream status on YouTube."""


class URLNotProvided(ChatDownloaderError):
    """Raised when no URL is provided."""


class InvalidURL(ChatDownloaderError):
    """Raised when an unmatched URL has no network location after normalization."""


class ChatGeneratorError(ChatDownloaderError):
    """Raised when the selected site handler returns ``None``."""


class SiteError(ChatDownloaderError):
    """Raised when an error occurs with a specific site."""


class SiteNotSupported(SiteError):
    """Raised when a URL has a network location but matches no supported pattern."""


class NoContinuation(ChatDownloaderError):
    """Raised when the requested chat lacks an initial token or polling stalls."""


class CookieError(ChatDownloaderError):
    """Raised when an error occurs while loading a cookie file."""


class FormatError(ChatDownloaderError):
    """Raised when a formatting error occurs."""


class FormatNotFound(FormatError):
    """Raised when a specified format cannot be found."""


class FormatFileNotFound(FormatError):
    """Raised when the format file cannot be found."""


__all__ = [
    "CaptchaChallengeRequired",
    "ChatDisabled",
    "ChatDownloaderError",
    "ChatGeneratorError",
    "CookieError",
    "FormatError",
    "FormatFileNotFound",
    "FormatNotFound",
    "IncompleteContinuationError",
    "InvalidParameter",
    "InvalidURL",
    "LoginRequired",
    "NoChatReplay",
    "NoContinuation",
    "NoVideos",
    "ParsingError",
    "RetriesExceeded",
    "SiteError",
    "SiteNotSupported",
    "URLNotProvided",
    "UserNotFound",
    "VideoNotFound",
    "VideoUnavailable",
    "VideoUnplayable",
]
