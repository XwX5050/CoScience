"""Structured generation contracts and the AI runtime client boundary.

Python owns contracts, validation, grouping, checkpoints and the ledger. The
model transport lives in the local AI runtime; nothing in this package talks to
a provider directly and no prompt or API key is persisted here.
"""
