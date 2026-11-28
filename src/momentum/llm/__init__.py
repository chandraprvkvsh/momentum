"""LLM layer (PLAN section 4): client, schemas, prompt assembly, validators and the code-side gates.

Nothing here writes to the database except the optional `llm_calls` row recorded by the client.
Every model output is a proposal; services (a later phase) turn accepted proposals into rows.
"""
