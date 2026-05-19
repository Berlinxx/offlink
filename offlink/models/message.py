"""Message model"""
from dataclasses import dataclass, field
from offlink.models.enums import MsgType
import uuid
import time


@dataclass
class Message:
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    type: MsgType = MsgType.TEXT
    sender_id: str = ""
    content: str = ""
    timestamp: float = field(default_factory=time.time)
    ack_required: bool = True

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "type": self.type.value,
            "sender_id": self.sender_id,
            "content": self.content,
            "timestamp": self.timestamp,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Message":
        return cls(
            id=data.get("id", str(uuid.uuid4())),
            type=MsgType(data.get("type", "text")),
            sender_id=data.get("sender_id", ""),
            content=data.get("content", ""),
            timestamp=data.get("timestamp", time.time()),
        )
