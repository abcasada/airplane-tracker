import pytest
from pydantic import ValidationError

from app.config import Settings


def test_opensky_daily_credits_must_be_positive() -> None:
    # 0 would divide by zero in the OpenSky token bucket.
    with pytest.raises(ValidationError):
        Settings(opensky_daily_credits=0)
