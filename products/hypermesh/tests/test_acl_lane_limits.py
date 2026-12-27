from fastapi import HTTPException
import pytest

from hypermesh_service.acl_lanes import LIMITS, check_capacity


@pytest.mark.parametrize("channel", LIMITS)
def test_exact_lane_and_channel_limits(channel):
    limits = LIMITS[channel]
    maximum = dict(total=4095, bytes=limits.global_bytes - 100, lane_total=127,
                   lane_bytes=1024 * 1024 - 100, recent=limits.per_minute - 1)
    check_capacity(maximum, 100, limits)
    for key in maximum:
        with pytest.raises(HTTPException) as error:
            check_capacity({**maximum, key: maximum[key] + 1}, 100, limits)
        assert error.value.status_code == 429
