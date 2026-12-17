"""Log format for every way the dashboard is started (the systemd unit,
staging's systemd-run, the dev harness).

uvicorn's default format has no timestamps, which made the appended log file
impossible to correlate, and app.* loggers had no handler at all, so their
warnings went through logging's lastResort handler without a level or name.

main.py applies this when the app is imported, which uvicorn does after its
own logging setup, so it takes the place of uvicorn's default config (and of
--log-config / --log-level, which none of our launchers pass).
"""
import logging.config

ACCESS_FORMAT = '%(asctime)s %(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s'

LOGGING_CONFIG = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "default": {
            "()": "uvicorn.logging.DefaultFormatter",
            "fmt": "%(asctime)s %(levelprefix)s %(message)s",
        },
        "access": {
            "()": "uvicorn.logging.AccessFormatter",
            "fmt": ACCESS_FORMAT,
        },
        "named": {
            "()": "uvicorn.logging.DefaultFormatter",
            "fmt": "%(asctime)s %(levelprefix)s %(name)s: %(message)s",
        },
    },
    "handlers": {
        "default": {"class": "logging.StreamHandler", "formatter": "default", "stream": "ext://sys.stderr"},
        "access": {"class": "logging.StreamHandler", "formatter": "access", "stream": "ext://sys.stdout"},
        "named": {"class": "logging.StreamHandler", "formatter": "named", "stream": "ext://sys.stderr"},
    },
    "loggers": {
        "uvicorn": {"handlers": ["default"], "level": "INFO", "propagate": False},
        "uvicorn.error": {"level": "INFO"},
        "uvicorn.access": {"handlers": ["access"], "level": "INFO", "propagate": False},
        "app": {"level": "INFO"},
    },
    # app.* propagates here (so pytest's caplog still sees it); other
    # libraries only reach the log from WARNING up.
    "root": {"handlers": ["named"], "level": "WARNING"},
}


def configure_logging() -> None:
    logging.config.dictConfig(LOGGING_CONFIG)
