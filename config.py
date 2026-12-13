import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[2] / ".env")


def setting(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def csv_setting(name: str) -> list[str]:
    return [value.strip().rstrip("/") for value in setting(name).split(",") if value.strip()]
