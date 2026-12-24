# lwbnd — Stage 1

## Included
- `/rank`
- `/tune frequency:104.7`
- SQLite persistence in `lwbnd.db`
- Server-only slash-command registration
- Startup creation of missing level/reward roles
- No privileged Discord intents and no message-content access

## Windows setup
1. Install Python 3.11 or newer from https://www.python.org/downloads/
   During installation, enable "Add Python to PATH".
2. Extract this folder somewhere easy to find, such as your Desktop.
3. Rename `.env.example` to `.env`.
4. Open `.env` in Notepad and replace `PASTE_YOUR_BOT_TOKEN_HERE` with your bot token.
5. Open Command Prompt in this folder.
6. Run:
   py -m pip install -r requirements.txt
7. Run:
   py bot.py

Keep `.env` private. Never send your bot token to anyone.

## Discord setup
- Invite the bot to nosgnl with Manage Roles, View Channels, Send Messages,
  Read Message History, and Use Application Commands.
- Move the lwbnd bot role above Static, Listener, Runner, Insider, Ghost,
  Interceptor, and 104.7.
- All three privileged intents must remain OFF in the Developer Portal.
- Slash commands are synced only to the configured server.

## Stage 1 notes
- `/rank` and `/tune` replies are private (ephemeral).
- `/tune` accepts `104.7`; the first successful tune gives 100 XP.
- `/tune` has a 30-second cooldown.
- Level 0 -> 1 costs 100 XP; level 1 -> 2 costs 200 XP, and so on.
- Signal remains at 0 until Stage 2.
- The configured channel IDs are checked at startup. `/tune` is not restricted
  to a particular channel.
- `MOD_ROLE_ID` is reserved for the later moderator-command stage.
