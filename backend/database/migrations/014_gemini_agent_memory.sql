-- Persistent multi-turn conversation and tool memory for MARDA's central Gemini agent.
-- Stores user transcripts/prompts, assistant responses, tool calls, and context snapshots
-- per owner_id + conversation_id so contextual follow-ups work across voice and text turns.

CREATE TABLE IF NOT EXISTS agent_conversation_turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT 'voice',
    user_message TEXT NOT NULL,
    assistant_reply TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    tool_calls_json TEXT NOT NULL DEFAULT '[]',
    tool_results_json TEXT NOT NULL DEFAULT '[]',
    context_summary TEXT NOT NULL DEFAULT '',
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_agent_conv_owner_conv_created
    ON agent_conversation_turns (owner_id, conversation_id, id DESC);
