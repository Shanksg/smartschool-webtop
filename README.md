# SmartSchool Homework Monitor

Monitors SmartSchool (Webtop) for new **homework** and new **school messages**,
pushing both to Home Assistant over MQTT plus any Apprise channel (Telegram,
Discord, email, webhooks).

It also ships as a [native Home Assistant integration](#home-assistant-integration--native-entities-no-mqtt),
installable through the Marketplace or HACS on older Home Assistant versions.

## How authentication works — read this first

**SmartSchool cannot be logged into programmatically.** Login is gated behind a
reCAPTCHA "I'm not a robot" checkbox, verified server-side. Username and
password alone are rejected before the credentials are even checked, so no
script — this one, or any library — can mint a token unattended.

What *does* work: every data endpoint authenticates with a single `webToken`
cookie and needs no captcha.

**Best: unattended renewal.** The monitor can mint its own tokens from a
`bioLogin` credential via `user/loginByBio` (no password, no captcha). The
credential lasts ~1 year, so one browser login keeps the monitor running for a
year with **zero** manual pasting. Set it up once — see
[EXTRACT_BIO.md](EXTRACT_BIO.md). This is the recommended path.

**Fallback: paste a token.** Without a `bioLogin`, paste a `webToken` into
`config/token.txt` (9 hours, or ~6 months with the remember-me trick — see
[Getting a long-lived token](#getting-a-long-lived-token-6-months)). If it dies
you get a Home Assistant notification; write a new value and the daemon picks it
up within one cycle, no restart.

### Token lifetime: 9 hours, or ~6 months with remember-me

A plain `webToken` lasts **9 hours** (issued `15:46:06`, `Expires 00:46:06` —
observed directly). One paste covers a school day.

**But if `saveRememberMe=1` is set before you log in, the token lasts ~6
months** (measured: `Expires 2027-03-02`, ~180 days). This account's login page
does not render a remember-me checkbox, so set the cookie by hand — see
[Getting a long-lived token](#getting-a-long-lived-token-6-months). One paste
then covers half a year, which is as close to set-and-forget as this gets.

The token **cannot be extended**:

- No endpoint (`CheckToken`, `CheckBackgroundToken`, `InitDashboard`,
  `GetMenuCounters`, `RefreshPushTokens`, `getInput`) ever returns a
  `Set-Cookie` with a new `webToken`. `TOKEN_ROTATE_MINUTES` is a *health
  check*, not a refresh — polling more often detects death sooner, it does not
  postpone it.
- `user/ChangeUser` does mint a fresh token from the current cookie, but it
  refused every call after the first and appears to create a *competing*
  session: the original token died early while a second one existed. The
  monitor deliberately never calls it.

So the monitor predicts expiry from `obtained_at + TOKEN_TTL_HOURS` and warns
`TOKEN_WARN_MINUTES` ahead of time, letting you swap the token before a check
fails. The prediction is an **upper bound** — a token already part-way through
its life when pasted will die sooner — so a `401` is still treated as the
authoritative signal.

### Automated renewal (solved 2026-09-03)

The monitor **can** renew itself, via `user/loginByBio` replaying a
browser-registered `bioLogin` credential — verified end to end. Set it up with
[EXTRACT_BIO.md](EXTRACT_BIO.md). What does *not* work, for the record:

| Avenue | Result |
|---|---|
| `LoginByUserNameAndPassword` | reCAPTCHA checkbox, server-verified. Rejects before checking the password. |
| `CheckBackgroundToken` / any endpoint | Never returns `Set-Cookie`. Nothing to refresh. |
| `user/ChangeUser` | Mints a token, but rate-limits and creates a *competing* session that kills the original. |
| Self-registered `writeBio` credential | `writeBio` registers and `isBioExist` confirms it, but `loginByBio` rejects a *self*-registered credential. Only a **browser-registered** `bioLogin` is accepted — which is exactly what [EXTRACT_BIO.md](EXTRACT_BIO.md) captures. The key params were `param5="true"` (isMobile) and an empty `deviceId`. |

Untried: `user/LoginByOneTimePassword` (the SMS/email login button) — no longer
needed now that renewal works.

### One session per account

The web `webToken` is a single session, and re-authenticating this account
elsewhere can invalidate it. A browser/web re-login definitely does (an OTP
re-login killed it during development). Whether the iPhone app does is
**unclear**: the token survived immediately after an app login, but was found
dead hours later with no obvious cause — so treat any re-login on this account
as potentially session-ending. A *different* account never matters.

If the token dies you get the `token_status = expired` notification; redo the
long-lived-token steps. This is also why the monitor never calls `ChangeUser`:
minting a second web token for the same account would kill the one it is using.

## Getting a long-lived token (~6 months)

Do this once. It makes the `webToken` last ~6 months instead of 9 hours.

1. Go to <https://webtop.smartschool.co.il> (log out first if you are in).
2. Open the DevTools Console and run:
   ```js
   document.cookie = "saveRememberMe=1; path=/; domain=.smartschool.co.il"
   ```
   (Chrome makes you type `allow pasting` first.) The cookie has a ~10-minute
   life, so log in right after.
3. Log in — the OTP (SMS/email) button works and needs no captcha.
4. DevTools → Application → Cookies → copy the **`webToken`** value into the
   first line of `config/token.txt`.
5. In the same cookie view, copy the **`webToken` Expires** date onto the
   **second line** of `config/token.txt` (so the monitor predicts expiry
   correctly instead of assuming 9 hours):
   ```
   <the long webToken value>
   2027-03-02T14:03:26.466Z
   ```

The expiry line is optional — without it the monitor assumes 9 hours and warns
early, which is merely conservative, not wrong.

> **One session per account.** Do not log in again elsewhere (phone, another
> browser) while the monitor runs — it invalidates the token. If you must,
> just repeat the steps above.

## Setup

```bash
pip install -r requirements.txt
cp .env.example .env        # fill in NOTIFIERS / MQTT_*
```

Then give the monitor credentials, either:

- **Recommended (self-renewing):** set up `config/bio_credentials.json` once —
  see [EXTRACT_BIO.md](EXTRACT_BIO.md). The monitor mints its own tokens for
  ~a year and `config/token.txt` becomes optional.
- **Or paste a token:** put a `webToken` into `config/token.txt` — see
  [Getting a long-lived token](#getting-a-long-lived-token-6-months).

`config/` is gitignored, so nothing you put there is ever committed.

### Verify the token and the API

```bash
python3 token_test.py
```

This is read-only — it sends no notifications and publishes nothing. It reports
token liveness, the students and class params discovered at runtime, whether
the token rotates, and an A/B of both homework endpoints.

Verified results on 2026-09-03 with a fresh token:

| Check | Result |
|---|---|
| `CheckToken` | token valid |
| `InitDashboard` | 1 student, `classCode=4`, `classNum=1` |
| `CheckBackgroundToken` | responds `status=true`, no rotation |
| `PupilCard/GetPupilLessonsAndHomework` | **works** — 6 days, real homework |
| `dashboard/GetHomeWork` | works, but today only and no per-row dates |

**The February `"view is blocked"` was never a block.** It was a stale request:
`config.yaml` had `classCode=3`, `studyYear=2026` and an old encrypted
`studentID` frozen into it, while the student had moved up a grade. The same
call succeeds with runtime-discovered params. Nothing school-year specific is
hardcoded any more.

### Run

```bash
python3 run.py                 # local process
docker compose up -d --build   # container
```

When updating an existing standalone install, reinstall `requirements.txt` and
restart the process, or rebuild and restart the container with the command above.

## Configuration

All runtime settings are environment variables (see `.env.example`):

| Variable | Default | Purpose |
|---|---|---|
| `NOTIFIERS` | — | Comma-separated Apprise URLs |
| `MQTT_BROKER` / `MQTT_PORT` | — / `1883` | Home Assistant MQTT discovery |
| `MQTT_USER` / `MQTT_PASS` | — | MQTT credentials |
| `SCHEDULES` | `12:00,16:00,20:00` | Homework check times |
| `TOKEN_ROTATE_MINUTES` | `20` | Session keep-alive interval (stay under 30) |
| `SEED_QUIETLY` | `1` | First sighting records existing homework/messages without notifying |
| `MESSAGES_ENABLED` | `1` | Also monitor the school message inbox |
| `TOKEN_TTL_HOURS` | `9` | Assumed lifetime when `token.txt` has no expiry line (a remember-me token is ~6 months; record its real expiry instead) |
| `TOKEN_WARN_MINUTES` | `45` | Warn this far before the predicted expiry |
| `NO_HOMEWORK_VALUES` | (see below) | Values a teacher types to mean "no homework" |
| `VERIFY_TLS` | `1` | Set `0` only behind a TLS-intercepting proxy |

### Notification behaviour

Any newly detected assignment notifies, **whatever its date**. The endpoint
returns a six-day window (past, today and tomorrow), so a today-only filter —
what this repo used to do — dropped most of it: real homework entered for
yesterday or tomorrow never reached you.

Teachers often type `אין` ("none") instead of leaving the field blank. Those
are treated as *no homework*: `אין`, `אין שיעורי בית`, `לא הוזן`, `ללא`,
`none`, `n/a`, `-`. Override the list with `NO_HOMEWORK_VALUES`.

The first time a student is seen, the visible week is recorded silently so you
do not get a burst of "new" homework that is simply pre-existing.

`config/config.yaml` is **optional**. Students and their class codes are
discovered at runtime from `dashboard/InitDashboard`, so nothing school-year
specific is hardcoded. Use it only to override a display name:

```yaml
students:
  - name: "Display Name"
    student_id: "<encrypted id from token_test.py>"
```

## Message inbox

Alongside homework, the monitor polls `messageBox/GetMessagesInbox` and
notifies about messages it has not seen before. Set `MESSAGES_ENABLED=0` to
turn it off.

Notable details:

- Identity is subject + sender + timestamp, deliberately **excluding** the read
  flag — marking a message read in the browser must not make it look new.
- The inbox is account-level, not per-student, so it gets its own Home
  Assistant device (`SmartSchool - Messages`) rather than hanging off a child.
- An inbox failure never costs you the homework check; they are independent.

## Home Assistant entities

There are two ways to get these entities, matching the two run paths. Pick one —
they publish overlapping sensors and running both duplicates them.

### Standalone daemon — via MQTT discovery

Run the daemon (`python3 run.py` / Docker) with `MQTT_*` set, and it publishes
the sensors below over MQTT discovery. Setup details, automations and a
dashboard card are in [`HOME_ASSISTANT_SETUP.md`](HOME_ASSISTANT_SETUP.md).

Per student:

| Sensor | Meaning |
|---|---|
| Homework Count | due today |
| Homework This Week | everything in the six-day window |
| Homework Upcoming | today and later |
| Homework Details | rendered list; falls back to the week when nothing is due today |
| Last Check | timestamp of the last successful run |
| Token Status | `ok` / `expired` — alert on this to know when to re-paste |
| Token Hours Left | predicted hours until expiry |

Plus a `SmartSchool - Messages` device:

| Sensor | Meaning |
|---|---|
| Messages Unread | unread count |
| Messages Total | messages in the inbox page |
| Latest Message | newest subject |
| Messages Details | rendered list, `*` marks unread |
| Messages Last Check | timestamp of the last inbox poll |

### Home Assistant integration — native entities (no MQTT)

The integration under `custom_components/smartschool/` produces the same sensors
as native entities, set up through the UI, with the coordinator renewing its own
token via `bioLogin`. No MQTT broker required.

Requires **Home Assistant 2026.9.0 or newer**.

**Install via Marketplace (Home Assistant 2026.11 or later).**

1. Open **Settings → Marketplace → Add from link**.
2. Enter `https://github.com/Shanksg/smartschool-webtop`. Connect GitHub if
   prompted and choose **Integration** if asked for a type.
3. Open **SmartSchool (Webtop)**, install the latest release, and restart
   Home Assistant.

Home Assistant moves existing HACS installs and custom repositories to the
Marketplace automatically during the upgrade to 2026.11.
[Marketplace documentation](https://www.home-assistant.io/integrations/marketplace/#coming-from-hacs)

**Install via HACS (Home Assistant 2026.9 or 2026.10).** In [HACS](https://hacs.xyz),
open **⋮ → Custom repositories** and add
`https://github.com/Shanksg/smartschool-webtop` as an **Integration**.
Open **SmartSchool (Webtop)**, choose **Download**, pick the latest release,
and restart Home Assistant.

**Or install manually.** Copy the folder into your Home Assistant config
directory, then restart Home Assistant:

```bash
cp -r custom_components/smartschool <HA_CONFIG>/custom_components/smartschool
```

**Configure.** Settings → Devices & Services → **Add Integration** →
*SmartSchool*. The config flow asks for the values from the browser's
`loginByBio` request — capture them once as described in
[EXTRACT_BIO.md](EXTRACT_BIO.md):

| Field | Notes |
|---|---|
| bioLogin id | the `bioLogin` credential blob |
| uniqueId | device unique id from the same request |
| selectedUser | selected user id (optional) |
| deviceId | usually empty |
| isMobile | leave on |

Entities created:

- **Per student** (device `SmartSchool - <name>`): Homework Count (due today),
  Homework This Week, Homework Upcoming, Homework Details, and a Homework
  to-do list.
- **Inbox** (device `SmartSchool - Messages`): Messages Unread, Total, Latest,
  Details.

`Homework Details` shows today's items when any are due and falls back to the
whole visible week only when nothing is due today — the same contract as the
MQTT path. When the preferred PupilCard endpoint is unavailable and the
integration falls back to the today-only dashboard, `This Week` and `Upcoming`
report **unknown** rather than a misleadingly small number.

For dashboard cards, `Homework Details` also has two structured attributes:

| Attribute | Contents |
|---|---|
| `items` | The whole visible window as a list — `date`, `subject`, `teacher`, `homework`, `description` for each item, sorted by date — even on a day when `text` shows only today's homework |
| `full_window` | `false` when only the today-only fallback answered, so a card can say the week is unavailable rather than empty |

`text` and `items` are live-only: they are kept out of the recorder's history,
since they change every poll. The sensor state is still recorded.

**Across school years.** SmartSchool's student ids can change when the school
year rolls over. Each student keeps the devices, entities and event history
they started with: a new id is matched back to the same child by name. If the
match is ambiguous (for example two children with the same name), the new id
is treated as a new student rather than merged into the wrong one.

**When the credential stops working** (revoked, or the ~1-year `bioLogin`
lifetime has passed), Home Assistant shows a **Reconnect SmartSchool** prompt.
Paste fresh `loginByBio` values (see [EXTRACT_BIO.md](EXTRACT_BIO.md)); they are
checked before saving, and the existing entry and entities are kept. If none
of the students those values can see match the ones already set up (by id or
name), the form warns that they may belong to a different account and asks you
to confirm before saving — so a mix-up cannot silently swap in another family's
students. To add a second account, use **Add Integration** instead.

#### Homework to-do lists

Each student's device also has a **Homework** to-do list — open it from
**To-do lists** in the sidebar, the to-do card, or Assist. One item per
assignment:

| Field | Value |
|---|---|
| Title | Subject |
| Due | The due date (blank when only the today-only fallback answered) |
| Description | Homework and teacher |

Items whose due date has passed start out **completed**. Tick or untick an
item to override that; the choice is saved straight away and survives
restarts. The list is tick-off only: SmartSchool is the source of truth, so
items cannot be renamed, re-dated, edited, added or deleted here.

What you tick is stored privately per account in
`.storage/smartschool.todo.<entry_id>` — item fingerprints, statuses and
dates only, never school content — and deleted when you remove the
integration.

#### Options

Settings → Devices & services → **SmartSchool** → **Configure**:

| Option | Default | Notes |
|---|---|---|
| Polling interval | 30 min | 15–360 minutes. Each check is a few requests to SmartSchool. |
| Monitor the message inbox | on | When off, the inbox is not checked and the message sensors show *unavailable*. Messages that arrive while it is off are announced when you switch it back on. |

Saving the options reloads the integration.

#### Diagnostics

For a bug report: the SmartSchool integration page → ⋮ → **Download
diagnostics**. The file contains the integration's settings with the
credential fields redacted, whether the last check succeeded (errors by type
only), and counts per student — homework items, inbox messages, stored history.
Students appear as `student_1`, `student_2`, …; no names, ids or school content
are included.

#### Automation events

When a poll finds a new item, the integration fires an event on the Home
Assistant event bus. Use it as the trigger of an automation (for example to
send a Telegram message); the events themselves send no notifications.

| Event | Payload |
|---|---|
| `smartschool_new_homework` | `entry_id`, `device_id`, `student_id`, `student_name`, `item_id`, `subject`, `homework`, `date`, `teacher`, `description`, `date_is_synthetic` |
| `smartschool_new_message` | `entry_id`, `device_id`, `item_id`, `subject`, `sender`, `sent_at`, `has_read`, `has_files` |

`device_id` is the student's (or the Messages) device. Filter on `entry_id`
if you have more than one account configured. To watch them live: Developer
Tools → Events → listen to `smartschool_new_homework`.

- The first successful poll after setup is silent: it records what is already
  there instead of announcing it. The same applies after an upgrade from 0.1.0,
  which kept no history.
- Each item fires once. Marking a message read does not fire again.
- History survives restarts and reloads. Items that arrived while Home
  Assistant was offline fire at the first poll after it starts, as long as
  they are still listed upstream; nothing already announced is repeated.
- History is stored per account in `.storage/smartschool.history.<entry_id>`.
  It holds only item fingerprints (hashes) and dates, never school content,
  and is deleted when you remove the integration. Items absent upstream for
  90 days are forgotten.
- Payloads carry school content for your own automations; credentials and
  raw API responses are never included.

## Layout

```
smartschool/               standalone daemon (Docker / python3 run.py)
  client.py      Webtop API client (cookie auth, rotation, endpoint map)
  session.py     token load/save/rotate (hand-pasted vs cached)
  homework.py    extractors for both homework endpoint shapes
  state.py       seen-item tracking (homework and messages)
  notifiers.py   Apprise + Home Assistant MQTT
  monitor.py     scheduler daemon
  config.py      paths + settings
custom_components/smartschool/   native Home Assistant integration
  api/           the core above, vendored (stdlib logging, no loguru)
  coordinator.py DataUpdateCoordinator (self-renewing auth, executor-wrapped)
  sensor.py      native HA entities: per-student homework + inbox device
  events.py      smartschool_new_homework / smartschool_new_message events
  students.py    stable per-student keys (survive an encrypted-id change)
  todo.py        per-student homework to-do lists (tick-off only)
  config_flow.py UI setup, reauthentication and options for the bioLogin credential
  diagnostics.py redacted diagnostics download (no credentials, ids or content)
hacs.json        Marketplace and HACS metadata (minimum Home Assistant version)
tests/           offline tests with stubbed Webtop requests
token_test.py    live token/API diagnostics
bio_test.py      verifies the loginByBio renewal setup (see EXTRACT_BIO.md)
```

Two ways to run it: the **standalone daemon** (Docker / `python3 run.py`,
pushing to MQTT + Apprise), or the **Home Assistant integration** under
`custom_components/` (native entities and UI setup).

The endpoint map was derived from the SmartSchool web client, reimplemented
synchronously and extended with token renewal and session keep-alive. Password
login is deliberately not used, for the captcha reason above.

## Testing

Run the standalone suite in a Python 3.12 environment.

```bash
pip install -r requirements-dev.txt
python3 -m pytest tests/ -q
```

The integration tests need Home Assistant 2026.9.0 or newer, which requires
Python 3.14. They skip if Home Assistant is missing or older than the minimum.
Run the full suite in a separate environment to use Home Assistant's
dependencies. The tests stub Webtop requests.

```bash
python3.14 -m venv venv && . venv/bin/activate
pip install "homeassistant==2026.12.2" pytest loguru schedule pyyaml apprise paho-mqtt
python -m pytest tests/ -q
```

CI runs the full suite on Home Assistant 2026.9.0 and 2026.12.2, along with
HACS and hassfest validation.

## License

[MIT](LICENSE) — a permissive, OSI-approved open-source license. Free to use,
modify, and distribute.
