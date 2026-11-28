"""Versioned lossless JSON storage; readers accept both legacy and compact rows."""
import base64
import binascii
import json
import zlib

MAX_JSON_BYTES = 64 * 1024 * 1024
MARKER = 'zlib-json-v1'


def compact(raw):
    if not isinstance(raw, str) or len(raw) < 4096:
        return raw
    parsed = json.loads(raw)
    if isinstance(parsed, dict) and parsed.get('$storage') == MARKER:
        return raw
    data = raw.encode('utf-8')
    if len(data) > MAX_JSON_BYTES:
        return raw
    packed = json.dumps({'$storage': MARKER, 'bytes': len(data),
                         'data': base64.b64encode(zlib.compress(data, 6)).decode('ascii')}, separators=(',', ':'))
    return packed if len(packed) < len(raw) * .8 else raw


def dumps(value, **kwargs):
    return compact(json.dumps(value, **kwargs))


def loads(value, **kwargs):
    parsed = json.loads(value, **kwargs)
    if not isinstance(parsed, dict) or parsed.get('$storage') != MARKER:
        return parsed
    try:
        size = parsed['bytes']
        if type(size) is not int or not 0 < size <= MAX_JSON_BYTES:
            raise ValueError('Invalid compact JSON length')
        decoder = zlib.decompressobj()
        raw = decoder.decompress(base64.b64decode(parsed['data'], validate=True), size + 1)
        if len(raw) != size or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
            raise ValueError('Invalid compact JSON payload')
        return json.loads(raw.decode('utf-8'), **kwargs)
    except (KeyError, ValueError, TypeError, zlib.error, binascii.Error, UnicodeDecodeError):
        raise json.JSONDecodeError('Invalid compact stored JSON', '', 0) from None
