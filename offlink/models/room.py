"""Room model"""
from dataclasses import dataclass, field
from offlink.models.peer import Peer
from typing import Dict
import time


@dataclass
class Room:
    id: str = ""
    name: str = "default"
    peers: Dict[str, Peer] = field(default_factory=dict)
    call_active: bool = False
    created_at: float = field(default_factory=time.time)

    def add_peer(self, peer: Peer):
        self.peers[peer.id] = peer

    def remove_peer(self, peer_id: str):
        self.peers.pop(peer_id, None)

    def get_peer(self, peer_id: str) -> Peer | None:
        return self.peers.get(peer_id)

    @property
    def peer_count(self) -> int:
        return len(self.peers)

    @property
    def online_peers(self) -> list[Peer]:
        return [p for p in self.peers.values() if p.status.name == "ONLINE"]
