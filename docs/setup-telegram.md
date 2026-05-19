# Telegram Setup

## Create The Bot

1. Open Telegram and message `@BotFather`.
2. Run `/newbot` and follow the prompts.
3. Copy the bot token into `.env` as `TELEGRAM_BOT_TOKEN`.

## Find Your User Id

1. Message `@userinfobot` in Telegram.
2. Copy the numeric id into `.env` as `ALLOWED_TELEGRAM_USER_ID`.

The app silently ignores all commands from other Telegram users.

## Start The Chat

Before scheduled digests can reach you, open a direct chat with your bot and send:

```text
/start
```

Telegram does not allow bots to initiate a direct conversation until the user has started one.
