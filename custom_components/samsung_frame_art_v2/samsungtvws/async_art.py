"""
SamsungTVWS - Samsung Smart TV WS API wrapper

Copyright (C) 2019 DSR! <xchwarze@gmail.com>
Copyright (C) 2021 Matthew Garrett <mjg59@srcf.ucam.org>
Copyright (C) 2024,2025 Nick Waterton <n.waterton@outlook.com>

SPDX-License-Identifier: LGPL-3.0
"""

from datetime import datetime
import contextlib
import json
import logging
import random
from pathlib import Path
import asyncio
import aiohttp
from typing import Any, Dict, List, Optional, Union, Callable, Awaitable
from urllib.parse import urlparse
import uuid

from . import exceptions, helper
from .command import SamsungTVCommand
from .async_connection import SamsungTVWSAsyncConnection
from .event import D2D_SERVICE_MESSAGE_EVENT, MS_CHANNEL_READY_EVENT
from .helper import get_ssl_context, is_true

_LOGGING = logging.getLogger(__name__)

ART_ENDPOINT = "com.samsung.art-app"


class ArtChannelEmitCommand(SamsungTVCommand):
    def __init__(self, params: Dict[str, Any]) -> None:
        super().__init__("ms.channel.emit", params)

    @staticmethod
    def art_app_request(data: Dict[str, Any]) -> "ArtChannelEmitCommand":
        return ArtChannelEmitCommand(
            {
                "event": "art_app_request",
                "to": "host",
                "data": json.dumps(data),
            }
        )


