# morrowind-witness

Lets Claude see and hear *The Elder Scrolls III: Morrowind* while you play,
through Claude Desktop.

An MWSE Lua mod reports what the game engine knows (where you are, who's
nearby, dialogue, journal, books, combat, every sound with its source and
direction). A small local MCP server captures the game window and the PC's
audio, and gives Claude five tools: `look`, `recent_scenes`, `status`,
`what_happened` and `listen`.

Windows, MWSE, Claude Desktop. Setup, design notes and settings are in
[`witness/README.md`](witness/README.md).

Tests: `pip install -r witness/requirements.txt pytest lupa`, then
`python -m pytest witness/tests`.
