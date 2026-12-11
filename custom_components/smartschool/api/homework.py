"""Homework extraction.

Two response shapes, both verified against the live API on 2026-09-03:

  * PupilCard/GetPupilLessonsAndHomework - a dated multi-day (week) view.
    Primary source. Its February 'view is blocked' turned out to be a
    dead-token symptom, not a permanent block.
  * dashboard/GetHomeWork - today only, homework text in `homeworkData`, no
    per-row date. Fallback.

Both extractors are pure functions over already-parsed JSON, so they are
testable offline with fixtures - unlike the old parse_homework_from_text(),
which needed a live browser and matched against a hardcoded list of 16 Hebrew
subject names.
"""

import os
from datetime import datetime
from typing import Any, Dict, List

import logging

_LOGGER = logging.getLogger(__name__)

from .exceptions import RequestFailed
from .models import HomeworkItem

# Teachers routinely type "there is none" into the homework field rather than
# leaving it empty. Those are not assignments and must not be pushed.
# Override with NO_HOMEWORK_VALUES (comma-separated) if a teacher invents a
# new way of saying nothing.
DEFAULT_NO_HOMEWORK_VALUES = (
    "אין",
    "אין שיעורי בית",
    "אין שעורי בית",
    "לא הוזן",
    "ללא",
    "ללא שיעורי בית",
    "none",
    "n/a",
    "-",
    "--",
    ".",
)


def _no_homework_values() -> frozenset:
    raw = os.getenv("NO_HOMEWORK_VALUES", "")
    if raw.strip():
        return frozenset(v.strip().casefold() for v in raw.split(",") if v.strip())
    return frozenset(v.casefold() for v in DEFAULT_NO_HOMEWORK_VALUES)


def is_no_homework(text: str) -> bool:
    """True when the text is a teacher's way of saying 'nothing assigned'."""
    if not text:
        return True
    normalised = " ".join(text.split()).strip().strip(".!:;־-").casefold()
    return not normalised or normalised in _no_homework_values()


def _clean(value: Any) -> str:
    return (value or "").strip() if isinstance(value, str) else ""


def from_pupilcard(data: Any, *, require_recognized: bool = False) -> List[HomeworkItem]:
    """Extract from PupilCard/GetPupilLessonsAndHomework.

    Shape: [ {date, hoursData: [ {scheduale: [ {homeWork, subject_name, ...} ]} ]} ]
    ('scheduale' is the server's spelling.)
    """
    items: List[HomeworkItem] = []
    recognized = data == []
    days = data if isinstance(data, list) else []

    for day in days:
        if not isinstance(day, dict):
            continue
        date = _clean(day.get("date"))
        hours = day.get("hoursData")
        if not isinstance(hours, list):
            continue
        recognized = recognized or not hours
        for hour in hours:
            if not isinstance(hour, dict):
                continue
            schedule = hour.get("scheduale")
            if not isinstance(schedule, list):
                continue
            recognized = recognized or not schedule
            for entry in schedule:
                if not isinstance(entry, dict):
                    continue
                homework = entry.get("homeWork")
                if homework is not None and not isinstance(homework, str):
                    continue
                subject = _clean(entry.get("subject_name"))
                teacher = _clean(entry.get("teacher"))
                description = _clean(entry.get("descClass"))
                recognized = (
                    recognized or "homeWork" in entry or bool(subject or teacher or description)
                )
                text = _clean(homework)
                if is_no_homework(text):
                    continue
                items.append(
                    HomeworkItem(
                        date=date,
                        subject=subject or "Unknown",
                        teacher=teacher or "Unknown",
                        homework=text,
                        description=description,
                    )
                )
    if require_recognized and not recognized:
        raise RequestFailed("GetPupilLessonsAndHomework returned unexpected homework data")
    return items


