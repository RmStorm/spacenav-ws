"""Basic WAMP V1 protocol."""

import asyncio
import logging
import random
import string
from collections.abc import Callable
from enum import IntEnum
from types import CoroutineType
from typing import Any, ClassVar, NamedTuple

from fastapi import WebSocket


def _rand_id(length: int) -> str:
    """Generate a random alphanumeric identifier of length `length`."""
    return "".join(random.choices(string.ascii_uppercase + string.digits, k=length))


class WAMP_MSG_TYPE(IntEnum):
    """WAMP v1 message type numeric identifiers."""

    WELCOME = 0
    PREFIX = 1
    CALL = 2
    CALLRESULT = 3
    CALLERROR = 4
    SUBSCRIBE = 5
    UNSUBSCRIBE = 6
    PUBLISH = 7
    EVENT = 8


class WampMessage(tuple[Any, ...]):
    """Base class for typed WAMP v1 wire messages with automatic type registration."""

    REGISTRY: dict[WAMP_MSG_TYPE, type["WampMessage"]] = {}
    MSG_TYPE: ClassVar[WAMP_MSG_TYPE]

    def __init_subclass__(cls) -> None:
        """Register each WampMessage subclass in REGISTRY by its MSG_TYPE."""
        super().__init_subclass__()
        WampMessage.REGISTRY[cls.MSG_TYPE] = cls

    def serialize(self) -> list[Any]:
        """Serialize message fields without the leading message-type integer."""
        return list(self)

    def serialize_with_msg_id(self) -> list[Any]:
        """Serialize the message as a JSON-ready list prefixed with its WAMP_MSG_TYPE."""
        return [self.MSG_TYPE, *self.serialize()]


class Welcome(NamedTuple("WelcomeBase", [("session_id", str), ("version", int), ("server_ident", str)]), WampMessage):
    """WAMP WELCOME message sent by the server upon WebSocket accept."""

    MSG_TYPE: ClassVar[WAMP_MSG_TYPE] = WAMP_MSG_TYPE.WELCOME


class Prefix(NamedTuple("PrefixBase", [("prefix", str), ("uri", str)]), WampMessage):
    """WAMP PREFIX message binding a CURIE shorthand prefix to a full URI."""

    MSG_TYPE: ClassVar[WAMP_MSG_TYPE] = WAMP_MSG_TYPE.PREFIX


class Call(NamedTuple("CallBase", [("call_id", str), ("proc_uri", str), ("args", list[Any])]), WampMessage):
    """WAMP CALL message invoking a remote procedure."""

    MSG_TYPE: ClassVar[WAMP_MSG_TYPE] = WAMP_MSG_TYPE.CALL

    def __new__(cls, call_id: str, proc_uri: str, *args: Any):
        """Construct a Call message collecting trailing positional arguments into `args`."""
        return super().__new__(cls, call_id, proc_uri, list(args))

    def serialize(self) -> list[Any]:
        """Serialize call fields with `args` unpacked inline."""
        return [self.call_id, self.proc_uri, *self.args]

    @classmethod
    def create(cls, proc_uri: str, *args: Any):
        """Create a new Call message with a freshly generated random call ID."""
        return Call(_rand_id(18), proc_uri, *args)


class CallResult(NamedTuple("CallResultBase", [("call_id", str), ("result", Any)]), WampMessage):
    """WAMP CALLRESULT message carrying the return value of a successful RPC."""

    MSG_TYPE: ClassVar[WAMP_MSG_TYPE] = WAMP_MSG_TYPE.CALLRESULT


class CallError(NamedTuple("CallErrorBase", [("call_id", str), ("error_uri", str), ("desc", str), ("details", Any | None)]), WampMessage):
    """WAMP CALLERROR message reporting an RPC failure."""

    MSG_TYPE: ClassVar[WAMP_MSG_TYPE] = WAMP_MSG_TYPE.CALLERROR

    def __new__(cls, call_id: str, error_uri: str, desc: str, details: Any | None = None):
        """Construct a CallError message with optional error details."""
        return super().__new__(cls, call_id, error_uri, desc, details)


class Subscribe(NamedTuple("SubscribeBase", [("topic", str)]), WampMessage):
    """WAMP SUBSCRIBE message subscribing to a topic URI."""

    MSG_TYPE: ClassVar[WAMP_MSG_TYPE] = WAMP_MSG_TYPE.SUBSCRIBE


class Unsubscribe(NamedTuple("UnsubscribeBase", [("topic", str)]), WampMessage):
    """WAMP UNSUBSCRIBE message unsubscribing from a topic URI."""

    MSG_TYPE: ClassVar[WAMP_MSG_TYPE] = WAMP_MSG_TYPE.UNSUBSCRIBE


class Publish(NamedTuple("PublishBase", [("topic", str), ("payload", Any)]), WampMessage):
    """WAMP PUBLISH message publishing a payload to a topic URI."""

    MSG_TYPE: ClassVar[WAMP_MSG_TYPE] = WAMP_MSG_TYPE.PUBLISH


class Event(NamedTuple("EventBase", [("topic", str), ("payload", Any)]), WampMessage):
    """WAMP EVENT message delivering a topic event payload to a subscriber."""

    MSG_TYPE: ClassVar[WAMP_MSG_TYPE] = WAMP_MSG_TYPE.EVENT


