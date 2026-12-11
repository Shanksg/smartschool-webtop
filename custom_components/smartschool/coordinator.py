"""Data update coordinator for the SmartSchool (Webtop) integration.

The vendored client is synchronous (requests), so every network call runs in
the executor. Auth is self-renewing: a fresh webToken is minted from the
bioLogin credential (no password, no captcha) whenever the current one is
missing or rejected.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api.bio import BioCredentials
from .api.client import WebtopClient
from .api.exceptions import ApiError, RequestFailed, TokenExpired
from .api.homework import extract
from .api.models import HomeworkItem, Message, Student
from .const import (
    CONF_BIO_LOGIN,
    CONF_DEVICE_ID,
    CONF_IS_MOBILE,
    CONF_MESSAGES_ENABLED,
    CONF_SCAN_INTERVAL,
    CONF_SELECTED_USER,
    CONF_UNIQUE_ID,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)
from .events import SmartSchoolEvents
from .students import assign_keys, known_students, normalize_name

_LOGGER = logging.getLogger(__name__)

# PupilCard returns a dated multi-day window (preferred); dashboard is today
# only, used as a fallback.
_HOMEWORK_SOURCES = ("pupilcard", "dashboard")


class SmartSchoolData:
    """Snapshot returned by one update: per-student homework + inbox."""

    def __init__(
        self,
        students: list[Student],
        homework: dict[str, list[HomeworkItem]],
        messages: list[Message],
        full_window: dict[str, bool] | None = None,
        messages_fresh: bool = True,
        messages_enabled: bool = True,
    ) -> None:
        self.students = students
        # Keyed by student_id as fetched; SmartSchoolCoordinator re-keys both
        # dicts to stable student keys (see students.py) before publishing.
        self.homework = homework
        self.messages = messages
        self.messages_fresh = messages_fresh
        # False when the inbox is switched off in the options: message sensors
        # go unavailable and the inbox history baseline is left untouched.
        self.messages_enabled = messages_enabled
        # Per student: True if the homework is the full multi-day PupilCard
        # window, False if it came from the today-only dashboard fallback.
        # Window-dependent sensors report "unknown" when this is False.
        self.full_window = full_window or {}
        # current encrypted student id -> stable key (empty until re-keyed)
        self.keys: dict[str, str] = {}

    def key_of(self, student: Student) -> str:
        """The stable key for a student in this snapshot."""
        return self.keys.get(student.student_id, student.student_id)


class SmartSchoolCoordinator(DataUpdateCoordinator[SmartSchoolData]):
    """Polls SmartSchool, renewing the token via bioLogin as needed."""

    _messages_enabled = True
    # stable key -> normalized name, for students seen earlier in this run
    # (the device registry covers earlier runs).
    _student_names: dict[str, str] | None = None

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(
                minutes=entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
            ),
        )
        self.entry = entry
        self._messages_enabled = entry.options.get(CONF_MESSAGES_ENABLED, True)
        self._creds = BioCredentials(
            bio_login=entry.data[CONF_BIO_LOGIN],
            unique_id=entry.data.get(CONF_UNIQUE_ID, ""),
            selected_user=entry.data.get(CONF_SELECTED_USER, ""),
            device_id=entry.data.get(CONF_DEVICE_ID, ""),
            is_mobile=entry.data.get(CONF_IS_MOBILE, True),
        )
        self._client: WebtopClient | None = None
        self._events = SmartSchoolEvents(hass, entry.entry_id)

    async def async_load_history(self) -> None:
        """Restore event history; must run before the first refresh."""
        await self._events.async_load()

    def history_stats(self) -> dict[str, Any]:
        """Counts only (for diagnostics)."""
        return self._events.stats()

    async def async_flush_history(self) -> None:
        """Write event history now (on unload)."""
        await self._events.async_flush()

    async def _async_update_data(self) -> SmartSchoolData:
        """Fetch homework and messages (all blocking work in the executor)."""
        data = await self.hass.async_add_executor_job(self._fetch)
        self._async_assign_student_keys(data)
        # Event bus calls belong on the event loop, after the fetch succeeds.
        try:
            self._events.async_process(data)
        except Exception:
            # Events must not discard good sensor data. Exception text and
            # tracebacks may contain school content, so keep this log generic.
            _LOGGER.warning("Event publishing failed; keeping successfully fetched data")
        return data

    def _async_assign_student_keys(self, data: SmartSchoolData) -> None:
        """Re-key the snapshot to stable student keys (event loop only)."""
        if self._student_names is None:
            self._student_names = {}
        # This run's names win: a device's registry name only updates at setup,
        # so it can be older than what the server reported this run.
        known = {**known_students(self.hass, self.entry.entry_id), **self._student_names}
        data.keys = assign_keys(((s.student_id, s.name) for s in data.students), known)
        data.homework = {data.keys.get(sid, sid): v for sid, v in data.homework.items()}
        data.full_window = {data.keys.get(sid, sid): v for sid, v in data.full_window.items()}
        for student in data.students:
            self._student_names[data.key_of(student)] = normalize_name(student.name)

    # ------------------------------------------------------------------
    # everything below runs in a worker thread
    # ------------------------------------------------------------------
    def _mint_client(self) -> WebtopClient:
        """Mint a fresh webToken from the bioLogin credential.

        loginByBio must be sent from a clean session (no stale webToken cookie),
        or the server returns an immediately-invalid token.
        """
        client = WebtopClient("")
        # Close the temporary client on any failure so a repeatedly-retried
        # setup/auth cycle does not accumulate unclosed requests.Session
        # objects. On success it is returned and owned by the coordinator.
        try:
            try:
                token = client.login_by_bio(
                    bio_login=self._creds.bio_login,
                    device_id=self._creds.device_id,
                    selected_user=self._creds.selected_user,
                    unique_id=self._creds.unique_id,
                    is_mobile=self._creds.is_mobile,
                    mode=self._creds.mode,
                )
            except (ApiError, TokenExpired) as err:
                # The credential was rejected (status=false or 401) -> reauth.
                # HA logs this message when it starts reauth, so keep it free
                # of server text; the cause is still chained for debugging.
                raise ConfigEntryAuthFailed("bioLogin credential rejected") from err
            # RequestFailed (timeout / transport / HTTP error) is transient and
            # propagates so the caller surfaces it as UpdateFailed, not a
            # spurious reauthentication.
            if not token:
                raise ConfigEntryAuthFailed("bioLogin credential was rejected")
        except BaseException:
            client.close()
            raise

        _LOGGER.debug("Minted a fresh webToken via bioLogin")
        return client

    def _ensure_client(self) -> WebtopClient:
        if self._client is None or not self._client.check_token():
            fresh = self._mint_client()
            if self._client is not None and self._client is not fresh:
                # Close the old session before dropping it, or renewals leak
                # connection pools over time.
                self._client.close()
            self._client = fresh
        return self._client

    def async_shutdown_client(self) -> None:
        """Close and clear the owned client."""
        if self._client is not None:
            self._client.close()
            self._client = None

    def _fetch(self) -> SmartSchoolData:
        # ConfigEntryAuthFailed (bad credential) propagates untouched -> reauth.
        # TokenExpired mid-cycle triggers one fresh-mint retry. Everything else
        # (ApiError, RequestFailed incl. timeouts, and transport errors while
        # minting) becomes a transient UpdateFailed.
        try:
            return self._collect()
        except TokenExpired:
            _LOGGER.debug("Token rejected mid-cycle; minting a fresh one and retrying")
            self.async_shutdown_client()
            try:
                return self._collect()
            except TokenExpired as err:
                self.async_shutdown_client()
                # A freshly minted token was immediately rejected -> the
                # credential/session is no longer valid; go to reauth rather
                # than let a second TokenExpired escape to the coordinator.
                raise ConfigEntryAuthFailed(
                    "freshly minted token was rejected"
                ) from err
            except (ApiError, RequestFailed) as err:
                raise UpdateFailed(str(err)) from err
        except (ApiError, RequestFailed) as err:
            raise UpdateFailed(str(err)) from err

    def _collect(self) -> SmartSchoolData:
        client = self._ensure_client()
        students = client.get_students()
        if not students:
            # An unrecognised/empty InitDashboard payload (schema drift or a
            # transient blip) must not be published as "no students", which
            # would wipe every entity. Treat it as a transient failure so HA
            # keeps the last good snapshot.
            raise UpdateFailed("no students discovered (empty InitDashboard payload)")

        homework: dict[str, list[HomeworkItem]] = {}
        full_window: dict[str, bool] = {}
        for s in students:
            items, is_full = self._fetch_homework(client, s)
            homework[s.student_id] = items
            full_window[s.student_id] = is_full

        # The inbox is a bonus, not the job: an inbox outage must not discard
        # the homework fetched just above. Keep the previous message snapshot.
        messages_fresh = True
        if not self._messages_enabled:
            # Switched off in the options: no inbox request at all.
            messages: list[Message] = []
            messages_fresh = False
        else:
            try:
                messages = client.get_messages_inbox()
            except (ApiError, RequestFailed) as err:
                messages_fresh = False
                previous = self.data.messages if self.data else []
                _LOGGER.warning(
                    "Inbox fetch failed (%s); keeping the previous %d message(s)",
                    err,
                    len(previous),
                )
                messages = previous

        return SmartSchoolData(
            students=students,
            homework=homework,
            messages=messages,
            full_window=full_window,
            messages_fresh=messages_fresh,
            messages_enabled=self._messages_enabled,
        )

    def _fetch_homework(
        self, client: WebtopClient, student: Student
    ) -> tuple[list[HomeworkItem], bool]:
        """Try each homework source; a genuine outage propagates as UpdateFailed.

        Returns the items and whether they are a full multi-day window
        (PupilCard) rather than the today-only dashboard fallback.
        """
        last_error: Exception | None = None
        for source in _HOMEWORK_SOURCES:
            try:
                if source == "dashboard":
                    body = client.get_homework(student)
                else:
                    params = self._pupilcard_params(student)
                    if not params:
                        continue
                    body = client.get_homework_pupilcard(params)
                # Stamp dateless rows with "today" in HA's timezone, matching
                # how the sensors compute "today".
                today = dt_util.now().strftime("%Y-%m-%d")
                items = extract(body, source=source, default_date=today)
            except TokenExpired:
                raise
            except (ApiError, RequestFailed) as err:
                last_error = err
                continue
            return items, source == "pupilcard"

        if last_error:
            raise UpdateFailed(f"all homework sources failed: {last_error}")
        # No source produced data and none errored (e.g. no PupilCard params and
        # an empty dashboard): an empty full window, not a partial one.
        return [], True

    @staticmethod
    def _pupilcard_params(student: Student) -> dict[str, Any] | None:
        if student.class_code is None or not student.student_id:
            return None
        return {
            "classCode": student.class_code,
            "moduleID": 11,
            "studentID": student.student_id,
            "studentName": student.name,
            "studyYear": student.study_year,
            "viewType": 0,
            "weekIndex": 0,
        }
