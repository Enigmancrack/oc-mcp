"""Newline-delimited JSON framing for the MCP stdio transport.

One JSON object per line, UTF-8, no Content-Length headers.
"""

import json

MAX_MESSAGE_BYTES = 4 * 1024 * 1024

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


class JsonRpcError(Exception):
    """Base class for transport-level JSON-RPC failures."""


class JsonRpcParseError(JsonRpcError):
    """A line was not valid UTF-8 JSON."""


class JsonRpcTooLarge(JsonRpcError):
    """A single message exceeded MAX_MESSAGE_BYTES."""


def _is_binary(stream):
    return "b" in getattr(stream, "mode", "") or isinstance(stream, (bytes, bytearray))


def _read_line(stream, limit):
    return stream.readline(limit)


def read_message(stream):
    """Read one JSON object from *stream*.

    Returns None on EOF. Blank lines are skipped. Raises JsonRpcParseError on
    invalid JSON and JsonRpcTooLarge when a message exceeds MAX_MESSAGE_BYTES.
    """
    limit = MAX_MESSAGE_BYTES + 2
    while True:
        line = _read_line(stream, limit)
        if not line:
            return None
        if isinstance(line, (bytes, bytearray)):
            payload = bytes(line).rstrip(b"\r\n")
            too_large = len(payload) > MAX_MESSAGE_BYTES
            try:
                text = payload.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise JsonRpcParseError("invalid UTF-8: %s" % exc) from exc
        else:
            text = str(line).rstrip("\r\n")
            too_large = len(text.encode("utf-8")) > MAX_MESSAGE_BYTES
        if too_large:
            raise JsonRpcTooLarge(
                "message exceeds MAX_MESSAGE_BYTES (%d)" % MAX_MESSAGE_BYTES
            )
        if not text.strip():
            continue
        try:
            msg = json.loads(text)
        except ValueError as exc:
            raise JsonRpcParseError("invalid JSON: %s" % exc) from exc
        if not isinstance(msg, dict):
            raise JsonRpcParseError("message is not a JSON object")
        return msg


def write_message(stream, obj):
    """Write one JSON object as a single line and flush."""
    text = json.dumps(obj, ensure_ascii=False) + "\n"
    try:
        stream.write(text)
    except TypeError:
        stream.write(text.encode("utf-8"))
    stream.flush()


def error_response(id, code, message, data=None):
    error = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": id, "error": error}


def result_response(id, result):
    return {"jsonrpc": "2.0", "id": id, "result": result}
