"""Engine room — parsers, extraction, verifier, recovery.

See the Architecture section of README.md. Every engine returns typed dataclasses;
no raw dicts cross module boundaries so the verifier can assume shape.
"""
