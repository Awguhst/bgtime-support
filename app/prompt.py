"""The system prompt: the bot document, the live channel list and the service notice."""
from __future__ import annotations

from .context import ContextFiles


def build_system_prompt(context: ContextFiles, channel_names: dict[str, str]) -> str:
    bot = context.read(ContextFiles.BOT)
    status = context.read(ContextFiles.STATUS)
    names = sorted(set(channel_names.values()), key=str.lower)
    if names:
        channels = (f"# Channels in the program guide right now ({len(names)} channels)\n\n" + ", ".join(names)
                    + "\n\nRead from bgtime.tv; refreshed hourly. This list is what BGTime offers today "
                      "and wins over the snapshot in the document above.")
    else:
        channels = ("# Channels in the program guide right now\n\nNot available at the moment (the site could "
                    "not be read); use the snapshot list in the document above.")
    return f"{bot}\n\n{channels}\n\n# Current service status\n\n{status}"
