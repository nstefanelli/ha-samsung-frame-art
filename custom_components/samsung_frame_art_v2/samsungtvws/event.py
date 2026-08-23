"""
SamsungTVWS - Samsung Smart TV WS API wrapper

Copyright (C) 2019 DSR! <xchwarze@gmail.com>

SPDX-License-Identifier: LGPL-3.0
"""


D2D_SERVICE_MESSAGE_EVENT = "d2d_service_message"
ED_EDENTV_UPDATE_EVENT = "ed.edenTV.update"
MS_CHANNEL_CONNECT_EVENT = "ms.channel.connect"
MS_CHANNEL_READY_EVENT = "ms.channel.ready"
MS_CHANNEL_UNAUTHORIZED = "ms.channel.unauthorized"
MS_CHANNEL_TIMEOUT = "ms.channel.timeOut"
MS_ERROR_EVENT = "ms.error"
MS_VOICEAPP_HIDE_EVENT = "ms.voiceApp.hide"

IGNORE_EVENTS_AT_STARTUP = (ED_EDENTV_UPDATE_EVENT, MS_VOICEAPP_HIDE_EVENT)


