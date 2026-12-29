""" The text of a Modbus/TCP frame in the logs, the same for the client and the server. """


def frame_text(frame: bytes, is_tx: bool) -> str:
    """Format a frame sent (Tx) or received (Rx): the MBAP header in brackets, then the PDU, in hexadecimal, like
    "Tx [8F 8A 00 00 00 06 01] 03 00 00 00 02"."""
    mbap, pdu = frame[:7].hex(' ').upper(), frame[7:].hex(' ').upper()
    return f'{"Tx" if is_tx else "Rx"} [{mbap}] {pdu}'.rstrip()
