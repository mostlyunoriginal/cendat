"""What tests of the two ways a data reply is taken in share.

A run's first work's reply is read as it arrives, by a transport that can give it
so. :func:`reads_whole` makes a transport one that cannot: it only says when a
reply had arrived and asks for a turn to decode it in, and gives the reply whole.
Then every reply is taken in as those that go out behind another are: read whole,
decoded, checked after its arrival."""

import dataclasses


class OnlyWhole:
    """``SendContext.decoding`` without ``receive``."""

    def __init__(self, decoding):
        self.arrived, self.turn = decoding.arrived, decoding.turn


def reads_whole(transport):
    """``transport``, which gives every reply whole from here."""
    send = transport.send

    def whole(request, context):
        if context.decoding is not None:
            context = dataclasses.replace(context, decoding=OnlyWhole(context.decoding))
        return send(request, context)

    transport.send = whole
    return transport