class SamsungTVAsyncArt(SamsungTVWSAsyncConnection):
    """Async client for Samsung Frame TV Art Mode API."""

    def __init__(
        self,
        host: str,
        token: Optional[str] = None,
        token_file: Optional[str] = None,
        port: int = 8001,
        timeout: Optional[float] = None,
        key_press_delay: float = 1,
        name: str = "SamsungTvRemote",
    ) -> None:
        """Initialize the art mode client.

        Args:
            host: TV IP address or hostname
            token: Authentication token
            token_file: Path to token file for persistence
            port: WebSocket port (default 8001)
            timeout: Connection timeout in seconds
            key_press_delay: Delay between key presses
            name: Client name for identification
        """
        super().__init__(
            host,
            endpoint=ART_ENDPOINT,
            token=token,
            token_file=token_file,
            port=port,
            timeout=timeout,
            key_press_delay=key_press_delay,
            name=name,
        )
        self.art_uuid: str = str(uuid.uuid4())
        self.art_mode: Optional[bool] = None
        self.session: Optional[aiohttp.ClientSession] = None
        self.lock: asyncio.Lock = asyncio.Lock()
        self.pending_requests: Dict[str, asyncio.Future] = {}
        self.callbacks: Dict[str, Callable] = {}
        # Strong references to fire-and-forget callback tasks (a task with no
        # reference can be garbage-collected mid-flight).
        self._callback_tasks: set = set()
        # Token is read from token_file by the async base class on open()
        # via _get_token_async(). No need for sync pre-check here.

    async def open(self):
        await super().open()

        # Override base class to wait for MS_CHANNEL_READY_EVENT.
        # self.connection is assigned by super().open(), so close() on any
        # failure — including cancellation from an outer timeout — actually
        # tears the socket down instead of leaking a TV session slot.
        try:
            assert self.connection
            data = await self.connection.recv()
            response = helper.process_api_response(data)
            event = response.get("event", "*")
            self._websocket_event(event, response)

            if event != MS_CHANNEL_READY_EVENT:
                raise exceptions.ConnectionFailure(response)
        except BaseException:
            # Suppress cleanup errors so they can't mask the original failure
            # (mirrors the base class).
            with contextlib.suppress(Exception):
                await self.close()
            raise

        return self.connection

    async def close(self):
        """Close the connection and session.

        Properly cleans up:
        - Cancels all pending request futures to prevent memory leaks
        - Clears all callbacks to prevent circular references
        - Closes aiohttp session
        """
        # Cancel all pending requests to prevent memory leaks
        for request_id, future in list(self.pending_requests.items()):
            if not future.done():
                future.cancel()
        self.pending_requests.clear()

        # Clear callbacks to prevent circular references and dangling callbacks
        self.callbacks.clear()

        # Close aiohttp session
        try:
            if self.session and not self.session.closed:
                await self.session.close()
        except Exception:
            pass  # Ignore errors during session close
        finally:
            self.session = None

        await super().close()
   
    async def start_listening(self) -> None:
        # Override base class to process events
        if not self.is_alive():
            await self.open()
        if await super().start_listening(self.process_event):
            try:
                await self.get_artmode()
            except (AssertionError, exceptions.ResponseError):
                # Local patch (2026-07-18): the warm-up get_artmode() uses the
                # default 2s response timeout and raises ResponseError when a
                # Frame in art-standby answers slowly — which previously
                # escaped and made the caller tear down a HEALTHY connection
                # (defeating the 15s connect_timeout). It is best-effort
                # priming; art status arrives via normal polling.
                pass
            
    def get_uuid(self):
        self.art_uuid = str(uuid.uuid4())
        return self.art_uuid
        
    async def wait_for_response(self, request_uuid, timeout=2):
        data = None
        if request_uuid not in self.pending_requests.keys():
            self.pending_requests[request_uuid] = asyncio.Future()
        future = self.pending_requests[request_uuid]
        try:
            response = await asyncio.wait_for(future, timeout)
            data = json.loads(response["data"])
        except asyncio.exceptions.TimeoutError:
            # Covers both a real timeout and being displaced by a later
            # request under the same event key (_send_art_request resolves
            # the loser with TimeoutError).
            pass
        finally:
            # Local patch (2026-07-18): pop in finally — external cancellation
            # (callers wrap these calls in their own asyncio.wait_for)
            # previously skipped the cleanup, leaking a future per slow reply
            # for the lifetime of the connection (and retaining full response
            # payloads once process_event resolved the orphan).
            #
            # Local patch (2026-08-04): only pop OUR future — a displaced
            # waiter unwinding after the key was reused would otherwise
            # delete the winner's future and strand it.
            if self.pending_requests.get(request_uuid) is future:
                self.pending_requests.pop(request_uuid, None)
        if data and data.get("event", "*") == "error":
            raise exceptions.ResponseError(
                f"{json.loads(data['request_data'])['request']} request failed "
                f"with error number {data['error_code']}"
            )
        return data

    async def _send_art_request(
        self,
        request_data: Dict[str, Any],
        wait_for_event: Optional[str] = None,
        timeout: int = 2
    ) -> Optional[Dict[str, Any]]:
        if not request_data.get("id"):
            request_data["id"] = self.get_uuid()            #old api
        request_data["request_id"] = request_data["id"]     #new api
        request_key = wait_for_event or request_data["id"]
        # Local patch (2026-08-04): event-keyed requests (favorite_changed,
        # image_added, ...) reuse a constant key, so two overlapping calls
        # replaced the first waiter's future — orphaning it until its own
        # timeout, and leaking the response payload. Resolve the displaced
        # waiter before replacing it.
        #
        # TimeoutError, NOT cancel(): the orphan is parked inside
        # wait_for_response's asyncio.wait_for, and a cancellation there
        # re-raises CancelledError, which neither wait_for_response's
        # `except TimeoutError` nor ArtModeAPI's `except Exception` catches —
        # it would tear out of whatever service handler made the losing call.
        # A TimeoutError gives that caller the ordinary "no answer" result.
        previous = self.pending_requests.get(request_key)
        if previous is not None and not previous.done():
            previous.set_exception(asyncio.TimeoutError())
            # Mark it retrieved so a displaced waiter that has already gone
            # away can't produce "Future exception was never retrieved".
            previous.add_done_callback(lambda fut: fut.exception())
        self.pending_requests[request_key] = asyncio.Future()
        try:
            await self.start_listening()
            await self.send_command(ArtChannelEmitCommand.art_app_request(request_data))
        except BaseException:
            # Local patch (2026-07-18): the pending future is registered
            # before the open/send — don't leak it when either fails or is
            # cancelled.
            self.pending_requests.pop(request_key, None)
            raise
        return await self.wait_for_response(request_key, timeout)
        
    async def process_event(self, event=None, response=None):
        if event == D2D_SERVICE_MESSAGE_EVENT:
            data = json.loads(response["data"])
            sub_event = data.get("event", "*")
            if 'artmode_status' in sub_event:
                self.art_mode = data['value'] == 'on'
            elif sub_event == 'art_mode_changed':
                self.art_mode = data['status'] == 'on'
            elif sub_event == 'go_to_standby':
                self.art_mode = False
            # NOTE: Removed automatic get_artmode() call on wakeup events.
            # This was causing the TV to wake up during power-off sequence
            # because sending any command to the TV can wake it from standby.
            # The coordinator handles art mode state via callbacks instead.

            # Call event-specific callback if registered
            if sub_event in self.callbacks.keys():
                awaitable = self.callbacks[sub_event](event, response)
                if awaitable:
                    task = asyncio.create_task(awaitable)
                    self._callback_tasks.add(task)
                    task.add_done_callback(self._callback_tasks.discard)

            # Call general callback for all events (used by coordinator)
            if '_all_events' in self.callbacks.keys():
                try:
                    self.callbacks['_all_events'](sub_event, data)
                except Exception:
                    # Local patch (2026-08-04): this used to be a bare pass,
                    # silently eating every failure in the coordinator's whole
                    # art-event chain.
                    _LOGGING.exception(
                        "Error in art event callback for %s", sub_event
                    )

            request_id = data.get('request_id', data.get('id'))
            try:
                if request_id in self.pending_requests.keys():
                    self.pending_requests[request_id].set_result(response)
                elif sub_event in self.pending_requests.keys():
                    self.pending_requests[sub_event].set_result(response)
            except asyncio.exceptions.InvalidStateError:    #already completed
                pass
                
    def set_callback(self, trigger, callback=None):
        if not callback:
            self.callbacks.pop(trigger, None)
        else:
            self.callbacks[trigger] = callback
            
    def get_session(self):
        """Lazy aiohttp session, used by the URL/stream upload paths only."""
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession()
        return self.session

    # Local patch (2026-08-04): the REST helpers that used to live here
    # (_get_rest_api / _get_device_info / supported / on / is_artmode /
    # in_artmode) had no callers anywhere in this integration — power and
    # art-mode truth come from SmartThings and the art websocket — and each
    # of them hit the TV's REST API, a wake-capable path. Removed along with
    # the async_rest import.

    async def get_api_version(self):
        data = await self._send_art_request(
            {"request": "get_api_version"}
        )
        if not data:
            data = await self._send_art_request(
                {"request": "api_version"}
            )
        if not data:
            raise exceptions.ResponseError("No response from TV")
        return data["version"]

    async def get_device_info(self):
        data = await self._send_art_request(
            {"request": "get_device_info"}
        )
        if not data:
            raise exceptions.ResponseError("No response from TV")
        return data

    async def available(self, category=None, timeout=4):
        '''
        category is 'MY-C0004' or 'MY-C0002' where 4 is favourites, 2 is my pictures, and 8 is store
        '''
        data = await self._send_art_request(
            {"request": "get_content_list", "category": category},
            timeout=timeout
        )
        if not data:
            raise exceptions.ResponseError("No response from TV")
        return [ v for v in json.loads(data["content_list"]) if v["category_id"] == category] if category else json.loads(data["content_list"])

    async def get_current(self):
        data = await self._send_art_request(
            {"request": "get_current_artwork"}
        )
        if not data:
            raise exceptions.ResponseError("No response from TV")
        return data
        
    async def set_favourite(self, content_id, status="on"):
        status = "on" if is_true(status) else "off"
        data = await self._send_art_request(
            {   "request": "change_favorite",
                "content_id": content_id,
                "status": status},
            wait_for_event = "favorite_changed"
        )
        if not data:
            raise exceptions.ResponseError("No response from TV")
        return data
        
    async def get_artmode_settings(self, setting=''):
        '''
        setting can be any of 'brightness', 'color_temperature', 'motion_sensitivity',
        'motion_timer', or 'brightness_sensor_setting'
        '''
        data = await self._send_art_request(
            {"request": "get_artmode_settings"}
        )
        if not data:
            raise exceptions.ResponseError("No response from TV")
        data = json.loads(data['data'])
        return next(iter(item for item in data if item['item'] == setting), data)

    async def get_auto_rotation_status(self):
        data = await self._send_art_request(
            {"request": "get_auto_rotation_status"}
        )
        if not data:
            raise exceptions.ResponseError("No response from TV")
        return data
 
    async def set_auto_rotation_status(self, duration=0, type=True, category=2):
        '''
        duration is "off" or "number" where number is duration in minutes. set 0 for 'off'
        slide show type can be "slideshow" or "shuffleslideshow", set True for shuffleslideshow
        category is 'MY-C0004' or 'MY-C0002' where 4 is favourites, 2 is my pictures, and 8 is store
        '''
        data = await self._send_art_request(
            {   "request": "set_auto_rotation_status",
                "value": str(duration) if duration > 0 else "off",
                "category_id": "MY-C000{}".format(category),
                "type": "shuffleslideshow" if type else "slideshow"
            }
        )
        if not data:
            raise exceptions.ResponseError("No response from TV")
        return data

    async def get_slideshow_status(self):
        data = await self._send_art_request(
            {"request": "get_slideshow_status"}
        )
        if not data:
            raise exceptions.ResponseError("No response from TV")
        return data

    async def set_slideshow_status(self, duration=0, type=True, category=2):
        '''
        duration is "off" or "number" where number is duration in minutes. set 0 for 'off'
        slide show type can be "slideshow" or "shuffleslideshow", set True for shuffleslideshow
        category is 'MY-C0004' or 'MY-C0002' where 4 is favourites, 2 is my pictures, and 8 is store
        '''
        data = await self._send_art_request(
            {   "request": "set_slideshow_status",
                "value": str(duration) if duration > 0 else "off",
                "category_id": "MY-C000{}".format(category),
                "type": "shuffleslideshow" if type else "slideshow"
            }
        )
        if not data:
            raise exceptions.ResponseError("No response from TV")
        return data

    async def get_brightness(self):
        data = await self._send_art_request(
            {"request": "get_brightness"}
        )
        if not data:
            data = await self.get_artmode_settings('brightness')
        if not data:
            raise exceptions.ResponseError("No response from TV")
        return data

    async def set_brightness(self, value):
        # "0" to "10"
        data = await self._send_art_request(
            {"request": "set_brightness", "value": value}
        )
        if not data:
            raise exceptions.ResponseError("No response from TV")
        return data
        
    async def get_color_temperature(self):
        data = await self._send_art_request(
            {"request": "get_color_temperature"}
        )
        if not data:
            data = await self.get_artmode_settings('color_temperature')
        if not data:
            raise exceptions.ResponseError("No response from TV")
        return data

    async def set_color_temperature(self, value):
        # "-5" to "5"
        data = await self._send_art_request(
            {"request": "set_color_temperature", "value": value}
        )
        if not data:
            raise exceptions.ResponseError("No response from TV")
        return data
        
    async def set_brightness_sensor_setting(self, value):
        value = "on" if is_true(value) else "off"
        data = await self._send_art_request(
            {"request": "set_brightness_sensor_setting", "value": value}
        )
        if not data:
            raise exceptions.ResponseError("No response from TV")
        return data
        
    async def set_motion_timer(self, value):
        # "off", "5", "15", "30", "60", "120","240" 
        data = await self._send_art_request(
            {"request": "set_motion_timer", "value": value}
        )
        if not data:
            raise exceptions.ResponseError("No response from TV")
        return data
        
    async def set_motion_sensitivity(self, value):
        # "1" to "3"
        data = await self._send_art_request(
            {"request": "set_motion_sensitivity", "value": value}
        )
        if not data:
            raise exceptions.ResponseError("No response from TV")
        return data
 
    async def get_thumbnail_list(self, content_id_list=[]):
        if isinstance(content_id_list, str):
            content_id_list=[content_id_list]
        content_id_list=[{"content_id": id} for id in content_id_list]
        data = await self._send_art_request(
            {
                "request": "get_thumbnail_list",
                "content_id_list": content_id_list,
                "conn_info": {
                    "d2d_mode": "socket",
                    "connection_id": random.randrange(4 * 1024 * 1024 * 1024),
                    "id": self.get_uuid(),
                }
            }
        )
        if not data:
            raise exceptions.ResponseError("No response from TV")
        conn_info = json.loads(data["conn_info"])
        ssl_context = get_ssl_context() if conn_info.get('secured', False) else None
        reader, writer = await asyncio.open_connection(conn_info['ip'], int(conn_info['port']), ssl=ssl_context)
        try:
            total_num_thumbnails = 1
            current_thumb = -1
            thumbnail_data_dict = {}
            while current_thumb+1 < total_num_thumbnails:
                header_len = int.from_bytes(await reader.readexactly(4), "big")
                header = json.loads(await reader.readexactly(header_len))
                thumbnail_data_len = int(header["fileLength"])
                current_thumb = int(header["num"])
                total_num_thumbnails = int(header["total"])
                filename = "{}.{}".format(header["fileID"], header["fileType"])
                thumbnail_data_dict[filename] = await reader.readexactly(thumbnail_data_len)
            return thumbnail_data_dict
        finally:
            writer.close()
            await writer.wait_closed()

    async def get_thumbnail(self, content_id_list=[], as_dict=False):
        if isinstance(content_id_list, str):
            content_id_list=[content_id_list]
        thumbnail_data_dict = {}
        thumbnail_data = None
        for content_id in content_id_list:
            data = await self._send_art_request(
                {
                    "request": "get_thumbnail",
                    "content_id": content_id,
                    "conn_info": {
                        "d2d_mode": "socket",
                        "connection_id": random.randrange(4 * 1024 * 1024 * 1024),
                        "id": self.get_uuid()
                    }
                }
            )
            if not data:
                raise exceptions.ResponseError("No response from TV")
            conn_info = json.loads(data["conn_info"])
            # Use SSL if connection is secured (matching get_thumbnail_list behavior)
            ssl_context = get_ssl_context() if conn_info.get('secured', False) else None
            reader, writer = await asyncio.open_connection(conn_info['ip'], int(conn_info['port']), ssl=ssl_context)
            try:
                header_len = int.from_bytes(await reader.readexactly(4), "big")
                header = json.loads(await reader.readexactly(header_len))
                thumbnail_data_len = int(header["fileLength"])
                thumbnail_data = await reader.readexactly(thumbnail_data_len)
                filename = "{}.{}".format(header["fileID"], header["fileType"])
                thumbnail_data_dict[filename] = thumbnail_data
            finally:
                writer.close()
                await writer.wait_closed()
        return thumbnail_data_dict if as_dict else list(thumbnail_data_dict.values()) if len(content_id_list) > 1 else thumbnail_data

    async def upload(self, file, matte="shadowbox_polar", portrait_matte="shadowbox_polar", file_type="png", date=None, timeout=10, CHUNK_SIZE=64*1024):
        '''
        NOTE: both id's and request_id have to be the same

        Handle uploading images from different source types.
        An image can be one of:
            a) a file path to an image on the local disk
            b) a url for an image on the web
            c) a series of bytes being directly passed to this method
        Both a) and b) will be passed as strings, so we use urlparse to see if it has a scheme,
        which makes it a URL.
        High quality images will be large, and reading them into memory can be inefficient, so we
        define several methods above to yield their contents in CHUNK_SIZE pieces.
        '''
        async def _bytes_chunker(data):
            '''
            Return the bytes in CHUNK_SIZE pieces
            '''
            for pos in range(0, len(data)+1, CHUNK_SIZE):
                yield data[pos: pos+CHUNK_SIZE]

        async def _stream_chunker(url):
            '''
            Stream the image, yielding CHUNK_SIZE pieces
            '''
            # Use self.get_session() to properly manage session lifecycle
            session = self.get_session()
            async with session.get(url) as response:
                response.raise_for_status()  # Raise an exception for bad status codes
                async for chunk in response.content.iter_chunked(CHUNK_SIZE):
                    yield chunk

        async def _file_chunker(pth):
            '''
            Read the image file, yielding CHUNK_SIZE pieces.

            Local patch (2026-08-04): open/read moved off the event loop —
            this runs inside Home Assistant and blocking file I/O in a
            coroutine stalls every other integration.
            '''
            f = await asyncio.to_thread(open, pth, "rb")
            try:
                while True:
                    chunk = await asyncio.to_thread(f.read, CHUNK_SIZE)
                    if not chunk:
                        break  # End of file
                    yield chunk
            finally:
                await asyncio.to_thread(f.close)

        if isinstance(file, str):
            pth = Path(file)
            file_name = pth.stem
            file_type = pth.suffix[1:]
            
            # Check if the string is a URL for a remote image file
            url_parts = urlparse(file)
            if url_parts.scheme:
                # Use self.get_session() to properly manage session lifecycle
                session = self.get_session()
                async with session.head(file) as resp:
                    resp.raise_for_status()  # Raise an exception for bad status codes
                    file_size = int(resp.headers.get("Content-Length", 0))
                chunker = _stream_chunker
            else:
                # It must be a file path
                file_size = pth.stat().st_size
                chunker = _file_chunker
        else:
            # Received the raw bytes for an image. `file_type` must be passed if it is not `.png`
            file_size = len(file)
            chunker = _bytes_chunker

        file_type = file_type.lower()
        if file_type == "jpeg":
            file_type = "jpg"

        if date is None:
            date = datetime.now().strftime("%Y:%m:%d %H:%M:%S")

        data = await self._send_art_request(
            {
                "request": "send_image",
                "file_type": file_type,
                "request_id" : self.get_uuid(),
                "id": self.art_uuid,
                "conn_info": {
                    "d2d_mode": "socket",
                    "connection_id": random.randrange(4 * 1024 * 1024 * 1024),
                    "id": self.art_uuid,
                },
                "image_date": date,
                "matte_id": matte or "none",
                "portrait_matte_id": portrait_matte or "none",
                "file_size": file_size,
            }
        )
        if not data:
            raise exceptions.ResponseError("No response from TV")
        conn_info = json.loads(data["conn_info"])
        header = json.dumps(
            {
                "num": 0,
                "total": 1,
                "fileLength": file_size,
                "fileName": "dummy",
                "fileType": file_type,
                "secKey": conn_info["key"],
                "version": "0.0.1",
            }
        )

        ssl_context = get_ssl_context() if conn_info.get('secured', False) else None
        reader, writer = await asyncio.open_connection(conn_info['ip'], int(conn_info['port']), ssl=ssl_context)
        try:
            writer.write(len(header).to_bytes(4, "big"))
            writer.write(header.encode("ascii"))
            # Send the image contents in chunks
            async for chunk in chunker(file):
                writer.write(chunk)
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
        data = await self.wait_for_response("image_added", timeout=timeout)
        return data["content_id"] if data else None

    async def delete(self, content_id):
        await self.delete_list([content_id])

    async def delete_list(self, content_ids):
        content_id_list = [{"content_id": item} for item in content_ids]
        await self._send_art_request(
            {   "request": "delete_image_list",
                "content_id_list": content_id_list
            }
        )

    async def select_image(self, content_id, category=None, show=True):
        await self._send_art_request(
            {
                "request": "select_image",
                "category_id": category,
                "content_id": content_id,
                "show": show,
            }
        )

    async def get_artmode(self):
        data = await self._send_art_request(
            {
                "request": "get_artmode_status",
            }
        )
        if not data:
            raise exceptions.ResponseError("No response from TV")
        return data["value"]

    async def set_artmode(self, mode):
        mode = "on" if is_true(mode) else "off"
        await self._send_art_request(
            {
                "request": "set_artmode_status",
                "value": mode,
            }
        )
        
    async def get_rotation(self):
        data = await self._send_art_request(
            {"request": "get_current_rotation"}
        )
        if not data:
            raise exceptions.ResponseError("No response from TV")
        return data.get("current_rotation_status",0)

    async def get_photo_filter_list(self):
        data = await self._send_art_request(
            {"request": "get_photo_filter_list"}
        )
        if not data:
            raise exceptions.ResponseError("No response from TV")
        return json.loads(data["filter_list"])

    async def set_photo_filter(self, content_id, filter_id):
        # Local patch (2026-08-04): verify the TV answered, like every other
        # setter here (set_motion_sensitivity et al). This used to discard the
        # response, so the caller reported success even when nothing came back.
        data = await self._send_art_request(
            {
                "request": "set_photo_filter",
                "content_id": content_id,
                "filter_id": filter_id,
            }
        )
        if not data:
            raise exceptions.ResponseError("No response from TV")
        return data

    async def get_matte_list(self, include_colour=False):
        data = await self._send_art_request(
            {"request": "get_matte_list"}
        )
        if not data:
            raise exceptions.ResponseError("No response from TV")
        return (json.loads(data["matte_type_list"]), json.loads(data.get("matte_color_list"))) if include_colour else json.loads(data["matte_type_list"])

    async def change_matte(self, content_id, matte_id=None, portrait_matte=None):
        '''
        matte is name_color eg flexible_polar or none
        NOTE: Not all mattes can be set for all image sizes!
        '''
        art_request = {
                        "request": "change_matte",
                        "content_id": content_id,
                        "matte_id": matte_id or 'none',
                      }
        if portrait_matte:
            art_request["portrait_matte_id"] = portrait_matte
        await self._send_art_request(art_request)
