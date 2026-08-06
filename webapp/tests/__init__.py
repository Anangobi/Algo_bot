"""Tests for the multi-tenant web app.

This package marker exists so pytest resolves the test modules as
``webapp.tests.*`` and puts the repository root on ``sys.path``, which is what
makes ``from webapp import dashboard`` work no matter where pytest is invoked
from.
"""
