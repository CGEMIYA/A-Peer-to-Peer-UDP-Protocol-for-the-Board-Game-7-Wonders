# A-Peer-to-Peer-UDP-Protocol-for-the-Board-Game-7-Wonders
A Peer-to-Peer UDP Protocol for the Board Game 7 Wonders

THIS SHOULD CONTAIN
Build and run instructions, including how to enable verbose mode
Work Distribution Matrix (see Groupings section)
AI Usage section — all tools used and how they were used
Any known limitations or deviations from the RFC


python peer_cli.py --room <room num> --name <name> --log-file name.log --verbose
## Commands while activating peer_cli.py
|Commands| Purpose |
| :--- | :---: |
| peers | list peers and whether they are live
| stats         |     per-channel stats (seq, ACK, RTO, last_rtt_ms)
| ping 2       |      PING peer 2 and print the RTT (Any peer can be pinged)
| gm hello    |       group chat to everyone
| dm 2 hi    |      direct message to peer 2 (Any peer can be direct message)
| verbose on/off  |    toggle verbose mode at runtime
| quit |              quit the session


## Terminal UI (ui.py)
At your turn the prompt now shows your board, both neighbours, the trade market, the war
comparison and, for every card, what it does and exactly how it would be paid for
(own production / chain / AUTO-TRADE with seller, price and total).

    python peer_cli.py --room <room> --name <name> [--verbose] [--log-file x.log]

Extra commands at the `choose>` prompt (info only, nothing is sent on the network):
`me`, `left`, `right`, `table`, `market`, `war`, `score`, `wonder`, `discards`, `hand`, `help`.
Play with `<index> <B|W|D>` (e.g. `2 b`), then Enter to confirm.
After every turn a "what happened" report lists each player's action, all trades and coin changes;
after every Age a military results table is printed.
Tip: use `--log-file` so verbose protocol logging does not mix into the game screen.

# 7 Wonders — Peer-to-Peer (P2P) Implementation

A decentralized, peer-to-peer Python implementation of the board game **7 Wonders** communicating over UDP without a central server.

---

## Team Task Distribution

| Task / Feature | Member 1 (ROCA) | Member 2 (ZYRE) | Member 3 (GWEN) | Member 4 (JUSTINE) |
| :--- | :---: | :---: | :---: | :---: |
| UDP socket handling, message framing, and per-peer channel management | ✅ | | | |
| Lobby Phase: presence gossip, roster convergence, session formation | ✅ | | | |
| Randomness Ceremony & Ring/Wonder/Guild derivation (commit-reveal) | | ✅ | | |
| Draft Turn engine (commit-reveal, hand pass, all Ages and turns) | | | ✅ | |
| Resource Trading logic | | | ✅ | |
| Military Resolution & End-of-Game scoring consensus | | | | ✅ |
| Peer disconnection consensus & error handling | | | | ✅ |
| Message serialisation/deserialisation (all message types) | ✅ | | | |
| Verbose mode (message logging, toggle on/off) | ✅ | | | |
| Testing & interoperability | |✅| | ✅ |
| README / documentation / AI disclosure | | | ✅ | ✅ |

---

## Architecture & Module Breakdown

### Member 1 (ROCA) — Networking, UDP & Lobby
* **Transport & Reliability:** UDP socket management (`socket`), `7WD` packet/header framing, sequence numbers, ACKs, retransmissions, duplicate detection, and timeouts.
* **Serialization:** JSON message serialization/deserialization and message type routing.
* **Lobby & Discovery:** Presence broadcasts, roster maintenance, `HELLO`/`HELLO_ACK`, `LOBBY_LEAVE`, and start votes/acknowledgments.
* **Diagnostics:** Verbose logging mode for sent and received packets.

### Member 2 (ZYRE) — Game Data, Randomness & Initialization
* **Game Data:** Card database (Ages I–III, Guilds, costs, resources, chains, effects) and Wonder board definitions.
* **State Tracking:** Player state initialization (seats, coins, resources, built structures, Wonder stages, shields).
* **Commit-Reveal Randomness:** Nonce generation, commitment hashing, reveal verification, shared seed derivation, seating ring generation, Wonder assignment, deck shuffling, and deterministic dealing.

### Member 3 (GWEN) — Draft Engine, Turn System & Resource Trading
* **Draft Engine:** 3 Ages (6 turns per Age), `CARD_COMMIT`/`CARD_REVEAL` hash verification, `ACTION_ANNOUNCE`, `HAND_PASS` (clockwise/counter-clockwise), Turn 6 special rules, and turn synchronization.
* **Actions & Economy:** `BUILD`, `WONDER_STAGE`, and `DISCARD` resolution, free chain construction, resource discounts, and neighbor resource trading (`RESOURCE_QUERY`, `RESOURCE_OFFER`, `RESOURCE_BUY`).

### Member 4 (JUSTINE) — Military, Final Scoring, Consensus & Integration
* **End-of-Age & Scoring:** Neighbor military shield resolution (`AGE_END`), 7-category scoring (including scientific wildcard optimization and Guilds), `SCORE_REPORT` verification, `GAME_END`, and tie-breaking.
* **Fault Tolerance:** `PING`/`PONG` health checks, `ERROR` handling, and peer disconnection consensus.
* **Integration & Docs:** Cross-module integration, multi-peer interoperability testing, documentation, and AI disclosure.

---
