# SPDX-License-Identifier: MIT

from __future__ import annotations

import pytest

from chat_downloader.errors import (
    CaptchaChallengeRequired,
    ChatDisabled,
    ChatDownloaderError,
    ChatGeneratorError,
    CookieError,
    FormatError,
    FormatFileNotFound,
    FormatNotFound,
    IncompleteContinuationError,
    InvalidParameter,
    InvalidURL,
    LoginRequired,
    NoChatReplay,
    NoContinuation,
    NoVideos,
    ParsingError,
    RetriesExceeded,
    SiteError,
    SiteNotSupported,
    URLNotProvided,
    UserNotFound,
    VideoNotFound,
    VideoUnavailable,
    VideoUnplayable,
)


@pytest.mark.parametrize(
    ("error_class", "catch_as"),
    [
        (ChatDownloaderError, Exception),
        (InvalidParameter, ChatDownloaderError),
        (RetriesExceeded, ChatDownloaderError),
        (IncompleteContinuationError, RetriesExceeded),
        (VideoNotFound, ChatDownloaderError),
        (UserNotFound, ChatDownloaderError),
        (NoVideos, ChatDownloaderError),
        (ParsingError, ChatDownloaderError),
        (VideoUnavailable, ChatDownloaderError),
        (LoginRequired, ChatDownloaderError),
        (CaptchaChallengeRequired, LoginRequired),
        (VideoUnplayable, ChatDownloaderError),
        (NoChatReplay, ChatDownloaderError),
        (ChatDisabled, ChatDownloaderError),
        (URLNotProvided, ChatDownloaderError),
        (InvalidURL, ChatDownloaderError),
        (ChatGeneratorError, ChatDownloaderError),
        (SiteError, ChatDownloaderError),
        (SiteNotSupported, SiteError),
        (NoContinuation, ChatDownloaderError),
        (CookieError, ChatDownloaderError),
        (FormatError, ChatDownloaderError),
        (FormatNotFound, FormatError),
        (FormatFileNotFound, FormatError),
    ],
)
def test_public_error_catch_category_and_message(error_class, catch_as):
    with pytest.raises(catch_as) as caught:
        raise error_class("failure detail")
    assert str(caught.value) == "failure detail"
