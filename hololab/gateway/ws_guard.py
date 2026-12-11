"""Preserve node Pong deadlines while Uvicorn itself pauses socket reads."""
from uvicorn.protocols.websockets.websockets_sansio_impl import WebSocketsSansIOProtocol


class NodeReadPauseWebSocket(WebSocketsSansIOProtocol):
    # The application-level node liveness checker still runs with its normal
    # timeout. This grace is only for a transport we know we have paused.
    _read_pause_grace_s = 120.0
    _recheck_s = 1.0

    def send_keepalive_ping(self):
        self._paused_pong_deadline = False
        return super().send_keepalive_ping()

    def keepalive_timeout(self):
        if (
            self.scope.get("path") == "/ws/node"
            and not self.close_sent
            and not self.transport.is_closing()
            and self.ping_timeout is not None
            and self.ping_sent_at is not None
            and self.loop.time() - self.ping_sent_at
                < self.ping_timeout + self._read_pause_grace_s
        ):
            if self.read_paused:
                self._paused_pong_deadline = True
                self.pong_timer = self.loop.call_later(self._recheck_s, self.keepalive_timeout)
                return
            if self._paused_pong_deadline:
                # Give the transport one turn to deliver buffered control bytes
                # after ASGI receive releases backpressure.
                self._paused_pong_deadline = False
                self.pong_timer = self.loop.call_later(self._recheck_s, self.keepalive_timeout)
                return
        return super().keepalive_timeout()
