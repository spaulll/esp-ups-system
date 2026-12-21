#!/usr/bin/env python3
"""Run PlatformIO's espota uploader in-process with OTA_PASSWORD from env.

The stock espota upload path passes the password on the espota child process
command line and enables espota's debug option dump, exposing the secret in
the process list and upload logs. This custom uploader reads OTA_PASSWORD from
the environment only and calls espota.serve() directly, so the password stays
in process memory and never appears in argv or log output.
"""
import argparse
import importlib.util
import logging
import os
import random
import sys


def _load_espota(path):
    spec = importlib.util.spec_from_file_location("espota_inproc", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load espota.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main(argv=None, env=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--espota", required=True)
    parser.add_argument("--host", required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--port", type=int, default=3232)
    parser.add_argument("--timeout", type=int, default=10)
    args = parser.parse_args(argv)

    env = os.environ if env is None else env
    password = env.get("OTA_PASSWORD", "")
    if not password:
        print("ota_upload: OTA_PASSWORD not set in environment",
              file=sys.stderr)
        return 1

    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    espota = _load_espota(args.espota)
    espota.PROGRESS = True
    espota.TIMEOUT = args.timeout
    host_port = random.randint(10000, 60000)
    return espota.serve(args.host, "0.0.0.0", args.port, host_port,
                        password, args.image, espota.FLASH)


if __name__ == "__main__":
    sys.exit(main())