class WampProtocol:
    """
    https://wamp-proto.org/wamp_bp_latest_ietf.html#name-session-establishment Offcourse nothing is compliant and the Onshape client doesn't even send a HELLO lol.
    """

    def __init__(self, websocket: WebSocket):
        """Initialize the WAMP v1 protocol handler around an accepted or pending WebSocket."""
        self._socket = websocket
        self._server_id = "snbridge v0.0.1"
        self._session_id = _rand_id(16)

        self.prefixes = {}
        self.call_handlers: dict[str, Callable[..., CoroutineType[Any, Any, None]]] = {}
        self.subscribe_handlers: dict[str, Callable[[Subscribe], CoroutineType[Any, Any, None]]] = {}

    async def begin(self):
        """Accept the WebSocket with the `wamp` subprotocol and send the initial WELCOME message."""
        await self._socket.accept(subprotocol="wamp")
        await self.send_message(Welcome(self._session_id, 1, self._server_id))

    async def send_message(self, msg: WampMessage):
        """Serialize and send a WAMP message as JSON over the WebSocket."""
        logging.debug(f"sending WAMP message: {msg=}")
        await self._socket.send_json(msg.serialize_with_msg_id())

    async def next_message(self) -> WampMessage:
        """Receive and decode the next incoming JSON frame into a typed WampMessage."""
        data = await self._socket.receive_json()
        msg_type = WAMP_MSG_TYPE(data[0])
        msg = WampMessage.REGISTRY[msg_type](*data[1:])
        logging.debug(f"received WAMP message: {msg=}")
        return msg

    async def run_message_handler(self, msg: WampMessage):
        """Dispatch an incoming WAMP message to its corresponding `handle_<type>` method."""
        handler = getattr(self, f"handle_{msg.MSG_TYPE.name.lower()}", self._handle_unimplemented_msg)
        return await handler(msg)

    async def _handle_unimplemented_msg(self, msg: WampMessage):
        """Log a warning for any WAMP message type without a dedicated handler."""
        logging.warning("Unhandled WAMP message type: %s", msg.MSG_TYPE)

    async def handle_prefix(self, msg: Prefix):
        """Store a CURIE prefix mapping sent by the client."""
        self.prefixes[msg.prefix] = msg.uri

    async def handle_call(self, msg: Call):
        """Resolve and execute a registered RPC handler, replying with CallResult or CallError."""
        rpc_name = self.resolve(msg.proc_uri)
        rpc = self.call_handlers.get(rpc_name)

        if rpc is None:
            logging.warning("Unhandled WAMP RPC: %s", msg.proc_uri)
            await self.send_message(CallError(msg.call_id, "wamp.error.not_found", f"RPC {msg.proc_uri!r} not registered", details=None))
        else:
            await self.send_message(CallResult(msg.call_id, await rpc(*msg.args)))

    async def handle_subscribe(self, msg: Subscribe):
        """Resolve a subscription topic URI and invoke its registered subscribe handler."""
        topic = self.resolve(msg.topic)
        handler = self.subscribe_handlers.get(topic)
        if handler is None:
            logging.warning("Unknown subscribable: %s", topic)
        else:
            logging.debug(f"handle subscribe to '{topic}' by calling: {handler}")
            await handler(msg)

    async def handle_callresult(self, msg: CallResult):
        """Default handler for unexpected incoming CallResult messages."""
        logging.warning("No callresult handler for msg: %s", msg)

    async def handle_callerror(self, msg: CallError):
        """Default handler for unexpected incoming CallError messages."""
        logging.warning("No callerror handler for msg: %s", msg)

    def resolve(self, uri: str) -> str:
        """Resolve a CURIE-prefixed URI using registered prefixes, leaving full URIs intact."""
        if ":" not in uri:
            return uri
        prefix, res = uri.split(":", 1)
        if prefix in self.prefixes:
            return self.prefixes[prefix] + res
        return uri


class WampSession:
    """Manage a WAMP v1 WebSocket session and track in-flight client RPC calls."""

    def __init__(self, websocket: WebSocket):
        """Initialize a WAMP session and wire CallResult/CallError callbacks for RPC tracking."""
        self.wamp = WampProtocol(websocket)

        self.in_flight_rpcs: dict[str, dict[str, Any]] = {}

        self.wamp.handle_callresult = self.handle_callresult
        self.wamp.handle_callerror = self.handle_callerror

    async def start_wamp_message_stream(self):
        """Continuously receive incoming WAMP messages and dispatch each in a background task."""
        while True:
            msg = await self.wamp.next_message()
            asyncio.create_task(self.wamp.run_message_handler(msg))

    async def client_rpc(self, controller_uri: str, method: str, *args: Any):
        """Send an RPC wrapped in a WAMP EVENT to the client and await its CallResult or CallError."""
        call = Call.create(method, "", *args)
        rpc: dict[str, Any] = {"gate": asyncio.Event(), "result": None, "error": None}
        self.in_flight_rpcs[call.call_id] = rpc
        try:
            await self.wamp.send_message(Event(controller_uri, call.serialize_with_msg_id()))
            await rpc["gate"].wait()
        finally:
            self.in_flight_rpcs.pop(call.call_id, None)

        if rpc["error"] is not None:
            logging.error('Encountered error "%s" during %s', rpc["error"], call)
            raise ValueError(rpc["error"])
        return rpc["result"]

    async def handle_callresult(self, msg: CallResult):
        """Resolve an in-flight RPC future with the returned result payload."""
        rpc = self.in_flight_rpcs.get(msg.call_id)
        if rpc is None:
            logging.warning("Received CallResult for unknown call_id: %s", msg.call_id)
            return
        rpc["result"] = msg.result
        rpc["gate"].set()

    async def handle_callerror(self, msg: CallError):
        """Reject an in-flight RPC future with the returned error URI and description."""
        rpc = self.in_flight_rpcs.get(msg.call_id)
        if rpc is None:
            logging.warning("Received CallError for unknown call_id: %s", msg.call_id)
            return
        rpc["error"] = (msg.error_uri, msg.desc)
        rpc["gate"].set()
