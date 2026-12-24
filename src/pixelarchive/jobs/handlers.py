"""Import every module that registers job handlers. Workers call load_handlers() at start."""

import importlib

HANDLER_MODULES = (
    "pixelarchive.jobs.queue",
    "pixelarchive.services.pipeline",
    "pixelarchive.services.renditions",
    "pixelarchive.services.maintenance",
    "pixelarchive.services.backup",
    "pixelarchive.services.analysis",
    "pixelarchive.services.search.docs",
    "pixelarchive.services.webhooks",
    "pixelarchive.services.exports",
    "pixelarchive.services.concepts",
    "pixelarchive.services.people",
    "pixelarchive.services.events",
    "pixelarchive.services.watch",
    "pixelarchive.services.invites",
    "pixelarchive.services.resets",
    "pixelarchive.services.mail",
    "pixelarchive.services.model_trial",
)


def load_handlers() -> None:
    for name in HANDLER_MODULES:
        importlib.import_module(name)
