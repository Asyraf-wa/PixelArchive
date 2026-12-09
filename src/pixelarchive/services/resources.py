"""Shared, long-lived helpers for jobs and CLI commands."""

from typing import cast

from pixelarchive.config import Settings
from pixelarchive.jobs.worker import JobContext
from pixelarchive.media.compress import Compressor
from pixelarchive.media.metadata import ExifTool
from pixelarchive.storage import Storage, storage_from_settings


def exiftool(ctx: JobContext) -> ExifTool:
    return cast(ExifTool, ctx.resource("exiftool", lambda: ExifTool(ctx.settings.media.exiftool)))


def storage(ctx: JobContext) -> Storage:
    return cast(Storage, ctx.resource("storage", lambda: storage_from_settings(ctx.settings)))


def compressor(ctx: JobContext) -> Compressor:
    def make() -> Compressor:
        s: Settings = ctx.settings
        return Compressor(
            s.compression, exiftool=exiftool(ctx), cjxl=s.media.cjxl, djxl=s.media.djxl
        )

    return cast(Compressor, ctx.resource("compressor", make))
