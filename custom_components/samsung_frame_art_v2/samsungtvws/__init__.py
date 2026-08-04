"""
SamsungTVWS - Samsung Smart TV WS API wrapper

Copyright (C) 2019 DSR! <xchwarze@gmail.com>

SPDX-License-Identifier: LGPL-3.0

Local fork note (2026-08-04): this package used to re-export the synchronous
SamsungTVWS/SamsungTVShortcuts clients, so importing ANY submodule (including
the async ones this integration actually uses) pulled in the entire sync tree
— requests, urllib3 and websocket-client — for dead code. Import the specific
async module you need instead:

    from .samsungtvws.async_remote import SamsungTVWSAsyncRemote
    from .samsungtvws.async_art import SamsungTVAsyncArt
"""

from .version import __version__

__all__ = ["__version__"]
