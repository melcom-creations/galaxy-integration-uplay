"""Minimal reader for the protobuf wire format used by the Ubisoft Connect cache files."""

VARINT = 0
FIXED64 = 1
LENGTH_DELIMITED = 2
FIXED32 = 5


class ProtobufError(ValueError):
    pass


def read_varint(data, pos, end):
    """Return the varint found at `pos` and the position that follows it."""
    value = 0
    shift = 0
    while pos < end and shift < 64:
        byte = data[pos]
        pos += 1
        if shift == 63 and byte > 1:
            raise ProtobufError("Protobuf varint exceeds 64 bits")
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, pos
        shift += 7
    raise ProtobufError("Invalid protobuf varint")


def iter_fields(data):
    """Yield (field number, wire type, value) for every field of a message."""
    end = len(data)
    pos = 0
    while pos < end:
        tag, pos = read_varint(data, pos, end)
        number = tag >> 3
        wire = tag & 7
        if not 0 < number < (1 << 29):
            raise ProtobufError("Invalid protobuf field number")
        if wire == VARINT:
            value, pos = read_varint(data, pos, end)
            yield number, wire, value
            continue
        if wire == LENGTH_DELIMITED:
            size, pos = read_varint(data, pos, end)
        elif wire == FIXED64:
            size = 8
        elif wire == FIXED32:
            size = 4
        else:
            raise ProtobufError(f"Unsupported protobuf wire type {wire}")
        if size > end - pos:
            raise ProtobufError("Truncated protobuf field")
        yield number, wire, data[pos:pos + size]
        pos += size
