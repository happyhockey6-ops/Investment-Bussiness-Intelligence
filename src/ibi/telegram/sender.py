"""Public interface to the outbound Telegram transport."""

from ibi.core.telegram_transport import Sender, SendError

__all__ = ["SendError", "Sender"]
