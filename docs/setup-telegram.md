# Telegram Setup

These steps apply to both Docker and the local Python runtime.

## Create The Bot

1. Open Telegram and message `@BotFather`.
2. Run `/newbot` and follow the prompts.
3. Copy the bot token.

## Find Your User Id

1. Message `@userinfobot` in Telegram.
2. Copy the numeric id.

The app silently ignores all commands from other Telegram users.

## Save The Settings

Use the env file that matches your runtime:

Docker:

```powershell
Copy-Item .\compose.env.example .\compose.env
notepad .\compose.env
```

Set `TELEGRAM_BOT_TOKEN` and `ALLOWED_TELEGRAM_USER_ID` in `compose.env`.

Local Python:

```powershell
Copy-Item .\.env.example .\.env
notepad .\.env
```

Set `TELEGRAM_BOT_TOKEN` and `ALLOWED_TELEGRAM_USER_ID` in `.env`.

## Start The Chat

Before scheduled digests can reach you, open a direct chat with your bot and send:

```text
/start
```

Telegram does not allow bots to initiate a direct conversation until the user has started one.
