import os
import sys

# Use the project's tested dependencies even when launched with system Python.
# This must run before importing Discord or any optional party dependencies.
if __name__ == "__main__":
    project_env = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".venv")
    project_python = os.path.join(project_env, "Scripts", "python.exe") if os.name == "nt" else os.path.join(project_env, "bin", "python")
    if (os.path.isfile(project_python)
            and os.path.realpath(sys.prefix) != os.path.realpath(project_env)):
        os.execv(project_python, [project_python, os.path.abspath(__file__), *sys.argv[1:]])

# Many fortnitepy clients (XMPP + HTTP each) quickly exceed the default
# file-descriptor soft limit, causing "Too many open files" -> connection
# errors. Raise the soft limit to the hard limit as early as possible.
try:
    import resource
    _soft, _hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    _target = _hard if _hard not in (resource.RLIM_INFINITY, -1) else 10240
    _target = min(_target, 65535)
    if _target > _soft:
        resource.setrlimit(resource.RLIMIT_NOFILE, (_target, _hard))
        print(f"[BOT] Raised open-file limit: {_soft} -> {_target}")
except Exception:
    pass

import asyncio
import traceback

import discord
from discord.ext import commands
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN", "").strip()

PLACEHOLDER = "PUT_YOUR_SECOND_DISCORD_BOT_TOKEN_HERE"

if not TOKEN or TOKEN == PLACEHOLDER:
    print("=" * 60)
    print("ERROR: Discord bot token has not been added.")
    print("")
    print("Open the .env file in this folder and change:")
    print(f"DISCORD_TOKEN={PLACEHOLDER}")
    print("")
    print("to your real Discord BOT token.")
    print("=" * 60)
    input("Press Enter to close...")
    raise SystemExit(1)

intents = discord.Intents.default()

bot = commands.Bot(
    command_prefix="!",
    intents=intents
)

@bot.event
async def on_ready():
    print("=" * 60)
    print(f"Discord logged in as: {bot.user}")
    print("=" * 60)

    try:
        synced = await bot.tree.sync()
        print(f"Synced {len(synced)} slash commands.")
    except Exception as e:
        print(f"Command sync failed: {e}")
        traceback.print_exc()

async def main():
    async with bot:
        print("[BOT] Loading lobby_bot.py...")
        await bot.load_extension("lobby_bot")
        print("[BOT] Lobby cog loaded.")
        print("[BOT] Connecting to Discord...")
        await bot.start(TOKEN)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n[BOT] Stopped.")
    except discord.LoginFailure:
        print("=" * 60)
        print("ERROR: Discord rejected the token in .env.")
        print("Make sure you used the BOT TOKEN, not the Public Key or Application ID.")
        print("=" * 60)
        input("Press Enter to close...")
    except Exception as e:
        print("=" * 60)
        print(f"BOT STARTUP ERROR: {type(e).__name__}: {e}")
        print("=" * 60)
        traceback.print_exc()
        input("Press Enter to close...")
