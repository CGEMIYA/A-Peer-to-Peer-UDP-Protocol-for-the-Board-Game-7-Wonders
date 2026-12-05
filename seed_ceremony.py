
import hashlib
import hmac
import secrets

# Result codes of on_commit / on_reveal.
OK = "OK"
DUPLICATE = "DUPLICATE"                      # already have this; ignore
COMMITMENT_MISMATCH = "COMMITMENT_MISMATCH"  # SHA256(nonce) != commitment
OUT_OF_PHASE = "OUT_OF_PHASE"                # reveal with no prior commit / unknown peer
MALFORMED_MESSAGE = "MALFORMED_MESSAGE"      # bad / missing field


def generate_nonce() -> bytes:
    #A fresh 256-bit nonce
    return secrets.token_bytes(32)


def commitment_of(nonce: bytes) -> str:
    return hashlib.sha256(nonce).hexdigest()


def verify_reveal(commitment_hex: str, nonce: bytes) -> bool:
    return hmac.compare_digest(commitment_of(nonce), commitment_hex)


def compute_seed(nonces: dict) -> bytes:
    h = hashlib.sha256()
    for peer_id in sorted(nonces):
        h.update(nonces[peer_id])
    return h.digest()


def _is_hex(s, length):
    return (
        isinstance(s, str)
        and len(s) == length
        and all(c in "0123456789abcdef" for c in s)
    )


class SeedCeremony:
    #Tracks one peer's view of the commit-reveal barrier.

    def __init__(self, my_peer_id: int, live_peer_ids, nonce: bytes = None):
        self.my_peer_id = my_peer_id
        self.live = set(live_peer_ids)
        if my_peer_id not in self.live:
            raise ValueError("my_peer_id must be in live_peer_ids")
        self._nonce = nonce if nonce is not None else generate_nonce()
        self._commits = {my_peer_id: commitment_of(self._nonce)}
        self._reveals = {my_peer_id: self._nonce}
        self.mismatched = set()   # peers whose reveal failed verification
        self.dropped = set()      # peers removed from the live set

    # ---- outbound payloads ----
    def my_commit_payload(self) -> dict:
        return {"commitment": self._commits[self.my_peer_id]}

    def my_reveal_payload(self) -> dict:
        return {"nonce": self._nonce.hex()}

    # ---- inbound ----
    def on_commit(self, peer_id: int, payload: dict) -> str:
        if peer_id not in self.live:
            return OUT_OF_PHASE
        c = payload.get("commitment") if isinstance(payload, dict) else None
        if not _is_hex(c, 64):
            return MALFORMED_MESSAGE
        if peer_id in self._commits:
            return DUPLICATE
        self._commits[peer_id] = c
        return OK

    def on_reveal(self, peer_id: int, payload: dict) -> str:
        #Verify a reveal against that peer's earlier commitment.
        if peer_id not in self.live:
            return OUT_OF_PHASE
        n = payload.get("nonce") if isinstance(payload, dict) else None
        if not _is_hex(n, 64):
            return MALFORMED_MESSAGE
        if peer_id not in self._commits:
            return OUT_OF_PHASE  # reliable channels are ordered: commit must come first
        if peer_id in self._reveals:
            return DUPLICATE
        nonce = bytes.fromhex(n)
        if not verify_reveal(self._commits[peer_id], nonce):
            self.mismatched.add(peer_id)
            self.drop_peer(peer_id)
            return COMMITMENT_MISMATCH
        self._reveals[peer_id] = nonce
        return OK

    # ---- barriers ----
    def have_all_commits(self) -> bool:
        return all(p in self._commits for p in self.live)

    def can_reveal(self) -> bool:
        #reveal only after one SEED_COMMIT from every live participant
        return self.have_all_commits()

    def have_all_reveals(self) -> bool:
        return all(p in self._reveals for p in self.live)

    def is_complete(self) -> bool:
        return self.have_all_commits() and self.have_all_reveals()

    def missing_commits(self) -> set:
        return {p for p in self.live if p not in self._commits}

    def missing_reveals(self) -> set:
        return {p for p in self.live if p not in self._reveals}

    def drop_peer(self, peer_id: int) -> None:
        if peer_id == self.my_peer_id:
            return
        self.live.discard(peer_id)
        self.dropped.add(peer_id)

    # ---- result ----
    def seed(self) -> bytes:
        if not self.is_complete():
            raise RuntimeError("ceremony not complete: missing commits or reveals")
        return compute_seed({p: self._reveals[p] for p in self.live})

    @property
    def live_peers(self) -> list:
        return sorted(self.live)
