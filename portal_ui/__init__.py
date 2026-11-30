"""Streamlit pages of the enterprise portal (``portal.py``).

They only draw and collect input. Every read and change goes through
``expense_reviewer.enterprise``, which authorizes it again; hiding a page is not
what protects it. Claim text, comments and model text are untrusted and shown
only as plain text.
"""
