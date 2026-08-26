from __future__ import annotations

from datetime import date

from config_model import CourseConfig
from models import TeeTime


async def generate_booking_link(
    tt: TeeTime,
    target_date: date,
    course: CourseConfig,
) -> str:
    course_type = course.get("type", "teeitup")

    if course_type == "cps":
        return course.get("url", "")

    if course_type == "membersports":
        base_url = course.get("url", "").split("?", 1)[0]
        return f"{base_url}?date={target_date.isoformat()}"

    base_url = course.get("url", "").rstrip("/")
    facility_id = course.get("facility_id", "")
    return (
        f"{base_url}/?course={facility_id}"
        f"&date={target_date.isoformat()}"
        f"#time={tt.local_time.strftime('%H:%M')}"
    )
