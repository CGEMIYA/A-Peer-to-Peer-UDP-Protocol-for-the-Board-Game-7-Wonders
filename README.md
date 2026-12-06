# A-Peer-to-Peer-UDP-Protocol-for-the-Board-Game-7-Wonders
A Peer-to-Peer UDP Protocol for the Board Game 7 Wonders

THIS SHOULD CONTAIN
Build and run instructions, including how to enable verbose mode
Work Distribution Matrix (see Groupings section)
AI Usage section — all tools used and how they were used
Any known limitations or deviations from the RFC


python peer_cli.py --room <room num> --name <name> --verbose
Commands while activating peer_cli.py
peers              list peers and whether they are live
stats              per-channel stats (seq, ACK, RTO, last_rtt_ms)
ping 2             PING peer 2 and print the RTT (Any peer can be pinged)
gm hello           group chat to everyone
dm 2 hi            direct message to peer 2 (Any peer can be direct message)
verbose on|off     toggle verbose mode at runtime
quit               quit the session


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