def from_dashboard(
    data: Any, *, default_date: str = "", require_recognized: bool = False
) -> List[HomeworkItem]:
    """Extract from dashboard/GetHomeWork.

    Verified against the live API: data.dataTable[] holds one row per lesson
    for *today*, with the homework text in `homeworkData`. Rows carry no date,
    so `default_date` (today) is stamped on.

    Kept as a tolerant walker rather than a strict dataTable reader because
    this endpoint is the fallback, and its shape has already changed once.
    """
    items: List[HomeworkItem] = []
    default_date = default_date or datetime.now().strftime("%Y-%m-%d")
    recognized = data == []

    # Live GetHomeWork rows look like:
    #   {"lesson": "מדעי המחשב", "teacher": "...", "homeworkData": "",
    #    "lessonSubject": "...", "hourNum": "1", "status": "Done"}
    # There is no per-row date: the endpoint returns *today* only.
    hw_keys = ("homeworkData", "homeWork", "homework", "HomeWork", "Homework")
    subj_keys = ("lesson", "subject_name", "subjectName", "subject", "Subject", "Lesson")
    teacher_keys = ("teacher", "Teacher", "teacherName", "TeacherName")
    date_keys = ("date", "Date", "lessonDate", "LessonDate", "dueDate", "DueDate")

    def pick(d: Dict[str, Any], keys) -> str:
        for k in keys:
            v = _clean(d.get(k))
            if v:
                return v
        return ""

    def walk(
        node: Any,
        inherited_date: str = "",
        inherited_subject: str = "",
        date_found: bool = False,
    ) -> None:
        """Recurse, carrying context down from ancestors.

        The date usually sits on the enclosing day object while the homework
        text sits on a nested lesson, so a homework item has to inherit the
        nearest date above it rather than only reading its own keys. Track
        whether a *real* date was ever seen; if not, the item's date is the
        synthetic default (today) and must be flagged as such so identity()
        does not fold it in.
        """
        nonlocal recognized
        if isinstance(node, dict):
            if require_recognized and not recognized:
                table = node.get("dataTable")
                recognized = (
                    isinstance(table, list)
                    and (
                        not table or any(
                            isinstance(row, dict)
                            and pick(row, subj_keys + teacher_keys + ("lessonSubject", "hourNum"))
                            and all(
                                row.get(key) is None or isinstance(row[key], str) for key in hw_keys
                            )
                            for row in table
                        )
                    )
                ) or any(
                    key in node and (node[key] is None or isinstance(node[key], str))
                    for key in hw_keys
                )
            own_date = pick(node, date_keys)
            date = own_date or inherited_date
            here_found = date_found or bool(own_date)
            subject = pick(node, subj_keys) or inherited_subject

            text = pick(node, hw_keys)
            if not is_no_homework(text):
                items.append(
                    HomeworkItem(
                        date=date,
                        subject=subject or "Unknown",
                        teacher=pick(node, teacher_keys) or "Unknown",
                        homework=text,
                        description=pick(node, ("descClass", "description", "Description")),
                        date_is_synthetic=not here_found,
                    )
                )
            for value in node.values():
                if isinstance(value, (dict, list)):
                    walk(value, date, subject, here_found)
        elif isinstance(node, list):
            for entry in node:
                walk(entry, inherited_date, inherited_subject, date_found)

    walk(data, default_date)
    if require_recognized and not recognized:
        raise RequestFailed("GetHomeWork returned unexpected homework data")
    if items:
        _LOGGER.debug(f"dashboard/GetHomeWork yielded {len(items)} homework item(s)")
    return items


def extract(
    body: Dict[str, Any], *, source: str, default_date: str = ""
) -> List[HomeworkItem]:
    """Extract homework from a full API envelope for the named source.

    `default_date` is the date to stamp on dateless dashboard rows. Pass the
    caller's notion of "today" (e.g. derived from Home Assistant's timezone) so
    the synthetic date agrees with however "today" is computed downstream.
    """
    data = body.get("data") if isinstance(body, dict) else None
    if source == "pupilcard":
        return from_pupilcard(data, require_recognized=True)
    if source == "dashboard":
        return from_dashboard(data, default_date=default_date, require_recognized=True)
    raise ValueError(f"Unknown homework source: {source!r}")
