# Google Calendar setup (optional)

By default the receptionist keeps its calendar in SQLite, and nothing here is needed. With the steps below, every visit it books, moves or cancels also shows up in a real Google Calendar, and anything else in that calendar counts as busy time. Visits and customers still live in SQLite, which is what the approval rules read.

I use a Gmail account made only for this demo and a calendar made only for it. I recommend the same: the receptionist treats every event in the calendar as busy, and it writes to it.

It takes me about 20 minutes. You need the project already running as in the README (`uv sync`, `.env`, `uv run receptionist seed`).

## 1. Create a Google Cloud project

1. Sign in to <https://console.cloud.google.com> with the demo account.
2. Open the project picker at the top, choose **New project**, give it a name (I use `ai-receptionist`) and create it. Make sure it is the selected project before going on.

## 2. Turn on the Calendar API

1. Go to **APIs & Services → Library**.
2. Search for **Google Calendar API**, open it and click **Enable**.

## 3. Set up the consent screen

1. Go to **APIs & Services → OAuth consent screen** (it opens the **Google Auth Platform**) and click **Get started**.
2. App information: any app name, and the demo account as the support email.
3. Audience: **External**.
4. Contact information: the demo account again. Accept the policy and click **Create**.
5. In **Audience**, leave the publishing status as **Testing** and, under **Test users**, add the demo account.

There is no need to add scopes in **Data access**: the app asks for one scope, `calendar.events`, at sign-in.

## 4. Create the OAuth client

1. In **Clients**, click **Create client**.
2. Application type: **Desktop app**. Any name.
3. Copy the **Client ID** and the **Client secret** now: Google may not show the secret again. If it offers a JSON download, that file is ignored by git, but nothing here needs it.

Put both in `.env`:

```
GOOGLE_OAUTH_CLIENT_ID=<client ID>
GOOGLE_OAUTH_CLIENT_SECRET=<client secret>
```

## 5. Make a calendar for the demo

1. Open <https://calendar.google.com> with the demo account.
2. Next to **Other calendars**, click **+** → **Create new calendar**. Name it (I use `AI Receptionist demo`). I set its time zone to the business's (`BUSINESS_TZ`, `America/Chicago` by default) so the hours on screen match what the receptionist says.
3. Open the calendar's **Settings**, scroll to **Integrate calendar** and copy the **Calendar ID** (it ends in `@group.calendar.google.com`).

Put it in `.env`:

```
GOOGLE_CALENDAR_ID=<calendar ID>
```

## 6. Sign in once

```bash
uv run receptionist google-auth               # opens the default browser
uv run receptionist google-auth --no-browser  # only prints the link
```

I use `--no-browser`: my default browser profile is not the demo account, so I copy the printed link into a window that is signed in to it.

Pick the demo account. Google warns that it hasn't verified the app. That is expected for an app in Testing, so click **Continue**, allow access to the calendar's events, and go back to the terminal. It prints `Saved the token in data/google-token.json`. The token is readable only by your user and ignored by git.

After this the client ID and secret are not used again. Only the token and `GOOGLE_CALENDAR_ID` are.

## 7. Check it

```bash
uv run receptionist serve
```

It needs `RECEPTIONIST_MODEL` in `.env`, as in the README; I test with `claude-haiku-5-5`, which costs a fraction of a cent here. It prints `Visits also go to Google Calendar (GOOGLE_CALENDAR_ID is set).` before loading the speech models. Open <http://localhost:8000>, book a visit in the chat, and it shows up in the demo calendar, named after the service and the customer.

Google shows the event in the time zone of whoever is looking, so a 9 AM visit in Chicago shows as 12 PM if your Google Calendar is set to Brasília time. The event itself is right.

If the calendar can't be read, `serve` and `chat` stop before any paid call and say why.

## Good to know

- **The sign-in lasts 7 days.** Google gives apps in Testing a refresh token that expires after a week. When it does, `serve` stops with a message: run `uv run receptionist google-auth` again. Do it shortly before a recording.
- **To go back to SQLite only**, leave `GOOGLE_CALENDAR_ID` empty. Nothing else changes.
- Visits from the seed are not in Google until one is moved; then it gets an event at its new time.
- To revoke access: <https://myaccount.google.com/permissions> with the demo account, and delete `data/google-token.json`.
