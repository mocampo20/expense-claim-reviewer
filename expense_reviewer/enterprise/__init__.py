"""Optional enterprise enhancement: a multi-role portal on top of the reviewer.

Nothing in the assessment application (CLI and ``app.py``) imports this package.
It adds accounts, a human decision workflow and administration around the
existing claim stores, policy engine, save gate and agent. It holds no policy
rule that could replace one of theirs: it can only be more restrictive.
"""
