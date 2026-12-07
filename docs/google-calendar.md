# Setting up the bot's Google Calendar

meetnotes only joins meetings the bot was **invited to**. That works by giving the bot its
own Google account and connecting *that account's* calendar to Vexa. Vexa never sees your
personal calendar.

## 1. Create a Google account for the bot

Create a normal Google account, for example `acme.notes@gmail.com`. A Google Workspace
account in your company domain also works (see the note in step 3).

## 2. Let invitations appear automatically

By default, Google only adds invitations from known senders to the calendar. Change that so
every invitation shows up without anyone accepting it:

1. Sign in to <https://calendar.google.com> as the bot.
2. Open **Settings** (gear icon) → **General** → **Event settings**.
3. Set **Add invitations to my calendar** to **From everyone**.

## 3. Copy the secret iCal address

1. In **Settings**, under **Settings for my calendars** on the left, click the bot's
   calendar.
2. Open **Integrate calendar**.
3. Copy **Secret address in iCal format** (it ends in `basic.ics`).

Treat this address like a password: anyone with it can read the bot's calendar.
meetnotes passes it to Vexa during setup and does not store it in `.env`.

> **Google Workspace accounts:** the secret address is only shown if your Workspace
> admin allows external sharing of calendars (Admin console → Apps → Google Workspace →
> Calendar → Sharing settings → *External sharing options for primary calendars*). If you
> can't change that, use a personal Gmail account for the bot.

## 4. Register it

Run `meetnotes setup` and paste the address when asked. The wizard registers it in Vexa
with auto-join on and prints how many upcoming events were imported.

## 5. Use it

Invite the bot's email to any event that has a Google Meet, Zoom or Teams link, like any
other guest. The bot joins from one minute before the start time and up to ten minutes
after. New invitations are picked up on Vexa's next calendar sync.

Notes:

- For recurring meetings, Vexa tracks the next occurrence; later occurrences are picked
  up as they come.
- Some meetings make guests wait in a lobby. Someone in the meeting has to admit the bot;
  if nobody does, the meeting is marked `skipped` in `meetnotes status`.
- Tell participants that the meeting is being recorded.
