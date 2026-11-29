"""YouTube GUIDs use the RSS feed's ``yt:video:<id>`` form and round-trip to the video ID."""

import logging

from podcast_shared.youtube import video_guid, video_id_from_guid


def check() -> None:
    """Verify GUID formatting and parsing.

    Raises:
        AssertionError: If a GUID is formatted or parsed wrongly.

    """
    if video_guid("b1mc1gNSZxA") != "yt:video:b1mc1gNSZxA":
        msg = f"unexpected GUID {video_guid('b1mc1gNSZxA')!r}"
        raise AssertionError(msg)
    if video_id_from_guid(video_guid("b1mc1gNSZxA")) != "b1mc1gNSZxA":
        msg = "GUID must round-trip to the video ID"
        raise AssertionError(msg)
    if video_id_from_guid("b1mc1gNSZxA") != "b1mc1gNSZxA":
        msg = "a bare video ID must pass through unchanged"
        raise AssertionError(msg)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    check()
    logging.info("youtube GUID test passed.")
