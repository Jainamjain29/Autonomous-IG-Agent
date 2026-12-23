"""Test package initializer.

Opts out of automatic .env loading so unit tests never read a developer's real .env.
"""
import os

os.environ.setdefault("IG_AGENT_DISABLE_DOTENV", "1")
