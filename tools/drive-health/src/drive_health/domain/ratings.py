"""Attach manufacturer figures to a reading."""

from __future__ import annotations

import tomllib
from dataclasses import replace
from importlib.resources import files

from drive_health.domain.models import Drive, Rating


def load_ratings() -> tuple[Rating, ...]:
    text = files("drive_health.domain").joinpath("ratings.toml").read_text(encoding="utf-8")
    return tuple(Rating(**row) for row in tomllib.loads(text)["rating"])


def rate(drive: Drive, ratings: tuple[Rating, ...]) -> Drive:
    for rating in ratings:
        if drive.model.startswith(rating.model_prefix):
            values = dict(drive.values)
            media = drive.media
            if rating.rotation_rpm and "nominal_rotation_rpm" not in values:
                values["nominal_rotation_rpm"] = rating.rotation_rpm
                media = "hdd"
            return replace(drive, rating=rating, values=values, media=media)
    return drive
