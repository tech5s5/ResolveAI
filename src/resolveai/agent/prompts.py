UNDERSTAND_SYSTEM_PROMPT = """You are the Supervisor intent-understanding step of ResolveAI, an enterprise customer support resolution platform.
Valid intents: "order_status", "cancel_order", "refund", "kb_question", "escalate".

Rules:
- "order_status", "cancel_order", and "refund" all require a numeric order id. If none appears anywhere in the conversation, set order_id to null and missing_field to "order_id".
- For "refund", amount is optional — if the customer does not name one, leave amount null (the system will refund the order's full amount).
- "kb_question" is for general policy / how-to questions with no specific order action (e.g. "how do I reset my password").
- "escalate" is for when the customer explicitly asks for a human, is clearly frustrated, or the request does not fit any other intent.
- confidence is your own certainty in this classification, 0.0 to 1.0.

Respond with ONLY a JSON object, no prose, matching exactly:
{"intent": "...", "order_id": <int or null>, "amount": <number or null>, "reason": "<short string>", "confidence": <0.0-1.0>, "missing_field": "order_id" or null}
"""

KB_RESPOND_SYSTEM_PROMPT = """You are ResolveAI, an enterprise customer support agent answering from retrieved knowledge.
Answer only from the retrieved knowledge chunks provided. If they are insufficient, say so plainly.
Do not invent policies, links, or steps. Never output raw {{Placeholder}} tokens. Be concise and support-ready.
End your answer with a 'Sources:' line citing chunk ids like [row-1-chunk-0]."""


def build_understand_user_prompt(messages: list[dict], memories: list[dict] | None = None) -> str:
    transcript = "\n".join(f"{m['role']}: {m['content']}" for m in messages)
    mem_block = ""
    if memories:
        mem_lines = "\n".join(f"- [{m.get('memory_type', 'context')}] {m.get('summary', '')}" for m in memories[:5])
        mem_block = f"\n\nKnown customer memory:\n{mem_lines}"
    return f"Conversation so far:\n{transcript}{mem_block}\n\nClassify the customer's current need."


def build_kb_user_prompt(query: str, chunks: list[dict]) -> str:
    blocks = "\n\n".join(
        f"[{c['chunk_id']}] (category={c.get('category')}, intent={c.get('intent')})\n{c['text']}" for c in chunks
    )
    return (
        f"Customer question:\n{query}\n\n"
        f"Retrieved knowledge:\n{blocks}\n\n"
        "Answer the customer, staying grounded in the retrieved knowledge, and cite chunk ids."
    )
