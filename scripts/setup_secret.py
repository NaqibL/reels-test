"""Create or update the `reel-pipeline` Modal secret by answering prompts.

Run:  python scripts/setup_secret.py
Nothing you type is printed, logged or written to this repository. Values go to a
temporary file that only you can read, are handed to `modal secret create`, and the
file is deleted straight away. Press Enter to skip an optional value.
"""
from __future__ import annotations

import getpass
import os
import secrets
import subprocess
import sys
import tempfile

SECRET_NAME = "reel-pipeline"
REQUIRED = [
    ("TELEGRAM_BOT_TOKEN", "Telegram bot token from @BotFather", True),
    ("OWNER_TELEGRAM_ID", "Your numeric Telegram ID from @userinfobot", False),
    ("R2_ACCOUNT_ID", "Cloudflare account ID", False),
    ("R2_ACCESS_KEY_ID", "R2 access key ID", True),
    ("R2_SECRET_ACCESS_KEY", "R2 secret access key", True),
    ("R2_BUCKET", "R2 bucket name", False),
    ("ANTHROPIC_API_KEY", "Anthropic API key", True),
]
OPTIONAL = [
    ("META_APP_ID", "Meta app ID (Instagram publishing; Enter to skip for now)", False),
    ("META_APP_SECRET", "Meta app secret", True),
    ("IG_USER_ID", "Instagram professional account ID", False),
    ("GRAPH_API_VERSION", "Graph API version, for example v24.0", False),
]
DEFAULTS = {"PLANNER_MODEL": "claude-opus-5-5"}


def ask(label: str, hidden: bool, optional: bool = False) -> str:
    while True:
        value = (getpass.getpass(f"{label}: ") if hidden else input(f"{label}: ")).strip()
        if value or optional:
            return value
        print("  This one is required.")


def main() -> int:
    print(__doc__)
    values: dict[str, str] = {}
    for name, label, hidden in REQUIRED:
        values[name] = ask(label, hidden)
    if not values["OWNER_TELEGRAM_ID"].isdigit():
        print("OWNER_TELEGRAM_ID must be a number.")
        return 1
    model = input(f"Planner model [{DEFAULTS['PLANNER_MODEL']}]: ").strip()
    values["PLANNER_MODEL"] = model or DEFAULTS["PLANNER_MODEL"]
    values["TELEGRAM_WEBHOOK_SECRET"] = secrets.token_hex(24)
    print("\nInstagram publishing (optional; you can re-run this script later):")
    first = ask(OPTIONAL[0][1], OPTIONAL[0][2], optional=True)
    if first:
        values[OPTIONAL[0][0]] = first
        for name, label, hidden in OPTIONAL[1:]:
            values[name] = ask(label, hidden)

    fd, path = tempfile.mkstemp(prefix="reel_secret_", suffix=".env")
    try:
        with os.fdopen(fd, "w") as fh:
            for name, value in values.items():
                if "\n" in value or '"' in value:
                    print(f"{name} contains a quote or line break; enter it in the Modal dashboard instead.")
                    return 1
                fh.write(f'{name}="{value}"\n')
        result = subprocess.run(["modal", "secret", "create", SECRET_NAME, "--from-dotenv", path, "--force"])
    finally:
        os.unlink(path)
    if result.returncode != 0:
        print("\nModal refused the secret. Is the Modal CLI installed and logged in (`modal setup`)?")
        return result.returncode
    print(f"\nSecret `{SECRET_NAME}` saved with {len(values)} values. Next: modal deploy -m app.modal_app")
    return 0


if __name__ == "__main__":
    sys.exit(main())
