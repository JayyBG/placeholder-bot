SECURE BOT PACKAGE

Secrets are deliberately kept outside the Python source:
- .env contains the Discord token and other private configuration.
- accounts.json contains device-auth credentials.
- Do not commit either file to GitHub or send them to other people.

The Python code reads these values at runtime and avoids printing credential values
or raw API error bodies.

IMPORTANT:
The Discord bot token and device-auth credentials uploaded with the original
project should be treated as exposed. Rotate/revoke them before production use,
then replace the values in the local .env/accounts.json files.

Run:
  python bot.py
